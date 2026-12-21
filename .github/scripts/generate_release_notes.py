"""
Generates clean, human-readable 'What's New' release notes for BeatVault Windows & Android
GitHub Releases while preserving custom author notes and CI build metadata markers.
"""

import argparse
import os
import re
import subprocess
import sys
from typing import Iterable, List, Optional, Tuple


_PREFIX_LABELS = {
    "feat": "New",
    "fix": "Fix",
    "perf": "Improved",
    "ui": "UI",
    "ux": "UI",
    "style": "UI",
    "harden": "Security",
    "sec": "Security",
    "security": "Security",
    "refactor": "Improved",
}

_NOISE_SUBJECT_RE = re.compile(
    r"^(?:merge\b|revert\s+\"merge|chore\(release\)|ci(?:\([^)]*\))?:|build(?:\([^)]*\))?:\s*bump\b|"
    r"docs(?:\([^)]*\))?:|wip\b|\[skip ci\])",
    re.IGNORECASE,
)

_PLACEHOLDER_LINE_RE = re.compile(
    r"^(?:release\s+preparing\.{0,3}|preparing\s+release\.{0,3}|tbd)$",
    re.IGNORECASE,
)

_PREV_BUILD_MARKER_RE = re.compile(r"<!--\s*bv-build:([^>]+?)\s*-->", re.IGNORECASE)
_PREV_BUILD_COMMIT_RE = re.compile(r"<!--\s*bv-build:[^>]*\bcommit=([a-f0-9]{6,40})\b", re.IGNORECASE)

_VERSION_PAIR_TAIL_RE = re.compile(
    r"\s*[\(\[]"
    r"(?:desktop\s+|windows\s+|android\s+)?(?:android-)?v?\d+(?:\.\d+)+"
    r"(?:\s*(?:/|&|,|\band\b)\s*(?:desktop\s+|windows\s+|android\s+)?(?:android-)?v?\d+(?:\.\d+)+)*"
    r"[\)\]]\s*$",
    re.IGNORECASE,
)

_CROSS_PLATFORM_PHRASE_RE = re.compile(
    r"\s*(?:\b(?:for|on|across)\s+)?"
    r"(?:"
    r"(?:desktop|windows)\s+(?:android-)?v?\d+(?:\.\d+)*\s*(?:&|and|/)\s*(?:android|mobile)\s+(?:android-)?v?\d+(?:\.\d+)*|"
    r"(?:android|mobile)\s+(?:android-)?v?\d+(?:\.\d+)*\s*(?:&|and|/)\s*(?:desktop|windows)\s+(?:android-)?v?\d+(?:\.\d+)*|"
    r"(?:android-)?v?\d+(?:\.\d+)*\s*(?:&|and|/)\s*(?:android-)?v?\d+(?:\.\d+)*|"
    r"(?:desktop|windows)\s*(?:&|and|/)\s*(?:android|mobile)|"
    r"(?:android|mobile)\s*(?:&|and|/)\s*(?:desktop|windows)"
    r")\b",
    re.IGNORECASE,
)

_DESKTOP_TERMS_RE = re.compile(
    r"\b(?:desktop|windows|pywebview|inno\s*setup|installer|portable)\b|\.exe\b",
    re.IGNORECASE,
)
_ANDROID_TERMS_RE = re.compile(
    r"\b(?:android|mobile|kotlin|chaquopy|mediastore|play\s*protect|saf)\b|\.apk\b",
    re.IGNORECASE,
)


def parse_existing_build_marker(body: str) -> dict:
    info = {"version": "", "run": "", "commit": "", "sha256": ""}
    m = _PREV_BUILD_MARKER_RE.search(body or "")
    if not m:
        return info
    for part in m.group(1).split(";"):
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        key = k.strip().lower()
        val = v.strip()
        if key in info:
            info[key] = val.lstrip("vV") if key == "version" else val
    return info


def _strip_auto_blocks(body: str) -> str:
    """Removes previous CI changelog block, placeholders, Full Changelog links, and build footers."""
    if not body:
        return ""
    cleaned = re.sub(
        r"<!--\s*bv-changelog-start\s*-->[\s\S]*?<!--\s*bv-changelog-end\s*-->",
        "",
        body,
        flags=re.IGNORECASE,
    )
    kept_lines: List[str] = []
    for line in cleaned.splitlines():
        s = line.strip()
        if _PLACEHOLDER_LINE_RE.match(s):
            continue
        if re.match(
            r"^(?:\*\*)?(?:Full Changelog|Latest CI Build)(?:\*\*)?\s*:|<!--\s*bv-build:",
            s,
            re.IGNORECASE,
        ):
            continue
        kept_lines.append(line)
    return "\n".join(kept_lines).strip()


def _clause_belongs_to_other_platform(text: str, platform: str) -> bool:
    has_desk = bool(_DESKTOP_TERMS_RE.search(text))
    has_and = bool(_ANDROID_TERMS_RE.search(text))
    if platform == "android":
        return has_desk and not has_and
    if platform == "windows":
        return has_and and not has_desk
    return False


def _sanitize_text_for_platform(desc: str, platform: str) -> Optional[str]:
    text = str(desc or "").strip()
    if not text:
        return None
    text = _VERSION_PAIR_TAIL_RE.sub("", text).strip()
    if platform in ("android", "windows"):
        text = _CROSS_PLATFORM_PHRASE_RE.sub("", text).strip()
        # Filter comma-separated clauses that explicitly reference only the other platform
        raw_clauses = [c.strip() for c in re.split(r"\s*,\s*", text) if c.strip()]
        if len(raw_clauses) > 1:
            kept: List[str] = []
            for idx, raw_c in enumerate(raw_clauses):
                lead_and = raw_c.lower().startswith("and ")
                probe = raw_c[4:].strip() if lead_and else raw_c
                if _clause_belongs_to_other_platform(probe, platform):
                    continue
                kept.append(probe if (idx == 0 or not kept) and lead_and else raw_c)
            if not kept:
                return None
            if len(kept) >= 2 and kept[-1].lower().startswith("and ") and len(kept) == 2:
                text = f"{kept[0]} {kept[1]}"
            else:
                text = ", ".join(kept)
        elif _clause_belongs_to_other_platform(text, platform):
            return None

    text = re.sub(r"\s+,", ",", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" ,;-")
    return text or None


def format_commit_highlight(subject: str, platform: str = "") -> Optional[str]:
    """Formats a single commit subject into a platform-pure What's New bullet, or None if noise."""
    raw = str(subject or "").strip()
    if not raw or _NOISE_SUBJECT_RE.match(raw):
        return None
    if "[skip ci]" in raw.lower():
        return None

    raw = re.sub(r"\s*\(#\d+\)\s*$", "", raw).strip()

    conv = re.match(r"^([a-zA-Z]+)(?:\(([^)]+)\))?!?:\s*(.+)$", raw)
    if conv:
        kind = conv.group(1).strip().lower()
        scope = (conv.group(2) or "").strip()
        desc = conv.group(3).strip()
        if kind in ("chore", "docs", "test", "tests", "ci"):
            return None
        scope_low = scope.lower()
        if platform == "android" and scope_low in ("desktop", "windows", "win"):
            return None
        if platform == "windows" and scope_low in ("android", "mobile", "apk"):
            return None

        cleaned_desc = _sanitize_text_for_platform(desc, platform)
        if not cleaned_desc:
            return None

        label = _PREFIX_LABELS.get(kind)
        if kind in ("android", "windows", "desktop", "mobile") and re.match(r"^v?\d+\.\d+", scope, re.IGNORECASE):
            prefix = ""
        elif scope and scope_low not in (platform.lower(), "desktop", "windows", "android", "mobile", "app", "release", "ci", "repo") and not re.match(r"^v?\d+\.\d+", scope, re.IGNORECASE):
            scope_title = ", ".join(p.strip().replace("-", " ").replace("_", " ").title() for p in scope.split(",") if p.strip())
            prefix = f"{label} ({scope_title}): " if label else f"{scope_title}: "
        else:
            prefix = f"{label}: " if label else ""

        cleaned_desc = cleaned_desc[0].upper() + cleaned_desc[1:]
        return f"{prefix}{cleaned_desc}".rstrip(".")

    cleaned = _sanitize_text_for_platform(raw.rstrip("."), platform)
    return (cleaned[0].upper() + cleaned[1:]) if cleaned else None


def _run_git(args: List[str]) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return ""


def _git_commit_exists(ref: str) -> bool:
    if not ref:
        return False
    try:
        proc = subprocess.run(
            ["git", "cat-file", "-e", f"{ref}^{{commit}}"],
            capture_output=True,
            timeout=10,
        )
        return proc.returncode == 0
    except Exception:
        return False


def _git_find_previous_platform_tag(platform: str, target_tag: str) -> str:
    raw = _run_git(["tag", "--sort=-creatordate"])
    if not raw:
        return ""
    for tag in raw.splitlines():
        t = tag.strip()
        if not t or t == target_tag:
            continue
        low = t.lower()
        if platform == "android" and low.startswith("android-v"):
            return t
        if platform == "windows" and low.startswith("v") and not low.startswith("android-"):
            return t
    return ""


def _collect_git_subjects(rev_range: str, platform: str, limit: int = 20) -> List[str]:
    args = ["log", "--no-merges", f"-n{limit}", "--pretty=format:%s", rev_range]
    if platform == "android":
        args.extend(["--", "BeatVault-Android"])
    elif platform == "windows":
        args.extend(["--", ".", ":(exclude)BeatVault-Android", ":(exclude).github/workflows/build-android-apk.yml"])
    out = _run_git(args)
    return [line.strip() for line in out.splitlines() if line.strip()] if out else []


def _format_bullets(subjects: Iterable[str], platform: str, max_items: int = 10) -> List[str]:
    bullets: List[str] = []
    seen = set()
    for subj in subjects:
        item = format_commit_highlight(subj, platform=platform)
        if not item:
            continue
        key = item.lower()
        if key in seen:
            continue
        seen.add(key)
        bullets.append(item)
        if len(bullets) >= max_items:
            break
    return bullets


def build_release_markdown(
    platform: str,
    target_tag: str,
    app_ver: str,
    run_num: str,
    short_sha: str,
    asset_sha: str,
    existing_body: str = "",
    custom_notes: str = "",
    commits_override: Optional[List[str]] = None,
    build_commits_override: Optional[List[str]] = None,
) -> str:
    """Composes full GitHub Release Markdown with platform-pure highlights + CI build metadata."""
    sections: List[str] = []

    manual_notes = (custom_notes or "").strip() or _strip_auto_blocks(existing_body)
    if manual_notes:
        sections.append(manual_notes)

    prev_marker_commit = ""
    m = _PREV_BUILD_COMMIT_RE.search(existing_body or "")
    if m:
        prev_marker_commit = m.group(1).strip()

    latest_build_bullets: List[str] = []
    if build_commits_override is not None:
        latest_build_bullets = _format_bullets(build_commits_override, platform, max_items=6)
    elif prev_marker_commit and prev_marker_commit != short_sha and _git_commit_exists(prev_marker_commit):
        latest_subjects = _collect_git_subjects(f"{prev_marker_commit}..HEAD", platform, limit=15)
        latest_build_bullets = _format_bullets(latest_subjects, platform, max_items=6)
    elif prev_marker_commit and prev_marker_commit == short_sha and _git_commit_exists(short_sha):
        # Re-rendering notes for the exact stamped commit preserves that build's change summary cleanly
        single_subjects = _collect_git_subjects(f"{short_sha}~1..{short_sha}", platform, limit=5)
        latest_build_bullets = _format_bullets(single_subjects, platform, max_items=6)

    release_bullets: List[str] = []
    if commits_override is not None:
        release_bullets = _format_bullets(commits_override, platform, max_items=10)
    else:
        prev_tag = _git_find_previous_platform_tag(platform, target_tag)
        end_ref = short_sha if (short_sha and _git_commit_exists(short_sha)) else "HEAD"
        rev_range = f"{prev_tag}..{end_ref}" if prev_tag else f"{end_ref}~12..{end_ref}"
        if not prev_tag and not _run_git(["rev-parse", "--verify", f"{end_ref}~12"]):
            rev_range = end_ref
        subjects = _collect_git_subjects(rev_range, platform, limit=25)
        release_bullets = _format_bullets(subjects, platform, max_items=10)

    if latest_build_bullets or release_bullets:
        changelog_lines = ["<!-- bv-changelog-start -->"]
        if latest_build_bullets:
            changelog_lines.append(f"### Latest Build Changes (#{run_num})")
            changelog_lines.extend(f"- {item}" for item in latest_build_bullets)
        seen_recent = {x.lower() for x in latest_build_bullets}
        older_bullets = [x for x in release_bullets if x.lower() not in seen_recent]
        if older_bullets:
            if latest_build_bullets:
                changelog_lines.append("")
            changelog_lines.append(f"### What's New in v{app_ver}")
            changelog_lines.extend(f"- {item}" for item in older_bullets)
        changelog_lines.append("<!-- bv-changelog-end -->")
        sections.append("\n".join(changelog_lines))

    sha_label = "SHA-256" if platform == "android" else "Setup SHA-256"
    footer = (
        f"**Latest CI Build:** `v{app_ver}` • Build `#{run_num}` (`{short_sha}`) • {sha_label}: `{asset_sha}`\n"
        f"<!-- bv-build:version={app_ver};run={run_num};commit={short_sha};sha256={asset_sha} -->"
    )
    sections.append(footer)
    return "\n\n".join(s for s in sections if s.strip()).strip() + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Generate BeatVault release notes.")
    parser.add_argument("--platform", choices=("android", "windows"), required=True)
    parser.add_argument("--target-tag", required=True)
    parser.add_argument("--app-ver", default="")
    parser.add_argument("--run-num", default="")
    parser.add_argument("--short-sha", default="")
    parser.add_argument("--asset-sha", default="")
    parser.add_argument("--preserve-existing-build", action="store_true")
    parser.add_argument("--existing-body-file", default="")
    parser.add_argument("--custom-notes-env", default="INPUT_RELEASE_NOTES")
    parser.add_argument("--output", required=True)
    args = parser.parse_args(argv)

    existing_body = ""
    if args.existing_body_file and os.path.isfile(args.existing_body_file):
        with open(args.existing_body_file, "r", encoding="utf-8", errors="replace") as fh:
            existing_body = fh.read()

    app_ver = args.app_ver
    run_num = args.run_num
    short_sha = args.short_sha
    asset_sha = args.asset_sha
    if args.preserve_existing_build:
        parsed = parse_existing_build_marker(existing_body)
        app_ver = app_ver or parsed["version"]
        run_num = run_num or parsed["run"]
        short_sha = short_sha or parsed["commit"]
        asset_sha = asset_sha or parsed["sha256"]

    custom_notes = os.environ.get(args.custom_notes_env, "") or ""
    rendered = build_release_markdown(
        platform=args.platform,
        target_tag=args.target_tag,
        app_ver=app_ver,
        run_num=run_num,
        short_sha=short_sha,
        asset_sha=asset_sha,
        existing_body=existing_body,
        custom_notes=custom_notes,
    )
    with open(args.output, "w", encoding="utf-8") as fh:
        fh.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
