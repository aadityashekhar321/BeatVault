"""
Live progressive audio stream resolution and token store for BeatVault.

Allows full-song playback of un-downloaded tracks without saving temporary
audio files into the user's Music vault.
"""

import logging
import re
import secrets
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import yt_dlp

logger = logging.getLogger("stream_service")

PROGRESSIVE_AUDIO_FORMAT = (
    "bestaudio[protocol^=http][protocol!*=m3u8][ext=m4a]/"
    "bestaudio[protocol^=http][protocol!*=m3u8]/"
    "bestaudio[ext=m4a]/bestaudio/best"
)

EXT_MIME_MAP = {
    "m4a": "audio/mp4",
    "mp4": "audio/mp4",
    "mp3": "audio/mpeg",
    "webm": "audio/webm",
    "weba": "audio/webm",
    "ogg": "audio/ogg",
    "opus": "audio/ogg",
    "aac": "audio/aac",
    "wav": "audio/wav",
}

UNWANTED_MATCH_TAGS = ("live", "concert", "slowed", "reverb", "8d", "reaction")

SAFE_FORWARD_HEADERS = (
    "User-Agent",
    "Referer",
    "Origin",
    "Cookie",
    "Accept",
    "Accept-Language",
)


def _normalize_text(val: Any) -> str:
    return re.sub(r"\s+", " ", str(val or "").strip())


def _is_progressive_http_url(url: str, require_https: bool = False) -> bool:
    if not url or not isinstance(url, str):
        return False
    low = url.strip().lower()
    if require_https:
        if not low.startswith("https://"):
            return False
    elif not (low.startswith("https://") or low.startswith("http://")):
        return False
    if ".m3u8" in low or "manifest/hls" in low or ("dash" in low and "mime=application" in low):
        return False
    return True


def _sanitize_upstream_headers(raw_headers: Any) -> Dict[str, str]:
    clean: Dict[str, str] = {}
    if isinstance(raw_headers, dict):
        lower_lookup = {str(k).lower(): str(v) for k, v in raw_headers.items() if k and v is not None}
        for hdr in SAFE_FORWARD_HEADERS:
            val = lower_lookup.get(hdr.lower())
            if val:
                clean[hdr] = val
    if "User-Agent" not in clean:
        clean["User-Agent"] = (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        )
    # Never request gzip compression so Range byte offsets remain exact 1:1.
    clean["Accept-Encoding"] = "identity"
    return clean


def _format_score(fmt: Dict[str, Any], require_https: bool = False) -> Tuple[int, float]:
    url = str(fmt.get("url") or "")
    proto = str(fmt.get("protocol") or "").lower()
    if not _is_progressive_http_url(url, require_https=require_https):
        return (-1, -1.0)
    if "m3u8" in proto or "dash" in proto:
        return (-1, -1.0)

    vcodec = str(fmt.get("vcodec") or "").lower()
    acodec = str(fmt.get("acodec") or "").lower()
    ext = str(fmt.get("ext") or "").lower()
    if acodec == "none":
        return (-1, -1.0)

    is_audio_only = vcodec in ("", "none")
    ext_bonus = 0
    if ext == "m4a":
        ext_bonus = 40
    elif ext in ("webm", "opus", "ogg"):
        ext_bonus = 25
    elif ext == "mp3":
        ext_bonus = 35
    elif ext == "mp4":
        ext_bonus = 10

    abr = float(fmt.get("abr") or fmt.get("tbr") or 0.0)
    tier = 200 if is_audio_only else 50
    return (tier + ext_bonus, abr)


def pick_progressive_audio_stream(
    info: Dict[str, Any],
    require_https: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    Selects the best progressive HTTP(S) full-audio stream from a yt-dlp extract_info dict.
    """
    if not isinstance(info, dict):
        return None
    if isinstance(info.get("entries"), list):
        entries = [e for e in info["entries"] if isinstance(e, dict)]
        if not entries:
            return None
        info = entries[0]

    best_fmt: Optional[Dict[str, Any]] = None
    best_rank: Tuple[int, float] = (-1, -1.0)

    for fmt in info.get("formats") or []:
        if not isinstance(fmt, dict):
            continue
        rank = _format_score(fmt, require_https=require_https)
        if rank > best_rank:
            best_rank = rank
            best_fmt = fmt

    if best_fmt is None:
        direct_url = str(info.get("url") or "")
        direct_proto = str(info.get("protocol") or "").lower()
        if (
            "m3u8" not in direct_proto
            and "dash" not in direct_proto
            and _is_progressive_http_url(direct_url, require_https=require_https)
        ):
            best_fmt = info
        else:
            return None

    stream_url = str(best_fmt.get("url") or "")
    if not _is_progressive_http_url(stream_url, require_https=require_https):
        return None

    ext = str(best_fmt.get("ext") or info.get("ext") or "m4a").lower()
    mime_type = EXT_MIME_MAP.get(ext, "audio/mp4")
    merged_headers = dict(info.get("http_headers") or {})
    if isinstance(best_fmt.get("http_headers"), dict):
        merged_headers.update(best_fmt["http_headers"])

    duration_sec = int(round(float(info.get("duration") or 0) or 0))
    return {
        "url": stream_url,
        "mime_type": mime_type,
        "ext": ext,
        "http_headers": _sanitize_upstream_headers(merged_headers),
        "duration_sec": duration_sec,
        "matched_title": _normalize_text(info.get("title")),
        "source_webpage": str(info.get("webpage_url") or ""),
    }


def _track_duration_sec(track: Dict[str, Any]) -> float:
    dur_ms = float(track.get("duration_ms") or 0)
    if dur_ms > 0:
        return dur_ms / 1000.0
    return float(track.get("duration_sec") or 0)


def build_stream_candidates(track: Dict[str, Any]) -> List[str]:
    """
    Returns prioritized source URLs or ytsearch queries matching track duration.
    """
    direct = (
        track.get("direct_source_url")
        or track.get("youtube_url")
        or track.get("source_url")
        or ""
    ).strip()
    if direct:
        return [direct]

    title = _normalize_text(track.get("title"))
    artist = _normalize_text(track.get("artist"))
    target_duration = _track_duration_sec(track)
    base_query = f"{artist} - {title}".strip(" -")
    if not base_query:
        return []

    fallback_query = f"ytsearch1:{base_query} audio".strip()
    topic_query = f"ytsearch1:{base_query} topic audio".strip()
    defaults = [fallback_query, topic_query]
    if target_duration < 15:
        return defaults

    candidates: List[str] = []
    search_query = f"ytsearch5:{base_query} audio".strip()
    try:
        ydl_opts = {
            "extract_flat": True,
            "no_check_formats": True,
            "cachedir": False,
            "socket_timeout": 12,
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
        }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(search_query, download=False)
            entries = (info or {}).get("entries") or []
            title_lower = title.lower()
            active_filter = [w for w in UNWANTED_MATCH_TAGS if w not in title_lower]
            scored: List[Tuple[float, str]] = []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                cand_title = str(entry.get("title") or "").lower()
                if any(w in cand_title for w in active_filter):
                    continue
                cand_url = entry.get("url") or (
                    f"https://www.youtube.com/watch?v={entry['id']}" if entry.get("id") else None
                )
                cand_dur = float(entry.get("duration") or 0)
                if cand_url and cand_dur > 0:
                    diff = abs(cand_dur - target_duration)
                    if diff <= 12:
                        scored.append((diff, cand_url))
            scored.sort(key=lambda item: item[0])
            for _, u in scored:
                if u not in candidates:
                    candidates.append(u)
    except Exception as e:
        logger.debug(f"Candidate search note: {e}")

    for q in defaults:
        if q not in candidates:
            candidates.append(q)
    return candidates[:3]


class StreamTokenStore:
    """Thread-safe bounded TTL store mapping opaque stream tokens to resolved upstream URLs."""

    def __init__(self, ttl_sec: float = 5400.0, max_entries: int = 64):
        self._ttl_sec = ttl_sec
        self._max_entries = max(4, int(max_entries))
        self._lock = threading.Lock()
        self._by_token: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
        self._by_track_key: Dict[str, str] = {}

    def _prune_locked(self, now: float) -> None:
        expired = [
            tok for tok, item in self._by_token.items()
            if (now - item["created_at"]) > self._ttl_sec
        ]
        for tok in expired:
            item = self._by_token.pop(tok, None)
            if item and self._by_track_key.get(item["track_key"]) == tok:
                self._by_track_key.pop(item["track_key"], None)

        while len(self._by_token) > self._max_entries:
            oldest_tok, oldest_item = self._by_token.popitem(last=False)
            if oldest_item and self._by_track_key.get(oldest_item["track_key"]) == oldest_tok:
                self._by_track_key.pop(oldest_item["track_key"], None)

    def get_by_track_key(self, track_key: str) -> Optional[Dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            tok = self._by_track_key.get(track_key)
            if not tok:
                return None
            entry = self._by_token.get(tok)
            if not entry:
                self._by_track_key.pop(track_key, None)
                return None
            self._by_token.move_to_end(tok)
            return dict(entry)

    def get_by_token(self, token: str) -> Optional[Dict[str, Any]]:
        if not token or not isinstance(token, str):
            return None
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            entry = self._by_token.get(token.strip())
            if not entry:
                return None
            self._by_token.move_to_end(token.strip())
            return dict(entry)

    def put(self, track_key: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        now = time.monotonic()
        token = secrets.token_urlsafe(18)
        entry = {
            **payload,
            "token": token,
            "track_key": track_key,
            "created_at": now,
        }
        with self._lock:
            prev_tok = self._by_track_key.get(track_key)
            if prev_tok:
                self._by_token.pop(prev_tok, None)
            self._by_token[token] = entry
            self._by_track_key[track_key] = token
            self._prune_locked(now)
        return dict(entry)


class StreamResolver:
    """Resolves any track metadata dict into a cached opaque token backed by full progressive audio."""

    def __init__(self, require_https: bool = False, ttl_sec: float = 5400.0):
        self.require_https = bool(require_https)
        self.store = StreamTokenStore(ttl_sec=ttl_sec)

    @staticmethod
    def track_cache_key(track: Dict[str, Any]) -> str:
        direct = _normalize_text(
            track.get("direct_source_url") or track.get("youtube_url") or track.get("source_url")
        )
        if direct:
            return f"url:{direct.lower()}"
        tid = _normalize_text(track.get("id"))
        title = _normalize_text(track.get("title")).lower()
        artist = _normalize_text(track.get("artist")).lower()
        dur = int(round(_track_duration_sec(track)))
        if tid and title:
            return f"id:{tid}:{title}:{artist}:{dur}"
        return f"meta:{title}:{artist}:{dur}"

    def resolve_track(self, track: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(track, dict):
            return {"success": False, "error": "Track metadata must be an object"}

        title = _normalize_text(track.get("title"))
        artist = _normalize_text(track.get("artist"))
        direct = _normalize_text(
            track.get("direct_source_url") or track.get("youtube_url") or track.get("source_url")
        )
        if not title and not direct:
            return {"success": False, "error": "Track title or source URL is required"}

        track_key = self.track_cache_key(track)
        cached = self.store.get_by_track_key(track_key)
        if cached:
            return {
                "success": True,
                "token": cached["token"],
                "mime_type": cached["mime_type"],
                "ext": cached["ext"],
                "duration_sec": cached["duration_sec"],
                "matched_title": cached.get("matched_title") or title,
                "quality": "Full Stream",
                "cached": True,
            }

        candidates = build_stream_candidates(track)
        if not candidates:
            return {"success": False, "error": "Could not build stream search query"}

        profile_variants: List[Dict[str, Any]] = [
            {},
            {
                "extractor_args": {"youtube": {"player_client": ["visionos", "web_safari", "tv"]}},
            },
        ]

        last_err = "No progressive audio stream returned"
        for src in candidates:
            for extra_opts in profile_variants:
                ydl_opts: Dict[str, Any] = {
                    "format": PROGRESSIVE_AUDIO_FORMAT,
                    "quiet": True,
                    "no_warnings": True,
                    "noplaylist": True,
                    "cachedir": False,
                    "socket_timeout": 15,
                    "retries": 1,
                }
                ydl_opts.update(extra_opts)
                try:
                    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                        info = ydl.extract_info(src, download=False)
                    picked = pick_progressive_audio_stream(info, require_https=self.require_https)
                    if picked:
                        stored = self.store.put(track_key, picked)
                        return {
                            "success": True,
                            "token": stored["token"],
                            "mime_type": stored["mime_type"],
                            "ext": stored["ext"],
                            "duration_sec": stored["duration_sec"],
                            "matched_title": stored.get("matched_title") or title,
                            "quality": "Full Stream",
                            "cached": False,
                        }
                except Exception as exc:
                    last_err = str(exc)
                    logger.debug(f"Stream extract attempt failed for '{src}': {exc}")

        return {"success": False, "error": f"Unable to resolve full stream: {last_err}"}

    def get_target(self, token: str) -> Optional[Dict[str, Any]]:
        entry = self.store.get_by_token(token)
        if not entry:
            return None
        parsed = urlparse(str(entry.get("url") or ""))
        if self.require_https and parsed.scheme.lower() != "https":
            return None
        if parsed.scheme.lower() not in ("http", "https"):
            return None
        return entry
