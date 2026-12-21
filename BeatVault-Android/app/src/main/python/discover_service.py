"""
Shared Online Music Discovery, Recommendation & User Playlist Storage Service.
Used cleanly by both BeatVault Desktop (api.py) and BeatVault Android (android_api.py)
with zero external API keys required.
"""

import json
import logging
import os
import re
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

logger = logging.getLogger("discover_service")

SUPPORTED_REGIONS: Dict[str, Dict[str, str]] = {
    "us": {"code": "us", "label": "Global / US"},
    "in": {"code": "in", "label": "India"},
    "gb": {"code": "gb", "label": "UK"},
    "kr": {"code": "kr", "label": "Korea"},
    "jp": {"code": "jp", "label": "Japan"},
}

GENRE_QUERIES: Dict[str, str] = {
    "trending": "top hits",
    "pop": "pop hits",
    "hip-hop": "hip hop rap",
    "desi": "bollywood hindi punjabi hits",
    "electronic": "electronic dance",
    "lofi": "lofi chill beats",
    "rock": "rock classics",
    "indie": "indie alternative",
    "r&b": "r&b soul",
    "jazz": "jazz instrumental",
}


class DiscoverService:
    """Provides region-aware chart discovery, online catalog search, and taste recommendations."""

    def __init__(self, cache_ttl_sec: float = 180.0):
        self._cache_ttl = float(cache_ttl_sec)
        self._cache_lock = threading.Lock()
        self._cache: Dict[Tuple[str, str, str, int], Tuple[float, Dict[str, Any]]] = {}

    @staticmethod
    def normalize_region(region: Optional[str]) -> str:
        raw = str(region or "us").strip().lower()
        if raw in ("global", "world", "all"):
            return "us"
        return raw if raw in SUPPORTED_REGIONS else "us"

    @staticmethod
    def _format_duration(dur_ms: Any) -> Tuple[int, str]:
        try:
            ms_val = int(dur_ms or 0)
        except (TypeError, ValueError):
            ms_val = 0
        if ms_val == 30000:
            # 30s Apple preview lengths are not full track durations
            return 0, "--:--"
        sec = int(ms_val / 1000) if ms_val > 0 else 0
        fmt = f"{sec // 60}:{sec % 60:02d}" if sec > 0 else "--:--"
        return ms_val, fmt

    @staticmethod
    def _upgrade_artwork(url: str) -> str:
        if not url:
            return ""
        upgraded = url.replace("100x100bb", "600x600bb")
        upgraded = re.sub(r"/\d+x\d+bb\.", "/600x600bb.", upgraded)
        return upgraded

    def discover_music(
        self,
        query: str = "",
        category: str = "trending",
        limit: int = 24,
        region: str = "us",
    ) -> Dict[str, Any]:
        """
        Discovers online tracks via search query or curated genre/region feeds.
        Returns normalized track metadata with artwork and preview URLs (full playback
        is routed via OnlineStreamResolver on demand).
        """
        try:
            limit_val = max(1, min(50, int(limit or 24)))
        except (TypeError, ValueError):
            limit_val = 24

        clean_query = (query or "").strip()
        clean_cat = (category or "trending").strip().lower()
        clean_region = self.normalize_region(region)

        cache_key = (clean_region, clean_cat, clean_query.lower(), limit_val)
        now = time.monotonic()
        with self._cache_lock:
            cached = self._cache.get(cache_key)
            if cached and (now - cached[0]) < self._cache_ttl:
                res_copy = dict(cached[1])
                res_copy["tracks"] = [dict(t) for t in cached[1].get("tracks", [])]
                return res_copy

        tracks: List[Dict[str, Any]] = []

        # 1. Try regional iTunes RSS Top Songs when browsing Trending without a search query
        if not clean_query and clean_cat == "trending":
            tracks = self._fetch_rss_trending(clean_region, limit_val)
            if not tracks and clean_region != "us":
                tracks = self._fetch_rss_trending("us", limit_val)
            if tracks:
                result = {
                    "success": True,
                    "tracks": tracks,
                    "category": clean_cat,
                    "query": clean_query,
                    "region": clean_region,
                }
                self._store_cache(cache_key, result)
                return result

        # 2. Fallback / Query Search via iTunes Search API
        base_term = clean_query or GENRE_QUERIES.get(clean_cat, clean_cat or "top hits")
        if not clean_query and clean_region == "in" and clean_cat in ("trending", "pop"):
            base_term = f"indian {base_term}" if "indian" not in base_term else base_term

        try:
            resp = requests.get(
                "https://itunes.apple.com/search",
                params={
                    "term": base_term,
                    "entity": "song",
                    "country": clean_region,
                    "limit": limit_val,
                },
                timeout=7,
            )
            if resp.status_code != 200:
                return {"success": False, "error": f"Discovery search returned status {resp.status_code}"}

            results = resp.json().get("results", [])
            for idx, item in enumerate(results):
                title = (item.get("trackName") or "").strip()
                artist = (item.get("artistName") or "").strip()
                if not title:
                    continue
                dur_ms, dur_fmt = self._format_duration(item.get("trackTimeMillis", 0))
                artwork = self._upgrade_artwork(item.get("artworkUrl100", ""))

                tracks.append({
                    "index": idx + 1,
                    "id": f"discover_{item.get('trackId', idx + 1)}",
                    "title": title,
                    "artist": artist or "Unknown Artist",
                    "album": item.get("collectionName", "Single"),
                    "genre": item.get("primaryGenreName", "Music"),
                    "duration_ms": dur_ms,
                    "duration_formatted": dur_fmt,
                    "cover_url": artwork,
                    "audio_preview": item.get("previewUrl", ""),
                    "source": "online",
                    "status": "queued",
                    "status_message": "Online",
                    "progress": 0,
                    "selected": True,
                    "duplicate_info": None,
                })

            result = {
                "success": True,
                "tracks": tracks,
                "category": clean_cat,
                "query": clean_query,
                "region": clean_region,
            }
            if tracks:
                self._store_cache(cache_key, result)
            return result
        except Exception as e:
            logger.error(f"Online music discovery error: {e}")
            return {"success": False, "error": str(e)}

    def _store_cache(self, cache_key: Tuple[str, str, str, int], result: Dict[str, Any]) -> None:
        with self._cache_lock:
            if len(self._cache) >= 48:
                oldest = min(self._cache.items(), key=lambda kv: kv[1][0])[0]
                self._cache.pop(oldest, None)
            cached_copy = dict(result)
            cached_copy["tracks"] = [dict(t) for t in result.get("tracks", [])]
            self._cache[cache_key] = (time.monotonic(), cached_copy)

    def _fetch_rss_trending(self, region: str, limit_val: int) -> List[Dict[str, Any]]:
        tracks: List[Dict[str, Any]] = []
        try:
            rss_url = f"https://itunes.apple.com/{region}/rss/topsongs/limit={limit_val}/json"
            rss_resp = requests.get(rss_url, timeout=6)
            if rss_resp.status_code != 200:
                return []
            entries = rss_resp.json().get("feed", {}).get("entry", [])
            if isinstance(entries, dict):
                entries = [entries]
            for idx, entry in enumerate(entries):
                title = (entry.get("im:name") or {}).get("label", "Unknown Title")
                artist = (entry.get("im:artist") or {}).get("label", "Unknown Artist")
                album = ((entry.get("im:collection") or {}).get("im:name") or {}).get("label", "Single")
                genre = ((entry.get("category") or {}).get("attributes") or {}).get("label", "Music")
                raw_id = ((entry.get("id") or {}).get("attributes") or {}).get("im:id") or f"rss_{idx + 1}"

                images = entry.get("im:image") or []
                artwork = ""
                if isinstance(images, list) and images:
                    artwork = self._upgrade_artwork(images[-1].get("label", ""))

                preview_url = ""
                dur_ms = 0
                links = entry.get("link") or []
                if isinstance(links, dict):
                    links = [links]
                for lnk in links:
                    attrs = lnk.get("attributes") or {}
                    if attrs.get("rel") == "enclosure" or str(attrs.get("type", "")).startswith("audio/"):
                        preview_url = attrs.get("href", "")
                        dur_node = lnk.get("im:duration") or {}
                        try:
                            dur_ms = int(dur_node.get("label", 0))
                        except (TypeError, ValueError):
                            dur_ms = 0
                        break

                dur_ms_clean, dur_fmt = self._format_duration(dur_ms)
                tracks.append({
                    "index": idx + 1,
                    "id": f"discover_{raw_id}",
                    "title": title,
                    "artist": artist,
                    "album": album,
                    "genre": genre,
                    "duration_ms": dur_ms_clean,
                    "duration_formatted": dur_fmt,
                    "cover_url": artwork,
                    "audio_preview": preview_url,
                    "source": "online",
                    "status": "queued",
                    "status_message": "Online",
                    "progress": 0,
                    "selected": True,
                    "duplicate_info": None,
                })

            if tracks:
                self._hydrate_rss_durations(tracks, region)
        except Exception as e:
            logger.warning(f"RSS trending feed failed for '{region}': {e}")
        return tracks

    def _hydrate_rss_durations(self, tracks: List[Dict[str, Any]], region: str) -> None:
        """Batch-queries iTunes Lookup API so chart entries carry full track durations instead of 30s previews."""
        try:
            raw_ids = [
                t["id"].replace("discover_", "")
                for t in tracks
                if str(t.get("id", "")).startswith("discover_")
            ]
            if not raw_ids:
                return
            lookup_resp = requests.get(
                "https://itunes.apple.com/lookup",
                params={"id": ",".join(raw_ids[:50]), "country": region},
                timeout=5,
            )
            if lookup_resp.status_code != 200:
                return
            dur_by_id: Dict[str, int] = {}
            for item in lookup_resp.json().get("results", []):
                tid = str(item.get("trackId", ""))
                tms = item.get("trackTimeMillis", 0) or 0
                if tid and tms > 31000:
                    dur_by_id[tid] = tms
            for t in tracks:
                tid = t["id"].replace("discover_", "")
                real_ms = dur_by_id.get(tid, 0)
                if real_ms > 0:
                    t["duration_ms"] = real_ms
                    sec = int(real_ms / 1000)
                    t["duration_formatted"] = f"{sec // 60}:{sec % 60:02d}"
        except Exception as lookup_err:
            logger.debug(f"Batch duration lookup skipped: {lookup_err}")

    def get_recommendations(
        self,
        seed_artists: Optional[List[str]] = None,
        seed_genres: Optional[List[str]] = None,
        exclude_titles: Optional[List[str]] = None,
        limit: int = 18,
        region: str = "us",
    ) -> Dict[str, Any]:
        """
        Personalized taste-weighted discovery mix using recent plays, likes, library artists,
        and genres. Scores, diversifies (max 2 tracks per artist), and deduplicates candidates.
        """
        try:
            limit_val = max(1, min(36, int(limit or 18)))
        except (TypeError, ValueError):
            limit_val = 18

        clean_region = self.normalize_region(region)
        artists = [str(a).strip() for a in (seed_artists or []) if str(a).strip()][:4]
        genres = [str(g).strip() for g in (seed_genres or []) if str(g).strip()][:3]
        excluded = {str(t).strip().lower() for t in (exclude_titles or []) if str(t).strip()}

        has_personal_seeds = bool(artists or genres)
        queries: List[Dict[str, Any]] = []
        for a in artists[:3]:
            queries.append({"term": a, "weight": 3, "kind": "artist"})
        for g in genres[:2]:
            queries.append({"term": f"{g} hits", "weight": 2, "kind": "genre"})
        if not queries:
            if clean_region == "in":
                queries = [
                    {"term": "arijit singh chill", "weight": 2, "kind": "discovery"},
                    {"term": "indian indie hits", "weight": 2, "kind": "discovery"},
                    {"term": "lofi bollywood chill", "weight": 2, "kind": "discovery"},
                ]
            else:
                queries = [
                    {"term": "indie electronic chill", "weight": 2, "kind": "discovery"},
                    {"term": "synthwave pop hits", "weight": 2, "kind": "discovery"},
                    {"term": "modern r&b soul", "weight": 2, "kind": "discovery"},
                ]

        candidates: List[Dict[str, Any]] = []
        seen_keys = set()
        seed_artists_lower = {a.lower() for a in artists}
        seed_genres_lower = {g.lower() for g in genres}

        for q in queries:
            try:
                resp = requests.get(
                    "https://itunes.apple.com/search",
                    params={
                        "term": q["term"],
                        "entity": "song",
                        "country": clean_region,
                        "limit": 10,
                    },
                    timeout=5,
                )
                if resp.status_code != 200:
                    continue
                for item in resp.json().get("results", []):
                    title = (item.get("trackName") or "").strip()
                    artist = (item.get("artistName") or "").strip()
                    if not title or not artist:
                        continue
                    key = f"{artist.lower()}|{title.lower()}"
                    if key in seen_keys or title.lower() in excluded:
                        continue
                    seen_keys.add(key)

                    dur_ms, dur_fmt = self._format_duration(item.get("trackTimeMillis", 0))
                    artwork = self._upgrade_artwork(item.get("artworkUrl100", ""))
                    genre = item.get("primaryGenreName", "Music")

                    score = q["weight"]
                    if any(sa in artist.lower() for sa in seed_artists_lower):
                        score += 2
                    if any(sg in genre.lower() for sg in seed_genres_lower):
                        score += 3

                    candidates.append({
                        "id": f"rec_{item.get('trackId', len(candidates) + 1)}",
                        "title": title,
                        "artist": artist,
                        "album": item.get("collectionName", "Single"),
                        "genre": genre,
                        "duration_ms": dur_ms,
                        "duration_formatted": dur_fmt,
                        "cover_url": artwork,
                        "audio_preview": item.get("previewUrl", ""),
                        "source": "online",
                        "status": "queued",
                        "status_message": "Recommended",
                        "progress": 0,
                        "selected": True,
                        "duplicate_info": None,
                        "_score": score,
                    })
            except Exception as e:
                logger.debug(f"Recommendation query '{q['term']}' failed: {e}")

        candidates.sort(key=lambda x: x.get("_score", 0), reverse=True)
        final_tracks: List[Dict[str, Any]] = []
        artist_counts: Dict[str, int] = {}
        overflow: List[Dict[str, Any]] = []

        for c in candidates:
            ak = c["artist"].lower()
            cnt = artist_counts.get(ak, 0)
            c_clean = {k: v for k, v in c.items() if k != "_score"}
            if cnt < 2:
                artist_counts[ak] = cnt + 1
                c_clean["index"] = len(final_tracks) + 1
                final_tracks.append(c_clean)
            else:
                overflow.append(c_clean)
            if len(final_tracks) >= limit_val:
                break

        for o in overflow:
            if len(final_tracks) >= limit_val:
                break
            o["index"] = len(final_tracks) + 1
            final_tracks.append(o)

        reason = (
            f"Inspired by {', '.join(artists[:2])}"
            if artists
            else (f"Your {genres[0]} mix" if has_personal_seeds else "Curated discovery mix")
        )
        return {"success": True, "tracks": final_tracks, "reason": reason, "region": clean_region}


class UserPlaylistStore:
    """Thread-safe atomic JSON persistence for custom user playlists across restarts."""

    def __init__(self, file_path: str):
        self._path = os.path.abspath(file_path)
        self._lock = threading.RLock()

    @staticmethod
    def _sanitize_track(track: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(track, dict):
            return None
        title = str(track.get("title") or "").strip()
        if not title:
            return None
        # Keep fields lightweight and JSON-safe (avoid oversized temporary blobs)
        allowed = (
            "id", "track_id", "title", "artist", "album", "genre", "duration_ms",
            "duration_sec", "duration_formatted", "duration", "cover_url", "cover_data_url",
            "audio_preview", "preview_url", "url", "source_url", "direct_source_url",
            "file_path", "filePath", "source", "quality",
        )
        cleaned = {k: track[k] for k in allowed if k in track and track[k] is not None}
        cleaned["title"] = title
        cleaned["artist"] = str(track.get("artist") or "Unknown Artist").strip()
        return cleaned

    @classmethod
    def sanitize_playlists(cls, raw_list: Any) -> List[Dict[str, Any]]:
        if not isinstance(raw_list, list):
            return []
        result: List[Dict[str, Any]] = []
        seen_ids = set()
        now_ms = int(time.time() * 1000)
        for idx, item in enumerate(raw_list[:200]):
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id") or f"pl_{now_ms}_{idx}").strip()[:80]
            if not pid or pid in seen_ids:
                continue
            seen_ids.add(pid)
            name = str(item.get("name") or "Untitled Playlist").strip()[:120] or "Untitled Playlist"
            desc = str(item.get("description") or "").strip()[:240]
            raw_tracks = item.get("tracks") if isinstance(item.get("tracks"), list) else []
            tracks: List[Dict[str, Any]] = []
            for tr in raw_tracks[:1000]:
                clean_tr = cls._sanitize_track(tr)
                if clean_tr is not None:
                    tracks.append(clean_tr)
            try:
                created_at = int(item.get("createdAt") or item.get("created_at") or now_ms)
            except (TypeError, ValueError):
                created_at = now_ms
            result.append({
                "id": pid,
                "name": name,
                "description": desc,
                "tracks": tracks,
                "createdAt": created_at,
                "updatedAt": now_ms,
            })
        return result

    def load(self) -> List[Dict[str, Any]]:
        with self._lock:
            if not os.path.isfile(self._path):
                return []
            try:
                with open(self._path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    raw = raw.get("playlists", [])
                return self.sanitize_playlists(raw)
            except Exception as e:
                logger.warning(f"Failed to read user playlists from '{self._path}': {e}")
                return []

    def save(self, playlists: Any) -> Dict[str, Any]:
        clean = self.sanitize_playlists(playlists)
        with self._lock:
            parent = os.path.dirname(self._path)
            os.makedirs(parent, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(prefix=".playlists_", suffix=".tmp", dir=parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump({"playlists": clean}, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_path, self._path)
            except Exception:
                if os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass
                raise
        return {"success": True, "playlists": clean, "count": len(clean)}
