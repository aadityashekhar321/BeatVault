"""Fast zero-download progressive audio stream resolver for BeatVault Android."""

import hashlib
import logging
import re
import socket
import threading
import time
from urllib.parse import parse_qs, urlparse, urlunparse
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter
import yt_dlp

try:
    from urllib3.connection import HTTPSConnection as _Urllib3HTTPSConnection
    from urllib3.connectionpool import HTTPSConnectionPool as _Urllib3HTTPSConnectionPool
    from urllib3.exceptions import (
        ConnectTimeoutError as _Urllib3ConnectTimeoutError,
        NameResolutionError as _Urllib3NameResolutionError,
        NewConnectionError as _Urllib3NewConnectionError,
    )
except Exception:  # pragma: no cover - defensive import fallback
    _Urllib3HTTPSConnection = None
    _Urllib3HTTPSConnectionPool = None
    _Urllib3ConnectTimeoutError = None
    _Urllib3NameResolutionError = None
    _Urllib3NewConnectionError = None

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


def _happy_eyeballs_create_connection(
    address: Tuple[str, int],
    timeout: Any = socket._GLOBAL_DEFAULT_TIMEOUT,
    source_address: Optional[Tuple[str, int]] = None,
    socket_options: Any = None,
) -> socket.socket:
    """Connects with RFC-8305 staggered dual-stack racing so stalled anycast IPs do not stall playback."""
    host, port = address
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    if not infos:
        raise OSError("getaddrinfo returns an empty list")

    v6 = [item for item in infos if item[0] == socket.AF_INET6]
    v4 = [item for item in infos if item[0] == socket.AF_INET]
    ordered = []
    for idx in range(max(len(v6), len(v4))):
        if idx < len(v6):
            ordered.append(v6[idx])
        if idx < len(v4):
            ordered.append(v4[idx])
    for item in infos:
        if item not in ordered:
            ordered.append(item)
    candidates = ordered[:6]

    eff_timeout = 8.0 if timeout is socket._GLOBAL_DEFAULT_TIMEOUT or timeout is None else max(0.5, float(timeout))
    if len(candidates) == 1 or source_address is not None:
        fam, stype, proto, _, sa = candidates[0]
        sock = socket.socket(fam, stype, proto)
        try:
            if socket_options:
                for opt in socket_options:
                    sock.setsockopt(*opt)
            if source_address:
                sock.bind(source_address)
            sock.settimeout(eff_timeout)
            sock.connect(sa)
            return sock
        except Exception:
            try:
                sock.close()
            except Exception:
                pass
            raise

    winner: Dict[str, Any] = {"sock": None, "err": None}
    lock = threading.Lock()
    done = threading.Event()
    pending = {"n": len(candidates)}

    def _try_candidate(info: Tuple[Any, ...], delay_sec: float) -> None:
        if delay_sec > 0.0 and done.wait(delay_sec):
            with lock:
                pending["n"] -= 1
                if pending["n"] == 0:
                    done.set()
            return
        if done.is_set():
            with lock:
                pending["n"] -= 1
                if pending["n"] == 0:
                    done.set()
            return
        fam, stype, proto, _, sa = info
        sock = None
        try:
            sock = socket.socket(fam, stype, proto)
            if socket_options:
                for opt in socket_options:
                    sock.setsockopt(*opt)
            sock.settimeout(eff_timeout)
            sock.connect(sa)
            with lock:
                if winner["sock"] is None and not done.is_set():
                    winner["sock"] = sock
                    done.set()
                    sock = None
        except Exception as exc:
            with lock:
                if winner["err"] is None:
                    winner["err"] = exc
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass
            with lock:
                pending["n"] -= 1
                if pending["n"] == 0:
                    done.set()

    for idx, info in enumerate(candidates):
        threading.Thread(
            target=_try_candidate,
            args=(info, idx * 0.12),
            name="BVHappyEyeballs",
            daemon=True,
        ).start()

    done.wait(eff_timeout + 0.5)
    if winner["sock"] is not None:
        return winner["sock"]
    raise winner["err"] or TimeoutError(f"Timed out connecting to {host}:{port}")


if _Urllib3HTTPSConnection is not None and _Urllib3HTTPSConnectionPool is not None:
    class _FastHTTPSConnection(_Urllib3HTTPSConnection):
        def _new_conn(self) -> socket.socket:
            try:
                return _happy_eyeballs_create_connection(
                    (self._dns_host, self.port),
                    self.timeout,
                    source_address=self.source_address,
                    socket_options=self.socket_options,
                )
            except socket.gaierror as exc:
                raise _Urllib3NameResolutionError(self.host, self, exc) from exc
            except TimeoutError as exc:
                raise _Urllib3ConnectTimeoutError(
                    self,
                    f"Connection to {self.host} timed out. (connect timeout={self.timeout})",
                ) from exc
            except OSError as exc:
                raise _Urllib3NewConnectionError(
                    self, f"Failed to establish a new connection: {exc}"
                ) from exc


    class _FastHTTPSConnectionPool(_Urllib3HTTPSConnectionPool):
        ConnectionCls = _FastHTTPSConnection


    class _FastHTTPAdapter(HTTPAdapter):
        def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
            super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)
            if hasattr(self.poolmanager, "pool_classes_by_scheme"):
                self.poolmanager.pool_classes_by_scheme = {
                    **self.poolmanager.pool_classes_by_scheme,
                    "https": _FastHTTPSConnectionPool,
                }
else:  # pragma: no cover - defensive fallback
    _FastHTTPSConnectionPool = None
    _FastHTTPAdapter = None


def create_fast_http_session(pool_connections: int = 16, pool_maxsize: int = 16) -> requests.Session:
    """Creates a requests.Session equipped with fast dual-stack Happy-Eyeballs HTTPS dialing."""
    session = requests.Session()
    if _FastHTTPAdapter is not None:
        try:
            session.mount("https://", _FastHTTPAdapter(pool_connections=pool_connections, pool_maxsize=pool_maxsize))
        except Exception:
            pass
    return session


def _attach_fast_https_to_ydl(ydl: Any) -> None:
    """Attaches Happy-Eyeballs HTTPS dialing to a YoutubeDL instance's internal Requests session."""
    if _FastHTTPSConnectionPool is None or ydl is None:
        return
    try:
        rd = getattr(ydl, "_request_director", None)
        handlers = getattr(rd, "handlers", None) if rd is not None else None
        rh = handlers.get("Requests") if isinstance(handlers, dict) else None
        orig_create = getattr(rh, "_create_instance", None) if rh is not None else None
        if not callable(orig_create) or getattr(orig_create, "_bv_he_wrapped", False):
            return

        def _fast_create_instance(*args: Any, **kwargs: Any) -> Any:
            sess = orig_create(*args, **kwargs)
            try:
                adapter = sess.adapters.get("https://") if hasattr(sess, "adapters") else None
                pm = getattr(adapter, "poolmanager", None) if adapter is not None else None
                if pm is not None and hasattr(pm, "pool_classes_by_scheme"):
                    pm.pool_classes_by_scheme = {
                        **pm.pool_classes_by_scheme,
                        "https": _FastHTTPSConnectionPool,
                    }
            except Exception:
                pass
            return sess

        _fast_create_instance._bv_he_wrapped = True
        rh._create_instance = _fast_create_instance
    except Exception:
        pass


class OnlineStreamResolver:
    """
    Resolves full-length progressive HTTPS audio streams without writing files to disk.
    Combines direct-URL fast paths, lightweight YouTube HTML videoId lookup, multi-client
    yt-dlp extraction, HTTP Range preflight verification, CDN mirror/redirector fallback,
    TTL caching, and concurrent request coalescing.
    """

    def __init__(
        self,
        cache_ttl_sec: float = 1800.0,
        max_cache_entries: int = 160,
        verify_range: bool = True,
        probe_on_refresh: bool = True,
    ):
        self.cache_ttl_sec = float(cache_ttl_sec)
        self.max_cache_entries = max(16, int(max_cache_entries))
        self.verify_range = bool(verify_range)
        self.probe_on_refresh = bool(probe_on_refresh)
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._targets: Dict[str, Dict[str, Any]] = {}
        self._video_cache: Dict[str, Tuple[float, str]] = {}
        self._dead_hosts: Dict[str, float] = {}
        self._probe_resolved_urls: Dict[str, str] = {}
        self._lock = threading.Lock()
        self._inflight: Dict[str, threading.Event] = {}
        self._session = create_fast_http_session()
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

    @classmethod
    def build_fallback_urls(cls, url: str) -> List[str]:
        """Builds backup CDN URLs (global redirector with cmo=pf=1 and mn mirror nodes) for googlevideo URLs."""
        clean = str(url or "").strip()
        if not clean:
            return []
        candidates: List[str] = [clean]
        try:
            parsed = urlparse(clean)
        except Exception:
            return candidates
        host = (parsed.hostname or "").lower()
        if parsed.scheme.lower() not in ("http", "https") or not (
            host == "googlevideo.com" or host.endswith(".googlevideo.com")
        ):
            return candidates
        if "/videoplayback" not in (parsed.path or "") or not parsed.query:
            return candidates

        qs = parse_qs(parsed.query, keep_blank_values=True)
        q_pf = parsed.query if "cmo=pf=1" in parsed.query else f"{parsed.query}&cmo=pf=1"
        if host != "redirector.googlevideo.com":
            redir_pf = urlunparse(("https", "redirector.googlevideo.com", parsed.path, "", q_pf, ""))
            if redir_pf not in candidates:
                candidates.append(redir_pf)

        mn_raw = (qs.get("mn") or [""])[0]
        mn_nodes = [m.strip() for m in mn_raw.split(",") if m.strip()]
        for node in mn_nodes[1:]:
            for prefix in ("rr1---", "rr2---"):
                mirror_host = f"{prefix}{node}.googlevideo.com"
                if mirror_host == host:
                    continue
                mirror_url = urlunparse(("https", mirror_host, parsed.path, "", q_pf, ""))
                if mirror_url not in candidates:
                    candidates.append(mirror_url)
                if len(candidates) >= 5:
                    return candidates
        return candidates

    @staticmethod
    def _extract_ggc_cluster(host: str) -> str:
        m = re.match(r"^rr\d+---(sn-[a-z0-9]+)-[a-z0-9]+\.googlevideo\.com$", host or "")
        return m.group(1) if m else ""

    def mark_host_unhealthy(self, url: str) -> None:
        try:
            host = (urlparse(str(url or "").strip()).hostname or "").lower()
        except Exception:
            host = ""
        if not host or host in ("127.0.0.1", "localhost", "::1", "redirector.googlevideo.com"):
            return
        now = time.time()
        cluster = self._extract_ggc_cluster(host)
        with self._lock:
            self._dead_hosts[host] = now
            if cluster:
                self._dead_hosts[f"cluster:{cluster}"] = now

    def _is_host_unhealthy(self, url: str, now: Optional[float] = None) -> bool:
        try:
            host = (urlparse(str(url or "").strip()).hostname or "").lower()
        except Exception:
            return False
        if not host:
            return False
        cur_t = time.time() if now is None else now
        cluster = self._extract_ggc_cluster(host)
        keys = [host] + ([f"cluster:{cluster}"] if cluster else [])
        with self._lock:
            for k in keys:
                ts = self._dead_hosts.get(k)
                if ts is None:
                    continue
                if (cur_t - ts) >= 180.0:
                    self._dead_hosts.pop(k, None)
                    continue
                return True
        return False

    def ordered_stream_candidates(self, url: str, extra_fallbacks: Optional[List[str]] = None) -> List[str]:
        """Orders candidate URLs, prioritizing non-unhealthy mirrors ahead of recently failed CDN hosts."""
        raw_list: List[str] = []
        for item in ([url] + list(extra_fallbacks or []) + self.build_fallback_urls(url)):
            s = str(item or "").strip()
            if s and s not in raw_list:
                raw_list.append(s)
        if len(raw_list) <= 1:
            return raw_list
        now = time.time()
        healthy = [u for u in raw_list if not self._is_host_unhealthy(u, now)]
        unhealthy = [u for u in raw_list if self._is_host_unhealthy(u, now)]
        return healthy + unhealthy

    def promote_stream_target(self, stream_key: str, working_url: str, failed_url: str = "") -> None:
        """Promotes a verified working CDN redirect/mirror URL so subsequent range seeks bypass dead nodes."""
        clean_key = str(stream_key or "").strip()
        clean_work = str(working_url or "").strip()
        if failed_url:
            self.mark_host_unhealthy(failed_url)
        if not clean_key or not clean_work:
            return
        with self._lock:
            entry = self._targets.get(clean_key)
            if not entry:
                return
            existing_fallbacks = list(entry.get("fallback_urls") or [])
            merged = self.build_fallback_urls(clean_work)
            for item in ([entry.get("url", "")] + existing_fallbacks):
                s = str(item or "").strip()
                if s and s not in merged and len(merged) < 6:
                    merged.append(s)
            entry["url"] = clean_work
            entry["fallback_urls"] = [u for u in merged if u != clean_work]
            entry["ts"] = time.time()
            cache_key = entry.get("cache_key")
            if cache_key and cache_key in self._cache:
                cached = self._cache[cache_key]
                if isinstance(cached.get("payload"), dict):
                    cached["payload"]["stream_url"] = clean_work
                    cached["ts"] = entry["ts"]

    def _quick_youtube_video_url(self, search_query: str) -> Optional[str]:
        q_key = str(search_query or "").strip().lower()
        now = time.time()
        if q_key:
            with self._lock:
                hit = self._video_cache.get(q_key)
                if hit and (now - hit[0]) < 21600.0:
                    return hit[1]
        try:
            resp = self._session.get(
                "https://www.youtube.com/results",
                params={"search_query": f"{search_query} audio"},
                timeout=5.0,
            )
            if resp.status_code != 200 or not resp.text:
                return None
            m = _YT_VIDEO_RENDERER_RE.search(resp.text)
            if m:
                watch_url = f"https://www.youtube.com/watch?v={m.group(1)}"
                if q_key:
                    with self._lock:
                        if len(self._video_cache) >= self.max_cache_entries * 2:
                            oldest = min(self._video_cache, key=lambda k: self._video_cache[k][0])
                            self._video_cache.pop(oldest, None)
                        self._video_cache[q_key] = (now, watch_url)
                return watch_url
        except Exception:
            pass
        return None

    def _probe_stream_url(self, url: str, headers: Optional[Dict[str, str]] = None, force_probe: bool = False) -> bool:
        if not self.verify_range and not force_probe:
            return True
        if not str(url).startswith(("http://", "https://")):
            return True
        try:
            req_headers = {**(headers or {}), "Range": "bytes=0-0"}
            resp = self._session.get(
                url,
                headers=req_headers,
                timeout=(4.0, 6.0),
                stream=True,
                allow_redirects=True,
            )
            try:
                status = resp.status_code
                final_url = str(getattr(resp, "url", "") or "").strip()
            finally:
                resp.close()
            if status >= 400:
                logger.debug(f"Stream probe rejected with HTTP {status}")
                return False
            if final_url and final_url != url and final_url.startswith(("http://", "https://")):
                with self._lock:
                    if len(self._probe_resolved_urls) >= self.max_cache_entries * 2:
                        self._probe_resolved_urls.clear()
                    self._probe_resolved_urls[url] = final_url
            return True
        except Exception as exc:
            logger.debug(f"Stream probe failed: {exc}")
            return False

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
            self._video_cache.clear()
            self._dead_hosts.clear()
            self._probe_resolved_urls.clear()
            return count

    def _format_target_dict(self, entry: Dict[str, Any]) -> Dict[str, Any]:
        primary_raw = str(entry.get("url") or "").strip()
        if not primary_raw:
            return {"found": False}
        ordered = self.ordered_stream_candidates(primary_raw, entry.get("fallback_urls"))
        return {
            "found": True,
            "url": ordered[0],
            "fallback_urls": ordered[1:],
            "headers": dict(entry.get("headers") or {}),
            "mime": entry.get("mime") or "audio/mp4",
        }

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
            return self._format_target_dict(entry)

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
        return self._format_target_dict(refreshed)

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
                force_refresh=bool(force_refresh),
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
            attempts.append((direct_url, {"extractor_args": {"youtube": {"player_client": ["visionos"], "skip": skip_args}}}))
            attempts.append((direct_url, {"extractor_args": {"youtube": {"player_client": ["android_vr"], "skip": skip_args}}}))
            attempts.append((direct_url, {"extractor_args": {"youtube": {"skip": skip_args}}}))

        search_query = f"{clean_artist} - {clean_title}" if (clean_artist and clean_title) else (clean_title or clean_artist)
        if search_query:
            quick_url = self._quick_youtube_video_url(search_query)
            if quick_url and quick_url != direct_url:
                attempts.append((quick_url, {"extractor_args": {"youtube": {"player_client": ["visionos"], "skip": skip_args}}}))
                attempts.append((quick_url, {"extractor_args": {"youtube": {"player_client": ["android_vr"], "skip": skip_args}}}))
            yt_q = f"ytsearch1:{search_query} audio"
            attempts.append((yt_q, {"extractor_args": {"youtube": {"player_client": ["visionos"], "skip": skip_args}}}))
            if not quick_url:
                attempts.append((yt_q, {"extractor_args": {"youtube": {"player_client": ["android_vr"], "skip": skip_args}}}))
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
        force_refresh: bool = False,
    ) -> Tuple[Dict[str, Any], Dict[str, Any]]:
        last_error = "Could not extract a playable progressive audio stream"
        attempts = self._build_attempts(clean_title, clean_artist, direct_url)
        should_probe = bool(self.verify_range or (force_refresh and self.probe_on_refresh))
        base_opts: Dict[str, Any] = {
            "format": _PROGRESSIVE_AUDIO_FORMAT,
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
            "extract_flat": False,
            "retries": 0,
            "extractor_retries": 0,
            "socket_timeout": 10,
            "cachedir": False,
        }

        for target, extra_opts in attempts:
            opts = {**base_opts, **extra_opts}
            try:
                with ydl_factory(opts) as ydl:
                    _attach_fast_https_to_ydl(ydl)
                    info = ydl.extract_info(target, download=False)
                stream_url, ext, duration, http_headers = self.pick_progressive_audio_details(info)
                if not stream_url:
                    continue
                candidates = self.ordered_stream_candidates(stream_url)
                selected_url = ""
                if should_probe:
                    for cand in candidates:
                        try:
                            probe_ok = self._probe_stream_url(cand, http_headers, force_probe=should_probe)
                        except TypeError:
                            # Respect 2-arg test patches on _probe_stream_url(url, headers)
                            probe_ok = self._probe_stream_url(cand, http_headers)
                        if probe_ok:
                            with self._lock:
                                redirected = self._probe_resolved_urls.pop(cand, "")
                            selected_url = redirected or cand
                            break
                        self.mark_host_unhealthy(cand)
                    if not selected_url:
                        last_error = "Resolved stream failed upstream reachability/HTTP check; fallback exhausted"
                        continue
                else:
                    selected_url = candidates[0] if candidates else stream_url

                fallback_list = [u for u in candidates if u != selected_url]
                dur_fmt = f"{duration // 60}:{duration % 60:02d}" if duration > 0 else ""
                mime = self.mime_for_ext(ext or "m4a")
                payload = {
                    "success": True,
                    "stream_url": selected_url,
                    "stream_key": stream_key,
                    "mime": mime,
                    "ext": ext or "m4a",
                    "duration": duration,
                    "duration_formatted": dur_fmt,
                }
                target_meta = {
                    "url": selected_url,
                    "fallback_urls": fallback_list,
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
