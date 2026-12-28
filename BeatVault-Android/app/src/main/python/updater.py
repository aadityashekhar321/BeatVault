"""
BeatVault In-App Auto-Updater & GitHub Release Sync Service
Provides non-blocking GitHub releases querying, semver comparison,
background startup update notifications, and 1-click update installation.
"""

import os
import sys
import re
import json
import time
import logging
import datetime
import threading
from typing import Tuple, Optional, Dict, Any, Callable, List

import requests

from version import (
    __version__,
    APP_NAME,
    GITHUB_API_LATEST_RELEASE,
    GITHUB_API_RELEASES,
    GITHUB_RELEASES_URL,
    GITHUB_REPO_URL,
    get_build_meta,
    get_version_info,
)

logger = logging.getLogger("updater")


def _normalize_sha256(val: Any) -> str:
    if not val or not isinstance(val, str):
        return ""
    cleaned = val.strip().lower()
    if cleaned.startswith("sha256:"):
        cleaned = cleaned[len("sha256:"):].strip()
    return cleaned if re.fullmatch(r"[a-f0-9]{64}", cleaned) else ""


def parse_build_marker(body: Optional[str]) -> Dict[str, Any]:
    """
    Extracts CI build metadata (`<!-- bv-build:version=...;run=...;commit=...;sha256=... -->`)
    from GitHub Release notes so same-version APK updates can be detected reliably.
    """
    info: Dict[str, Any] = {
        "version": "",
        "build_number": 0,
        "commit": "",
        "sha256": "",
    }
    if not body or not isinstance(body, str):
        return info

    marker = re.search(r"<!--\s*bv-build:([^>]+?)\s*-->", body, re.IGNORECASE)
    if marker:
        for part in marker.group(1).split(";"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            key = k.strip().lower()
            val = v.strip()
            if key == "version":
                info["version"] = val.lstrip("vV")
            elif key in ("run", "build", "build_number"):
                try:
                    info["build_number"] = int(val)
                except ValueError:
                    pass
            elif key in ("commit", "sha"):
                info["commit"] = val
            elif key == "sha256":
                info["sha256"] = _normalize_sha256(val)
        return info

    # Graceful fallback for visible build footer if HTML comment stripped
    build_match = re.search(r"Build\s*#(\d+)", body, re.IGNORECASE)
    if build_match:
        try:
            info["build_number"] = int(build_match.group(1))
        except ValueError:
            pass
    return info


_BOILERPLATE_LINE_RE = re.compile(
    r"^(?:\*\*)?(?:full changelog|latest ci build|sha-?256|checksum)(?:\*\*)?\s*:",
    re.IGNORECASE,
)
_GENERIC_HEADING_RE = re.compile(
    r"^(?:what'?s new(?:\s+in\s+.*)?|release\s*(?:notes|highlights)|changelog|"
    r"highlights|features|bug\s*fixes|fixes|improvements|latest\s*build\s*changes(?:\s*\([^)]*\))?|"
    r"new\s*features|security|updates|changes(?:\s+since\s+.*)?)$",
    re.IGNORECASE,
)


def _strip_markdown_inline(text: str) -> str:
    cleaned = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
    cleaned = cleaned.replace("`", "")
    cleaned = re.sub(r"\*\*([^*]+)\*\*|__([^_]+)__", r"\1\2", cleaned)
    cleaned = re.sub(r"(?<!\w)[*_]([^*_]+)[*_](?!\w)", r"\1", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip()


def extract_release_highlights(body: Optional[str], max_items: int = 8) -> List[str]:
    """
    Extracts clean, user-facing 'What's New' bullet highlights from GitHub Release markdown,
    stripping CI build markers, raw SHA-256 footers, and compare URLs.
    """
    if not body or not isinstance(body, str):
        return []

    no_comments = re.sub(r"<!--[\s\S]*?-->", "\n", body)
    highlights: List[str] = []
    seen = set()

    for raw_line in no_comments.splitlines():
        line = raw_line.strip()
        if not line or re.match(r"^[-*_]{3,}$", line):
            continue

        heading_match = re.match(r"^#{1,6}\s+(.*)$", line)
        if heading_match:
            heading_txt = _strip_markdown_inline(heading_match.group(1)).rstrip(":")
            if not heading_txt or _GENERIC_HEADING_RE.match(heading_txt) or _BOILERPLATE_LINE_RE.match(heading_txt):
                continue
            cleaned_line = heading_txt
        else:
            list_match = re.match(r"^(?:[-*+•]|\d+[.)])\s+(.*)$", line)
            cleaned_line = _strip_markdown_inline(list_match.group(1) if list_match else line)

        if not cleaned_line or _BOILERPLATE_LINE_RE.match(cleaned_line):
            continue
        if cleaned_line.startswith("http://") or cleaned_line.startswith("https://"):
            continue
        if _GENERIC_HEADING_RE.match(cleaned_line.rstrip(":")):
            continue

        key = cleaned_line.lower()
        if key in seen:
            continue
        seen.add(key)
        highlights.append(cleaned_line)
        if len(highlights) >= max_items:
            break

    return highlights


def build_release_summary(highlights: List[str], release_name: str = "") -> str:
    """Returns a concise 1-line preview of what's new for badges/notifications."""
    if not highlights:
        return _strip_markdown_inline(str(release_name or ""))
    first = highlights[0]
    if len(first) > 110:
        first = first[:107].rstrip() + "..."
    extra = len(highlights) - 1
    return f"{first} (+{extra} more)" if extra > 0 else first


def parse_version(v_str: str) -> Tuple[int, ...]:
    """
    Parses a semver string (e.g. 'v1.2.3', '1.0.0', 'v2.1.0-beta') into a tuple of integers.
    Strips leading 'v' or 'V' and non-numeric suffixes for numeric comparison.
    """
    if not v_str:
        return (0, 0, 0)
    clean = str(v_str).strip().lstrip("vV")
    matches = re.findall(r"\d+", clean)
    if not matches:
        return (0, 0, 0)
    return tuple(int(x) for x in matches)


def _semver_sort_key(v_str: str) -> Tuple[Tuple[int, ...], int, Tuple[Tuple[int, Any], ...]]:
    """
    Returns a strict semver comparison key where prereleases (e.g. '1.8.4-rc1')
    sort BEFORE the final release ('1.8.4').
    """
    if not v_str:
        return ((0, 0, 0), 1, ())
    clean = str(v_str).strip().lstrip("vV")
    no_build = clean.split("+", 1)[0]
    if "-" in no_build:
        core_part, pre_part = no_build.split("-", 1)
        is_release = 0
    else:
        core_part, pre_part = no_build, ""
        is_release = 1

    core_nums = tuple(int(x) for x in re.findall(r"\d+", core_part)) or (0, 0, 0)
    pre_tokens: List[Tuple[int, Any]] = []
    for tok in re.split(r"[.\-_]+", pre_part.strip()):
        if not tok:
            continue
        if tok.isdigit():
            pre_tokens.append((0, int(tok)))
        else:
            pre_tokens.append((1, tok.lower()))
    return (core_nums, is_release, tuple(pre_tokens))


def is_newer_version(latest_v: str, current_v: str) -> bool:
    """
    Returns True if latest_v is strictly newer than current_v.
    Correctly handles different segment counts (e.g. 1.0 vs 1.0.1) and prereleases.
    """
    return compare_semver(latest_v, current_v) > 0


def compare_semver(v1: str, v2: str) -> int:
    """
    Compares two version strings.
    Returns 1 if v1 > v2, 0 if v1 == v2, -1 if v1 < v2.
    """
    c1, rel1, pre1 = _semver_sort_key(v1)
    c2, rel2, pre2 = _semver_sort_key(v2)
    max_len = max(len(c1), len(c2), 3)
    p1 = c1 + (0,) * (max_len - len(c1))
    p2 = c2 + (0,) * (max_len - len(c2))

    if p1 != p2:
        return 1 if p1 > p2 else -1
    if rel1 != rel2:
        return 1 if rel1 > rel2 else -1
    if pre1 != pre2:
        return 1 if pre1 > pre2 else -1
    return 0


class UpdateChecker:
    """
    Asynchronous and synchronous GitHub release checker for BeatVault.
    Safely queries GitHub API with zero crashes on rate limits or offline state.
    """
    _serializable = False

    def __init__(
        self,
        current_version: str = __version__,
        current_build_number: Optional[int] = None,
        current_build_commit: Optional[str] = None,
    ):
        self.current_version = current_version
        meta = get_build_meta()
        self.current_build_number = int(
            meta["build_number"] if current_build_number is None else (current_build_number or 0)
        )
        self.current_build_commit = str(
            meta["build_commit"] if current_build_commit is None else (current_build_commit or "")
        ).strip()
        self.last_result: Optional[Dict[str, Any]] = None
        self.is_checking: bool = False
        self._check_lock = threading.Lock()
        self._last_check_ts: float = 0.0

    def check_for_updates(self, manual: bool = False, timeout: int = 6) -> Dict[str, Any]:
        """
        Synchronously queries GitHub Releases API for the latest release.
        Returns a structured dictionary with update information.
        """
        with self._check_lock:
            if not manual and self.last_result and self.last_result.get("success") and (time.monotonic() - self._last_check_ts) < 30.0:
                cached_copy = dict(self.last_result)
                cached_copy["manual"] = False
                return cached_copy
            return self._check_for_updates_locked(manual=manual, timeout=timeout)

    def _check_for_updates_locked(self, manual: bool = False, timeout: int = 6) -> Dict[str, Any]:
        self.is_checking = True
        result: Dict[str, Any] = {
            "success": False,
            "update_available": False,
            "same_version_update": False,
            "current_version": self.current_version,
            "latest_version": self.current_version,
            "current_build_number": self.current_build_number,
            "current_build_commit": self.current_build_commit,
            "latest_build_number": 0,
            "latest_build_commit": "",
            "update_key": self.current_version,
            "apk_sha256": "",
            "release_tag": f"v{self.current_version}",
            "release_name": "",
            "release_notes": "",
            "release_highlights": [],
            "release_summary": "",
            "html_url": GITHUB_RELEASES_URL,
            "download_url": "",
            "published_at": "",
            "assets": [],
            "manual": manual,
            "checked_at": datetime.datetime.now().isoformat(),
            "status_message": "",
            "error": None,
        }

        headers = {
            "User-Agent": f"{APP_NAME}-AutoUpdater/{self.current_version}",
            "Accept": "application/vnd.github.v3+json",
        }

        try:
            resp = requests.get(f"{GITHUB_API_RELEASES}?per_page=20", headers=headers, timeout=timeout)

            if resp.status_code == 200:
                raw_data = resp.json()
                data = None
                if isinstance(raw_data, dict):
                    data = raw_data
                elif isinstance(raw_data, list):
                    for rel in raw_data:
                        if not isinstance(rel, dict) or rel.get("draft") or rel.get("prerelease"):
                            continue
                        rel_tag = str(rel.get("tag_name") or "").strip().lower()
                        rel_assets = rel.get("assets") or []
                        has_apk = any(
                            isinstance(a, dict) and str(a.get("name") or "").lower().endswith(".apk")
                            for a in rel_assets
                        )
                        if rel_tag.startswith("android-") or has_apk:
                            data = rel
                            break
                if not isinstance(data, dict):
                    result.update({
                        "success": True,
                        "update_available": False,
                        "status_message": "No public Android releases found on GitHub repository.",
                        "html_url": GITHUB_RELEASES_URL,
                    })
                    logger.info("No matching Android release found in GitHub Releases API response.")
                    return result

                tag_name = data.get("tag_name", "").strip()
                release_name = data.get("name", "") or tag_name
                html_url = data.get("html_url", GITHUB_RELEASES_URL)
                body = data.get("body", "")
                published_at = data.get("published_at", "")
                raw_assets = data.get("assets", [])

                assets_list: List[Dict[str, Any]] = []
                apk_download_url = ""
                fallback_download_url = ""
                apk_size = 0
                apk_sha256 = ""

                for a in raw_assets:
                    asset_info = {
                        "name": a.get("name", ""),
                        "size": a.get("size", 0),
                        "digest": _normalize_sha256(a.get("digest", "")),
                        "download_url": a.get("browser_download_url", ""),
                        "download_count": a.get("download_count", 0),
                    }
                    assets_list.append(asset_info)
                    name_lower = asset_info["name"].lower()
                    if name_lower.endswith(".apk"):
                        is_debug_apk = name_lower.endswith("-debug.apk")
                        if not apk_download_url or not is_debug_apk:
                            apk_download_url = asset_info["download_url"]
                            apk_size = int(asset_info.get("size") or 0)
                            if not is_debug_apk:
                                apk_sha256 = asset_info["digest"] or ""
                            elif not apk_sha256:
                                apk_sha256 = asset_info["digest"]
                    elif not fallback_download_url and (
                        name_lower.endswith(".exe") or "setup" in name_lower
                    ):
                        fallback_download_url = asset_info["download_url"]

                if not fallback_download_url and assets_list:
                    fallback_download_url = assets_list[0].get("download_url", "")

                installer_download_url = apk_download_url or fallback_download_url

                clean_latest_v = tag_name.lstrip("vV") if tag_name else self.current_version
                if clean_latest_v.startswith("android-v"):
                    clean_latest_v = clean_latest_v[len("android-v"):]
                elif clean_latest_v.startswith("android-"):
                    clean_latest_v = clean_latest_v[len("android-"):]

                remote_meta = parse_build_marker(body)
                remote_build_number = int(remote_meta.get("build_number") or 0)
                remote_build_commit = str(remote_meta.get("commit") or "").strip()
                if apk_download_url:
                    apk_sha256 = apk_sha256 or str(remote_meta.get("sha256") or "")

                has_semver_update = is_newer_version(clean_latest_v, self.current_version)
                same_version_update = False
                if (
                    not has_semver_update
                    and compare_semver(clean_latest_v, self.current_version) == 0
                    and remote_build_number > 0
                    and self.current_build_number > 0
                ):
                    commit_changed = (
                        bool(remote_build_commit)
                        and bool(self.current_build_commit)
                        and remote_build_commit != self.current_build_commit
                        and remote_build_number >= self.current_build_number
                    )
                    if remote_build_number > self.current_build_number or commit_changed:
                        same_version_update = True

                has_update = has_semver_update or same_version_update
                update_key = (
                    f"{clean_latest_v}-b{remote_build_number}"
                    if (same_version_update and remote_build_number > 0)
                    else clean_latest_v
                )
                if has_semver_update:
                    status_msg = f"BeatVault v{clean_latest_v} is available!"
                elif same_version_update:
                    status_msg = (
                        f"New build update in BeatVault v{clean_latest_v} "
                        f"(Build #{remote_build_number})!"
                    )
                elif self.current_build_number > 0:
                    status_msg = (
                        f"You're running the latest build of BeatVault "
                        f"(v{self.current_version} • Build #{self.current_build_number})."
                    )
                else:
                    status_msg = f"You're running the latest version of BeatVault (v{self.current_version})."

                highlights = extract_release_highlights(body)
                release_summary = build_release_summary(highlights, release_name=release_name)

                result.update({
                    "success": True,
                    "update_available": has_update,
                    "same_version_update": same_version_update,
                    "latest_version": clean_latest_v,
                    "latest_build_number": remote_build_number,
                    "latest_build_commit": remote_build_commit,
                    "update_key": update_key,
                    "apk_sha256": apk_sha256,
                    "release_tag": tag_name,
                    "release_name": release_name,
                    "release_notes": body,
                    "release_highlights": highlights,
                    "release_summary": release_summary,
                    "html_url": html_url,
                    "download_url": installer_download_url,
                    "apk_download_url": apk_download_url,
                    "apk_size": apk_size,
                    "published_at": published_at,
                    "assets": assets_list,
                    "status_message": status_msg,
                })
                logger.info(
                    f"Update check completed. Has update: {has_update} (same_version={same_version_update}, "
                    f"latest={tag_name}#{remote_build_number}, current={self.current_version}#{self.current_build_number})"
                )

            elif resp.status_code == 404:
                result.update({
                    "success": True,
                    "update_available": False,
                    "status_message": "No public releases found on GitHub repository.",
                    "html_url": GITHUB_RELEASES_URL,
                })
                logger.info("GitHub API returned 404: No releases yet.")

            elif resp.status_code in (403, 429):
                result.update({
                    "success": False,
                    "update_available": False,
                    "error": "rate_limited",
                    "status_message": "GitHub API rate limit exceeded. Please check back later.",
                    "html_url": GITHUB_RELEASES_URL,
                })
                logger.warning("GitHub API rate limit hit during update check.")

            else:
                result.update({
                    "success": False,
                    "update_available": False,
                    "error": f"http_{resp.status_code}",
                    "status_message": f"GitHub returned HTTP status {resp.status_code}.",
                    "html_url": GITHUB_RELEASES_URL,
                })
                logger.warning(f"GitHub API update check returned HTTP {resp.status_code}")

        except requests.exceptions.Timeout:
            result.update({
                "success": False,
                "update_available": False,
                "error": "timeout",
                "status_message": "Connection timed out while checking for updates.",
                "html_url": GITHUB_RELEASES_URL,
            })
            logger.info("Update check request timed out.")

        except requests.exceptions.RequestException as e:
            result.update({
                "success": False,
                "update_available": False,
                "error": "network_error",
                "status_message": "Unable to connect to GitHub. Check your internet connection.",
                "html_url": GITHUB_RELEASES_URL,
            })
            logger.info(f"Network error during update check: {e}")

        except Exception as e:
            result.update({
                "success": False,
                "update_available": False,
                "error": "unexpected_error",
                "status_message": f"Unexpected error checking updates: {e}",
                "html_url": GITHUB_RELEASES_URL,
            })
            logger.error(f"Unexpected error in update check: {e}")

        finally:
            self.is_checking = False
            if result.get("success"):
                self._last_check_ts = time.monotonic()
            self.last_result = result

        return result

    def check_for_updates_async(
        self,
        callback: Optional[Callable[[Dict[str, Any]], None]] = None,
        manual: bool = False,
        delay_seconds: float = 0.0,
    ) -> threading.Thread:
        """
        Launches check_for_updates in a background daemon thread.
        Optional delay_seconds is useful for delayed startup checks.
        """
        import time

        def worker():
            if delay_seconds > 0:
                time.sleep(delay_seconds)
            res = self.check_for_updates(manual=manual)
            if callback:
                try:
                    callback(res)
                except Exception as cb_err:
                    logger.error(f"Error executing update callback: {cb_err}")

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        return thread
