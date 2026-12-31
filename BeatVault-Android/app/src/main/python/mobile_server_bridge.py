"""
In-Process API Router, Path Sandbox, and Media Resolver for BeatVault Android WebView.
Replaces loopback HTTP sockets with zero-port in-process Chaquopy routing over
HTTPS WebViewAssetLoader (`https://appassets.androidplatform.net/`).
"""

import os
import re
import time
import json
import base64
import ipaddress
import mimetypes
import tempfile
import threading
import requests
import socket
from urllib.parse import urlparse, parse_qs, urljoin
from typing import Any, Dict, Optional, Tuple

from android_api import AndroidAppAPI
import ffmpeg_bridge

_init_lock = threading.Lock()
_api_instance: Optional[AndroidAppAPI] = None
_router_instance: Optional["BeatVaultLocalRouter"] = None
_cover_fallback_lock = threading.Lock()
_cover_fallback_neg: Dict[str, float] = {}
_cover_fallback_sem = threading.Semaphore(2)


def _is_safe_remote_cover_url(url: str) -> bool:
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


def _extract_extra_local_cover(file_path: str) -> Optional[Tuple[bytes, str]]:
    """Extracts direct ID3 APIC, OGG/Opus metadata_block_picture, or matching sidecar image if present."""
    if not file_path or not os.path.isfile(file_path):
        return None
    if file_path.lower().endswith(".mp3"):
        try:
            from mutagen.id3 import ID3
            id3 = ID3(file_path)
            apics = id3.getall("APIC")
            if apics and getattr(apics[0], "data", None):
                return bytes(apics[0].data), (getattr(apics[0], "mime", "") or "image/jpeg")
        except Exception:
            pass
    try:
        import mutagen
        from mutagen.flac import Picture
        audio = mutagen.File(file_path)
        tags = getattr(audio, "tags", None) if audio is not None else None
        if tags and hasattr(tags, "get"):
            mbp = tags.get("metadata_block_picture")
            if mbp:
                raw_b64 = mbp[0] if isinstance(mbp, list) else mbp
                pic = Picture(base64.b64decode(raw_b64))
                if getattr(pic, "data", None):
                    return bytes(pic.data), (getattr(pic, "mime", "") or "image/jpeg")
    except Exception:
        pass
    stem = os.path.splitext(file_path)[0]
    for ext, mime in ((".jpg", "image/jpeg"), (".jpeg", "image/jpeg"), (".png", "image/png"), (".webp", "image/webp")):
        sidecar = stem + ext
        if os.path.isfile(sidecar):
            try:
                if 0 < os.path.getsize(sidecar) <= 5 * 1024 * 1024:
                    with open(sidecar, "rb") as f:
                        data = f.read()
                    if data:
                        return data, mime
            except OSError:
                pass
    return None


def _is_cover_target_allowed(api: AndroidAppAPI, target: str) -> bool:
    """Authorizes local audio paths and BeatVault-accessible SAF / MediaStore content:// URIs."""
    if not target or not isinstance(target, str):
        return False
    if target.startswith("content://"):
        if target.startswith(("content://media/external/audio/", "content://media/external_primary/audio/")):
            return True
        settings = api.get_settings().get("settings", {})
        tree_uri = str(settings.get("custom_tree_uri") or "").strip()
        if tree_uri and target.startswith(tree_uri):
            return True
        try:
            with api._meta_lock:
                saf_meta = api._load_json_cache("saf_meta_cache.json")
                ms_map = api._load_json_cache("mediastore_uri_map.json")
            if target in saf_meta or target in ms_map.values():
                return True
        except Exception:
            pass
        return bool(api.get_cached_cover(target))
    return _is_path_allowed(api, target)


def _fetch_itunes_cover_bytes(api: AndroidAppAPI, clean_title: str, clean_artist: str = "") -> Tuple[Optional[Tuple[bytes, str]], str]:
    """Fetches and caches an iTunes square thumbnail for a song title + artist."""
    if not clean_title:
        return (None, "")
    meta_key = f"itunes|{clean_title.lower()}|{clean_artist.lower()}"
    meta_hit = api.get_cached_cover(meta_key)
    if meta_hit and meta_hit[0]:
        return (meta_hit, meta_key)

    with _cover_fallback_lock:
        neg_until = _cover_fallback_neg.get(meta_key, 0.0)
    if time.monotonic() < neg_until:
        return (None, meta_key)
    if not _cover_fallback_sem.acquire(timeout=1.5):
        return (None, meta_key)
    try:
        raw_term = f"{clean_title} {clean_artist}".strip()
        stripped_term = re.sub(
            r"\s*[\(\[].*?(?:official|audio|video|lyrics|slowed|reverb|lofi|remix|live|version).*?[\)\]]",
            "",
            raw_term,
            flags=re.IGNORECASE,
        ).strip()
        search_terms = [raw_term]
        if stripped_term and stripped_term.lower() != raw_term.lower():
            search_terms.append(stripped_term)
        art_url = ""
        for term in search_terms:
            sr = requests.get(
                "https://itunes.apple.com/search",
                params={"term": term, "entity": "song", "limit": 2},
                timeout=2.5,
            )
            if sr.status_code == 200:
                items = (sr.json() or {}).get("results") or []
                for it in items:
                    if it.get("artworkUrl100"):
                        art_url = str(it["artworkUrl100"]).replace("100x100bb", "400x400bb")
                        break
            if art_url:
                break
        if art_url and _is_safe_remote_cover_url(art_url):
            ar = requests.get(art_url, timeout=3.0)
            if ar.status_code == 200 and ar.content:
                ctype = (ar.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip().lower()
                if ctype.startswith("image/"):
                    api.save_cached_cover(meta_key, ar.content, ctype)
                    return ((ar.content, ctype), meta_key)
        with _cover_fallback_lock:
            _cover_fallback_neg[meta_key] = time.monotonic() + 300.0
    except Exception:
        with _cover_fallback_lock:
            _cover_fallback_neg[meta_key] = time.monotonic() + 120.0
    finally:
        _cover_fallback_sem.release()
    return (None, meta_key)


def _resolve_missing_cover_impl(api: AndroidAppAPI, raw_path: str, title: str = "", artist: str = "") -> Dict[str, Any]:
    path_str = str(raw_path or "").strip()
    clean_title = str(title or "").strip()
    clean_artist = str(artist or "").strip()
    path_allowed = bool(path_str and _is_cover_target_allowed(api, path_str))
    if not path_allowed and not clean_title:
        return {"success": False, "found": False}

    if path_allowed:
        hit = api.get_cached_cover(path_str)
        if hit and hit[0]:
            return {"success": True, "found": True, "source": "cache"}

        if path_str.startswith("content://"):
            native_cov = ffmpeg_bridge.extract_uri_cover_bytes(path_str)
            if native_cov and native_cov[0]:
                api.save_cached_cover(path_str, native_cov[0], native_cov[1])
                return {"success": True, "found": True, "source": "native"}

        router = BeatVaultLocalRouter(api)
        readable = router.resolve_readable_path(path_str)
        if readable and os.path.isfile(readable):
            emb = api.extract_embedded_cover_bytes(readable) or _extract_extra_local_cover(readable)
            if emb and emb[0]:
                api.save_cached_cover(path_str, emb[0], emb[1])
                return {"success": True, "found": True, "source": "embedded"}

    if not clean_title and path_str and not path_str.startswith("content://"):
        stem = os.path.splitext(os.path.basename(path_str))[0]
        if " - " in stem:
            left, right = stem.split(" - ", 1)
            clean_title = right.strip() or stem.strip()
            if not clean_artist:
                clean_artist = left.strip()
        else:
            clean_title = re.sub(r"^\d+\s*[-._]\s*", "", stem).strip()

    if clean_title:
        fetched, meta_key = _fetch_itunes_cover_bytes(api, clean_title, clean_artist)
        if fetched and fetched[0]:
            if path_allowed:
                api.save_cached_cover(path_str, fetched[0], fetched[1])
            return {"success": True, "found": True, "source": "online", "meta_key": meta_key}

    return {"success": True, "found": False}


def _guess_mime(path: str) -> str:
    lower = path.lower()
    if lower.endswith(".html"):
        return "text/html; charset=utf-8"
    if lower.endswith(".js"):
        return "application/javascript; charset=utf-8"
    if lower.endswith(".css"):
        return "text/css; charset=utf-8"
    if lower.endswith(".json") or lower.endswith(".webmanifest"):
        return "application/json; charset=utf-8"
    if lower.endswith(".png"):
        return "image/png"
    if lower.endswith(".jpg") or lower.endswith(".jpeg"):
        return "image/jpeg"
    if lower.endswith(".webp"):
        return "image/webp"
    if lower.endswith(".mp3"):
        return "audio/mpeg"
    if lower.endswith(".flac"):
        return "audio/flac"
    if lower.endswith(".m4a"):
        return "audio/mp4"
    if lower.endswith(".opus"):
        return "audio/opus"
    if lower.endswith(".ogg"):
        return "audio/ogg"
    if lower.endswith(".wav"):
        return "audio/wav"
    if lower.endswith(".lrc"):
        return "text/plain; charset=utf-8"
    return mimetypes.guess_type(path)[0] or "application/octet-stream"


def _is_path_allowed(api: AndroidAppAPI, target_path: str) -> bool:
    if not target_path or not isinstance(target_path, str):
        return False
    real_target = os.path.realpath(target_path)
    allowed_media_exts = {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".webm", ".lrc"}
    if os.path.splitext(real_target)[1].lower() not in allowed_media_exts:
        return False
    music_dir = os.path.realpath(
        api.get_settings().get("settings", {}).get("destination_folder") or api.get_default_folder()
    )
    default_dir = os.path.realpath(api.get_default_folder())
    app_music_dir = os.path.realpath(os.path.join(api._app_files_dir, "Music"))
    saf_cache_dir = os.path.realpath(os.path.join(api._app_files_dir, "cache", "saf_cache"))
    tmp_dir = os.path.realpath(tempfile.gettempdir())
    allowed_roots = [music_dir, default_dir, app_music_dir, saf_cache_dir, tmp_dir]
    audio_exts = {".mp3", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".webm"}
    if os.path.splitext(real_target)[1].lower() in audio_exts:
        for base_dir in (music_dir, default_dir):
            norm_base = os.path.splitdrive(base_dir)[1].replace("\\", "/")
            if norm_base.startswith(("/storage/", "/sdcard/", "/mnt/")):
                parent = os.path.dirname(base_dir)
                if os.path.basename(parent).lower() == "music":
                    allowed_roots.append(os.path.realpath(parent))
    for allowed in allowed_roots:
        try:
            if os.path.commonpath([allowed, real_target]) == allowed:
                return True
        except ValueError:
            pass
    return False


class BeatVaultLocalRouter:
    """Pure in-process request router and media resolver for Android WebView."""

    def __init__(self, api: AndroidAppAPI, static_root: str = ""):
        self.api = api
        self.static_root = static_root

    def read_static(self, rel_path: str) -> Optional[bytes]:
        clean = rel_path.lstrip("/").replace("..", "")
        if not clean:
            clean = "index.html"
        asset_bytes = ffmpeg_bridge.read_android_asset(f"mobile_gui/{clean}")
        if asset_bytes is not None:
            return asset_bytes
        if self.static_root:
            full = os.path.realpath(os.path.join(self.static_root, clean))
            root_abs = os.path.realpath(self.static_root)
            if os.path.commonpath([root_abs, full]) == root_abs and os.path.isfile(full):
                with open(full, "rb") as f:
                    return f.read()
        return None

    def resolve_readable_path(self, raw_path: str) -> Optional[str]:
        if not raw_path or not isinstance(raw_path, str):
            return None
        if raw_path.startswith("content://"):
            return self.api.materialize_saf_uri(raw_path)
        if _is_path_allowed(self.api, raw_path) and os.path.isfile(raw_path):
            return os.path.realpath(raw_path)
        return None

    @staticmethod
    def parse_byte_range(range_header: str, file_size: int) -> Tuple[int, int, int]:
        """Returns (status_code, start, end) for HTTP Range header handling."""
        if file_size <= 0:
            return (416, 0, -1)
        if not range_header:
            return (200, 0, file_size - 1)
        m = re.match(r"^bytes=(\d*)-(\d*)$", range_header.strip())
        if not m:
            return (200, 0, file_size - 1)
        s_str, e_str = m.group(1), m.group(2)
        if not s_str and not e_str:
            return (416, 0, -1)
        if s_str:
            start = int(s_str)
            end = int(e_str) if e_str else file_size - 1
        else:
            suffix = int(e_str)
            if suffix <= 0:
                return (416, 0, -1)
            start = max(0, file_size - suffix)
            end = file_size - 1
        if start < 0 or start >= file_size or start > end:
            return (416, 0, -1)
        return (206, start, min(end, file_size - 1))

    @staticmethod
    def _safe_fetch_remote_image(remote_url: str, timeout: float = 3.5) -> Optional[Tuple[bytes, str]]:
        max_bytes = 10 * 1024 * 1024
        cur_url = str(remote_url or "").strip()
        headers = {"User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36"}
        for _ in range(4):
            if not _is_safe_remote_cover_url(cur_url):
                return None
            r = requests.get(cur_url, timeout=timeout, stream=True, allow_redirects=False, headers=headers)
            try:
                code = getattr(r, "status_code", 0)
                if isinstance(code, int) and code in (301, 302, 303, 307, 308):
                    loc = r.headers.get("Location") if hasattr(r, "headers") else None
                    if not loc:
                        return None
                    cur_url = urljoin(cur_url, loc)
                    continue
                if code != 200:
                    return None
                hdrs = getattr(r, "headers", None) or {}
                ctype = str(hdrs.get("Content-Type") or "image/jpeg").split(";")[0].strip().lower()
                if not ctype.startswith("image/"):
                    return None
                try:
                    cl_val = int(hdrs.get("Content-Length") or 0)
                except (TypeError, ValueError):
                    cl_val = 0
                if cl_val > max_bytes:
                    return None
                raw = b""
                if hasattr(r, "iter_content"):
                    buf = bytearray()
                    for chunk in r.iter_content(chunk_size=65536):
                        if not chunk:
                            continue
                        if len(buf) + len(chunk) > max_bytes:
                            return None
                        buf.extend(chunk)
                    raw = bytes(buf)
                if not raw:
                    cand = getattr(r, "content", b"")
                    if isinstance(cand, (bytes, bytearray)) and len(cand) <= max_bytes:
                        raw = bytes(cand)
                if not raw:
                    return None
                return (raw, ctype)
            finally:
                try:
                    r.close()
                except Exception:
                    pass
        return None

    def _find_or_extract_cover(self, raw_path: str, remote_url: str = "", title: str = "", artist: str = "") -> Optional[Tuple[bytes, str]]:
        if remote_url and _is_safe_remote_cover_url(remote_url):
            remote_key = f"remote|{remote_url}"
            cached_remote = self.api.get_cached_cover(remote_key)
            if cached_remote:
                return cached_remote
            candidates = [remote_url]
            if "600x600bb" in remote_url:
                candidates.append(remote_url.replace("600x600bb", "300x300bb"))
                candidates.append(remote_url.replace("600x600bb", "100x100bb"))
            for cand_remote in candidates:
                try:
                    fetched = self._safe_fetch_remote_image(cand_remote, timeout=3.5)
                    if fetched:
                        self.api.save_cached_cover(remote_key, fetched[0], fetched[1])
                        return fetched
                except Exception:
                    pass
            if not raw_path and not title:
                return None

        if raw_path:
            cached_cover = self.api.get_cached_cover(raw_path)
            if cached_cover:
                return cached_cover
            if raw_path.startswith("content://"):
                native_cover = ffmpeg_bridge.extract_uri_cover_bytes(raw_path)
                if native_cover and native_cover[0]:
                    self.api.save_cached_cover(raw_path, native_cover[0], native_cover[1])
                    return native_cover
            if _is_cover_target_allowed(self.api, raw_path):
                resolved_file = self.resolve_readable_path(raw_path)
                if resolved_file and os.path.isfile(resolved_file):
                    cover = self.api.extract_embedded_cover_bytes(resolved_file)
                    if cover:
                        self.api.save_cached_cover(raw_path, cover[0], cover[1])
                        return cover

        clean_title = str(title or "").strip()
        clean_artist = str(artist or "").strip()
        if clean_title:
            fetched, _ = _fetch_itunes_cover_bytes(self.api, clean_title, clean_artist)
            if fetched and fetched[0]:
                if raw_path and _is_cover_target_allowed(self.api, raw_path):
                    self.api.save_cached_cover(raw_path, fetched[0], fetched[1])
                return fetched
        return None

    def get_cover_payload(self, raw_path: str, remote_url: str = "", title: str = "", artist: str = "") -> Tuple[int, str, bytes]:
        cover = self._find_or_extract_cover(raw_path, remote_url=remote_url, title=title, artist=artist)
        if cover:
            img_bytes, mime = cover
            return (200, mime, img_bytes)
        return (404, "application/json", b'{"found":false}')

    def dispatch_api(self, method: str, path_with_query: str, body_json: str = "") -> Tuple[int, Any]:
        parsed = urlparse(path_with_query or "/")
        route = parsed.path
        qs = parse_qs(parsed.query)
        upper_method = str(method or "GET").upper()
        api = self.api

        if upper_method == "GET":
            if route == "/api/health":
                return (200, {"ok": True, "version": api.version, "port": 0, "transport": "in-process-https"})
            if route == "/api/get_settings":
                return (200, api.get_settings())
            if route == "/api/get_default_folder":
                return (200, {"folder": api.get_default_folder()})
            if route == "/api/get_library_tracks":
                return (200, api.get_library_tracks(qs.get("folder", [""])[0]))
            if route == "/api/get_storage_stats":
                return (200, api.get_storage_stats(qs.get("folder", [""])[0]))
            if route == "/api/poll_events":
                try:
                    since = int(qs.get("since", ["0"])[0])
                except ValueError:
                    since = 0
                return (200, api.poll_events(since))
            if route == "/api/get_status":
                return (200, api.get_status())
            if route == "/api/pause_download":
                return (200, api.pause_download())
            if route == "/api/resume_download":
                return (200, api.resume_download())
            if route == "/api/cancel_download":
                return (200, api.cancel_download())
            if route == "/api/get_version_info":
                return (200, api.get_version_info())
            if route == "/api/get_user_playlists":
                return (200, api.get_user_playlists())
            if route == "/api/discover_music":
                try:
                    lim = int(qs.get("limit", ["24"])[0])
                except ValueError:
                    lim = 24
                return (
                    200,
                    api.discover_music(
                        qs.get("query", [""])[0],
                        qs.get("category", qs.get("genre", ["trending"]))[0],
                        lim,
                        qs.get("region", ["us"])[0],
                        str(qs.get("force_refresh", [""])[0]).lower() in ("1", "true", "yes"),
                    ),
                )
            return (404, {"success": False, "error": "Unknown API endpoint"})

        if upper_method == "POST":
            try:
                payload = json.loads(body_json) if body_json else {}
                if not isinstance(payload, dict):
                    payload = {}
            except Exception:
                payload = {}

            if route == "/api/save_settings":
                return (200, api.save_settings(payload.get("settings", payload)))
            if route == "/api/reset_settings":
                return (200, api.reset_settings())
            if route == "/api/load_playlist":
                return (200, api.load_playlist(payload.get("url", "")))
            if route == "/api/search_single_song":
                return (200, api.search_single_song(payload.get("query", "")))
            if route == "/api/get_online_stream_url":
                return (
                    200,
                    api.get_online_stream_url(
                        payload.get("title", ""),
                        payload.get("artist", ""),
                        payload.get("track_id", ""),
                        payload.get("url", ""),
                        bool(payload.get("force_refresh", False)),
                    ),
                )
            if route == "/api/scan_duplicates":
                return (200, api.scan_duplicates(payload.get("tracks", []), payload.get("folder", "")))
            if route == "/api/start_download":
                return (
                    200,
                    api.start_download(
                        tracks=payload.get("tracks", []),
                        destination_folder=payload.get("folder", ""),
                        playlist_title=payload.get("title", "BeatVault Playlist"),
                        audio_quality=payload.get("quality", "192"),
                        filename_template=payload.get("filename_template", "title_artist"),
                        embed_lyrics=payload.get("embed_lyrics", True),
                        save_lrc_file=payload.get("save_lrc_file", True),
                        concurrency=payload.get("concurrency", 2),
                        embed_artwork=payload.get("embed_artwork", None),
                        auto_skip_duplicates=payload.get("auto_skip_duplicates", None),
                    ),
                )
            if route == "/api/respond_duplicate":
                return (200, api.respond_duplicate(payload.get("decision", "skip"), payload.get("apply_to_all", False)))
            if route == "/api/pause_download":
                return (200, api.pause_download())
            if route == "/api/resume_download":
                return (200, api.resume_download())
            if route == "/api/cancel_download":
                return (200, api.cancel_download())
            if route == "/api/cancel_track":
                return (
                    200,
                    api.cancel_track(
                        payload.get("track_id", ""),
                        payload.get("title", ""),
                        payload.get("artist", ""),
                    ),
                )
            if route == "/api/get_lyrics":
                return (
                    200,
                    api.get_lyrics(
                        payload.get("title", ""),
                        payload.get("artist", ""),
                        payload.get("duration_sec", None),
                        payload.get("file_path", None),
                        bool(payload.get("force_online", False)),
                    ),
                )
            if route == "/api/save_lyrics_offset":
                return (
                    200,
                    api.save_lyrics_offset(
                        file_path=payload.get("file_path", ""),
                        offset_sec=payload.get("offset_sec", 0.0),
                        synced_text=payload.get("synced_text", ""),
                    ),
                )
            if route == "/api/get_library_tracks":
                return (200, api.get_library_tracks(payload.get("folder_path", "")))
            if route == "/api/resolve_missing_cover":
                return (
                    200,
                    _resolve_missing_cover_impl(
                        api,
                        payload.get("file_path", "") or payload.get("path", ""),
                        payload.get("title", ""),
                        payload.get("artist", ""),
                    ),
                )
            if route == "/api/discover_music":
                return (
                    200,
                    api.discover_music(
                        payload.get("query", ""),
                        payload.get("category", "trending"),
                        payload.get("limit", 24),
                        payload.get("region", "us"),
                        bool(payload.get("force_refresh", False)),
                    ),
                )
            if route == "/api/get_recommendations":
                return (
                    200,
                    api.get_recommendations(
                        payload.get("seed_artists", []),
                        payload.get("seed_genres", []),
                        payload.get("exclude_titles", []),
                        payload.get("limit", 50),
                        payload.get("region", "us"),
                        payload.get("variation", 0),
                        payload.get("avoid_artists", []),
                        payload.get("artist_profiles", []),
                        payload.get("mix_mode", "balanced"),
                    ),
                )
            if route == "/api/get_daily_mixes":
                return (
                    200,
                    api.get_daily_mixes(
                        payload.get("artist_profiles", []),
                        payload.get("exclude_titles", []),
                        payload.get("avoid_artists", []),
                        payload.get("limit_per_mix", 50),
                        payload.get("region", "us"),
                        payload.get("variation", 0),
                    ),
                )
            if route == "/api/get_fresh_radar":
                return (
                    200,
                    api.get_fresh_radar(
                        payload.get("seed_artists", []),
                        payload.get("seed_genres", []),
                        payload.get("exclude_titles", []),
                        payload.get("played_keys", []),
                        payload.get("vault_keys", []),
                        payload.get("avoid_artists", []),
                        payload.get("limit", 45),
                        payload.get("region", "us"),
                        payload.get("variation", 0),
                    ),
                )
            if route == "/api/get_mood_mix":
                return (
                    200,
                    api.get_mood_mix(
                        payload.get("mood_key", "chill"),
                        payload.get("seed_artists", []),
                        payload.get("seed_genres", []),
                        payload.get("exclude_titles", []),
                        payload.get("avoid_artists", []),
                        payload.get("limit", 50),
                        payload.get("region", "us"),
                        payload.get("variation", 0),
                        payload.get("artist_profiles", []),
                        payload.get("mix_mode", "balanced"),
                    ),
                )
            if route == "/api/get_artist_hub":
                return (
                    200,
                    api.get_artist_hub(
                        payload.get("artist_name", ""),
                        payload.get("region", "us"),
                        payload.get("avoid_artists", []),
                        payload.get("limit", 18),
                    ),
                )
            if route == "/api/get_home_playlists":
                return (
                    200,
                    api.get_home_playlists(
                        payload.get("seed_artists", []),
                        payload.get("seed_genres", []),
                        payload.get("avoid_artists", []),
                        payload.get("region", "us"),
                        payload.get("local_tracks", None),
                        payload.get("variation", 0),
                    ),
                )
            if route == "/api/search_lyrics":
                return (
                    200,
                    api.search_lyrics(
                        payload.get("query", ""),
                        payload.get("limit", 16),
                        payload.get("local_tracks", None),
                    ),
                )
            if route == "/api/get_time_of_day_mix":
                return (
                    200,
                    api.get_time_of_day_mix(
                        payload.get("seed_artists", []),
                        payload.get("seed_genres", []),
                        payload.get("exclude_titles", []),
                        payload.get("limit", 50),
                        payload.get("region", "us"),
                        payload.get("variation", 0),
                        payload.get("hour", None),
                        payload.get("avoid_artists", []),
                        payload.get("artist_profiles", []),
                        payload.get("mix_mode", "balanced"),
                    ),
                )
            if route == "/api/get_song_radio":
                return (
                    200,
                    api.get_song_radio(
                        payload.get("seed_title", ""),
                        payload.get("seed_artist", ""),
                        payload.get("seed_genre", ""),
                        payload.get("exclude_titles", []),
                        payload.get("limit", 50),
                        payload.get("region", "us"),
                        payload.get("mode", "song"),
                        payload.get("avoid_artists", []),
                        payload.get("mix_mode", "balanced"),
                    ),
                )
            if route == "/api/generate_smart_playlist":
                return (
                    200,
                    api.generate_smart_playlist(
                        payload.get("prompt", ""),
                        payload.get("vibe_key", ""),
                        payload.get("mix_mode", "balanced"),
                        payload.get("limit", 35),
                        payload.get("region", "us"),
                        payload.get("seed_artists", []),
                        payload.get("seed_genres", []),
                        payload.get("artist_profiles", []),
                        payload.get("exclude_titles", []),
                        payload.get("avoid_artists", []),
                        payload.get("local_tracks", None),
                        payload.get("variation", 0),
                    ),
                )
            if route == "/api/suggest_playlist_additions":
                return (
                    200,
                    api.suggest_playlist_additions(
                        payload.get("playlist_tracks", []),
                        payload.get("playlist_name", ""),
                        payload.get("limit", 12),
                        payload.get("region", "us"),
                        payload.get("exclude_titles", []),
                        payload.get("avoid_artists", []),
                        payload.get("local_tracks", None),
                        payload.get("variation", 0),
                    ),
                )
            if route == "/api/get_user_playlists":
                return (200, api.get_user_playlists())
            if route == "/api/save_user_playlists":
                return (200, api.save_user_playlists(payload.get("playlists", [])))
            if route == "/api/get_storage_stats":
                return (200, api.get_storage_stats(payload.get("folder_path", "")))
            if route == "/api/delete_library_track":
                return (200, api.delete_library_track(payload.get("file_path", "")))
            if route == "/api/clear_cache":
                return (200, api.clear_cache())
            if route == "/api/check_for_updates":
                return (200, api.check_for_updates(bool(payload.get("manual", False))))
            if route == "/api/set_storage_location":
                if payload.get("reset"):
                    return (200, api.set_public_subfolder("BeatVault", export_public=True))
                if payload.get("custom_tree_uri"):
                    return (
                        200,
                        api.apply_android_folder_selection(
                            payload.get("custom_tree_uri", ""),
                            payload.get("destination_display", ""),
                        ),
                    )
                export_pub = payload.get("export_public_music", payload.get("export_public", None))
                return (
                    200,
                    api.set_public_subfolder(
                        payload.get("public_subfolder", "BeatVault"),
                        export_public=export_pub,
                    ),
                )
            if route == "/api/set_storage_mode":
                return (
                    200,
                    api.set_storage_mode(
                        mode=payload.get("mode") or payload.get("storage_mode") or "public",
                        subfolder=payload.get("subfolder") or payload.get("public_subfolder") or "",
                        tree_uri=payload.get("tree_uri") or payload.get("custom_tree_uri") or "",
                        display_path=payload.get("display_path") or payload.get("destination_display") or "",
                    ),
                )
            return (404, {"success": False, "error": "Unknown API endpoint"})

        return (405, {"success": False, "error": "Method not allowed"})


def init_backend(app_files_dir: str, default_music_dir: str, static_root: str = "") -> bool:
    """Initializes the singleton AndroidAppAPI & BeatVaultLocalRouter in-process via Chaquopy."""
    global _api_instance, _router_instance
    with _init_lock:
        if _api_instance is None:
            _api_instance = AndroidAppAPI(app_files_dir=app_files_dir, default_music_dir=default_music_dir)
        if _router_instance is None:
            _router_instance = BeatVaultLocalRouter(_api_instance, static_root=static_root)
    return True


def get_api() -> Optional[AndroidAppAPI]:
    return _api_instance


def get_router() -> Optional[BeatVaultLocalRouter]:
    return _router_instance


def dispatch_api_json(method: str, path_with_query: str, body_json: str = "") -> str:
    router = _router_instance
    if router is None:
        return json.dumps({"success": False, "error": "BeatVault backend not initialized"})
    _, data = router.dispatch_api(method, path_with_query, body_json)
    return json.dumps(data, ensure_ascii=False)


def resolve_stream_path(raw_path: str) -> str:
    router = _router_instance
    if router is None:
        return ""
    return router.resolve_readable_path(raw_path) or ""


def get_cover_payload_json(raw_path: str, remote_url: str = "", title: str = "", artist: str = "") -> str:
    router = _router_instance
    if router is None:
        return json.dumps({"found": False})
    cover = router._find_or_extract_cover(raw_path, remote_url=remote_url, title=title, artist=artist)
    if cover:
        img_bytes, mime = cover
        return json.dumps({
            "found": True,
            "mime": mime,
            "b64": base64.b64encode(img_bytes).decode("ascii"),
        })
    return json.dumps({"found": False})


def get_online_stream_target_json(stream_key: str, force_refresh: bool = False) -> str:
    router = _router_instance
    if router is None:
        return json.dumps({"found": False})
    resolver = getattr(router.api, "_stream_resolver", None)
    if resolver is None:
        return json.dumps({"found": False})
    target = resolver.get_stream_target(stream_key, force_refresh=bool(force_refresh))
    return json.dumps(target)


def promote_online_stream_target(stream_key: str, working_url: str, failed_url: str = "") -> bool:
    router = _router_instance
    if router is None:
        return False
    resolver = getattr(router.api, "_stream_resolver", None)
    if resolver is None or not hasattr(resolver, "promote_stream_target"):
        return False
    resolver.promote_stream_target(stream_key, working_url, failed_url=failed_url)
    return True
