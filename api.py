import os
import sys
import re
import io
import math
import json
import glob
import time
import shutil
import socket
import base64
import hashlib
import subprocess
import weakref
import ipaddress
import logging
import tempfile
import threading
import requests
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, quote
from typing import Dict, Any, List, Optional, Tuple
from platform_service import PlatformService
from duplicate_detector import DuplicateDetector
from downloader import DownloadWorker
from stream_resolver import OnlineStreamResolver, create_fast_http_session
from discover_service import DiscoverService, UserPlaylistStore
from version import __version__, get_version_info
from updater import (
    UpdateChecker,
    open_release_page,
    download_release_asset,
    detect_windows_install_mode,
    get_update_staging_dir,
)

logger = logging.getLogger("api")
_REAL_REQUESTS_GET = requests.get
_STREAM_PROXY_SESSION = create_fast_http_session()

class AppAPI:
    def __init__(self, window=None):
        self._window = window
        self.version = __version__
        self._platform_service = PlatformService()
        self._stream_resolver = OnlineStreamResolver(verify_range=False, probe_on_refresh=True)
        self._discover_service = DiscoverService()
        self.current_worker: Optional[DownloadWorker] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._tray_service = None
        self._update_checker = UpdateChecker(current_version=__version__)
        self._last_update_check_mono = 0.0
        self._download_lock = threading.Lock()
        self._settings_lock = threading.RLock()
        self._detector_cache_lock = threading.Lock()
        self._cached_detector: Optional[DuplicateDetector] = None
        self._playlist_store_lock = threading.Lock()
        self._playlist_store: Optional[UserPlaylistStore] = None
        self._playlist_store_path: str = ""
        self._stream_proxy_lock = threading.Lock()
        self._stream_proxy_server = None
        self._stream_proxy_thread: Optional[threading.Thread] = None
        self._stream_proxy_base_url = ""
        self._cover_cache_lock = threading.Lock()
        self._cover_mem_cache: Dict[str, Tuple[bytes, str]] = {}
        self._cover_online_neg_cache: Dict[str, float] = {}
        self._cover_online_sem = threading.Semaphore(3)
        self._pip_lock = threading.RLock()
        self._pip_transitioning = False
        self._pip_active = False

        def _cleanup_proxy(srv_ref):
            srv = srv_ref()
            if srv is not None:
                try:
                    srv.close_stream_proxy()
                except Exception:
                    pass

        weakref.finalize(self, _cleanup_proxy, weakref.ref(self))

    def set_window(self, window):
        self._window = window
        try:
            self._ensure_winforms_pip_resize_guard(window)
        except Exception:
            pass

    def set_tray_service(self, tray_service):
        self._tray_service = tray_service

    def _get_config_path(self) -> str:
        """Returns standard path to persisted settings.json in %APPDATA%/BeatVault."""
        app_data = os.getenv("APPDATA") or os.path.expanduser("~")
        config_dir = os.path.join(app_data, "BeatVault")
        os.makedirs(config_dir, exist_ok=True)
        return os.path.join(config_dir, "settings.json")

    def _get_id3_cache_path(self) -> str:
        """Returns persistent ID3 tag metadata cache path for fast vault scans."""
        return os.path.join(os.path.dirname(self._get_config_path()), "id3_meta_cache.json")

    def _get_cover_cache_dir(self) -> str:
        """Returns persistent cover thumbnail cache directory under %APPDATA%/BeatVault."""
        path = os.path.join(os.path.dirname(self._get_config_path()), "cover_cache")
        os.makedirs(path, exist_ok=True)
        return path

    @staticmethod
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

    def _safe_fetch_remote_image(self, remote_url: str, timeout: float = 4.0) -> Optional[Tuple[bytes, str]]:
        """Fetches remote cover art safely with redirect validation and a 10 MB size cap."""
        from urllib.parse import urljoin
        max_bytes = 10 * 1024 * 1024
        cur_url = str(remote_url or "").strip()
        headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"}
        for _ in range(4):
            if not self._is_safe_remote_cover_url(cur_url):
                return None
            resp = requests.get(cur_url, timeout=timeout, stream=True, allow_redirects=False, headers=headers)
            try:
                code = getattr(resp, "status_code", 0)
                if isinstance(code, int) and code in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location") if hasattr(resp, "headers") else None
                    if not loc:
                        return None
                    cur_url = urljoin(cur_url, loc)
                    continue
                if code != 200:
                    return None
                hdrs = getattr(resp, "headers", None) or {}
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
                if hasattr(resp, "iter_content"):
                    buf = bytearray()
                    for chunk in resp.iter_content(chunk_size=65536):
                        if not chunk:
                            continue
                        if len(buf) + len(chunk) > max_bytes:
                            return None
                        buf.extend(chunk)
                    raw = bytes(buf)
                if not raw:
                    cand = getattr(resp, "content", b"")
                    if isinstance(cand, (bytes, bytearray)) and len(cand) <= max_bytes:
                        raw = bytes(cand)
                if not raw:
                    return None
                return self._normalize_cover_thumbnail(raw, ctype)
            finally:
                try:
                    resp.close()
                except Exception:
                    pass
        return None

    @staticmethod
    def _normalize_cover_thumbnail(img_bytes: bytes, mime: str, max_dim: int = 360) -> Tuple[bytes, str]:
        """Normalizes oversized/WebP cover art into a compact RGB JPEG thumbnail for smooth WebView rendering."""
        if not img_bytes:
            return img_bytes, mime or "image/jpeg"
        norm_mime = (mime or "image/jpeg").strip().lower()
        if norm_mime == "image/jpg":
            norm_mime = "image/jpeg"
        if norm_mime != "image/webp" and len(img_bytes) <= 96 * 1024:
            return img_bytes, norm_mime
        try:
            from PIL import Image
            with Image.open(io.BytesIO(img_bytes)) as im:
                if max(im.size) <= max_dim and norm_mime in ("image/jpeg", "image/png") and len(img_bytes) <= 128 * 1024:
                    return img_bytes, norm_mime
                if im.mode in ("RGBA", "LA", "P"):
                    bg = Image.new("RGB", im.size, (18, 20, 23))
                    rgba = im.convert("RGBA")
                    bg.paste(rgba, mask=rgba.split()[-1])
                    im = bg
                elif im.mode != "RGB":
                    im = im.convert("RGB")
                im.thumbnail((max_dim, max_dim))
                out = io.BytesIO()
                im.save(out, format="JPEG", quality=86, optimize=True)
                converted = out.getvalue()
                if converted:
                    return converted, "image/jpeg"
        except Exception:
            pass
        return img_bytes, norm_mime

    @staticmethod
    def _extract_embedded_cover_bytes(file_path: str) -> Optional[Tuple[bytes, str]]:
        """Extracts raw cover art bytes + MIME from MP3, FLAC, MP4/M4A, OGG/Opus, or matching sidecar image."""
        if not file_path or not os.path.isfile(file_path):
            return None
        try:
            import mutagen
            audio = mutagen.File(file_path)
            if audio is not None:
                pics = getattr(audio, "pictures", None)
                if pics:
                    data = bytes(getattr(pics[0], "data", b"") or b"")
                    if data:
                        return data, (getattr(pics[0], "mime", "") or "image/jpeg")

                tags = getattr(audio, "tags", None)
                if tags:
                    if hasattr(tags, "getall"):
                        apics = tags.getall("APIC")
                        if apics and getattr(apics[0], "data", None):
                            return bytes(apics[0].data), (getattr(apics[0], "mime", "") or "image/jpeg")
                    if hasattr(tags, "values"):
                        for val in tags.values():
                            if hasattr(val, "FrameID") and getattr(val, "FrameID", "") == "APIC" and getattr(val, "data", None):
                                return bytes(val.data), (getattr(val, "mime", "") or "image/jpeg")
                    covr = tags.get("covr") if hasattr(tags, "get") else None
                    if covr and len(covr) > 0:
                        raw = bytes(covr[0])
                        if raw:
                            mime = "image/png" if raw.startswith(b"\x89PNG") else "image/jpeg"
                            return raw, mime
                    mbp = tags.get("metadata_block_picture") if hasattr(tags, "get") else None
                    if mbp:
                        from mutagen.flac import Picture
                        raw_b64 = mbp[0] if isinstance(mbp, list) else mbp
                        pic = Picture(base64.b64decode(raw_b64))
                        if getattr(pic, "data", None):
                            return bytes(pic.data), (getattr(pic, "mime", "") or "image/jpeg")
        except Exception:
            pass

        # Fallback: direct ID3 tag read succeeds even if MPEG frame headers are irregular
        if file_path.lower().endswith(".mp3"):
            try:
                from mutagen.id3 import ID3
                id3 = ID3(file_path)
                apics = id3.getall("APIC")
                if apics and getattr(apics[0], "data", None):
                    return bytes(apics[0].data), (getattr(apics[0], "mime", "") or "image/jpeg")
            except Exception:
                pass

        stem = os.path.splitext(file_path)[0]
        for ext, mime in ((".jpg", "image/jpeg"), (".jpeg", "image/jpeg"), (".png", "image/png"), (".webp", "image/webp")):
            sidecar = stem + ext
            if os.path.isfile(sidecar):
                try:
                    if 0 < os.path.getsize(sidecar) <= 5 * 1024 * 1024:
                        with open(sidecar, "rb") as f:
                            raw = f.read()
                        if raw:
                            return raw, mime
                except OSError:
                    pass
        return None

    @staticmethod
    def _read_audio_title_artist(file_path: str) -> Tuple[str, str]:
        """Reads basic title/artist from audio tags or filename for fallback artwork search."""
        title, artist = "", ""
        try:
            import mutagen
            audio = mutagen.File(file_path, easy=True)
            if audio and audio.tags:
                t_val = audio.tags.get("title")
                a_val = audio.tags.get("artist")
                if t_val:
                    title = str(t_val[0] if isinstance(t_val, list) else t_val).strip()
                if a_val:
                    artist = str(a_val[0] if isinstance(a_val, list) else a_val).strip()
        except Exception:
            pass
        if not title:
            stem = os.path.splitext(os.path.basename(file_path))[0]
            if " - " in stem:
                left, right = stem.split(" - ", 1)
                title = right.strip() if left.strip() and right.strip() else stem.strip()
                if not artist:
                    artist = left.strip()
            else:
                title = re.sub(r"^\d+\s*[-._]\s*", "", stem).strip()
        return title, artist

    def _read_cached_cover_bytes(self, digest: str) -> Optional[Tuple[bytes, str]]:
        cover_dir = self._get_cover_cache_dir()
        for ext, mime in ((".jpg", "image/jpeg"), (".png", "image/png"), (".webp", "image/webp")):
            p = os.path.join(cover_dir, f"{digest}{ext}")
            if os.path.isfile(p):
                try:
                    with open(p, "rb") as f:
                        data = f.read()
                    if data:
                        return data, mime
                except OSError:
                    pass
        return None

    def _write_cached_cover_bytes(self, digest: str, img_bytes: bytes, mime: str) -> None:
        if not digest or not img_bytes:
            return
        ext = ".png" if "png" in (mime or "").lower() else (".webp" if "webp" in (mime or "").lower() else ".jpg")
        cover_dir = self._get_cover_cache_dir()
        target = os.path.join(cover_dir, f"{digest}{ext}")
        tmp = f"{target}.{threading.get_ident()}.tmp"
        try:
            with open(tmp, "wb") as f:
                f.write(img_bytes)
            os.replace(tmp, target)
        except OSError:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass

    def get_cover_payload(
        self,
        file_path: str,
        allow_online_fallback: bool = False,
        title: str = "",
        artist: str = "",
        remote_url: str = "",
    ) -> Tuple[int, str, bytes]:
        """Returns (status_code, mime_type, image_bytes) for an allowed local audio file, safe remote URL, or metadata fallback."""
        abs_target = self._is_allowed_audio_path(file_path) if file_path else None
        has_local_file = bool(abs_target and os.path.isfile(abs_target))

        if remote_url and self._is_safe_remote_cover_url(remote_url):
            remote_digest = hashlib.sha256(f"remote|{remote_url}".encode("utf-8", errors="replace")).hexdigest()[:24]
            with self._cover_cache_lock:
                cached_mem = self._cover_mem_cache.get(remote_digest)
            if cached_mem is not None:
                return 200, cached_mem[1], cached_mem[0]
            disk_hit = self._read_cached_cover_bytes(remote_digest)
            if disk_hit is not None:
                with self._cover_cache_lock:
                    if len(self._cover_mem_cache) >= 128:
                        self._cover_mem_cache.pop(next(iter(self._cover_mem_cache)), None)
                    self._cover_mem_cache[remote_digest] = disk_hit
                return 200, disk_hit[1], disk_hit[0]

            candidate_remotes = [remote_url]
            if "600x600bb" in remote_url:
                candidate_remotes.append(remote_url.replace("600x600bb", "300x300bb"))
                candidate_remotes.append(remote_url.replace("600x600bb", "100x100bb"))
            for cand_remote in candidate_remotes:
                try:
                    fetched = self._safe_fetch_remote_image(cand_remote, timeout=3.5)
                    if fetched is not None:
                        norm_bytes, norm_mime = fetched
                        self._write_cached_cover_bytes(remote_digest, norm_bytes, norm_mime)
                        with self._cover_cache_lock:
                            if len(self._cover_mem_cache) >= 128:
                                self._cover_mem_cache.pop(next(iter(self._cover_mem_cache)), None)
                            self._cover_mem_cache[remote_digest] = (norm_bytes, norm_mime)
                        return 200, norm_mime, norm_bytes
                except Exception:
                    pass
            if not has_local_file and not allow_online_fallback:
                return 404, "application/json", b'{"found":false}'

        if file_path and not has_local_file and not allow_online_fallback:
            return 404, "application/json", b'{"found":false}'

        file_digest = ""
        if has_local_file and abs_target:
            try:
                st = os.stat(abs_target)
                mtime_ns = getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9))
                sig = f"{abs_target}|{st.st_size}|{mtime_ns}"
            except OSError:
                sig = abs_target
            file_digest = hashlib.sha256(sig.encode("utf-8", errors="replace")).hexdigest()[:24]

            with self._cover_cache_lock:
                cached_mem = self._cover_mem_cache.get(file_digest)
            if cached_mem is not None:
                return 200, cached_mem[1], cached_mem[0]

            disk_hit = self._read_cached_cover_bytes(file_digest)
            if disk_hit is not None:
                with self._cover_cache_lock:
                    if len(self._cover_mem_cache) >= 128:
                        self._cover_mem_cache.pop(next(iter(self._cover_mem_cache)), None)
                    self._cover_mem_cache[file_digest] = disk_hit
                return 200, disk_hit[1], disk_hit[0]

            extracted = self._extract_embedded_cover_bytes(abs_target)
            if extracted is not None:
                norm_bytes, norm_mime = self._normalize_cover_thumbnail(extracted[0], extracted[1])
                self._write_cached_cover_bytes(file_digest, norm_bytes, norm_mime)
                with self._cover_cache_lock:
                    if len(self._cover_mem_cache) >= 128:
                        self._cover_mem_cache.pop(next(iter(self._cover_mem_cache)), None)
                    self._cover_mem_cache[file_digest] = (norm_bytes, norm_mime)
                return 200, norm_mime, norm_bytes

        if allow_online_fallback:
            clean_title = str(title or "").strip()
            clean_artist = str(artist or "").strip()
            if not clean_title and has_local_file and abs_target:
                clean_title, auto_artist = self._read_audio_title_artist(abs_target)
                if not clean_artist:
                    clean_artist = auto_artist
            if clean_title:
                meta_key = f"itunes|{clean_title.lower()}|{clean_artist.lower()}"
                meta_digest = hashlib.sha256(meta_key.encode("utf-8", errors="replace")).hexdigest()[:24]
                with self._cover_cache_lock:
                    cached_meta = self._cover_mem_cache.get(meta_digest)
                if cached_meta is not None:
                    return 200, cached_meta[1], cached_meta[0]
                meta_hit = self._read_cached_cover_bytes(meta_digest)
                if meta_hit is not None:
                    if file_digest:
                        self._write_cached_cover_bytes(file_digest, meta_hit[0], meta_hit[1])
                    with self._cover_cache_lock:
                        if len(self._cover_mem_cache) >= 128:
                            self._cover_mem_cache.pop(next(iter(self._cover_mem_cache)), None)
                        self._cover_mem_cache[file_digest or meta_digest] = meta_hit
                    return 200, meta_hit[1], meta_hit[0]

                with self._cover_cache_lock:
                    neg_until = self._cover_online_neg_cache.get(meta_digest, 0.0)
                if time.monotonic() >= neg_until and self._cover_online_sem.acquire(timeout=1.5):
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
                        if art_url and self._is_safe_remote_cover_url(art_url):
                            ar = requests.get(art_url, timeout=3.0)
                            if ar.status_code == 200 and ar.content:
                                ctype = (ar.headers.get("Content-Type") or "image/jpeg").split(";")[0].strip().lower()
                                if ctype.startswith("image/"):
                                    norm_bytes, norm_mime = self._normalize_cover_thumbnail(ar.content, ctype)
                                    self._write_cached_cover_bytes(meta_digest, norm_bytes, norm_mime)
                                    if file_digest:
                                        self._write_cached_cover_bytes(file_digest, norm_bytes, norm_mime)
                                    with self._cover_cache_lock:
                                        if len(self._cover_mem_cache) >= 128:
                                            self._cover_mem_cache.pop(next(iter(self._cover_mem_cache)), None)
                                        self._cover_mem_cache[file_digest or meta_digest] = (norm_bytes, norm_mime)
                                    return 200, norm_mime, norm_bytes
                        with self._cover_cache_lock:
                            self._cover_online_neg_cache[meta_digest] = time.monotonic() + 300.0
                    except Exception:
                        with self._cover_cache_lock:
                            self._cover_online_neg_cache[meta_digest] = time.monotonic() + 120.0
                    finally:
                        self._cover_online_sem.release()

        return 404, "application/json", b'{"found":false}'

    def get_track_cover(self, file_path: str, title: str = "", artist: str = "") -> Dict[str, Any]:
        """IPC helper returning a base64 cover_data_url for a single library track."""
        status, mime, data = self.get_cover_payload(
            file_path,
            allow_online_fallback=True,
            title=title,
            artist=artist,
        )
        if status == 200 and data:
            b64 = base64.b64encode(data).decode("ascii")
            return {"success": True, "cover_data_url": f"data:{mime};base64,{b64}", "mime_type": mime}
        return {"success": False, "cover_data_url": ""}

    def get_cover_base_url(self) -> str:
        """Returns the loopback HTTP base URL serving /api/cover thumbnails."""
        try:
            return self._get_stream_proxy_base_url()
        except Exception:
            return ""

    def _resolve_safe_folder(self, folder_path: Optional[str]) -> str:
        """
        Ensures the download folder is an absolute, writable path.
        Heals relative paths (e.g. 'Downloads/BeatVault') or restricted system paths
        back to the user's Music/BeatVault Downloads directory.
        """
        if not folder_path or not isinstance(folder_path, str):
            return self.get_default_folder()
        cleaned = folder_path.strip().strip('"').strip("'")
        normalized_slash = cleaned.replace("\\", "/")
        if (
            not cleaned
            or "C:/Users/Music" in normalized_slash
            or normalized_slash in ("/Music/BeatVault", "Downloads/BeatVault", "BeatVault Downloads", "BeatVault/Music")
            or not os.path.isabs(cleaned)
        ):
            return self.get_default_folder()
        return os.path.normpath(cleaned)

    @staticmethod
    def _sync_setting_keys(data: Dict[str, Any], fallback: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Keeps camelCase and snake_case setting keys synchronized for seamless persistence."""
        src = dict(fallback or {})
        src.update(data)

        def pick(snake: str, camel: str, default: Any):
            if snake in data:
                return data[snake]
            if camel in data:
                return data[camel]
            if snake in src:
                return src[snake]
            if camel in src:
                return src[camel]
            return default

        quality = pick("audio_quality", "audioQuality", "192")
        src["audio_quality"] = quality
        src["audioQuality"] = quality

        try:
            conc = int(float(pick("concurrency", "concurrency", 2) or 2))
        except (TypeError, ValueError):
            conc = 2
        src["concurrency"] = max(1, min(8, conc))

        template = pick("filename_template", "filenameTemplate", "title_artist")
        src["filename_template"] = template
        src["filenameTemplate"] = template

        embed_lyrics = bool(pick("embed_lyrics", "embedLyrics", True))
        src["embed_lyrics"] = embed_lyrics
        src["embedLyrics"] = embed_lyrics

        save_lrc = bool(pick("save_lrc_file", "saveLrcFile", True))
        src["save_lrc_file"] = save_lrc
        src["saveLrcFile"] = save_lrc

        embed_artwork = bool(pick("embed_artwork", "embedArtwork", True))
        src["embed_artwork"] = embed_artwork
        src["embedArtwork"] = embed_artwork

        auto_skip = bool(pick("auto_skip_duplicates", "autoSkipDupes", True))
        src["auto_skip_duplicates"] = auto_skip
        src["autoSkipDupes"] = auto_skip

        accent = pick("theme_accent", "themeAccent", "green")
        src["theme_accent"] = accent
        src["themeAccent"] = accent

        target_q = pick("target_quality", "targetQuality", "mp3")
        src["target_quality"] = target_q
        src["targetQuality"] = target_q

        try:
            crossfade_sec = int(float(pick("crossfade_sec", "crossfadeSec", 0) or 0))
        except (TypeError, ValueError):
            crossfade_sec = 0
        crossfade_sec = max(0, min(12, crossfade_sec))
        src["crossfade_sec"] = crossfade_sec
        src["crossfadeSec"] = crossfade_sec

        gapless_enabled = bool(pick("gapless_enabled", "gaplessEnabled", True))
        src["gapless_enabled"] = gapless_enabled
        src["gaplessEnabled"] = gapless_enabled

        autoplay_radio = bool(pick("autoplay_radio", "autoplayRadio", True))
        src["autoplay_radio"] = autoplay_radio
        src["autoplayRadio"] = autoplay_radio

        # AMOLED Pure Black mode is permanently enabled across Studio Themes
        src["amoled_mode"] = True
        src["amoledMode"] = True

        compact_density = bool(pick("compact_density", "compactDensity", False))
        src["compact_density"] = compact_density
        src["compactDensity"] = compact_density

        try:
            sidebar_w = int(float(pick("sidebar_width", "sidebarWidth", 256) or 256))
        except (TypeError, ValueError):
            sidebar_w = 256
        sidebar_w = max(200, min(340, sidebar_w))
        src["sidebar_width"] = sidebar_w
        src["sidebarWidth"] = sidebar_w

        dest = data.get("destination_folder") or data.get("destinationFolder") or src.get("destination_folder") or src.get("destinationFolder")
        if dest:
            src["destination_folder"] = dest
            src["destinationFolder"] = dest

        raw_eq = data.get("equalizer") if "equalizer" in data else src.get("equalizer")
        fallback_eq = fallback.get("equalizer") if isinstance(fallback, dict) else None
        src["equalizer"] = AppAPI._normalize_equalizer_settings(raw_eq, fallback_eq)

        return src

    @classmethod
    def _default_equalizer_settings(cls) -> Dict[str, Any]:
        """Returns normalized default 5-Band Studio Equalizer state."""
        return {
            "enabled": False,
            "preset": "flat",
            "gains": [0.0, 0.0, 0.0, 0.0, 0.0],
            "preamp": 0.0,
            "autoHeadroom": True,
            "customPresets": {},
        }

    @classmethod
    def _clamp_db(cls, value: Any, low: float, high: float, default: float = 0.0) -> float:
        try:
            num = float(value)
        except (TypeError, ValueError):
            return default
        if not math.isfinite(num):
            return default
        clamped = max(low, min(high, round(num, 1)))
        return 0.0 if abs(clamped) < 0.05 else clamped

    @classmethod
    def _normalize_equalizer_settings(
        cls,
        raw_eq: Any,
        fallback: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Sanitizes Equalizer payload (5 band gains, preamp, auto-headroom, custom presets)."""
        base = cls._default_equalizer_settings()
        if isinstance(fallback, dict):
            base.update({k: v for k, v in fallback.items() if k in base})
        data = raw_eq if isinstance(raw_eq, dict) else {}

        enabled = bool(data["enabled"]) if "enabled" in data else bool(base.get("enabled", False))
        raw_preset = data.get("preset", base.get("preset", "flat"))
        preset = str(raw_preset or "flat").strip()[:40] or "flat"

        raw_gains = data.get("gains", base.get("gains", [0.0] * 5))
        if not isinstance(raw_gains, (list, tuple)):
            raw_gains = [0.0] * 5
        gains = [cls._clamp_db(raw_gains[i] if i < len(raw_gains) else 0.0, -12.0, 12.0, 0.0) for i in range(5)]

        preamp = cls._clamp_db(data.get("preamp", base.get("preamp", 0.0)), -12.0, 6.0, 0.0)
        auto_headroom = (
            bool(data["autoHeadroom"])
            if "autoHeadroom" in data
            else bool(data["auto_headroom"]) if "auto_headroom" in data else bool(base.get("autoHeadroom", True))
        )

        raw_custom = data.get("customPresets", data.get("custom_presets", base.get("customPresets", {})))
        custom_presets: Dict[str, Dict[str, Any]] = {}
        if isinstance(raw_custom, dict):
            for name, entry in list(raw_custom.items())[:8]:
                clean_name = str(name or "").strip()[:32]
                if not clean_name:
                    continue
                if isinstance(entry, dict):
                    e_gains_raw = entry.get("gains")
                    e_pre = entry.get("preamp", 0.0)
                elif isinstance(entry, (list, tuple)):
                    e_gains_raw = entry
                    e_pre = 0.0
                else:
                    continue
                if not isinstance(e_gains_raw, (list, tuple)):
                    continue
                custom_presets[clean_name] = {
                    "gains": [cls._clamp_db(e_gains_raw[i] if i < len(e_gains_raw) else 0.0, -12.0, 12.0, 0.0) for i in range(5)],
                    "preamp": cls._clamp_db(e_pre, -12.0, 6.0, 0.0),
                }

        return {
            "enabled": enabled,
            "preset": preset,
            "gains": gains,
            "preamp": preamp,
            "autoHeadroom": auto_headroom,
            "customPresets": custom_presets,
        }

    def _write_settings_file_unlocked(self, merged: Dict[str, Any]) -> Dict[str, Any]:
        """Atomically persists normalized settings dictionary to disk (caller holds _settings_lock)."""
        config_file = self._get_config_path()
        raw_folder = merged.get("destination_folder") or merged.get("destinationFolder")
        folder = self._resolve_safe_folder(raw_folder)
        merged["destination_folder"] = folder
        merged["destinationFolder"] = folder

        os.makedirs(folder, exist_ok=True)
        cfg_dir = os.path.dirname(os.path.abspath(config_file))
        os.makedirs(cfg_dir, exist_ok=True)
        fd, tmp_cfg = tempfile.mkstemp(prefix=".settings_", suffix=".tmp", dir=cfg_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(merged, f, indent=2, ensure_ascii=False)
                f.flush()
            os.replace(tmp_cfg, config_file)
        except Exception:
            if os.path.exists(tmp_cfg):
                try:
                    os.remove(tmp_cfg)
                except OSError:
                    pass
            raise
        return merged

    def get_settings(self) -> Dict[str, Any]:
        """Loads persisted user settings, falling back to defaults."""
        default_folder = self.get_default_folder()
        defaults = {
            "concurrency": 2,
            "audio_quality": "192",
            "filename_template": "title_artist",
            "embed_lyrics": True,
            "save_lrc_file": True,
            "embed_artwork": True,
            "destination_folder": default_folder,
            "destinationFolder": default_folder,
            "auto_skip_duplicates": True,
            "theme_accent": "green",
            "target_quality": "mp3",
            "crossfade_sec": 0,
            "crossfadeSec": 0,
            "gapless_enabled": True,
            "gaplessEnabled": True,
            "autoplay_radio": True,
            "autoplayRadio": True,
            "amoled_mode": True,
            "amoledMode": True,
            "equalizer": self._default_equalizer_settings(),
        }
        with self._settings_lock:
            saved: Dict[str, Any] = {}
            config_file = self._get_config_path()
            if os.path.exists(config_file):
                try:
                    with open(config_file, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                        if isinstance(loaded, dict):
                            saved = loaded
                except Exception as e:
                    logger.warning(f"Error reading settings.json: {e}")

            # Ensure folder path is absolute and writable
            merged = self._sync_setting_keys(saved, defaults)
            folder = self._resolve_safe_folder(merged.get("destination_folder") or merged.get("destinationFolder"))
            merged["destination_folder"] = folder
            merged["destinationFolder"] = folder
            return {"success": True, "settings": merged, "app_version": self.version}

    def save_settings(self, settings: Dict[str, Any]) -> Dict[str, Any]:
        """Saves user settings to persisted settings.json."""
        if not isinstance(settings, dict):
            return {"success": False, "error": "Settings must be a dictionary"}
        try:
            with self._settings_lock:
                current = self.get_settings().get("settings", {})
                merged = self._sync_setting_keys(settings, current)
                self._write_settings_file_unlocked(merged)
                return {"success": True, "settings": merged}
        except Exception as e:
            logger.error(f"Error saving settings: {e}")
            return {"success": False, "error": str(e)}

    def get_equalizer_settings(self) -> Dict[str, Any]:
        """Returns normalized 5-Band Studio Equalizer configuration from persisted settings."""
        res = self.get_settings()
        eq = res.get("settings", {}).get("equalizer")
        return {"success": True, "equalizer": self._normalize_equalizer_settings(eq)}

    def save_equalizer_settings(self, eq_settings: Dict[str, Any]) -> Dict[str, Any]:
        """Persists 5-Band Studio Equalizer configuration into settings.json."""
        if not isinstance(eq_settings, dict):
            return {"success": False, "error": "Equalizer settings must be a dictionary"}
        try:
            with self._settings_lock:
                current = self.get_settings().get("settings", {})
                normalized_eq = self._normalize_equalizer_settings(eq_settings, current.get("equalizer"))
                current["equalizer"] = normalized_eq
                self._write_settings_file_unlocked(current)
                return {"success": True, "equalizer": normalized_eq}
        except Exception as e:
            logger.error(f"Error saving equalizer settings: {e}")
            return {"success": False, "error": str(e)}

    def get_default_folder(self) -> str:
        """Returns standard user Music directory, falling back to Downloads."""
        music_dir = os.path.join(os.path.expanduser("~"), "Music", "BeatVault Downloads")
        os.makedirs(music_dir, exist_ok=True)
        return music_dir

    def validate_folder(self, folder_path: Optional[str]) -> Dict[str, Any]:
        """Validates whether a typed destination folder path is absolute and writable."""
        if not folder_path or not isinstance(folder_path, str):
            return {
                "success": True,
                "valid": False,
                "exists": False,
                "writable": False,
                "resolved_path": self.get_default_folder(),
                "reason": "Folder path is empty; will use default folder."
            }
        cleaned = folder_path.strip().strip('"').strip("'")
        normalized_slash = cleaned.replace("\\", "/")
        if (
            not cleaned
            or "C:/Users/Music" in normalized_slash
            or normalized_slash in ("/Music/BeatVault", "Downloads/BeatVault", "BeatVault Downloads", "BeatVault/Music")
            or not os.path.isabs(cleaned)
        ):
            return {
                "success": True,
                "valid": False,
                "exists": False,
                "writable": False,
                "resolved_path": self.get_default_folder(),
                "reason": "Enter a full absolute path (e.g. C:\\Users\\...\\Music) or BeatVault will use the default folder."
            }
        norm = os.path.normpath(cleaned)
        exists = os.path.isdir(norm)
        writable = False
        if exists:
            writable = os.access(norm, os.W_OK)
        else:
            parent = os.path.dirname(norm)
            while parent and not os.path.exists(parent):
                next_parent = os.path.dirname(parent)
                if next_parent == parent:
                    break
                parent = next_parent
            writable = bool(parent and os.path.isdir(parent) and os.access(parent, os.W_OK))
        reason = "Valid writable folder" if (writable and exists) else ("New folder will be created on save" if writable else "Folder path is not writable")
        return {
            "success": True,
            "valid": writable,
            "exists": exists,
            "writable": writable,
            "resolved_path": norm if writable else self.get_default_folder(),
            "reason": reason,
        }

    def select_folder(self) -> Optional[str]:
        """Opens native Windows folder selection dialog."""
        initial_dir = self.get_default_folder()
        try:
            saved_dir = self.get_settings().get("settings", {}).get("destination_folder")
            if saved_dir and os.path.exists(saved_dir):
                initial_dir = saved_dir
        except Exception:
            pass

        # Method 1: Using pywebview window dialog
        if self._window:
            try:
                import webview
                folder_dialog_type = getattr(getattr(webview, "FileDialog", None), "FOLDER", getattr(webview, "FOLDER_DIALOG", 20))
                result = self._window.create_file_dialog(folder_dialog_type, directory=initial_dir)
                if result:
                    chosen = result if isinstance(result, str) else (result[0] if len(result) > 0 else None)
                    if chosen:
                        return os.path.normpath(chosen)
            except Exception as e:
                logger.warning(f"pywebview folder dialog error: {e}")

        # Method 2: Fallback via Tkinter
        try:
            import tkinter as tk
            from tkinter import filedialog
            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            folder = filedialog.askdirectory(title="Select Download Destination Folder", initialdir=initial_dir)
            root.destroy()
            if folder:
                return os.path.normpath(folder)
        except Exception as e:
            logger.warning(f"Tkinter folder dialog error: {e}")

        return None

    def open_folder(self, folder_path: str) -> bool:
        """Opens the selected folder in Windows File Explorer."""
        if folder_path and isinstance(folder_path, str):
            raw = folder_path.strip().strip('"').strip("'")
            audio_exts = (".mp3", ".flac", ".wav", ".m4a", ".ogg", ".opus")
            if os.path.isfile(raw) or (not os.path.exists(raw) and raw.lower().endswith(audio_exts)):
                parent = os.path.dirname(raw)
                if parent and os.path.isdir(parent):
                    folder_path = parent
        folder_path = self._resolve_safe_folder(folder_path)
        if not folder_path or not os.path.exists(folder_path):
            return False
        try:
            os.startfile(os.path.abspath(folder_path))
            return True
        except Exception as e:
            logger.error(f"Failed to open folder: {e}")
            return False

    def load_playlist(self, url: str) -> Dict[str, Any]:
        """
        Parses Spotify, YouTube, Apple Music, or SoundCloud playlist/album URL
        and retrieves tracks metadata.
        """
        if not url or not isinstance(url, str) or not url.strip():
            return {"success": False, "error": "Invalid or empty URL"}
        try:
            data = self._platform_service.fetch_metadata(url.strip())
            return {"success": True, "data": data}
        except Exception as e:
            logger.error(f"Error loading playlist: {e}")
            return {"success": False, "error": str(e)}

    def search_single_song(self, query: str) -> Dict[str, Any]:
        """
        Direct single song search without a playlist link.
        Returns high-quality metadata, album art, and audio preview.
        """
        if not query or not query.strip():
            return {"success": False, "error": "Search query cannot be empty"}

        try:
            resp = requests.get(
                "https://itunes.apple.com/search",
                params={"term": query.strip(), "entity": "song", "limit": 6},
                timeout=6
            )
            if resp.status_code != 200:
                return {"success": False, "error": f"Search returned status {resp.status_code}"}

            results = resp.json().get("results", [])
            tracks = []
            for idx, item in enumerate(results):
                dur_ms = item.get("trackTimeMillis", 0)
                sec = int(dur_ms / 1000)
                dur_fmt = f"{sec // 60}:{sec % 60:02d}" if sec > 0 else "0:00"

                # High-res cover art
                artwork = item.get("artworkUrl100", "")
                if artwork:
                    artwork = artwork.replace("100x100bb", "600x600bb")

                tracks.append({
                    "index": idx + 1,
                    "id": f"direct_{item.get('trackId', idx + 1)}",
                    "title": item.get("trackName", "Unknown Title"),
                    "artist": item.get("artistName", "Unknown Artist"),
                    "album": item.get("collectionName", "Single"),
                    "genre": str(item.get("primaryGenreName") or "").strip(),
                    "release_date": str(item.get("releaseDate") or "")[:10],
                    "duration_ms": dur_ms,
                    "duration_formatted": dur_fmt,
                    "cover_url": artwork,
                    "audio_preview": item.get("previewUrl", ""),
                    "status": "queued",
                    "status_message": "Ready",
                    "progress": 0,
                    "selected": True,
                    "duplicate_info": None
                })

            return {"success": True, "tracks": tracks}

        except Exception as e:
            logger.error(f"Direct song search error: {e}")
            return {"success": False, "error": str(e)}

    @staticmethod
    def _extract_embedded_cover(file_path: str) -> Optional[str]:
        """Extracts embedded cover art (ID3 APIC, FLAC picture, or MP4 covr) as a data URI."""
        try:
            ext = os.path.splitext(file_path)[1].lower()
            if ext == ".mp3":
                from mutagen.id3 import ID3
                tags = ID3(file_path)
                for frame in tags.getall("APIC"):
                    if getattr(frame, "data", None):
                        mime = getattr(frame, "mime", None) or "image/jpeg"
                        b64 = base64.b64encode(frame.data).decode("utf-8")
                        return f"data:{mime};base64,{b64}"
            elif ext == ".flac":
                from mutagen.flac import FLAC
                audio = FLAC(file_path)
                if getattr(audio, "pictures", None):
                    pic = audio.pictures[0]
                    if getattr(pic, "data", None):
                        mime = getattr(pic, "mime", None) or "image/jpeg"
                        b64 = base64.b64encode(pic.data).decode("utf-8")
                        return f"data:{mime};base64,{b64}"
            elif ext == ".m4a":
                from mutagen.mp4 import MP4, MP4Cover
                audio = MP4(file_path)
                covers = audio.tags.get("covr") if audio.tags else None
                if covers:
                    raw = bytes(covers[0])
                    mime = "image/png" if getattr(covers[0], "imageformat", None) == MP4Cover.FORMAT_PNG else "image/jpeg"
                    b64 = base64.b64encode(raw).decode("utf-8")
                    return f"data:{mime};base64,{b64}"
        except Exception:
            pass
        return None

    def _is_allowed_audio_path(self, file_path: str) -> Optional[str]:
        """Resolves file_path safely and verifies it sits inside an allowed music/temp directory."""
        if not file_path or not isinstance(file_path, str):
            return None
        try:
            abs_target = os.path.realpath(file_path)
        except Exception:
            return None
        settings_dest = self.get_settings().get("settings", {}).get("destination_folder")
        candidate_roots = [
            settings_dest,
            self.get_default_folder(),
            os.path.join(os.path.expanduser("~"), "Music"),
            os.path.join(os.path.expanduser("~"), "Downloads"),
            tempfile.gettempdir(),
        ]
        for raw_root in candidate_roots:
            if not raw_root:
                continue
            try:
                root = os.path.realpath(raw_root)
                if os.path.commonpath([root, abs_target]) == root:
                    return abs_target
            except ValueError:
                pass
        return None

    def get_audio_data(self, file_path: str) -> Dict[str, Any]:
        """
        Reads a local audio file (MP3, FLAC, WAV, M4A, etc.) and returns base64 audio data
        plus embedded cover art data URI when present for the in-app player.
        """
        if not file_path or not isinstance(file_path, str):
            return {"success": False, "error": "File not found"}

        mime_map = {
            ".mp3": "audio/mpeg",
            ".flac": "audio/flac",
            ".wav": "audio/wav",
            ".m4a": "audio/mp4",
            ".ogg": "audio/ogg",
            ".opus": "audio/ogg"
        }
        ext = os.path.splitext(file_path)[1].lower()
        if ext not in mime_map:
            return {"success": False, "error": "Unsupported audio file extension"}

        abs_target = self._is_allowed_audio_path(file_path)
        if not abs_target:
            return {"success": False, "error": "Audio file path is outside allowed music directories"}
        if not os.path.isfile(abs_target):
            return {"success": False, "error": "File not found"}

        try:
            size_bytes = os.path.getsize(abs_target)
            if size_bytes > 150 * 1024 * 1024:
                return {"success": False, "error": "Audio file exceeds maximum inline buffer size"}
            mime_type = mime_map[ext]
            with open(abs_target, "rb") as f:
                encoded = base64.b64encode(f.read()).decode("utf-8")
            data_uri = f"data:{mime_type};base64,{encoded}"
            result: Dict[str, Any] = {"success": True, "data_url": data_uri, "mime_type": mime_type}
            cover_data_url = self._extract_embedded_cover(abs_target)
            if cover_data_url:
                result["cover_data_url"] = cover_data_url
            return result
        except Exception as e:
            return {"success": False, "error": str(e)}

    def get_lyrics(
        self,
        title: str = "",
        artist: str = "",
        duration_sec: Optional[int] = None,
        file_path: Optional[str] = None,
        force_online: bool = False
    ) -> Dict[str, Any]:
        """
        Fetches synchronized and plain lyrics (preferring local .lrc / embedded ID3 tags
        unless force_online=True, falling back to LRCLIB).
        """
        if not title and not file_path:
            return {"success": False, "error": "Title is required"}
        safe_file_path = self._is_allowed_audio_path(file_path) if file_path else None
        try:
            from lyrics_service import LyricsService
            lyrics = LyricsService.fetch_lyrics(
                title or "",
                artist or "",
                duration_sec,
                file_path=safe_file_path,
                force_online=bool(force_online),
            )
            if lyrics:
                return {"success": True, "lyrics": lyrics}
            return {"success": False, "error": "No lyrics found"}
        except Exception as e:
            logger.error(f"Error fetching lyrics: {e}")
            return {"success": False, "error": str(e)}

    def save_lyrics_offset(
        self,
        file_path: str = "",
        offset_sec: float = 0.0,
        synced_text: str = "",
    ) -> Dict[str, Any]:
        """Permanently bakes synced lyrics offset calibration into embedded audio tags and .lrc."""
        abs_target = self._is_allowed_audio_path(file_path)
        if not abs_target or not os.path.isfile(abs_target):
            return {"success": False, "error": "Local audio file is required to save offset permanently"}
        try:
            from lyrics_service import LyricsService
            save_lrc = bool(self.get_settings().get("settings", {}).get("save_lrc_file", True))
            calibrated = LyricsService.save_lyrics_offset(
                abs_target,
                float(offset_sec or 0.0),
                synced_text_override=str(synced_text or ""),
                save_lrc_file=save_lrc,
            )
            if not calibrated:
                return {"success": False, "error": "No synced lyrics available to save"}
            return {"success": True, "synced": calibrated}
        except Exception as e:
            logger.error(f"Error saving lyrics offset: {e}")
            return {"success": False, "error": str(e)}

    def _get_temp_cache_paths(self) -> List[str]:
        """Returns BeatVault temporary cache directories safe for cleanup telemetry."""
        paths: List[str] = []
        tmp_root = tempfile.gettempdir()
        for prefix in ("beatvault_dl_*", "beatvault_cache_*", "beatvault_update_*", "spot_dl_*"):
            paths.extend(glob.glob(os.path.join(tmp_root, prefix)))
        app_cache = os.path.join(os.path.dirname(self._get_config_path()), "cache")
        if os.path.exists(app_cache):
            paths.append(app_cache)
        return paths

    @staticmethod
    def _measure_path_bytes(path: str) -> int:
        if not path or not os.path.exists(path):
            return 0
        if os.path.isfile(path):
            try:
                return os.path.getsize(path)
            except OSError:
                return 0
        total = 0
        for root, _, files in os.walk(path):
            for fname in files:
                try:
                    total += os.path.getsize(os.path.join(root, fname))
                except OSError:
                    pass
        return total

    def get_library_tracks(self, folder_path: str = "") -> Dict[str, Any]:
        """Scans the configured destination folder for downloaded audio files and real disk sizes."""
        settings_res = self.get_settings()
        default_dest = settings_res.get("settings", {}).get("destination_folder")
        folder = self._resolve_safe_folder(folder_path or default_dest)

        cache_bytes = sum(self._measure_path_bytes(p) for p in self._get_temp_cache_paths())

        if not folder or not os.path.isdir(folder):
            return {
                "success": True,
                "folder": folder,
                "tracks": [],
                "stats": {
                    "total_tracks": 0,
                    "total_bytes": 0,
                    "flac_bytes": 0,
                    "mp3_bytes": 0,
                    "cache_bytes": cache_bytes,
                    "flac_count": 0
                }
            }

        audio_exts = {".mp3", ".flac", ".m4a", ".wav", ".ogg", ".opus"}
        tracks: List[Dict[str, Any]] = []
        flac_bytes = 0
        mp3_bytes = 0
        flac_count = 0

        try:
            file_rows = []
            for e in os.scandir(folder):
                try:
                    if e.is_file() and os.path.splitext(e.name)[1].lower() in audio_exts:
                        st = e.stat()
                        file_rows.append((e, st))
                except OSError:
                    continue
            file_rows.sort(key=lambda pair: pair[1].st_mtime, reverse=True)
            import mutagen
            from mutagen.id3 import ID3

            for entry, stat in file_rows:
                size_bytes = stat.st_size
                size_mb = round(size_bytes / (1024 * 1024), 2)
                ext = os.path.splitext(entry.name)[1].lower()
                stem = os.path.splitext(entry.name)[0]
                has_lrc = os.path.isfile(os.path.join(folder, f"{stem}.lrc"))

                # Parse fallback title/artist from filename
                clean_stem = re.sub(r"^\d+\.\s+", "", stem)
                if " - " in clean_stem:
                    f_title, f_artist = [p.strip() for p in clean_stem.split(" - ", 1)]
                else:
                    f_title, f_artist = clean_stem, "Unknown Artist"

                title = f_title or entry.name
                artist = f_artist or "Unknown Artist"
                album = "Single"
                genre = ""
                release_year = 0
                duration_sec = 0
                bitrate_kbps = 192
                is_flac = ext == ".flac"

                mf = None
                try:
                    mf = mutagen.File(entry.path)
                except Exception:
                    mf = None

                try:
                    if mf is not None and getattr(mf, "info", None) is not None:
                        length = getattr(mf.info, "length", 0) or 0
                        duration_sec = int(round(length))
                        raw_br = getattr(mf.info, "bitrate", 0) or 0
                        if raw_br > 0:
                            bitrate_kbps = int(round(raw_br / 1000))
                    tags = getattr(mf, "tags", None) if mf is not None else None
                    if ext == ".mp3":
                        if tags is None:
                            tags = ID3(entry.path)
                        if tags.get("TIT2") and getattr(tags["TIT2"], "text", None):
                            title = str(tags["TIT2"].text[0])
                        if tags.get("TPE1") and getattr(tags["TPE1"], "text", None):
                            artist = str(tags["TPE1"].text[0])
                        if tags.get("TALB") and getattr(tags["TALB"], "text", None):
                            album = str(tags["TALB"].text[0])
                        if tags.get("TCON") and getattr(tags["TCON"], "text", None):
                            genre = str(tags["TCON"].text[0]).strip()
                        raw_dt = ""
                        if tags.get("TDRC") and getattr(tags["TDRC"], "text", None):
                            raw_dt = str(tags["TDRC"].text[0])
                        elif tags.get("TYER") and getattr(tags["TYER"], "text", None):
                            raw_dt = str(tags["TYER"].text[0])
                        if raw_dt:
                            ym = re.search(r"\b(19\d{2}|20\d{2})\b", raw_dt)
                            if ym:
                                release_year = int(ym.group(1))
                        if not has_lrc:
                            has_txxx_lyrics = any(
                                (getattr(f, "desc", "") or "").strip().upper() in ("SYNCEDLYRICS", "LYRICS")
                                and any(str(x).strip() for x in (getattr(f, "text", None) or []))
                                for f in tags.getall("TXXX")
                            )
                            if tags.getall("SYLT") or tags.getall("USLT") or has_txxx_lyrics:
                                has_lrc = True
                    elif ext == ".m4a" and tags:
                        if tags.get("\xa9nam"):
                            title = str(tags["\xa9nam"][0])
                        if tags.get("\xa9ART"):
                            artist = str(tags["\xa9ART"][0])
                        if tags.get("\xa9alb"):
                            album = str(tags["\xa9alb"][0])
                        if tags.get("\xa9gen"):
                            genre = str(tags["\xa9gen"][0]).strip()
                        if tags.get("\xa9day"):
                            ym = re.search(r"\b(19\d{2}|20\d{2})\b", str(tags["\xa9day"][0]))
                            if ym:
                                release_year = int(ym.group(1))
                        if not has_lrc and tags.get("\xa9lyr"):
                            has_lrc = any(str(x).strip() for x in (tags.get("\xa9lyr") or []))
                    elif tags:
                        if tags.get("title"):
                            title = str(tags["title"][0])
                        if tags.get("artist"):
                            artist = str(tags["artist"][0])
                        if tags.get("album"):
                            album = str(tags["album"][0])
                        if tags.get("genre"):
                            genre = str(tags["genre"][0]).strip()
                        raw_dt = str((tags.get("date") or tags.get("year") or [""])[0] or "")
                        if raw_dt:
                            ym = re.search(r"\b(19\d{2}|20\d{2})\b", raw_dt)
                            if ym:
                                release_year = int(ym.group(1))
                        if not has_lrc and (
                            tags.get("SYNCEDLYRICS")
                            or tags.get("LYRICS")
                            or tags.get("syncedlyrics")
                            or tags.get("lyrics")
                        ):
                            has_lrc = True
                except Exception:
                    pass

                dur_fmt = "0:00"
                if duration_sec > 0:
                    hrs = duration_sec // 3600
                    mins = (duration_sec % 3600) // 60
                    secs = duration_sec % 60
                    dur_fmt = f"{hrs}:{mins:02d}:{secs:02d}" if hrs > 0 else f"{mins}:{secs:02d}"

                if is_flac:
                    quality_label = "FLAC Lossless"
                    flac_bytes += size_bytes
                    flac_count += 1
                    bitrate_kbps = max(bitrate_kbps, 900)
                else:
                    ext_label = ext.lstrip(".").upper()
                    quality_label = f"{bitrate_kbps}kbps {ext_label}" if bitrate_kbps > 0 else ext_label
                    mp3_bytes += size_bytes

                cover_url = ""
                proxy_base = ""
                try:
                    proxy_base = self._get_stream_proxy_base_url()
                    if proxy_base:
                        cover_url = (
                            f"{proxy_base}/api/cover"
                            f"?path={quote(entry.path)}"
                            f"&title={quote(str(title or ''))}"
                            f"&artist={quote(str(artist or ''))}"
                            f"&v={int(stat.st_mtime)}"
                            f"&fallback=1"
                        )
                except Exception:
                    cover_url = ""
                tracks.append({
                    "id": f"disk-{hashlib.md5(entry.path.encode('utf-8', errors='replace')).hexdigest()[:12]}",
                    "title": title,
                    "artist": artist,
                    "album": album,
                    "genre": genre,
                    "year": release_year,
                    "duration": dur_fmt,
                    "duration_sec": duration_sec,
                    "quality": quality_label,
                    "bitrate": bitrate_kbps,
                    "size_bytes": size_bytes,
                    "size": size_mb,
                    "cover_url": cover_url,
                    "file_path": entry.path,
                    "destination_file": entry.path,
                    "isFlac": is_flac,
                    "has_lrc": has_lrc,
                    "addedAt": int(stat.st_mtime * 1000)
                })

            return {
                "success": True,
                "folder": folder,
                "proxy_base": proxy_base or self._get_stream_proxy_base_url(),
                "tracks": tracks,
                "stats": {
                    "total_tracks": len(tracks),
                    "total_bytes": flac_bytes + mp3_bytes,
                    "flac_bytes": flac_bytes,
                    "mp3_bytes": mp3_bytes,
                    "cache_bytes": cache_bytes,
                    "flac_count": flac_count
                }
            }
        except Exception as e:
            logger.error(f"Error scanning library folder: {e}")
            return {"success": False, "error": str(e)}

    def get_temp_cache_stats(self) -> Dict[str, Any]:
        """Returns current temporary staging & updater cache size on disk without scanning audio library."""
        cache_bytes = sum(self._measure_path_bytes(p) for p in self._get_temp_cache_paths())
        return {
            "success": True,
            "cache_bytes": cache_bytes,
            "cache_mb": round(cache_bytes / (1024 * 1024), 2),
        }

    def clear_cache(self) -> Dict[str, Any]:
        """Safely clears BeatVault temporary download/cache files on disk without touching saved music."""
        with self._download_lock:
            is_running = (
                (self.current_worker and getattr(self.current_worker, "stats", {}).get("is_active"))
                or (self._worker_thread is not None and self._worker_thread.is_alive())
            )
            if is_running:
                return {"success": False, "error": "Finish or cancel active downloads before clearing temporary cache."}

        freed_bytes = 0
        for p in self._get_temp_cache_paths():
            size_before = self._measure_path_bytes(p)
            try:
                if os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=False)
                elif os.path.isfile(p):
                    os.remove(p)
                freed_bytes += size_before
            except Exception as e:
                logger.debug(f"Skipped cache path {p}: {e}")

        try:
            self._stream_resolver.clear_cache()
        except Exception:
            pass

        return {
            "success": True,
            "freed_bytes": freed_bytes,
            "freed_mb": round(freed_bytes / (1024 * 1024), 2)
        }

    def scan_duplicates(self, tracks: List[Dict[str, Any]], folder: str) -> Dict[str, Any]:
        """
        Pre-scans the destination folder for duplicates before starting downloads.
        """
        if not isinstance(tracks, list):
            return {"success": False, "error": "Tracks parameter must be a list"}
        if not folder or not isinstance(folder, str):
            return {"success": False, "error": "Destination folder does not exist"}
        folder = self._resolve_safe_folder(folder)
        if not os.path.exists(folder):
            return {"success": False, "error": "Destination folder does not exist"}

        try:
            id3_cache_path = self._get_id3_cache_path()
            with self._detector_cache_lock:
                detector = self._cached_detector
                if detector is None or os.path.normcase(os.path.abspath(detector.target_directory)) != os.path.normcase(os.path.abspath(folder)):
                    detector = DuplicateDetector(folder, meta_cache_path=id3_cache_path)
                    self._cached_detector = detector
                dups = detector.check_duplicates_batch(tracks)

            duplicate_count = 0
            results = []
            for track, dup in zip(tracks, dups):
                if not isinstance(track, dict):
                    continue
                track_copy = dict(track)
                if dup:
                    duplicate_count += 1
                    track_copy["duplicate_info"] = dup
                    track_copy["status"] = "duplicate"
                    track_copy["status_message"] = f"Duplicate: {dup['existing_file_name']}"
                else:
                    track_copy["duplicate_info"] = None
                    track_copy["status"] = "queued"
                    track_copy["status_message"] = "Ready"
                results.append(track_copy)

            return {
                "success": True,
                "duplicate_count": duplicate_count,
                "tracks": results
            }
        except Exception as e:
            return {"success": False, "error": str(e)}

    def start_download(
        self,
        tracks: List[Dict[str, Any]],
        destination_folder: str,
        playlist_title: str = "Music Playlist",
        audio_quality: str = "192",
        filename_template: str = "title_artist",
        embed_lyrics: bool = True,
        save_lrc_file: bool = True,
        concurrency: int = 2,
        embed_artwork: Optional[bool] = None,
        auto_skip_duplicates: Optional[bool] = None
    ) -> Dict[str, Any]:
        """
        Starts the download queue worker with configurable concurrency in a background thread.
        """
        if not destination_folder or not isinstance(destination_folder, str):
            return {"success": False, "error": "Please choose a download folder"}

        if not tracks or not isinstance(tracks, list):
            return {"success": False, "error": "No tracks to download"}

        # Heal invalid, relative, or unwriteable paths (e.g. legacy C:/Users/Music or Downloads/BeatVault)
        destination_folder = self._resolve_safe_folder(destination_folder)

        try:
            os.makedirs(destination_folder, exist_ok=True)
        except Exception as e:
            logger.warning(f"Cannot create download folder '{destination_folder}': {e}. Falling back to default.")
            try:
                destination_folder = self.get_default_folder()
                os.makedirs(destination_folder, exist_ok=True)
            except Exception as e2:
                return {"success": False, "error": f"Cannot create download folder: {e2}"}

        try:
            concurrency_val = int(concurrency)
        except (ValueError, TypeError):
            concurrency_val = 2
        concurrency_val = max(1, min(concurrency_val, 8))

        raw_q = str(audio_quality or "192").strip().lower()
        if raw_q in ("flac", "lossless", "320"):
            resolved_quality = "320"
        elif raw_q.isdigit():
            resolved_quality = raw_q
        else:
            resolved_quality = "192"

        def on_progress(payload):
            self._send_event_to_frontend("download_progress", payload)

        def on_track_complete(payload):
            tr = payload.get("track") if isinstance(payload, dict) else None
            if isinstance(tr, dict):
                replaced_fp = str(tr.pop("_replaced_file_final", "") or tr.get("_replaced_existing_path") or "")
                with self._detector_cache_lock:
                    if self._cached_detector is not None:
                        if tr.get("status") == "completed" and tr.get("destination_file"):
                            self._cached_detector.update_file_in_cache(str(tr["destination_file"]))
                        if replaced_fp and replaced_fp != tr.get("destination_file"):
                            self._cached_detector.update_file_in_cache(replaced_fp)
            self._send_event_to_frontend("track_complete", payload)

        def on_duplicate_detected(track, dup_info):
            self._send_event_to_frontend("duplicate_detected", {
                "track": track,
                "duplicate_info": dup_info
            })

        def on_finished(stats):
            with self._detector_cache_lock:
                self._cached_detector = None
            self._send_event_to_frontend("download_finished", stats)

        settings_data = self.get_settings().get("settings", {})
        resolved_embed_artwork = (
            bool(settings_data.get("embed_artwork", True))
            if embed_artwork is None
            else bool(embed_artwork)
        )
        resolved_auto_skip = (
            bool(settings_data.get("auto_skip_duplicates", True))
            if auto_skip_duplicates is None
            else bool(auto_skip_duplicates)
        )

        with self._download_lock:
            if self.current_worker and (
                getattr(self.current_worker, "stats", {}).get("is_active")
                or (self._worker_thread is not None and self._worker_thread.is_alive())
            ):
                old_worker = self.current_worker
                old_thread = self._worker_thread
                if (old_thread and not old_thread.is_alive()) or old_worker.stats.get("is_cancelled"):
                    if old_thread and old_thread.is_alive():
                        old_thread.join(timeout=2.0)
                    if old_thread and old_thread.is_alive():
                        return {"success": False, "error": "Previous download is still finishing cleanup; please wait a moment."}
                    old_worker.on_progress = None
                    old_worker.on_track_complete = None
                    old_worker.on_duplicate_detected = None
                    old_worker.on_finished = None
                    old_worker.stats["is_active"] = False
                else:
                    return {"success": False, "error": "A download session is already active"}

            self.current_worker = DownloadWorker(
                tracks=tracks,
                destination_folder=destination_folder,
                playlist_title=playlist_title,
                audio_quality=resolved_quality,
                filename_template=filename_template,
                embed_lyrics=embed_lyrics,
                save_lrc_file=save_lrc_file,
                max_concurrency=concurrency_val,
                on_progress=on_progress,
                on_track_complete=on_track_complete,
                on_duplicate_detected=on_duplicate_detected,
                on_finished=on_finished,
                embed_artwork=resolved_embed_artwork,
                auto_skip_duplicates=resolved_auto_skip,
                meta_cache_path=self._get_id3_cache_path(),
            )
            if hasattr(self.current_worker, "stats") and isinstance(self.current_worker.stats, dict):
                self.current_worker.stats["is_active"] = True

            self._worker_thread = threading.Thread(target=self.current_worker.run, daemon=True)
            self._worker_thread.start()

        return {"success": True, "message": "Download started", "destination_folder": destination_folder}

    def respond_duplicate(self, *args, **kwargs) -> Dict[str, Any]:
        """
        Handles duplicate confirmation response from user:
        Supports:
          respond_duplicate(decision: str, apply_to_all: bool = False)
          respond_duplicate(track_id: str, action: str, apply_to_all: bool = False)
        decision: 'skip' | 'download_again' | 'replace' | 'overwrite'
        """
        try:
            if not self.current_worker:
                return {"success": False, "error": "No active worker"}

            req_track_id = str(kwargs.get("track_id") or "")
            decision = "skip"
            apply_to_all = False

            if len(args) >= 3:
                # (track_id, action, apply_to_all)
                req_track_id = str(args[0] or "")
                decision = str(args[1])
                apply_to_all = bool(args[2])
            elif len(args) == 2:
                decision = str(args[0])
                apply_to_all = bool(args[1])
            elif len(args) == 1:
                decision = str(args[0])

            if "action" in kwargs:
                decision = kwargs["action"]
            elif "decision" in kwargs:
                decision = kwargs["decision"]

            if "apply_to_all" in kwargs:
                apply_to_all = bool(kwargs["apply_to_all"])
            elif "applyToAll" in kwargs:
                apply_to_all = bool(kwargs["applyToAll"])

            if req_track_id:
                active_tr = getattr(self.current_worker, "_active_prompt_track", None)
                active_id = str(active_tr.get("id") or "") if isinstance(active_tr, dict) else ""
                if active_id and req_track_id != active_id:
                    return {"success": False, "error": "Stale duplicate prompt"}

            if decision == "overwrite":
                decision = "replace"

            self.current_worker.provide_duplicate_decision(decision, apply_to_all)
            return {"success": True}
        except Exception as e:
            logger.error(f"Error responding to duplicate: {e}")
            return {"success": False, "error": str(e)}

    def pause_download(self) -> Dict[str, Any]:
        try:
            if self.current_worker:
                self.current_worker.pause()
                return {"success": True}
            return {"success": False, "error": "No active download"}
        except Exception as e:
            logger.error(f"Error pausing download: {e}")
            return {"success": False, "error": str(e)}

    def resume_download(self) -> Dict[str, Any]:
        try:
            if self.current_worker:
                self.current_worker.resume()
                return {"success": True}
            return {"success": False, "error": "No active download"}
        except Exception as e:
            logger.error(f"Error resuming download: {e}")
            return {"success": False, "error": str(e)}

    def cancel_download(self) -> Dict[str, Any]:
        try:
            with self._download_lock:
                if self.current_worker:
                    worker = self.current_worker
                    worker.cancel()
                    worker.on_progress = None
                    worker.on_track_complete = None
                    worker.on_duplicate_detected = None

                    def _cleanup_after_cancel(_stats):
                        with self._detector_cache_lock:
                            self._cached_detector = None

                    worker.on_finished = _cleanup_after_cancel
                    still_active = bool(self._worker_thread and self._worker_thread.is_alive())
                    if not still_active:
                        with self._detector_cache_lock:
                            self._cached_detector = None
                        if hasattr(worker, "stats") and isinstance(worker.stats, dict):
                            worker.stats["is_active"] = False
                    return {"success": True, "still_active": still_active}
            return {"success": False, "error": "No active download"}
        except Exception as e:
            logger.error(f"Error cancelling download: {e}")
            return {"success": False, "error": str(e)}

    def cancel_track(self, track_id: str = "", title: str = "", artist: str = "") -> Dict[str, Any]:
        try:
            if self.current_worker:
                self.current_worker.cancel_track(track_id=track_id, title=title, artist=artist)
                return {"success": True}
            return {"success": False, "error": "No active download"}
        except Exception as e:
            logger.error(f"Error cancelling track: {e}")
            return {"success": False, "error": str(e)}

    def minimize_to_tray(self) -> Dict[str, Any]:
        """Minimizes the window to the Windows Notification Area (System Tray)."""
        if self._window:
            try:
                self._window.hide()
                if self._tray_service:
                    self._tray_service.notify(
                        "BeatVault Minimized",
                        "BeatVault is running in background. Click tray icon or press media keys to control playback."
                    )
                return {"success": True}
            except Exception as e:
                logger.warning(f"Error minimizing window: {e}")
                return {"success": False, "error": str(e)}
        return {"success": False, "error": "No window reference"}

    def restore_from_tray(self) -> Dict[str, Any]:
        """Restores and shows the window from the system tray."""
        if self._window:
            try:
                self._window.show()
                self._window.restore()
                return {"success": True}
            except Exception as e:
                logger.warning(f"Error restoring window: {e}")
                return {"success": False, "error": str(e)}
        return {"success": False, "error": "No window reference"}

    def trigger_media_key(self, action: str):
        """Dispatches global media key action ('play_pause', 'next', 'prev') to the UI."""
        self._send_event_to_frontend("media_key_action", {"action": action})

    def get_status(self) -> Dict[str, Any]:
        if self.current_worker:
            lock = getattr(self.current_worker, "_stats_lock", None)
            if lock is not None:
                with lock:
                    snap = dict(self.current_worker.stats)
                    snap["active_tracks"] = [dict(t) for t in self.current_worker.stats.get("active_tracks", [])]
            else:
                snap = dict(self.current_worker.stats)
            return {"success": True, "is_active": bool(snap.get("is_active")), "stats": snap}
        return {"success": False, "is_active": False, "message": "Idle"}

    def _send_event_to_frontend(self, event_name: str, data: Any):
        """Dispatches event to Javascript inside the webview."""
        if self._window:
            try:
                json_data = json.dumps(data)
                js_code = f"window.handleBackendEvent && window.handleBackendEvent('{event_name}', {json_data});"
                self._window.evaluate_js(js_code)
            except Exception as e:
                logger.debug(f"Failed to evaluate js event {event_name}: {e}")

    def get_version_info(self) -> Dict[str, Any]:
        """Returns version and repository metadata."""
        return {"success": True, "info": get_version_info()}

    def check_for_updates(self, manual: bool = False) -> Dict[str, Any]:
        """Checks GitHub for application updates (non-blocking safe)."""
        try:
            if (
                not manual
                and isinstance(self._update_checker.last_result, dict)
                and self._update_checker.last_result.get("success")
                and (time.monotonic() - self._last_update_check_mono) < 30.0
            ):
                return self._update_checker.last_result
            res = self._update_checker.check_for_updates(manual=manual)
            self._last_update_check_mono = time.monotonic()
            return res
        except Exception as e:
            logger.error(f"Error checking for updates: {e}")
            return {
                "success": False,
                "update_available": False,
                "current_version": self.version,
                "latest_version": self.version,
                "error": str(e),
                "status_message": f"Error checking updates: {e}",
            }

    def open_release_page(self, url: Optional[str] = None) -> Dict[str, Any]:
        """Opens the GitHub release page or download URL in default browser."""
        try:
            success = open_release_page(url)
            return {"success": success}
        except Exception as e:
            logger.error(f"Error opening release page: {e}")
            return {"success": False, "error": str(e)}

    def download_update_asset(self, download_url: str, expected_sha256: Optional[str] = None) -> Dict[str, Any]:
        """Downloads the installer asset directly to user Downloads folder and verifies SHA-256 when available."""
        def progress_cb(current, total):
            pct = int((current / total) * 100) if total > 0 else 0
            self._send_event_to_frontend("update_download_progress", {
                "current": current,
                "total": total,
                "percent": pct,
            })

        resolved_sha256 = expected_sha256
        if not resolved_sha256 and isinstance(self._update_checker.last_result, dict):
            last = self._update_checker.last_result
            for asset in last.get("assets") or []:
                if isinstance(asset, dict) and asset.get("download_url") == download_url and asset.get("digest"):
                    resolved_sha256 = asset["digest"]
                    break
            if not resolved_sha256 and last.get("download_url") == download_url:
                resolved_sha256 = last.get("installer_sha256") or None

        try:
            res = download_release_asset(
                download_url,
                dest_folder=get_update_staging_dir(),
                progress_callback=progress_cb,
                expected_sha256=resolved_sha256,
            )
            if res.get("success"):
                res["install_mode"] = detect_windows_install_mode()
                self._send_event_to_frontend("update_download_complete", res)
            return res
        except Exception as e:
            return {"success": False, "error": str(e)}

    def launch_update_installer(self, file_path: str = "", close_app: bool = True) -> Dict[str, Any]:
        """Launches a verified downloaded update asset (.exe/.msi) in-place and restarts BeatVault cleanly."""
        if not file_path or not isinstance(file_path, str):
            return {"success": False, "error": "No downloaded installer path provided"}

        abs_path = os.path.realpath(file_path)
        if not os.path.isfile(abs_path):
            return {"success": False, "error": "Downloaded installer file not found"}

        ext = os.path.splitext(abs_path)[1].lower()
        if ext not in (".exe", ".msi"):
            return {"success": False, "error": "Unsupported installer file type"}

        allowed_roots = [
            os.path.realpath(get_update_staging_dir()),
            os.path.realpath(os.path.join(os.path.expanduser("~"), "Downloads")),
            os.path.realpath(tempfile.gettempdir()),
        ]
        in_allowed_dir = False
        for root in allowed_roots:
            try:
                if os.path.commonpath([root, abs_path]) == root:
                    in_allowed_dir = True
                    break
            except ValueError:
                pass
        if not in_allowed_dir:
            return {"success": False, "error": "Installer path is outside authorized download directories"}

        try:
            install_mode = detect_windows_install_mode()
            base_name_lower = os.path.basename(abs_path).lower()
            if not close_app:
                startfile_fn = getattr(os, "startfile", None)
                if callable(startfile_fn):
                    startfile_fn(abs_path)
                elif sys.platform == "win32":
                    return {"success": False, "error": "Windows shell launcher unavailable"}
                else:
                    return {"success": False, "error": "Auto-launch is supported on Windows only"}
                return {"success": True, "file_path": abs_path, "install_mode": install_mode}

            if sys.platform != "win32":
                return {"success": False, "error": "Auto-launch is supported on Windows only"}

            creation_flags = (
                getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
                | getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
                | getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            )
            current_exe = os.path.abspath(sys.executable) if getattr(sys, "frozen", False) else ""

            if (
                install_mode == "portable"
                and current_exe
                and os.path.isfile(current_exe)
                and ext == ".exe"
                and "setup" not in base_name_lower
            ):
                ps_path = os.path.join(get_update_staging_dir(), "apply_portable_update.ps1")
                ps_script = (
                    "param([int]$OldPid, [string]$SourceExe, [string]$TargetExe)\n"
                    "$ErrorActionPreference = 'Stop'\n"
                    "for ($i = 0; $i -lt 45; $i++) {\n"
                    "  if (-not (Get-Process -Id $OldPid -ErrorAction SilentlyContinue)) { break }\n"
                    "  Start-Sleep -Milliseconds 300\n"
                    "}\n"
                    "Start-Sleep -Milliseconds 350\n"
                    "$bak = \"$TargetExe.bak\"\n"
                    "try {\n"
                    "  if (Test-Path -LiteralPath $bak) { Remove-Item -LiteralPath $bak -Force -ErrorAction SilentlyContinue }\n"
                    "  Move-Item -LiteralPath $TargetExe -Destination $bak -Force\n"
                    "  Move-Item -LiteralPath $SourceExe -Destination $TargetExe -Force\n"
                    "  Remove-Item -LiteralPath $bak -Force -ErrorAction SilentlyContinue\n"
                    "} catch {\n"
                    "  if ((Test-Path -LiteralPath $bak) -and (-not (Test-Path -LiteralPath $TargetExe))) {\n"
                    "    Move-Item -LiteralPath $bak -Destination $TargetExe -Force -ErrorAction SilentlyContinue\n"
                    "  }\n"
                    "  exit 1\n"
                    "}\n"
                    "Start-Process -FilePath $TargetExe\n"
                    "Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue\n"
                )
                with open(ps_path, "w", encoding="utf-8") as pf:
                    pf.write(ps_script)
                ps_bin = shutil.which("powershell") or "powershell"
                subprocess.Popen(
                    [ps_bin, "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden", "-File", ps_path, str(os.getpid()), abs_path, current_exe],
                    creationflags=creation_flags,
                    close_fds=True,
                )
            elif "setup" in base_name_lower and ext == ".exe":
                setup_args = [
                    abs_path,
                    "/VERYSILENT",
                    "/SUPPRESSMSGBOXES",
                    "/NORESTART",
                    "/CLOSEAPPLICATIONS",
                    "/RESTARTAPPLICATIONS",
                    "/SP-",
                ]
                if current_exe:
                    exe_dir = os.path.dirname(current_exe)
                    if os.path.isfile(os.path.join(exe_dir, "unins000.exe")) or os.path.isfile(os.path.join(exe_dir, "unins001.exe")):
                        setup_args.append(f"/DIR={exe_dir}")
                subprocess.Popen(setup_args, creationflags=creation_flags, close_fds=True)
            else:
                startfile_fn = getattr(os, "startfile", None)
                if callable(startfile_fn):
                    startfile_fn(abs_path)
                else:
                    return {"success": False, "error": "Windows shell launcher unavailable"}

            def _shutdown():
                try:
                    with self._download_lock:
                        worker = self.current_worker
                        wthread = self._worker_thread
                        if worker:
                            worker.cancel()
                    if wthread and wthread.is_alive():
                        wthread.join(timeout=1.5)
                except Exception:
                    pass
                try:
                    if getattr(self, "_media_key_service", None):
                        self._media_key_service.stop()
                except Exception:
                    pass
                try:
                    if self._tray_service:
                        self._tray_service.stop()
                except Exception:
                    pass
                try:
                    if self._stream_server:
                        self._stream_server.shutdown()
                        self._stream_server.server_close()
                except Exception:
                    pass
                try:
                    if self._window:
                        self._window.destroy()
                except Exception:
                    pass
                os._exit(0)

            threading.Timer(0.45, _shutdown).start()
            return {"success": True, "file_path": abs_path, "install_mode": install_mode}
        except Exception as e:
            logger.error(f"Error launching update installer '{abs_path}': {e}")
            return {"success": False, "error": str(e)}

    def start_background_update_check(self, delay_seconds: float = 2.5):
        """Runs background check at startup; dispatches 'update_available' if newer release exists."""
        def worker():
            if delay_seconds > 0:
                time.sleep(delay_seconds)
            result = self.check_for_updates(manual=False)
            if isinstance(result, dict) and result.get("update_available"):
                logger.info(f"Update available: {result.get('latest_version')}. Sending to UI...")
                self._send_event_to_frontend("update_available", result)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        return thread

    # =========================================================================
    # High-level API Bridge Compatibility Aliases
    # =========================================================================
    def get_playlist(self, url: str) -> Dict[str, Any]:
        """Alias for load_playlist."""
        return self.load_playlist(url)

    def download_playlist(self, tracks: List[Dict[str, Any]], destination_folder: str = "", **kwargs) -> Dict[str, Any]:
        """Alias for start_download."""
        return self.start_download(tracks, destination_folder, **kwargs)

    def download_track(self, track: Dict[str, Any], destination_folder: str = "", **kwargs) -> Dict[str, Any]:
        """Alias for downloading single track."""
        return self.start_download([track], destination_folder, **kwargs)

    def open_download_folder(self, folder_path: str = "") -> Dict[str, Any]:
        """Alias for open_folder."""
        return self.open_folder(folder_path)

    def get_downloads(self) -> Dict[str, Any]:
        """Alias returning active downloads/status."""
        return self.get_status()

    def _get_stream_proxy_base_url(self) -> str:
        """Lazy-starts a local loopback HTTP Range proxy for PyWebView and browser playback."""
        with self._stream_proxy_lock:
            if self._stream_proxy_base_url and self._stream_proxy_server is not None:
                return self._stream_proxy_base_url
            parent_api = self

            class _StreamProxyServer(ThreadingHTTPServer):
                allow_reuse_address = True
                daemon_threads = True

            class _StreamProxyHandler(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"

                def log_message(self, format, *args):
                    return

                def do_OPTIONS(self):
                    self.send_response(204)
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Access-Control-Allow-Methods", "GET, HEAD, OPTIONS")
                    self.send_header("Access-Control-Allow-Headers", "Range, Content-Type")
                    self.send_header("Content-Length", "0")
                    self.end_headers()

                def do_HEAD(self):
                    parsed = urlparse(self.path)
                    if parsed.path == "/api/stream":
                        local_stream_proxy_request(self, parent_api, parsed.query, head_only=True)
                    elif parsed.path == "/api/online_stream":
                        stream_proxy_request(self, parent_api, parsed.query, head_only=True)
                    elif parsed.path == "/api/cover":
                        cover_proxy_request(self, parent_api, parsed.query, head_only=True)
                    else:
                        self.send_response(404)
                        self.send_header("Content-Length", "0")
                        self.end_headers()

                def do_GET(self):
                    parsed = urlparse(self.path)
                    if parsed.path == "/api/stream":
                        local_stream_proxy_request(self, parent_api, parsed.query, head_only=False)
                    elif parsed.path == "/api/online_stream":
                        stream_proxy_request(self, parent_api, parsed.query, head_only=False)
                    elif parsed.path == "/api/cover":
                        cover_proxy_request(self, parent_api, parsed.query, head_only=False)
                    else:
                        self.send_response(404)
                        self.send_header("Content-Length", "0")
                        self.end_headers()

            server = _StreamProxyServer(("127.0.0.1", 0), _StreamProxyHandler)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, name="BeatVaultStreamProxy", daemon=True)
            thread.start()
            self._stream_proxy_server = server
            self._stream_proxy_thread = thread
            self._stream_proxy_base_url = f"http://127.0.0.1:{port}"
            return self._stream_proxy_base_url

    def close_stream_proxy(self) -> None:
        """Shuts down the loopback online stream proxy server cleanly if running."""
        with self._stream_proxy_lock:
            server = self._stream_proxy_server
            self._stream_proxy_server = None
            self._stream_proxy_base_url = ""
        if server is not None:
            try:
                server.shutdown()
                server.server_close()
            except Exception:
                pass

    def get_proxy_base_url(self) -> Dict[str, Any]:
        """Returns the active loopback HTTP proxy base URL for covers and streaming."""
        try:
            proxy_base = self._get_stream_proxy_base_url()
            return {"success": bool(proxy_base), "proxy_base": proxy_base}
        except Exception as e:
            return {"success": False, "proxy_base": "", "error": str(e)}

    def get_local_stream_url(self, file_path: str) -> Dict[str, Any]:
        """Returns a fast HTTP Range stream URL and cover URL for a local audio file."""
        if not file_path or not isinstance(file_path, str):
            return {"success": False, "error": "File not found"}
        mime_map = {
            ".mp3": "audio/mpeg",
            ".flac": "audio/flac",
            ".wav": "audio/wav",
            ".m4a": "audio/mp4",
            ".ogg": "audio/ogg",
            ".opus": "audio/ogg",
        }
        ext = os.path.splitext(file_path)[1].lower()
        if ext not in mime_map:
            return {"success": False, "error": "Unsupported audio file extension"}
        abs_target = self._is_allowed_audio_path(file_path)
        if not abs_target or not os.path.isfile(abs_target):
            return {"success": False, "error": "File not found"}
        try:
            proxy_base = self._get_stream_proxy_base_url()
            if not proxy_base:
                return {"success": False, "error": "Loopback proxy unavailable"}
            enc = quote(abs_target)
            title, artist = self._read_audio_title_artist(abs_target)
            cover_url = f"{proxy_base}/api/cover?path={enc}&fallback=1"
            if title or artist:
                cover_url += f"&title={quote(title or '')}&artist={quote(artist or '')}"
            return {
                "success": True,
                "stream_url": f"{proxy_base}/api/stream?path={enc}",
                "mime_type": mime_map[ext],
                "cover_url": cover_url,
            }
        except Exception as e:
            return {"success": False, "error": str(e)}

    def get_online_stream_url(
        self,
        title: str = "",
        artist: str = "",
        track_id: str = "",
        url: str = "",
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """Resolves a direct progressive audio stream URL on demand and exposes it via local Range proxy."""
        try:
            res = self._stream_resolver.resolve(
                title=title,
                artist=artist,
                track_id=track_id,
                url=url,
                force_refresh=bool(force_refresh),
            )
            if res.get("success") and res.get("stream_key"):
                cdn_url = str(res.get("stream_url") or "")
                res = dict(res)
                if cdn_url.startswith(("http://", "https://")):
                    res["cdn_url"] = cdn_url
                try:
                    proxy_base = self._get_stream_proxy_base_url()
                    if proxy_base:
                        res["stream_url"] = f"{proxy_base}/api/online_stream?key={res['stream_key']}"
                except Exception as proxy_exc:
                    logger.debug(f"Loopback proxy unavailable, using direct URL: {proxy_exc}")
            return res
        except Exception as e:
            logger.error(f"Online stream resolution error: {e}")
            return {"success": False, "error": str(e)}

    # =========================================================================
    # Online Discovery, Recommendations & Persistent User Playlists
    # =========================================================================
    def _get_playlist_store(self) -> UserPlaylistStore:
        path = os.path.join(os.path.dirname(self._get_config_path()), "playlists.json")
        with self._playlist_store_lock:
            if self._playlist_store is None or self._playlist_store_path != path:
                self._playlist_store = UserPlaylistStore(path)
                self._playlist_store_path = path
            return self._playlist_store

    def discover_music(
        self,
        query: str = "",
        category: str = "trending",
        limit: int = 24,
        region: str = "us",
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """Discovers curated region charts or searches online tracks without API keys."""
        try:
            return self._discover_service.discover_music(
                query=query,
                category=category,
                limit=limit,
                region=region,
                force_refresh=bool(force_refresh),
            )
        except Exception as e:
            logger.error(f"Discovery failed: {e}")
            return {"success": False, "error": str(e)}

    def get_recommendations(
        self,
        seed_artists: Optional[List[str]] = None,
        seed_genres: Optional[List[str]] = None,
        exclude_titles: Optional[List[str]] = None,
        limit: int = 50,
        region: str = "us",
        variation: int = 0,
        avoid_artists: Optional[List[str]] = None,
        artist_profiles: Optional[List[Dict[str, Any]]] = None,
        mix_mode: str = "balanced",
    ) -> Dict[str, Any]:
        """Builds personalized taste-weighted mixes diversified across artists."""
        try:
            return self._discover_service.get_recommendations(
                seed_artists=seed_artists,
                seed_genres=seed_genres,
                exclude_titles=exclude_titles,
                limit=limit,
                region=region,
                variation=variation,
                avoid_artists=avoid_artists,
                artist_profiles=artist_profiles,
                mix_mode=mix_mode,
            )
        except Exception as e:
            logger.error(f"Recommendations failed: {e}")
            return {"success": False, "error": str(e)}

    def get_daily_mixes(
        self,
        artist_profiles: Optional[List[Dict[str, Any]]] = None,
        exclude_titles: Optional[List[str]] = None,
        avoid_artists: Optional[List[str]] = None,
        limit_per_mix: int = 50,
        region: str = "us",
        variation: int = 0,
    ) -> Dict[str, Any]:
        """Builds 3 distinct artist/vibe-clustered Daily Mixes (Daily Mix 1, 2, 3)."""
        try:
            return self._discover_service.get_daily_mixes(
                artist_profiles=artist_profiles,
                exclude_titles=exclude_titles,
                avoid_artists=avoid_artists,
                limit_per_mix=limit_per_mix,
                region=region,
                variation=variation,
            )
        except Exception as e:
            logger.error(f"Daily mixes failed: {e}")
            return {"success": False, "error": str(e)}

    def get_fresh_radar(
        self,
        seed_artists: Optional[List[str]] = None,
        seed_genres: Optional[List[str]] = None,
        exclude_titles: Optional[List[str]] = None,
        played_keys: Optional[List[str]] = None,
        vault_keys: Optional[List[str]] = None,
        avoid_artists: Optional[List[str]] = None,
        limit: int = 45,
        region: str = "us",
        variation: int = 0,
    ) -> Dict[str, Any]:
        """Builds a zero-repeat Fresh For You radar plus a dynamic 'Because You Listened To [Artist]' shelf."""
        try:
            return self._discover_service.get_fresh_radar(
                seed_artists=seed_artists,
                seed_genres=seed_genres,
                exclude_titles=exclude_titles,
                played_keys=played_keys,
                vault_keys=vault_keys,
                avoid_artists=avoid_artists,
                limit=limit,
                region=region,
                variation=variation,
            )
        except Exception as e:
            logger.error(f"Fresh radar failed: {e}")
            return {"success": False, "error": str(e)}

    def get_mood_mix(
        self,
        mood_key: str = "chill",
        seed_artists: Optional[List[str]] = None,
        seed_genres: Optional[List[str]] = None,
        exclude_titles: Optional[List[str]] = None,
        avoid_artists: Optional[List[str]] = None,
        limit: int = 50,
        region: str = "us",
        variation: int = 0,
        artist_profiles: Optional[List[Dict[str, Any]]] = None,
        mix_mode: str = "balanced",
    ) -> Dict[str, Any]:
        """Builds an instant mood-aligned playlist for Mood Capsules."""
        try:
            return self._discover_service.get_mood_mix(
                mood_key=mood_key,
                seed_artists=seed_artists,
                seed_genres=seed_genres,
                exclude_titles=exclude_titles,
                avoid_artists=avoid_artists,
                limit=limit,
                region=region,
                variation=variation,
                artist_profiles=artist_profiles,
                mix_mode=mix_mode,
            )
        except Exception as e:
            logger.error(f"Mood mix failed: {e}")
            return {"success": False, "error": str(e)}

    def get_artist_hub(
        self,
        artist_name: str = "",
        region: str = "us",
        avoid_artists: Optional[List[str]] = None,
        limit: int = 18,
    ) -> Dict[str, Any]:
        """Fetches top songs, albums, genres & similar artists for Artist Hub."""
        try:
            return self._discover_service.get_artist_hub(
                artist_name=artist_name,
                region=region,
                avoid_artists=avoid_artists,
                limit=limit,
            )
        except Exception as e:
            logger.error(f"Artist hub failed: {e}")
            return {"success": False, "error": str(e)}

    def get_home_playlists(
        self,
        seed_artists: Optional[List[str]] = None,
        seed_genres: Optional[List[str]] = None,
        avoid_artists: Optional[List[str]] = None,
        region: str = "us",
        local_tracks: Optional[List[Dict[str, Any]]] = None,
        variation: int = 0,
    ) -> Dict[str, Any]:
        """Builds Spotify-style Home Favorite Artists, Artist Mix playlists ('This Is X'), and Charts/Era playlists."""
        try:
            tracks_pool = local_tracks
            if tracks_pool is None:
                lib_res = self.get_library_tracks("")
                tracks_pool = (lib_res.get("tracks") if isinstance(lib_res, dict) else None) or []
            return self._discover_service.get_home_playlists(
                seed_artists=seed_artists,
                seed_genres=seed_genres,
                avoid_artists=avoid_artists,
                region=region,
                local_tracks=tracks_pool,
                variation=variation,
            )
        except Exception as e:
            logger.error(f"Home playlists failed: {e}")
            return {"success": False, "error": str(e), "favorite_artists": [], "artist_mixes": [], "charts_playlists": []}

    def search_lyrics(
        self,
        query: str = "",
        limit: int = 16,
        local_tracks: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Searches songs by lyric phrase across local Vault files/tags & online LRCLIB."""
        try:
            from lyrics_service import LyricsService
            tracks_pool = local_tracks
            if tracks_pool is None:
                lib_res = self.get_library_tracks("")
                tracks_pool = (lib_res.get("tracks") if isinstance(lib_res, dict) else None) or []
            return LyricsService.search_lyrics(query=query, local_tracks=tracks_pool, limit=limit)
        except Exception as e:
            logger.error(f"Lyrics search failed: {e}")
            return {"success": False, "error": str(e), "tracks": []}

    def get_time_of_day_mix(
        self,
        seed_artists: Optional[List[str]] = None,
        seed_genres: Optional[List[str]] = None,
        exclude_titles: Optional[List[str]] = None,
        limit: int = 50,
        region: str = "us",
        variation: int = 0,
        hour: Optional[int] = None,
        avoid_artists: Optional[List[str]] = None,
        artist_profiles: Optional[List[Dict[str, Any]]] = None,
        mix_mode: str = "balanced",
    ) -> Dict[str, Any]:
        """Builds a context-aware Morning, Afternoon, Evening, or Late-Night mix."""
        try:
            return self._discover_service.get_time_of_day_mix(
                seed_artists=seed_artists,
                seed_genres=seed_genres,
                exclude_titles=exclude_titles,
                limit=limit,
                region=region,
                variation=variation,
                hour=hour,
                avoid_artists=avoid_artists,
                artist_profiles=artist_profiles,
                mix_mode=mix_mode,
            )
        except Exception as e:
            logger.error(f"Time-of-day mix failed: {e}")
            return {"success": False, "error": str(e)}

    def get_song_radio(
        self,
        seed_title: str = "",
        seed_artist: str = "",
        seed_genre: str = "",
        exclude_titles: Optional[List[str]] = None,
        limit: int = 50,
        region: str = "us",
        mode: str = "song",
        avoid_artists: Optional[List[str]] = None,
        mix_mode: str = "balanced",
    ) -> Dict[str, Any]:
        """Builds a continuous Song or Artist Radio queue seeded from a track."""
        try:
            return self._discover_service.get_song_radio(
                seed_title=seed_title,
                seed_artist=seed_artist,
                seed_genre=seed_genre,
                exclude_titles=exclude_titles,
                limit=limit,
                region=region,
                mode=mode,
                avoid_artists=avoid_artists,
                mix_mode=mix_mode,
            )
        except Exception as e:
            logger.error(f"Song radio failed: {e}")
            return {"success": False, "error": str(e)}

    def generate_smart_playlist(
        self,
        prompt: str = "",
        vibe_key: str = "",
        mix_mode: str = "balanced",
        limit: int = 35,
        region: str = "us",
        seed_artists: Optional[List[str]] = None,
        seed_genres: Optional[List[str]] = None,
        artist_profiles: Optional[List[Dict[str, Any]]] = None,
        exclude_titles: Optional[List[str]] = None,
        avoid_artists: Optional[List[str]] = None,
        local_tracks: Optional[List[Dict[str, Any]]] = None,
        variation: int = 0,
    ) -> Dict[str, Any]:
        """Generates a smart cohesive playlist blending offline Vault tracks and online discovery."""
        try:
            tracks_pool = local_tracks
            if tracks_pool is None:
                lib_res = self.get_library_tracks("")
                tracks_pool = (lib_res.get("tracks") if isinstance(lib_res, dict) else None) or []
            return self._discover_service.generate_smart_playlist(
                prompt=prompt,
                vibe_key=vibe_key,
                mix_mode=mix_mode,
                limit=limit,
                region=region,
                seed_artists=seed_artists,
                seed_genres=seed_genres,
                artist_profiles=artist_profiles,
                exclude_titles=exclude_titles,
                avoid_artists=avoid_artists,
                local_tracks=tracks_pool,
                variation=variation,
            )
        except Exception as e:
            logger.error(f"Smart playlist generation failed: {e}")
            return {"success": False, "error": str(e), "tracks": []}

    def suggest_playlist_additions(
        self,
        playlist_tracks: Optional[List[Dict[str, Any]]] = None,
        playlist_name: str = "",
        limit: int = 12,
        region: str = "us",
        exclude_titles: Optional[List[str]] = None,
        avoid_artists: Optional[List[str]] = None,
        local_tracks: Optional[List[Dict[str, Any]]] = None,
        variation: int = 0,
    ) -> Dict[str, Any]:
        """Suggests companion tracks matching a playlist's centroid for 1-click Enhance."""
        try:
            tracks_pool = local_tracks
            if tracks_pool is None:
                lib_res = self.get_library_tracks("")
                tracks_pool = (lib_res.get("tracks") if isinstance(lib_res, dict) else None) or []
            return self._discover_service.suggest_playlist_additions(
                playlist_tracks=playlist_tracks,
                playlist_name=playlist_name,
                limit=limit,
                region=region,
                exclude_titles=exclude_titles,
                avoid_artists=avoid_artists,
                local_tracks=tracks_pool,
                variation=variation,
            )
        except Exception as e:
            logger.error(f"Playlist enhance suggestions failed: {e}")
            return {"success": False, "error": str(e), "tracks": []}

    def get_user_playlists(self) -> Dict[str, Any]:
        """Loads user-created custom playlists from persistent storage."""
        try:
            playlists = self._get_playlist_store().load()
            return {"success": True, "playlists": playlists, "count": len(playlists)}
        except Exception as e:
            logger.error(f"Failed to load user playlists: {e}")
            return {"success": False, "playlists": [], "error": str(e)}

    def save_user_playlists(self, playlists: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """Atomically saves user-created custom playlists to persistent storage."""
        try:
            return self._get_playlist_store().save(playlists or [])
        except Exception as e:
            logger.error(f"Failed to save user playlists: {e}")
            return {"success": False, "error": str(e)}

    def save_lyric_card_png(self, data_url: str, default_name: str = "BeatVault-Lyric-Card.png") -> Dict[str, Any]:
        """Validates a PNG lyric-card data URL and saves it via native Desktop Save dialog."""
        import base64
        raw = str(data_url or "").strip()
        prefix = "data:image/png;base64,"
        if not raw.lower().startswith(prefix):
            return {"success": False, "error": "Invalid PNG image payload"}
        b64_part = raw[len(prefix):]
        if not b64_part or len(b64_part) > 11_000_000:
            return {"success": False, "error": "PNG payload exceeds size limit"}
        try:
            png_bytes = base64.b64decode(b64_part, validate=True)
        except Exception:
            return {"success": False, "error": "Malformed PNG base64 data"}
        if not png_bytes.startswith(b"\x89PNG\r\n\x1a\n") or len(png_bytes) > 8 * 1024 * 1024:
            return {"success": False, "error": "Corrupt or oversized PNG image"}

        safe_base = re.sub(r'[\\/:*?"<>|]+', "_", os.path.basename(str(default_name or "BeatVault-Lyric-Card.png"))).strip(" .")
        if not safe_base:
            safe_base = "BeatVault-Lyric-Card"
        if not safe_base.lower().endswith(".png"):
            safe_base += ".png"

        if not self._window:
            return {"success": True, "fallback_browser_download": True, "filename": safe_base, "bytes": len(png_bytes)}

        try:
            import webview
            save_type = getattr(webview, "SAVE_DIALOG", None)
            if save_type is None and hasattr(webview, "FileDialog"):
                save_type = getattr(webview.FileDialog, "SAVE", None)
            if save_type is None:
                return {"success": True, "fallback_browser_download": True, "filename": safe_base, "bytes": len(png_bytes)}
            result = self._window.create_file_dialog(
                save_type,
                directory=self.get_default_folder(),
                save_filename=safe_base,
                file_types=("PNG Images (*.png)",),
            )
            chosen = ""
            if isinstance(result, (list, tuple)) and result:
                chosen = str(result[0] or "")
            elif isinstance(result, str):
                chosen = result
            if not chosen.strip():
                return {"success": False, "cancelled": True}
            target_path = os.path.abspath(chosen.strip())
            if not target_path.lower().endswith(".png"):
                target_path += ".png"
            parent_dir = os.path.dirname(target_path)
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".lyric_card_", suffix=".tmp", dir=parent_dir or None)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(png_bytes)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, target_path)
            except Exception:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                raise
            return {"success": True, "saved_path": target_path, "bytes": len(png_bytes)}
        except Exception as e:
            logger.error(f"save_lyric_card_png failed: {e}")
            return {"success": False, "error": str(e)}

    @staticmethod
    def _get_winforms_view(win: Any) -> Any:
        try:
            import webview.platforms.winforms as wf
            return wf.BrowserView.instances.get(getattr(win, "uid", ""))
        except Exception:
            return None

    @classmethod
    def _winforms_dispatch(cls, view: Any, fn, wait_timeout: Optional[float] = 1.5) -> bool:
        """Executes fn on the WinForms UI thread safely via BeginInvoke with bounded wait."""
        if not view:
            return False
        try:
            if hasattr(view, "IsDisposed") and view.IsDisposed:
                return False
            if not getattr(view, "InvokeRequired", False):
                fn()
                return True
            from System import Action
            if wait_timeout is not None and wait_timeout <= 0:
                view.BeginInvoke(Action(fn))
                return True
            done = threading.Event()

            def _run_on_ui():
                try:
                    fn()
                finally:
                    done.set()

            view.BeginInvoke(Action(_run_on_ui))
            return bool(done.wait(timeout=wait_timeout if wait_timeout is not None else 2.0))
        except Exception:
            return False

    @classmethod
    def _winforms_invoke(cls, view: Any, fn) -> None:
        cls._winforms_dispatch(view, fn, wait_timeout=1.5)

    def _ensure_winforms_pip_resize_guard(self, win: Any) -> None:
        """Detects native Windows Maximize clicks while in PiP and cleanly exits PiP instead of trapping/hanging."""
        view = self._get_winforms_view(win)
        if not view or getattr(view, "_bv_pip_resize_hooked", False):
            return

        def _attach():
            try:
                import System.Windows.Forms as WinForms
                if getattr(view, "_bv_pip_resize_hooked", False):
                    return
                setattr(view, "_bv_pip_resize_hooked", True)

                def _on_pip_form_resize(_sender, _args):
                    try:
                        if not bool(getattr(self, "_pip_active", False)):
                            return
                        if bool(getattr(self, "_pip_transitioning", False)):
                            return
                        if view.WindowState == WinForms.FormWindowState.Maximized:
                            prev = dict(getattr(self, "_pre_pip_geom", None) or {
                                "width": 1120,
                                "height": 780,
                                "x": 80,
                                "y": 60,
                            })
                            prev["maximized"] = True
                            self._pre_pip_geom = prev

                            def _exit_to_maximized():
                                self.toggle_pip_mode(False)
                                try:
                                    self._send_event_to_frontend("pip_state_changed", {"pip_active": False, "maximized": True})
                                except Exception:
                                    pass

                            threading.Thread(target=_exit_to_maximized, daemon=True).start()
                    except Exception:
                        pass

                view.Resize += _on_pip_form_resize
            except Exception:
                pass

        self._winforms_dispatch(view, _attach, wait_timeout=0)

    @staticmethod
    def _read_win32_window_metrics(view: Any) -> Optional[Dict[str, Any]]:
        """Reads logical window rect and monitor work area lock-free via Win32 user32 calls."""
        if not view:
            return None
        try:
            import ctypes
            from ctypes import wintypes

            class _RECT(ctypes.Structure):
                _fields_ = [
                    ("left", ctypes.c_long),
                    ("top", ctypes.c_long),
                    ("right", ctypes.c_long),
                    ("bottom", ctypes.c_long),
                ]

            class _MONITORINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", ctypes.c_ulong),
                    ("rcMonitor", _RECT),
                    ("rcWork", _RECT),
                    ("dwFlags", ctypes.c_ulong),
                ]

            hwnd_int = int(view.Handle.ToInt64())
            hwnd = ctypes.c_void_p(hwnd_int)
            user32 = ctypes.windll.user32

            scale = 1.0
            try:
                dpi = int(user32.GetDpiForWindow(hwnd))
                if dpi > 0:
                    scale = dpi / 96.0
            except Exception:
                try:
                    scale = float(getattr(view, "_scale", 1.0) or 1.0)
                except Exception:
                    scale = 1.0
            if scale <= 0:
                scale = 1.0

            rect = _RECT()
            if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                return None

            mi = _MONITORINFO()
            mi.cbSize = ctypes.sizeof(_MONITORINFO)
            hmon = user32.MonitorFromWindow(hwnd, 2)
            if hmon and user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                wa_x = int(mi.rcWork.left / scale)
                wa_y = int(mi.rcWork.top / scale)
                wa_w = max(480, int((mi.rcWork.right - mi.rcWork.left) / scale))
                wa_h = max(320, int((mi.rcWork.bottom - mi.rcWork.top) / scale))
            else:
                wa_x, wa_y, wa_w, wa_h = 0, 0, 1280, 800

            return {
                "hwnd": hwnd_int,
                "scale": scale,
                "x": int(rect.left / scale),
                "y": int(rect.top / scale),
                "width": max(1, int((rect.right - rect.left) / scale)),
                "height": max(1, int((rect.bottom - rect.top) / scale)),
                "wa": (wa_x, wa_y, wa_w, wa_h),
            }
        except Exception:
            return None

    @classmethod
    def _set_winforms_min_size(cls, win: Any, min_w: int, min_h: int) -> None:
        """Adjusts WinForms minimum window constraints cleanly when entering/exiting Desktop PiP."""
        try:
            view = cls._get_winforms_view(win)
            if not view:
                return
            from System.Drawing import Size
            scale = float(getattr(view, "_scale", 1.0) or 1.0)
            target_size = Size(int(max(240, min_w) * scale), int(max(110, min_h) * scale))
            cls._winforms_dispatch(view, lambda: setattr(view, "MinimumSize", target_size), wait_timeout=1.0)
        except Exception:
            pass

    def _get_winforms_work_area(self, win: Any) -> Tuple[int, int, int, int]:
        """Returns logical (x, y, width, height) of the active monitor working area."""
        view = self._get_winforms_view(win)
        if not view:
            return (0, 0, 1280, 800)
        m = self._read_win32_window_metrics(view)
        if m and m.get("wa"):
            return m["wa"]
        box = [0, 0, 1280, 800]

        def _read():
            try:
                import System.Windows.Forms as WinForms
                scale = float(getattr(view, "_scale", 1.0) or 1.0)
                wa = WinForms.Screen.FromControl(view).WorkingArea
                box[0] = int(wa.X / scale)
                box[1] = int(wa.Y / scale)
                box[2] = max(480, int(wa.Width / scale))
                box[3] = max(320, int(wa.Height / scale))
            except Exception:
                pass

        self._winforms_dispatch(view, _read, wait_timeout=0.8)
        return (box[0], box[1], box[2], box[3])

    def nudge_window_repaint(self) -> Dict[str, Any]:
        """Forces WinForms & Edge WebView2 to re-sync bounds and repaint after resize/restore without thrashing size."""
        win = getattr(self, "_window", None)
        view = self._get_winforms_view(win) if win else None
        if not view:
            return {"success": True, "browser_fallback": True}

        def _repaint():
            try:
                import ctypes
                view.SuspendLayout()
                wv = getattr(view, "webview", None)
                if wv is not None:
                    try:
                        wv.Dock = type(wv.Dock).Fill
                        wv.Bounds = view.ClientRectangle
                    except Exception:
                        pass
                view.ResumeLayout(True)
                view.PerformLayout()
                view.Invalidate(True)
                if wv is not None:
                    try:
                        wv.Invalidate()
                    except Exception:
                        pass
                hwnd = ctypes.c_void_p(int(view.Handle.ToInt64()))
                # RDW_INVALIDATE | RDW_ALLCHILDREN | RDW_UPDATENOW
                ctypes.windll.user32.RedrawWindow(hwnd, None, None, 0x0001 | 0x0080 | 0x0100)
            except Exception:
                pass

        self._winforms_dispatch(view, _repaint, wait_timeout=0)
        return {"success": True, "browser_fallback": False}

    def get_window_position(self) -> Dict[str, Any]:
        """Returns current logical (x, y, width, height) of Desktop window lock-free for smooth PiP dragging."""
        win = getattr(self, "_window", None)
        if not win:
            return {"success": False, "x": 0, "y": 0, "width": 0, "height": 0}
        try:
            view = self._get_winforms_view(win)
            if view:
                m = self._read_win32_window_metrics(view)
                if m:
                    return {"success": True, "x": m["x"], "y": m["y"], "width": m["width"], "height": m["height"]}
                pos = [0, 0, 400, 158]

                def _read():
                    scale = float(getattr(view, "_scale", 1.0) or 1.0)
                    pos[0] = int(view.Left / scale)
                    pos[1] = int(view.Top / scale)
                    pos[2] = int(view.Width / scale)
                    pos[3] = int(view.Height / scale)

                self._winforms_dispatch(view, _read, wait_timeout=0.6)
                return {"success": True, "x": pos[0], "y": pos[1], "width": pos[2], "height": pos[3]}
            return {
                "success": True,
                "x": int(getattr(win, "x", 0) or 0),
                "y": int(getattr(win, "y", 0) or 0),
                "width": int(getattr(win, "width", 400) or 400),
                "height": int(getattr(win, "height", 158) or 158),
            }
        except Exception as e:
            return {"success": False, "error": str(e)}

    def move_pip_window(self, target_x: Optional[int] = None, target_y: Optional[int] = None, dx: int = 0, dy: int = 0) -> Dict[str, Any]:
        """Moves the Desktop PiP mini-player smoothly on the WinForms UI thread clamped inside work area."""
        win = getattr(self, "_window", None)
        if not win:
            return {"success": True, "browser_fallback": True}
        try:
            view = self._get_winforms_view(win)
            if view and (not bool(getattr(self, "_pip_active", False)) or bool(getattr(self, "_pip_transitioning", False))):
                return {"success": False, "pip_active": bool(getattr(self, "_pip_active", False))}
            metrics = self._read_win32_window_metrics(view) if view else None
            if metrics:
                wa_x, wa_y, wa_w, wa_h = metrics["wa"]
                cur_x, cur_y = metrics["x"], metrics["y"]
                pip_w = max(320, int(metrics["width"] or 400))
                pip_h = max(120, int(metrics["height"] or 158))
                scale = float(metrics.get("scale", 1.0) or 1.0)
                hwnd_int = int(metrics["hwnd"])
            else:
                wa_x, wa_y, wa_w, wa_h = self._get_winforms_work_area(win)
                cur = self.get_window_position()
                cur_x, cur_y = int(cur.get("x", 0) or 0), int(cur.get("y", 0) or 0)
                pip_w = max(320, int(cur.get("width", 400) or 400))
                pip_h = max(120, int(cur.get("height", 158) or 158))
                scale = 1.0
                hwnd_int = 0

            nx = int(target_x) if target_x is not None else int(cur_x + int(dx or 0))
            ny = int(target_y) if target_y is not None else int(cur_y + int(dy or 0))
            min_x = wa_x - int(pip_w * 0.25)
            max_x = wa_x + wa_w - int(pip_w * 0.75)
            min_y = wa_y
            max_y = wa_y + wa_h - int(pip_h * 0.65)
            clamped_x = max(min_x, min(max_x, nx))
            clamped_y = max(min_y, min(max_y, ny))
            self._pip_pos = (clamped_x, clamped_y)
            if view:
                def _move_ui():
                    try:
                        import ctypes
                        import System.Windows.Forms as WinForms
                        if not bool(getattr(self, "_pip_active", False)) or view.WindowState != WinForms.FormWindowState.Normal:
                            return
                        ui_scale = float(getattr(view, "_scale", scale) or scale or 1.0)
                        ui_hwnd = ctypes.c_void_p(hwnd_int or int(view.Handle.ToInt64()))
                        px = int(clamped_x * ui_scale)
                        py = int(clamped_y * ui_scale)
                        # SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE
                        ctypes.windll.user32.SetWindowPos(ui_hwnd, None, px, py, 0, 0, 0x0001 | 0x0004 | 0x0010)
                    except Exception:
                        pass

                self._winforms_dispatch(view, _move_ui, wait_timeout=0)
            else:
                win.move(clamped_x, clamped_y)
            return {"success": True, "x": clamped_x, "y": clamped_y}
        except Exception as e:
            return {"success": False, "error": str(e)}

    def toggle_pip_mode(self, enable: Optional[bool] = None) -> Dict[str, Any]:
        """Toggles Always-on-Top Floating Mini-Player (PiP) geometry atomically on WinForms UI thread."""
        with self._pip_lock:
            current = bool(getattr(self, "_pip_active", False))
            target = (not current) if enable is None else bool(enable)

            win = self._window
            if not win:
                self._pip_active = target
                return {"success": True, "pip_active": target, "browser_fallback": True}

            try:
                view = self._get_winforms_view(win)
                if not view:
                    self._pip_active = target
                    # Browser / headless / unit-test mock window path
                    if target:
                        try:
                            cur_w = int(getattr(win, "width", 1120) or 1120)
                            cur_h = int(getattr(win, "height", 780) or 780)
                            cur_x = int(getattr(win, "x", 80) or 80)
                            cur_y = int(getattr(win, "y", 60) or 60)
                            if cur_w >= 540 or not getattr(self, "_pre_pip_geom", None):
                                self._pre_pip_geom = {"width": cur_w, "height": cur_h, "x": cur_x, "y": cur_y, "maximized": False}
                        except Exception:
                            if not getattr(self, "_pre_pip_geom", None):
                                self._pre_pip_geom = {"width": 1120, "height": 780, "x": 80, "y": 60, "maximized": False}
                        try:
                            win.on_top = True
                        except Exception:
                            pass
                        try:
                            win.resize(400, 158)
                        except Exception:
                            pass
                        wa_x, wa_y, wa_w, wa_h = self._get_winforms_work_area(win)
                        saved_pos = getattr(self, "_pip_pos", None)
                        if (
                            isinstance(saved_pos, (tuple, list))
                            and len(saved_pos) == 2
                            and wa_x - 80 <= int(saved_pos[0]) <= wa_x + wa_w - 220
                            and wa_y <= int(saved_pos[1]) <= wa_y + wa_h - 100
                        ):
                            pip_x, pip_y = int(saved_pos[0]), int(saved_pos[1])
                        else:
                            pip_x = wa_x + max(16, wa_w - 400 - 20)
                            pip_y = wa_y + max(16, wa_h - 158 - 20)
                        try:
                            win.move(pip_x, pip_y)
                        except Exception:
                            pass
                    else:
                        try:
                            win.on_top = False
                        except Exception:
                            pass
                        geom = getattr(self, "_pre_pip_geom", None) or {"width": 1120, "height": 780, "x": 80, "y": 60, "maximized": False}
                        try:
                            win.resize(int(geom.get("width", 1120)), int(geom.get("height", 780)))
                            if "x" in geom and "y" in geom:
                                win.move(int(geom["x"]), int(geom["y"]))
                        except Exception:
                            pass
                    return {"success": True, "pip_active": target, "browser_fallback": False}

                self._ensure_winforms_pip_resize_guard(win)
                self._pip_transitioning = True
                try:
                    def _apply_pip_ui():
                        try:
                            import ctypes
                            import System.Windows.Forms as WinForms
                            from System.Drawing import Rectangle, Size

                            scale = float(getattr(view, "_scale", 1.0) or 1.0)
                            if scale <= 0:
                                scale = 1.0
                            wa = WinForms.Screen.FromControl(view).WorkingArea
                            wa_x = int(wa.X / scale)
                            wa_y = int(wa.Y / scale)
                            wa_w = max(480, int(wa.Width / scale))
                            wa_h = max(320, int(wa.Height / scale))

                            view.SuspendLayout()
                            if target:
                                is_max = view.WindowState == WinForms.FormWindowState.Maximized
                                if not getattr(self, "_pre_pip_geom", None) or not current:
                                    if is_max:
                                        rb = view.RestoreBounds
                                        gw = max(880, int(rb.Width / scale) or 1120)
                                        gh = max(620, int(rb.Height / scale) or 780)
                                        gx = max(wa_x, int(rb.X / scale))
                                        gy = max(wa_y, int(rb.Y / scale))
                                    else:
                                        gw = max(880, int(view.Width / scale))
                                        gh = max(620, int(view.Height / scale))
                                        gx = int(view.Left / scale)
                                        gy = int(view.Top / scale)
                                    self._pre_pip_geom = {
                                        "width": gw,
                                        "height": gh,
                                        "x": gx,
                                        "y": gy,
                                        "maximized": bool(is_max),
                                    }

                                if view.WindowState != WinForms.FormWindowState.Normal:
                                    view.WindowState = WinForms.FormWindowState.Normal
                                view.MinimumSize = Size(int(340 * scale), int(128 * scale))
                                view.TopMost = True

                                saved_pos = getattr(self, "_pip_pos", None)
                                if (
                                    isinstance(saved_pos, (tuple, list))
                                    and len(saved_pos) == 2
                                    and wa_x - 80 <= int(saved_pos[0]) <= wa_x + wa_w - 220
                                    and wa_y <= int(saved_pos[1]) <= wa_y + wa_h - 100
                                ):
                                    pip_x, pip_y = int(saved_pos[0]), int(saved_pos[1])
                                else:
                                    pip_x = wa_x + max(16, wa_w - 400 - 20)
                                    pip_y = wa_y + max(16, wa_h - 158 - 20)
                                self._pip_pos = (pip_x, pip_y)
                                view.Bounds = Rectangle(
                                    int(pip_x * scale),
                                    int(pip_y * scale),
                                    int(400 * scale),
                                    int(158 * scale),
                                )
                            else:
                                geom = getattr(self, "_pre_pip_geom", None) or {
                                    "width": 1120,
                                    "height": 780,
                                    "x": 80,
                                    "y": 60,
                                    "maximized": False,
                                }
                                want_max = bool(geom.get("maximized"))
                                gw = max(880, int(geom.get("width", 1120)))
                                gh = max(620, int(geom.get("height", 780)))
                                gx = int(geom.get("x", wa_x + 40))
                                gy = int(geom.get("y", wa_y + 40))
                                gx = max(wa_x - 100, min(wa_x + wa_w - 300, gx))
                                gy = max(wa_y, min(wa_y + wa_h - 200, gy))

                                view.TopMost = False
                                if view.WindowState != WinForms.FormWindowState.Normal:
                                    view.WindowState = WinForms.FormWindowState.Normal
                                view.MinimumSize = Size(int(880 * scale), int(620 * scale))
                                view.Bounds = Rectangle(
                                    int(gx * scale),
                                    int(gy * scale),
                                    int(gw * scale),
                                    int(gh * scale),
                                )
                                if want_max:
                                    view.WindowState = WinForms.FormWindowState.Maximized

                            wv = getattr(view, "webview", None)
                            if wv is not None:
                                try:
                                    wv.Dock = type(wv.Dock).Fill
                                    wv.Bounds = view.ClientRectangle
                                except Exception:
                                    pass
                            view.ResumeLayout(True)
                            view.PerformLayout()
                            view.Invalidate(True)
                            hwnd = ctypes.c_void_p(int(view.Handle.ToInt64()))
                            ctypes.windll.user32.RedrawWindow(hwnd, None, None, 0x0001 | 0x0080 | 0x0100)
                        except Exception as inner_err:
                            logger.error(f"toggle_pip_mode UI apply error: {inner_err}")

                    ok = self._winforms_dispatch(view, _apply_pip_ui, wait_timeout=1.8)
                    if not ok:
                        return {"success": False, "pip_active": current, "error": "Window UI dispatch unavailable"}
                    self._pip_active = target
                    if not target:
                        threading.Timer(0.14, self.nudge_window_repaint).start()
                finally:
                    self._pip_transitioning = False

                return {"success": True, "pip_active": target, "browser_fallback": False}
            except Exception as e:
                logger.error(f"toggle_pip_mode failed: {e}")
                return {"success": False, "pip_active": current, "error": str(e)}


def _build_upstream_stream_headers(target_headers: Dict[str, Any], range_header: str = "") -> Dict[str, str]:
    """Filters hop-by-hop headers from yt-dlp metadata and preserves client Range requests."""
    cleaned: Dict[str, str] = {}
    skip_lower = {"range", "host", "connection", "accept-encoding", "content-length"}
    for key, val in (target_headers or {}).items():
        if not key or val is None:
            continue
        if str(key).strip().lower() in skip_lower:
            continue
        cleaned[str(key)] = str(val)
    cleaned["Accept-Encoding"] = "identity"
    if range_header:
        cleaned["Range"] = range_header
    return cleaned


def _open_upstream_with_failover(
    app_api: AppAPI,
    stream_key: str,
    target: Dict[str, Any],
    range_header: str = "",
) -> Tuple[Optional[requests.Response], Dict[str, Any]]:
    """Opens upstream audio stream across mirror/redirector candidates and refreshes once on expiry or timeout."""
    resolver = getattr(app_api, "_stream_resolver", None)
    use_session = (requests.get is _REAL_REQUESTS_GET)
    http_get = _STREAM_PROXY_SESSION.get if use_session else requests.get

    def _try_target(cur_target: Dict[str, Any]) -> Optional[requests.Response]:
        primary_url = str(cur_target.get("url") or "").strip()
        if not primary_url:
            return None
        extra = cur_target.get("fallback_urls")
        if resolver is not None and hasattr(resolver, "ordered_stream_candidates"):
            candidates = resolver.ordered_stream_candidates(primary_url, extra)
        else:
            candidates = [primary_url] + [str(u) for u in (extra or []) if u and u != primary_url]
        last_err_resp: Optional[requests.Response] = None
        for idx, cand_url in enumerate(candidates):
            upstream_hdrs = _build_upstream_stream_headers(cur_target.get("headers") or {}, range_header)
            conn_timeout = 4.0 if (idx == 0 and len(candidates) > 1) else 7.5
            resp = None
            try:
                resp = http_get(cand_url, headers=upstream_hdrs, stream=True, timeout=(conn_timeout, 15.0), allow_redirects=True)
                if resp.status_code == 416:
                    return resp
                if resp.status_code < 400:
                    final_url = str(getattr(resp, "url", "") or cand_url).strip()
                    if resolver is not None and hasattr(resolver, "promote_stream_target"):
                        if idx > 0 or (final_url and final_url != primary_url):
                            resolver.promote_stream_target(
                                stream_key,
                                final_url or cand_url,
                                failed_url=(primary_url if idx > 0 else ""),
                            )
                    return resp
                if resp.status_code in (403, 410) or resp.status_code >= 500:
                    if resolver is not None and hasattr(resolver, "mark_host_unhealthy") and idx < len(candidates) - 1:
                        resolver.mark_host_unhealthy(cand_url)
                    if last_err_resp is not None:
                        try:
                            last_err_resp.close()
                        except Exception:
                            pass
                    last_err_resp = resp
                    continue
                return resp
            except requests.exceptions.RequestException as req_exc:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
                if resolver is not None and hasattr(resolver, "mark_host_unhealthy"):
                    resolver.mark_host_unhealthy(cand_url)
                logger.debug(f"Upstream stream candidate failed ({cand_url[:64]}): {req_exc}")
                continue
        return last_err_resp

    resp = _try_target(target)
    if resp is not None and resp.status_code < 400:
        return (resp, target)
    if resp is not None and resp.status_code == 416:
        return (resp, target)
    if resp is not None:
        try:
            resp.close()
        except Exception:
            pass

    if resolver is not None:
        refreshed = resolver.get_stream_target(stream_key, force_refresh=True)
        if refreshed.get("found") and refreshed.get("url"):
            resp2 = _try_target(refreshed)
            return (resp2, refreshed)
    return (None, target)


def stream_proxy_request(handler: BaseHTTPRequestHandler, app_api: AppAPI, query_string: str, head_only: bool = False) -> None:
    """Streams resolved upstream audio through localhost HTTP with Range (206) support and auto-refresh on 403/timeout."""
    def send_error_status(code: int, content_range: str = "") -> None:
        try:
            handler.send_response(code)
            handler.send_header("Accept-Ranges", "bytes")
            if content_range:
                handler.send_header("Content-Range", content_range)
            handler.send_header("Access-Control-Allow-Origin", "*")
            handler.send_header("Access-Control-Expose-Headers", "Content-Length, Content-Range, Accept-Ranges")
            handler.send_header("Connection", "close")
            handler.send_header("Content-Length", "0")
            handler.end_headers()
        except OSError:
            pass

    qs = parse_qs(query_string or "")
    stream_key = (qs.get("key") or [""])[0].strip()
    if not stream_key:
        send_error_status(400)
        return

    target = app_api._stream_resolver.get_stream_target(stream_key, force_refresh=False)
    if not target.get("found") or not target.get("url"):
        send_error_status(404)
        return

    range_header = (handler.headers.get("Range") or "").strip()
    headers_sent = False
    resp = None
    try:
        resp, target = _open_upstream_with_failover(app_api, stream_key, target, range_header=range_header)
        if resp is None:
            send_error_status(502)
            return

        if resp.status_code >= 400:
            code = 416 if resp.status_code == 416 else 502
            send_error_status(code, content_range=resp.headers.get("Content-Range", "") if code == 416 else "")
            return

        headers_sent = True
        handler.send_response(resp.status_code)
        content_type = resp.headers.get("Content-Type") or target.get("mime") or "audio/mp4"
        handler.send_header("Content-Type", content_type)
        if resp.headers.get("Content-Length"):
            handler.send_header("Content-Length", resp.headers["Content-Length"])
        if resp.headers.get("Content-Range"):
            handler.send_header("Content-Range", resp.headers["Content-Range"])
        handler.send_header("Accept-Ranges", resp.headers.get("Accept-Ranges") or "bytes")
        handler.send_header("Cache-Control", "no-store")
        handler.send_header("Access-Control-Allow-Origin", "*")
        handler.send_header("Access-Control-Expose-Headers", "Content-Length, Content-Range, Accept-Ranges")
        handler.send_header("Connection", "close")
        handler.end_headers()

        if not head_only:
            expected_len = None
            try:
                raw_cl = resp.headers.get("Content-Length")
                content_enc = (resp.headers.get("Content-Encoding") or "").strip().lower()
                if raw_cl is not None and (not content_enc or content_enc == "identity") and resp.status_code in (200, 206):
                    expected_len = int(raw_cl)
            except (TypeError, ValueError):
                expected_len = None
            bytes_written = 0
            try:
                for chunk in resp.iter_content(chunk_size=16384):
                    if chunk:
                        handler.wfile.write(chunk)
                        handler.wfile.flush()
                        bytes_written += len(chunk)
                if expected_len is not None and expected_len > 0 and bytes_written < expected_len:
                    logger.debug(
                        f"Online stream proxy truncated ({bytes_written}/{expected_len} bytes) for {stream_key[:8]}"
                    )
            except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
                pass
    except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
        pass
    except Exception as exc:
        logger.debug(f"Online stream proxy error ({stream_key[:8]}): {exc}")
        if not headers_sent:
            send_error_status(502)
    finally:
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass


def local_stream_proxy_request(handler: BaseHTTPRequestHandler, app_api: AppAPI, query_string: str, head_only: bool = False) -> None:
    """Streams allowed local audio files with HTTP 206 Range support for fast PyWebView playback."""
    qs = parse_qs(query_string or "")
    raw_path = (qs.get("path") or qs.get("file_path") or [""])[0]
    if not raw_path or not isinstance(raw_path, str):
        handler.send_response(400)
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return

    abs_target = app_api._is_allowed_audio_path(raw_path)
    if not abs_target:
        handler.send_response(403)
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return

    mime_map = {
        ".mp3": "audio/mpeg",
        ".flac": "audio/flac",
        ".wav": "audio/wav",
        ".m4a": "audio/mp4",
        ".ogg": "audio/ogg",
        ".opus": "audio/ogg",
    }
    ext = os.path.splitext(abs_target)[1].lower()
    if ext not in mime_map or not os.path.isfile(abs_target):
        handler.send_response(404)
        handler.send_header("Content-Length", "0")
        handler.end_headers()
        return

    total_size = os.path.getsize(abs_target)
    mime_type = mime_map[ext]
    range_header = handler.headers.get("Range")

    start = 0
    end = max(0, total_size - 1)
    is_partial = False
    if range_header:
        m = re.match(r"^bytes=(\d*)-(\d*)$", range_header.strip())
        if not m or (not m.group(1) and not m.group(2)):
            handler.send_response(416)
            handler.send_header("Content-Range", f"bytes */{total_size}")
            handler.send_header("Content-Length", "0")
            handler.send_header("Connection", "close")
            handler.end_headers()
            return
        if m.group(1):
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) else max(0, total_size - 1)
        else:
            suffix_len = int(m.group(2))
            start = max(0, total_size - suffix_len)
            end = max(0, total_size - 1)
        if total_size == 0 or start >= total_size or end < start:
            handler.send_response(416)
            handler.send_header("Content-Range", f"bytes */{total_size}")
            handler.send_header("Content-Length", "0")
            handler.send_header("Connection", "close")
            handler.end_headers()
            return
        end = min(end, total_size - 1)
        is_partial = True

    length = (end - start + 1) if total_size > 0 else 0
    try:
        handler.send_response(206 if is_partial else 200)
        handler.send_header("Content-Type", mime_type)
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Content-Length", str(length))
        handler.send_header("Access-Control-Allow-Origin", "*")
        handler.send_header("Access-Control-Expose-Headers", "Content-Length, Content-Range, Accept-Ranges")
        if is_partial:
            handler.send_header("Content-Range", f"bytes {start}-{end}/{total_size}")
        handler.end_headers()
        if not head_only and length > 0:
            remaining = length
            with open(abs_target, "rb") as f:
                f.seek(start)
                while remaining > 0:
                    chunk = f.read(min(65536, remaining))
                    if not chunk:
                        break
                    handler.wfile.write(chunk)
                    remaining -= len(chunk)
    except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
        pass


def cover_proxy_request(handler: BaseHTTPRequestHandler, app_api: AppAPI, query_string: str, head_only: bool = False) -> None:
    """Serves cached/embedded audio artwork over localhost HTTP for Library and Queue cards."""
    qs = parse_qs(query_string or "")
    raw_path = (qs.get("path") or [""])[0]
    fb_raw = (qs.get("fallback") or [""])[0].strip().lower()
    allow_fallback = fb_raw in ("1", "true", "yes")
    title = (qs.get("title") or [""])[0]
    artist = (qs.get("artist") or [""])[0]
    remote_url = (qs.get("remote") or [""])[0]

    status_code, mime_type, payload = app_api.get_cover_payload(
        raw_path,
        allow_online_fallback=allow_fallback,
        title=title,
        artist=artist,
        remote_url=remote_url,
    )
    try:
        handler.send_response(status_code)
        handler.send_header("Content-Type", mime_type)
        handler.send_header("Content-Length", str(len(payload)))
        handler.send_header("Cache-Control", "private, max-age=3600" if status_code == 200 else "no-store")
        handler.send_header("Access-Control-Allow-Origin", "*")
        handler.send_header("Connection", "close")
        handler.end_headers()
        if not head_only and payload:
            handler.wfile.write(payload)
    except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
        pass


# Module-level alias
BeatVaultApi = AppAPI



