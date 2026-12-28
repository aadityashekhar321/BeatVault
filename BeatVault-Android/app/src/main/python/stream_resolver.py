"""Fast zero-download progressive audio stream resolver for BeatVault Android."""

import hashlib
import logging
import re
import threading
import time
from urllib.parse import urlparse
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests
import yt_dlp

logger = logging.getLogger("stream_resolver")

_PROGRESSIVE_AUDIO_FORMAT = (
    "bestaudio[ext=m4a][protocol^=http][protocol!=m3u8_native]/"
    "bestaudio[ext=webm][protocol^=http][protocol!=m3u8_native]/"
    "bestaudio[protocol^=http][protocol!=m3u8_native]/"
    "bestaudio/best"
)

_DIRECT_URL_HOSTS = (
    "youtube.com/",
    "youtu.be/",
    "music.youtube.com/",
    "soundcloud.com/",
    "snd.sc/",
)

_YT_VIDEO_RENDERER_RE = re.compile(
    r'"videoRenderer"\s*:\s*\{\s*"videoId"\s*:\s*"([A-Za-z0-9_-]{11})"'
)


class OnlineStreamResolver:
    """
    Resolves full-length progressive HTTPS audio streams without writing files to disk.
    Combines direct-URL fast paths, lightweight YouTube HTML videoId lookup, multi-client
    yt-dlp extraction, optional HTTP 403 Range preflight verification, TTL caching, and
    concurrent request coalescing.
    """

    def __init__(
        self,
        cache_ttl_sec: float = 1800.0,
        max_cache_entries: int = 160,
        verify_range: bool = True,
    ):
        self.cache_ttl_sec = float(cache_ttl_sec)
        self.max_cache_entries = max(16, int(max_cache_entries))
        self.verify_range = bool(verify_range)
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._targets: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._inflight: Dict[str, threading.Event] = {}
        self._session = requests.Session()
        self._session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        })

    @staticmethod
    def clean_text(raw: str) -> str:
        cleaned = re.sub(
            r"\s*[\(\[].*?feat\..*?[\)\]]",
            "",
            str(raw or ""),
            flags=re.IGNORECASE,
        )
        return re.sub(r"\s+", " ", cleaned).strip()

    @classmethod
    def is_direct_media_url(cls, raw_url: str) -> bool:
        if not raw_url or not isinstance(raw_url, str):
            return False
        try:
            parsed = urlparse(raw_url.strip())
        except Exception:
            return False
        if parsed.scheme.lower() not in ("http", "https"):
            return False
        host = (parsed.hostname or "").lower()
        allowed_roots = ("youtube.com", "youtu.be", "soundcloud.com", "snd.sc")
        return any(host == d or host.endswith(f".{d}") for d in allowed_roots)

    @classmethod
    def build_cache_key(cls, title: str, artist: str, track_id: str = "", direct_url: str = "") -> str:
        if direct_url:
            return f"url|{direct_url.strip()}"
        clean_title = cls.clean_text(title).lower()
        clean_artist = cls.clean_text(artist).lower()
        if clean_title or clean_artist:
            return f"{clean_artist}|{clean_title}"
        return f"id|{str(track_id or '').strip().lower()}"

    @staticmethod
    def is_hls_stream(url: str, protocol: str = "") -> bool:
        proto = str(protocol or "").lower()
        low_url = str(url or "").lower()
        return "m3u8" in proto or ".m3u8" in low_url

    @classmethod
    def make_stream_key(cls, cache_key: str) -> str:
        return hashlib.sha1(str(cache_key or "").encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def mime_for_ext(ext: str) -> str:
        low = str(ext or "").lower().lstrip(".")
        if low in ("m4a", "mp4", "aac"):
            return "audio/mp4"
        if low in ("webm", "opus"):
            return "audio/webm"
        if low == "ogg":
            return "audio/ogg"
        if low == "flac":
            return "audio/flac"
        return "audio/mpeg"

    @classmethod
    def pick_progressive_audio_details(cls, info: Dict[str, Any]) -> Tuple[Optional[str], str, int, Dict[str, str]]:
        """Selects the best non-HLS progressive HTTPS audio URL, extension, duration, and matched headers."""
        if not isinstance(info, dict):
            return (None, "", 0, {})

        entry = info["entries"][0] if info.get("entries") else info
        if not isinstance(entry, dict):
            return (None, "", 0, {})

        duration = int(entry.get("duration") or 0)
        entry_headers = {
            str(k): str(v)
            for k, v in (entry.get("http_headers") or {}).items()
            if k and v is not None
        }
        candidates: List[Tuple[Tuple[int, int, int, float], str, str, Dict[str, str]]] = []

        for fmt in entry.get("formats") or []:
            if not isinstance(fmt, dict):
                continue
            f_url = fmt.get("url")
            acodec = fmt.get("acodec")
            vcodec = fmt.get("vcodec")
            proto = str(fmt.get("protocol") or "")
            ext = str(fmt.get("ext") or "").lower()
            if not f_url or acodec in (None, "none"):
                continue
            if cls.is_hls_stream(f_url, proto):
                continue
            is_audio_only = 1 if vcodec in (None, "none") else 0
            ext_rank = 2 if ext == "m4a" else (1 if ext == "webm" else 0)
            is_https = 1 if str(f_url).lower().startswith("http") else 0
            bitrate = float(fmt.get("abr") or fmt.get("tbr") or 0.0)
            fmt_headers = {
                **entry_headers,
                **{str(k): str(v) for k, v in (fmt.get("http_headers") or {}).items() if k and v is not None},
            }
            candidates.append(((is_https, is_audio_only, ext_rank, bitrate), f_url, ext, fmt_headers))

        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            _, best_url, best_ext, best_headers = candidates[0]
            return (best_url, best_ext, duration, best_headers)

        top_url = entry.get("url")
        top_proto = str(entry.get("protocol") or "")
        top_ext = str(entry.get("ext") or "m4a").lower()
        if top_url and not cls.is_hls_stream(top_url, top_proto):
            return (top_url, top_ext, duration, entry_headers)

        return (None, "", duration, {})

    @classmethod
    def pick_progressive_audio(cls, info: Dict[str, Any]) -> Tuple[Optional[str], str, int]:
        """Selects the best non-HLS progressive HTTPS audio URL from extracted yt-dlp info."""
        best_url, best_ext, duration, _ = cls.pick_progressive_audio_details(info)
        return (best_url, best_ext, duration)

    def _quick_youtube_video_url(self, search_query: str) -> Optional[str]:
        try:
            resp = self._session.get(
                "https://www.youtube.com/results",
                params={"search_query": f"{search_query} audio"},
                timeout=4.5,
            )
            if resp.status_code != 200 or not resp.text:
                return None
            m = _YT_VIDEO_RENDERER_RE.search(resp.text)
            if m:
                return f"https://www.youtube.com/watch?v={m.group(1)}"
        except Exception:
            pass
        return None

    def _probe_stream_url(self, url: str, headers: Optional[Dict[str, str]] = None) -> bool:
        if not self.verify_range:
            return True
        if not str(url).startswith(("http://", "https://")):
            return True
        try:
            req_headers = {**(headers or {}), "Range": "bytes=0-0"}
            resp = self._session.get(
                url,
                headers=req_headers,
                timeout=3.5,
                stream=True,
            )
            try:
                status = resp.status_code
            finally:
                resp.close()
            if status >= 400:
                logger.debug(f"Stream probe rejected with HTTP {status}")
                return False
            return True
        except Exception:
            return True

    def _read_cache(self, cache_key: str) -> Optional[Dict[str, Any]]:
        now = time.time()
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached and (now - cached["ts"]) < self.cache_ttl_sec:
                return dict(cached["payload"])
            if cached:
                self._cache.pop(cache_key, None)
        return None

    def _write_cache(self, cache_key: str, stream_key: str, target_meta: Dict[str, Any], payload: Dict[str, Any], expected_gen: Optional[int] = None) -> None:
        with self._lock:
            cache_gen = getattr(self, "_cache_gen", None)
            if cache_gen is None:
                cache_gen = {}
                self._cache_gen = cache_gen
            if expected_gen is not None and expected_gen < cache_gen.get(cache_key, 0):
                return
            now = time.time()
            if len(self._cache) >= self.max_cache_entries:
                oldest_key = min(self._cache, key=lambda k: self._cache[k]["ts"])
                self._cache.pop(oldest_key, None)
            if len(self._targets) >= self.max_cache_entries:
                oldest_tgt = min(self._targets, key=lambda k: self._targets[k]["ts"])
                self._targets.pop(oldest_tgt, None)
            self._cache[cache_key] = {"ts": now, "payload": dict(payload)}
            self._targets[stream_key] = {**target_meta, "ts": now}

    def clear_cache(self) -> int:
        with self._lock:
            count = len(self._cache)
            self._cache.clear()
            self._targets.clear()
            return count

    def get_stream_target(self, stream_key: str, force_refresh: bool = False) -> Dict[str, Any]:
        clean_key = str(stream_key or "").strip()
        if not clean_key:
            return {"found": False}
        with self._lock:
            entry = dict(self._targets.get(clean_key) or {})
        if not entry:
            return {"found": False}

        expired = (time.time() - float(entry.get("ts") or 0.0)) >= self.cache_ttl_sec
        if not force_refresh and not expired and entry.get("url"):
            return {
                "found": True,
                "url": entry["url"],
                "headers": dict(entry.get("headers") or {}),
                "mime": entry.get("mime") or "audio/mp4",
            }

        res = self.resolve(
            title=entry.get("title", ""),
            artist=entry.get("artist", ""),
            track_id=entry.get("track_id", ""),
            url=entry.get("direct_url", ""),
            force_refresh=True,
        )
        if not res.get("success"):
            return {"found": False}
        with self._lock:
            refreshed = dict(self._targets.get(clean_key) or {})
        if not refreshed.get("url"):
            return {"found": False}
        return {
            "found": True,
            "url": refreshed["url"],
            "headers": dict(refreshed.get("headers") or {}),
            "mime": refreshed.get("mime") or "audio/mp4",
        }

    def resolve(
        self,
        title: str = "",
        artist: str = "",
        track_id: str = "",
        url: str = "",
        ydl_factory: Optional[Callable[[Dict[str, Any]], Any]] = None,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        direct_url = url.strip() if self.is_direct_media_url(url) else ""
        clean_title = self.clean_text(title)
        clean_artist = self.clean_text(artist)

        if not direct_url and not clean_title and not clean_artist:
            return {"success": False, "error": "Missing track title or media URL"}

        cache_key = self.build_cache_key(clean_title, clean_artist, track_id, direct_url)
        stream_key = self.make_stream_key(cache_key)
        req_gen = 0
        if force_refresh:
            with self._lock:
                self._cache.pop(cache_key, None)
                cache_gen = getattr(self, "_cache_gen", None)
                if cache_gen is None:
                    cache_gen = {}
                    self._cache_gen = cache_gen
                req_gen = cache_gen.get(cache_key, 0) + 1
                cache_gen[cache_key] = req_gen
        else:
            hit = self._read_cache(cache_key)
            if hit:
                return {**hit, "cached": True}

        wait_event: Optional[threading.Event] = None
        own_event: Optional[threading.Event] = None
        for _attempt in range(2):
            wait_event = None
            own_event = None
            with self._lock:
                cache_gen = getattr(self, "_cache_gen", None)
                if cache_gen is None:
                    cache_gen = {}
                    self._cache_gen = cache_gen
                if not force_refresh:
                    cached_again = self._cache.get(cache_key)
                    if cached_again and (time.time() - cached_again["ts"]) < self.cache_ttl_sec:
                        return {**cached_again["payload"], "cached": True}
                    req_gen = max(req_gen, cache_gen.get(cache_key, 0))
                if not force_refresh and cache_key in self._inflight:
                    wait_event = self._inflight[cache_key]
                else:
                    own_event = threading.Event()
                    self._inflight[cache_key] = own_event
                    break

            if wait_event is not None:
                wait_event.wait(timeout=20.0)
                after_wait = self._read_cache(cache_key)
                if after_wait:
                    return {**after_wait, "cached": True}

        if own_event is None:
            with self._lock:
                own_event = threading.Event()
                if cache_key not in self._inflight:
                    self._inflight[cache_key] = own_event

        try:
            payload, target_meta = self._resolve_uncached(
                clean_title=clean_title,
                clean_artist=clean_artist,
                track_id=track_id,
                direct_url=direct_url,
                cache_key=cache_key,
                stream_key=stream_key,
                ydl_factory=ydl_factory or yt_dlp.YoutubeDL,
            )
            if payload.get("success"):
                self._write_cache(cache_key, stream_key, target_meta, payload, expected_gen=req_gen)
                return {**payload, "cached": False}
            return payload
        finally:
            if own_event is not None:
                with self._lock:
                    if self._inflight.get(cache_key) is own_event:
                        self._inflight.pop(cache_key, None)
                own_event.set()

    def _build_attempts(self, clean_title: str, clean_artist: str, direct_url: str) -> List[Tuple[str, Dict[str, Any]]]:
        attempts: List[Tuple[str, Dict[str, Any]]] = []
        skip_args = ["dash", "hls", "translated_subs"]
        if direct_url:
            attempts.append((direct_url, {"extractor_args": {"youtube": {"player_client": ["android_sdkless"], "skip": skip_args}}}))
            attempts.append((direct_url, {"extractor_args": {"youtube": {"player_client": ["visionos"], "skip": skip_args}}}))
            attempts.append((direct_url, {"extractor_args": {"youtube": {"skip": skip_args}}}))

        search_query = f"{clean_artist} - {clean_title}" if (clean_artist and clean_title) else (clean_title or clean_artist)
        if search_query:
            quick_url = self._quick_youtube_video_url(search_query)
            if quick_url and quick_url != direct_url:
                attempts.append((quick_url, {"extractor_args": {"youtube": {"player_client": ["android_sdkless"], "skip": skip_args}}}))
                attempts.append((quick_url, {"extractor_args": {"youtube": {"player_client": ["visionos"], "skip": skip_args}}}))
            yt_q = f"ytsearch1:{search_query} audio"
            if not quick_url:
                attempts.append((yt_q, {"extractor_args": {"youtube": {"player_client": ["android_sdkless"], "skip": skip_args}}}))
                attempts.append((yt_q, {"extractor_args": {"youtube": {"player_client": ["visionos"], "skip": skip_args}}}))
            attempts.append((yt_q, {"extractor_args": {"youtube": {"skip": skip_args}}}))
        return attempts

    def _resolve_uncached(
        self,
        clean_title: str,
        clean_artist: str,
        track_id: str,
        direct_url: str,
        cache_key: str,
        stream_key: str,
        ydl_factory: Callable[[Dict[str, Any]], Any],
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        last_error = "Could not extract a playable progressive audio stream"
        attempts = self._build_attempts(clean_title, clean_artist, direct_url)
        base_opts: Dict[str, Any] = {
            "format": _PROGRESSIVE_AUDIO_FORMAT,
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "extract_flat": False,
            "retries": 0,
            "extractor_retries": 0,
            "socket_timeout": 5,
            "cachedir": False,
        }

        for target, extra_opts in attempts:
            opts = {**base_opts, **extra_opts}
            try:
                with ydl_factory(opts) as ydl:
                    info = ydl.extract_info(target, download=False)
                stream_url, ext, duration, http_headers = self.pick_progressive_audio_details(info)
                if not stream_url:
                    continue
                if not self._probe_stream_url(stream_url, http_headers):
                    last_error = "Resolved stream returned HTTP 403/410; fallback exhausted"
                    continue
                dur_fmt = f"{duration // 60}:{duration % 60:02d}" if duration > 0 else ""
                mime = self.mime_for_ext(ext or "m4a")
                payload = {
                    "success": True,
                    "stream_url": stream_url,
                    "stream_key": stream_key,
                    "mime": mime,
                    "ext": ext or "m4a",
                    "duration": duration,
                    "duration_formatted": dur_fmt,
                }
                target_meta = {
                    "url": stream_url,
                    "headers": http_headers,
                    "mime": mime,
                    "title": clean_title,
                    "artist": clean_artist,
                    "track_id": track_id,
                    "direct_url": direct_url,
                    "cache_key": cache_key,
                }
                return (payload, target_meta)
            except Exception as exc:
                last_error = str(exc)
                logger.debug(f"Stream attempt failed ({target[:40]}): {exc}")

        return ({"success": False, "error": last_error}, {})
