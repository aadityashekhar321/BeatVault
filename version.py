"""
BeatVault Version & Release Metadata
Central source of truth for version tracking, metadata, and GitHub release synchronization.
"""

import json
import os
import sys
from typing import Dict, Any

__version__ = "1.7.5"
BUILD_ID = "2026.12-STABLE"


def get_build_meta() -> Dict[str, Any]:
    """Reads optional CI build metadata (build_meta.json) bundled with Desktop builds."""
    default_meta: Dict[str, Any] = {
        "build_number": 0,
        "build_commit": "",
        "built_at": "",
    }
    search_dirs = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            search_dirs.append(meipass)
        search_dirs.append(os.path.dirname(sys.executable))
    search_dirs.append(os.path.dirname(os.path.abspath(__file__)))

    for base_dir in search_dirs:
        meta_path = os.path.join(base_dir, "build_meta.json")
        if os.path.isfile(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    return {
                        "build_number": int(raw.get("build_number") or 0),
                        "build_commit": str(raw.get("commit_sha") or raw.get("build_commit") or "").strip(),
                        "built_at": str(raw.get("built_at") or "").strip(),
                    }
            except Exception:
                pass
    return default_meta

APP_NAME = "BeatVault"
APP_TITLE = "BeatVault - Music & Lyrics Studio"
APP_DESCRIPTION = "Studio-Grade Music Archival & Synchronized Lyrics Workstation"
AUTHOR = "Aaditya Shekhar"
AUTHOR_EMAIL = "aadityashekhar321@gmail.com"

# Repository and Release URLs
GITHUB_OWNER = "aadityashekhar321"
GITHUB_REPO = "BeatVault"
GITHUB_REPO_URL = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}"
GITHUB_RELEASES_URL = f"{GITHUB_REPO_URL}/releases"
GITHUB_API_RELEASES = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases"
GITHUB_API_LATEST_RELEASE = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest"
RELEASE_NOTES_URL = f"{GITHUB_RELEASES_URL}/latest"


def get_version_info() -> Dict[str, Any]:
    """
    Returns application version and repository metadata as a serializable dict.
    """
    build_meta = get_build_meta()
    return {
        "version": __version__,
        "build_id": BUILD_ID,
        "build_number": build_meta["build_number"],
        "build_commit": build_meta["build_commit"],
        "built_at": build_meta["built_at"],
        "app_name": APP_NAME,
        "app_title": APP_TITLE,
        "app_description": APP_DESCRIPTION,
        "author": AUTHOR,
        "author_email": AUTHOR_EMAIL,
        "repo_owner": GITHUB_OWNER,
        "repo_name": GITHUB_REPO,
        "repo_url": GITHUB_REPO_URL,
        "releases_url": GITHUB_RELEASES_URL,
        "api_latest_release": GITHUB_API_LATEST_RELEASE,
        "release_notes_url": RELEASE_NOTES_URL,
    }
