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
import socket
import hashlib
import logging
import datetime
import ipaddress
import threading
import webbrowser
from urllib.parse import urlparse, unquote, urljoin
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


def detect_windows_install_mode() -> str:
    """
    Returns 'installer' when BeatVault is running from an Inno Setup installation
    (or from Python source in development) and 'portable' when running as a
    standalone frozen executable outside an Inno Setup install directory.
    """
    if not getattr(sys, "frozen", False) or sys.platform != "win32":
        return "installer"
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    for unins_name in ("unins000.exe", "unins001.exe"):
        if os.path.isfile(os.path.join(exe_dir, unins_name)):
            return "installer"
    try:
        import winreg
        subkey = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\{5E3A1C90-8B94-4F1E-9C3E-2A4D7B8C0F12}_is1"
        for root_hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(root_hive, subkey) as key:
                    loc, _ = winreg.QueryValueEx(key, "InstallLocation")
                    if loc and os.path.normcase(os.path.abspath(str(loc))) == os.path.normcase(exe_dir):
                        return "installer"
            except OSError:
                continue
    except Exception:
        pass
    return "portable"


def get_update_staging_dir() -> str:
    """Returns a dedicated internal staging folder for verified in-app updates."""
    if sys.platform == "win32":
        base = os.getenv("LOCALAPPDATA") or os.getenv("APPDATA") or os.path.expanduser("~")
        path = os.path.abspath(os.path.join(base, APP_NAME, "updates"))
    else:
        import tempfile
        path = os.path.abspath(os.path.join(tempfile.gettempdir(), f"{APP_NAME}_updates"))
    os.makedirs(path, exist_ok=True)
    return path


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
    from GitHub Release notes so same-version Desktop updates can be detected cleanly.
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
    r"^(?:what'?s new(?:\s+in\s+.*)?|release\s*(?:notes|highlights|preparing\.{0,3})|changelog|"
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
        self._last_check_mono: float = 0.0

    def check_for_updates(self, manual: bool = False, timeout: int = 6) -> Dict[str, Any]:
        """
        Synchronously queries GitHub Releases API for the latest release.
        Uses a lock and short cooldown to deduplicate concurrent startup checks.
        Returns a structured dictionary with update information.
        """
        with self._check_lock:
            if (
                not manual
                and isinstance(self.last_result, dict)
                and self.last_result.get("success")
                and (time.monotonic() - self._last_check_mono) < 30.0
            ):
                return dict(self.last_result)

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
                "install_mode": detect_windows_install_mode(),
                "installer_sha256": "",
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
                            if not rel_tag.startswith("android-"):
                                data = rel
                                break
                    if not isinstance(data, dict):
                        result.update({
                            "success": True,
                            "update_available": False,
                            "status_message": "No public Windows releases found on GitHub repository.",
                            "html_url": GITHUB_RELEASES_URL,
                        })
                        logger.info("No matching desktop release found in GitHub Releases API response.")
                        return result

                    tag_name = data.get("tag_name", "").strip()
                    release_name = data.get("name", "") or tag_name
                    html_url = data.get("html_url", GITHUB_RELEASES_URL)
                    body = data.get("body", "")
                    published_at = data.get("published_at", "")
                    raw_assets = data.get("assets", [])

                    assets_list: List[Dict[str, Any]] = []
                    setup_url = ""
                    setup_sha256 = ""
                    portable_url = ""
                    portable_sha256 = ""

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
                        if name_lower.endswith((".exe", ".msi")):
                            if "setup" in name_lower or name_lower.endswith(".msi"):
                                if not setup_url:
                                    setup_url = asset_info["download_url"]
                                    setup_sha256 = asset_info["digest"]
                            else:
                                if not portable_url:
                                    portable_url = asset_info["download_url"]
                                    portable_sha256 = asset_info["digest"]

                    install_mode = detect_windows_install_mode()
                    if install_mode == "portable" and portable_url:
                        installer_download_url = portable_url
                        installer_sha256 = portable_sha256
                    elif setup_url:
                        installer_download_url = setup_url
                        installer_sha256 = setup_sha256
                    elif portable_url:
                        installer_download_url = portable_url
                        installer_sha256 = portable_sha256
                    else:
                        installer_download_url = ""
                        installer_sha256 = ""

                    if not installer_download_url and assets_list:
                        first_dl = str(assets_list[0].get("download_url") or "")
                        if first_dl.lower().endswith((".exe", ".msi")):
                            installer_download_url = first_dl
                    # Leave installer_download_url empty when no Windows installer binary is attached
                    # so downloadUpdate() safely falls back to opening the release page instead of saving HTML.

                    clean_latest_v = tag_name.lstrip("vV") if tag_name else self.current_version
                    remote_meta = parse_build_marker(body)
                    remote_build_number = int(remote_meta.get("build_number") or 0)
                    remote_build_commit = str(remote_meta.get("commit") or "").strip()
                    if install_mode != "portable" and setup_url and installer_download_url == setup_url:
                        installer_sha256 = installer_sha256 or str(remote_meta.get("sha256") or "")

                    has_semver_update = is_newer_version(tag_name, self.current_version)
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
                        "install_mode": install_mode,
                        "installer_sha256": installer_sha256,
                        "release_tag": tag_name,
                        "release_name": release_name,
                        "release_notes": body,
                        "release_highlights": highlights,
                        "release_summary": release_summary,
                        "html_url": html_url,
                        "download_url": installer_download_url,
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
                self.last_result = result
                if result.get("success"):
                    self._last_check_mono = time.monotonic()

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


def _is_safe_web_url(url: str) -> bool:
    try:
        parsed = urlparse(str(url or "").strip())
    except Exception:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host or host == "localhost" or host.endswith(".local"):
        return False
    if host.startswith(("0x", "0X")) or host.isdigit():
        return False
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            return False
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
            for _fam, _type, _proto, _canon, sockaddr in infos:
                ip_str = sockaddr[0].split("%", 1)[0]
                ip_obj = ipaddress.ip_address(ip_str)
                if (
                    ip_obj.is_private
                    or ip_obj.is_loopback
                    or ip_obj.is_link_local
                    or ip_obj.is_reserved
                    or ip_obj.is_multicast
                    or ip_obj.is_unspecified
                ):
                    return False
        except socket.gaierror:
            pass
        except Exception:
            return False
    return True


def open_release_page(url: Optional[str] = None) -> bool:
    """
    Opens the GitHub release page in the system default web browser.
    """
    raw_target = url.strip() if url and url.strip() else GITHUB_RELEASES_URL
    target = raw_target if _is_safe_web_url(raw_target) else GITHUB_RELEASES_URL
    try:
        webbrowser.open(target)
        return True
    except Exception as e:
        logger.error(f"Failed to open release page {target}: {e}")
        return False


def download_release_asset(
    download_url: str,
    dest_folder: Optional[str] = None,
    progress_callback: Optional[Callable[[int, int], None]] = None,
    expected_sha256: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Downloads an installer or release asset file in chunks with progress reporting
    and optional SHA-256 verification. Returns destination file path on success.
    """
    if not download_url or not _is_safe_web_url(download_url):
        return {"success": False, "error": "Invalid or disallowed download URL"}

    target_dir = os.path.abspath(dest_folder or os.path.join(os.path.expanduser("~"), "Downloads"))
    os.makedirs(target_dir, exist_ok=True)

    url_path = unquote(urlparse(download_url).path or "")
    raw_name = os.path.basename(url_path.replace("\\", "/")).strip()
    raw_name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", raw_name)
    if not raw_name or raw_name in (".", ".."):
        raw_name = "BeatVault-Update.exe"
    filename = raw_name

    target_path = os.path.abspath(os.path.join(target_dir, filename))
    try:
        if os.path.commonpath([target_dir, target_path]) != target_dir:
            return {"success": False, "error": "Invalid installer filename"}
    except ValueError:
        return {"success": False, "error": "Invalid installer filename"}

    expected = ""
    if expected_sha256 and isinstance(expected_sha256, str) and expected_sha256.strip():
        expected = expected_sha256.strip().lower()
        if expected.startswith("sha256:"):
            expected = expected[len("sha256:"):].strip()

    hasher = hashlib.sha256()
    max_download_bytes = 512 * 1024 * 1024
    cur_url = download_url

    try:
        for _hop in range(6):
            if not _is_safe_web_url(cur_url):
                return {"success": False, "error": "Invalid or disallowed redirect URL"}
            with requests.get(cur_url, stream=True, timeout=20, allow_redirects=False) as r:
                code = getattr(r, "status_code", 200)
                if isinstance(code, int) and code in (301, 302, 303, 307, 308):
                    loc = r.headers.get("Location") if hasattr(r, "headers") else None
                    if not loc:
                        return {"success": False, "error": "Redirect missing Location header"}
                    cur_url = urljoin(cur_url, loc)
                    continue
                r.raise_for_status()
                ctype = str(r.headers.get("content-type", "") or "").lower()
                if "text/html" in ctype or not filename.lower().endswith((".exe", ".msi")):
                    return {
                        "success": False,
                        "error": "No direct installer binary found; please download the installer from GitHub Releases.",
                    }
                try:
                    total_size = max(0, int(r.headers.get("content-length") or 0))
                except (TypeError, ValueError):
                    total_size = 0
                if total_size > max_download_bytes:
                    return {"success": False, "error": "Update installer exceeds maximum safe file size."}
                downloaded = 0

                with open(target_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=65536):
                        if chunk:
                            downloaded += len(chunk)
                            if downloaded > max_download_bytes:
                                return {"success": False, "error": "Update installer exceeded safe download size limit."}
                            f.write(chunk)
                            hasher.update(chunk)
                            if progress_callback and total_size > 0:
                                progress_callback(downloaded, total_size)
                break
        else:
            return {"success": False, "error": "Too many redirects while downloading update"}

        actual_sha256 = hasher.hexdigest().lower()
        if expected and actual_sha256 != expected:
            try:
                if os.path.exists(target_path):
                    os.remove(target_path)
            except OSError:
                pass
            return {
                "success": False,
                "error": "SHA-256 checksum verification failed for downloaded update asset.",
                "sha256": actual_sha256,
                "expected_sha256": expected,
            }

        return {
            "success": True,
            "file_path": target_path,
            "file_name": filename,
            "sha256": actual_sha256,
            "verified": bool(expected),
        }
    except Exception as e:
        try:
            if os.path.exists(target_path):
                os.remove(target_path)
        except OSError:
            pass
        logger.error(f"Error downloading update asset: {e}")
        return {"success": False, "error": str(e)}
