"""
Shared Online Music Discovery, Recommendation & User Playlist Storage Service.
Used cleanly by both BeatVault Desktop (api.py) and BeatVault Android (android_api.py)
with zero external API keys required.
"""

import copy
import json
import logging
import os
import re
import tempfile
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter

logger = logging.getLogger("discover_service")
_DEFAULT_REQUESTS_GET = requests.get

SUPPORTED_REGIONS: Dict[str, Dict[str, str]] = {
    "us": {"code": "us", "label": "Global / US", "lang": "en_us"},
    "in": {"code": "in", "label": "India", "lang": "en_us"},
    "gb": {"code": "gb", "label": "UK", "lang": "en_us"},
    "kr": {"code": "kr", "label": "Korea", "lang": "ko_kr"},
    "jp": {"code": "jp", "label": "Japan", "lang": "ja_jp"},
}

GENRE_QUERIES: Dict[str, str] = {
    "trending": "top hits",
    "pop": "pop hits",
    "hip-hop": "hip hop rap",
    "desi": "bollywood hindi punjabi hits",
    "electronic": "electronic dance",
    "lofi": "lofi chill beats",
    "rock": "rock hits",
    "indie": "indie alternative",
    "r&b": "r&b soul",
    "jazz": "jazz chill",
    "workout": "workout gym pump hits",
}

_REGIONAL_GENRE_QUERIES: Dict[str, Dict[str, str]] = {
    "in": {
        "trending": "hindi punjabi",
        "pop": "bollywood pop",
        "hip-hop": "indian hip hop",
        "desi": "bollywood hits",
        "electronic": "bollywood remix",
        "lofi": "indian lofi",
        "rock": "indian rock",
        "indie": "indian indie",
        "r&b": "indian r&b",
        "jazz": "indian fusion",
        "workout": "punjabi hits",
    },
    "kr": {
        "trending": "k-pop",
        "pop": "k-pop",
        "hip-hop": "korean hip hop",
        "desi": "k-pop",
        "electronic": "k-pop dance",
        "lofi": "korean lofi",
        "rock": "k-rock",
        "indie": "k-indie",
        "r&b": "korean r&b",
        "jazz": "korean jazz",
        "workout": "k-pop workout",
    },
    "jp": {
        "trending": "j-pop",
        "pop": "j-pop",
        "hip-hop": "japanese hip hop",
        "desi": "j-pop",
        "electronic": "japanese electronic",
        "lofi": "japanese lofi",
        "rock": "j-rock",
        "indie": "japanese indie",
        "r&b": "japanese r&b",
        "jazz": "japanese jazz",
        "workout": "anime rock",
    },
    "gb": {
        "trending": "uk top hits",
        "pop": "uk pop",
        "hip-hop": "uk rap",
        "desi": "uk bhangra",
        "electronic": "uk house",
        "lofi": "uk chill",
        "rock": "uk rock",
        "indie": "uk indie",
        "r&b": "uk r&b",
        "jazz": "uk jazz",
        "workout": "uk dance",
    },
}

_GENRE_MATCH_KEYWORDS: Dict[str, Tuple[str, ...]] = {
    "pop": ("pop", "dance pop", "synth", "k-pop", "j-pop", "팝", "ポップ"),
    "hip-hop": ("hip-hop", "hip hop", "rap", "trap", "punjabi", "힙합", "랩", "ヒップホップ", "ラップ"),
    "desi": ("indian", "bollywood", "hindi", "punjabi", "desi", "tollywood", "tamil", "filmi", "bhangra"),
    "electronic": ("electronic", "dance", "house", "edm", "techno", "댄스", "일렉트로닉", "ダンス", "エレクトロニック"),
    "lofi": ("chill", "ambient", "downtempo", "lo-fi", "lofi", "easy listening", "인디", "발라드", "イージーリスニング"),
    "rock": ("rock", "alternative", "metal", "punk", "록", "메탈", "ロック", "オルタナティブ"),
    "indie": ("indie", "alternative", "singer/songwriter", "folk", "인디", "얼터너티브", "포크", "インディー"),
    "r&b": ("r&b", "soul", "funk", "소울", "알앤비", "ソウル"),
    "jazz": ("jazz", "blues", "instrumental", "재즈", "ジャズ"),
    "workout": ("hip-hop", "rap", "electronic", "dance", "fitness", "rock", "댄스", "힙합", "ダンス"),
}

_NOISE_VARIANT_RE = re.compile(
    r"\b(?:karaoke|tribute|ringtone|instrumental cover|originally performed|"
    r"8d audio|slowed|reverb|sped up|nightcore|lo-fi flip)\b",
    re.IGNORECASE,
)

_CANONICAL_SUFFIX_RE = re.compile(
    r"\s*[\(\[](?:feat\.?|ft\.?|with|from|remix|slowed|reverb|sped up|lofi|acoustic|"
    r"live|remaster(?:ed)?|radio edit|version|explicit|clean)[^\)\]]*[\)\]]",
    re.IGNORECASE,
)

_GENERIC_GENRES = {
    "music", "음악", "ミュージック", "single", "song", "audio",
    "unknown", "track", "vault local", "online stream", "30s preview",
}


class DiscoverService:
    """Provides region-aware live streaming chart discovery, search, and personalized recommendations."""

    def __init__(self, cache_ttl_sec: float = 180.0):
        self._cache_ttl = float(cache_ttl_sec)
        self._cache_lock = threading.Lock()
        self._cache: Dict[Tuple[str, str, str, int], Tuple[float, Dict[str, Any]]] = {}
        self._chart_cache: Dict[Tuple[str, int], Tuple[float, List[Dict[str, Any]]]] = {}
        self._radio_cache: Dict[Tuple[str, str, str, str, str, int], Tuple[float, Dict[str, Any]]] = {}
        self._http = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
        self._http.mount("https://", adapter)
        self._http.mount("http://", adapter)

    def _http_get(self, url: str, params: Optional[Dict[str, Any]] = None, timeout: Tuple[float, float] = (2.2, 4.0)):
        """Uses pooled HTTP keep-alive session in production while respecting requests.get monkeypatches in unit tests."""
        if requests.get is not _DEFAULT_REQUESTS_GET:
            return requests.get(url, params=params, timeout=timeout)
        return self._http.get(url, params=params, timeout=timeout)

    @staticmethod
    def normalize_region(region: Optional[str]) -> str:
        raw = str(region or "us").strip().lower()
        if raw in ("global", "world", "all"):
            return "us"
        return raw if raw in SUPPORTED_REGIONS else "us"

    @staticmethod
    def _canonical_title(title: Any) -> str:
        s = unicodedata.normalize("NFC", str(title or "")).strip().lower()
        s = _CANONICAL_SUFFIX_RE.sub("", s)
        s = re.sub(r"\s*-\s*(?:slowed|reverb|remix|sped up|acoustic|live|from\b).*$", "", s, flags=re.IGNORECASE)
        s = "".join(
            ch if (unicodedata.category(ch).startswith(("L", "M", "N")) or ch.isspace()) else " "
            for ch in s
        )
        return re.sub(r"\s+", " ", s).strip()

    @staticmethod
    def _split_artists(raw_artist: Any) -> List[str]:
        s = str(raw_artist or "").strip()
        if not s or s.lower() in ("unknown artist", "unknown"):
            return []
        parts = re.split(
            r"\s*(?:,|&|\bfeat(?:\.(?!\w)|\b)|\bft(?:\.(?!\w)|\b)|\bfeaturing\b)\s*|\s+(?-i:x)\s+",
            s,
            flags=re.IGNORECASE,
        )
        clean: List[str] = []
        seen = set()
        for p in parts:
            t = p.strip()
            if len(t) >= 2 and t.lower() not in seen:
                seen.add(t.lower())
                clean.append(t)
        return clean or [s]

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

    @staticmethod
    def _pick_specific_genre(raw_genres: Any, default: str = "Music") -> str:
        skip = {"music", "음악", "ミュージック"}
        if isinstance(raw_genres, str):
            return raw_genres.strip() or default
        if isinstance(raw_genres, list):
            for g in raw_genres:
                name = str(g.get("name", "") if isinstance(g, dict) else g).strip()
                if name and name.lower() not in skip:
                    return name
            if raw_genres:
                first = raw_genres[0]
                return str(first.get("name", "") if isinstance(first, dict) else first).strip() or default
        return default

    @staticmethod
    def _genre_matches_category(track_genre: str, category: str) -> bool:
        keywords = _GENRE_MATCH_KEYWORDS.get(category)
        if not keywords:
            return False
        g_low = str(track_genre or "").lower()
        return any(kw in g_low for kw in keywords)

    def discover_music(
        self,
        query: str = "",
        category: str = "trending",
        limit: int = 24,
        region: str = "us",
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """
        Discovers real-time streaming chart tracks or online search results.
        Trending uses live Apple Music Most-Played streaming charts (not stale iTunes store sales),
        falling back gracefully to legacy RSS/Search if unavailable.
        """
        try:
            limit_val = max(1, min(50, int(limit or 24)))
        except (TypeError, ValueError):
            limit_val = 24

        clean_query = (query or "").strip()
        clean_cat = (category or "trending").strip().lower()
        clean_region = self.normalize_region(region)
        region_label = SUPPORTED_REGIONS.get(clean_region, {}).get("label", clean_region.upper())

        cache_key = (clean_region, clean_cat, clean_query.lower(), limit_val)
        now = time.monotonic()
        if not force_refresh:
            with self._cache_lock:
                cached = self._cache.get(cache_key)
                if cached and (now - cached[0]) < self._cache_ttl:
                    res_copy = dict(cached[1])
                    res_copy["tracks"] = [dict(t) for t in cached[1].get("tracks", [])]
                    return res_copy

        tracks: List[Dict[str, Any]] = []
        seen_keys = set()

        # 1. Real-time regional streaming charts strictly for the requested region
        if not clean_query and clean_cat == "trending":
            tracks = self._fetch_rss_trending(clean_region, limit_val, force_refresh=force_refresh)
            if not tracks:
                return {
                    "success": False,
                    "error": f"No live charts available for {region_label} right now",
                    "tracks": [],
                    "category": clean_cat,
                    "query": clean_query,
                    "region": clean_region,
                }
            result = {
                "success": True,
                "title": f"{region_label} Live Top {len(tracks)}",
                "chart_source": "Apple Music Most-Played Charts",
                "tracks": tracks,
                "category": clean_cat,
                "query": clean_query,
                "region": clean_region,
            }
            self._store_cache(cache_key, result)
            return result

        if not clean_query and clean_cat != "trending":
            live_chart = self._fetch_rss_trending(clean_region, max(limit_val, 50), force_refresh=force_refresh)
            for t in live_chart:
                if self._genre_matches_category(t.get("genre", ""), clean_cat):
                    t_title_val = str(t.get("title") or "")
                    canon_t = self._canonical_title(t_title_val) or t_title_val.strip().lower()
                    key = f"{str(t.get('artist', '')).lower()}|{canon_t}"
                    if key not in seen_keys:
                        seen_keys.add(key)
                        tracks.append(dict(t))
                        if len(tracks) >= limit_val:
                            break

        # 2. Online Search / Regional storefront genre supplement (strictly for clean_region)
        if len(tracks) < limit_val:
            regional_map = _REGIONAL_GENRE_QUERIES.get(clean_region, {})
            base_term = clean_query or regional_map.get(clean_cat) or GENRE_QUERIES.get(clean_cat, clean_cat or "top hits")

            try:
                search_params = {
                    "term": base_term,
                    "entity": "song",
                    "country": clean_region,
                    "limit": min(50, limit_val * 2),
                }
                resp = self._http_get(
                    "https://itunes.apple.com/search",
                    params=search_params,
                    timeout=(8, 12),
                )
                if resp.status_code != 200 and not tracks:
                    return {"success": False, "error": f"Discovery search returned status {resp.status_code}"}

                results = resp.json().get("results", []) if resp.status_code == 200 else []
                # Apple disabled legacy iTunes Search for 'kr' (returns []); query Korean-prefixed catalog cleanly when 'kr' returns empty
                if not results and clean_region == "kr":
                    kr_resp = self._http_get(
                        "https://itunes.apple.com/search",
                        params={
                            "term": base_term,
                            "entity": "song",
                            "country": "us",
                            "limit": min(50, limit_val * 2),
                        },
                        timeout=(8, 12),
                    )
                    if kr_resp.status_code == 200:
                        results = kr_resp.json().get("results", [])
                if results:
                    for item in results:
                        title = (item.get("trackName") or "").strip()
                        artist = (item.get("artistName") or "").strip()
                        if not title:
                            continue
                        if not clean_query and _NOISE_VARIANT_RE.search(title):
                            continue
                        canon_t = self._canonical_title(title) or title.lower()
                        key = f"{artist.lower()}|{canon_t}"
                        if key in seen_keys:
                            continue
                        seen_keys.add(key)

                        dur_ms, dur_fmt = self._format_duration(item.get("trackTimeMillis", 0))
                        artwork = self._upgrade_artwork(item.get("artworkUrl100", ""))
                        tracks.append({
                            "index": len(tracks) + 1,
                            "id": f"discover_{item.get('trackId', len(tracks) + 1)}",
                            "title": title,
                            "artist": artist or "Unknown Artist",
                            "album": item.get("collectionName", "Single"),
                            "genre": item.get("primaryGenreName", "Music"),
                            "release_date": str(item.get("releaseDate") or "")[:10],
                            "duration_ms": dur_ms,
                            "duration_formatted": dur_fmt,
                            "cover_url": artwork,
                            "audio_preview": item.get("previewUrl", ""),
                            "region": clean_region,
                            "source": "online",
                            "status": "queued",
                            "status_message": "Online",
                            "progress": 0,
                            "selected": True,
                            "duplicate_info": None,
                        })
                        if len(tracks) >= limit_val:
                            break
            except Exception as e:
                logger.error(f"Online music discovery error: {e}")
                if not tracks:
                    return {"success": False, "error": str(e)}

        if not tracks:
            if clean_query:
                return {
                    "success": True,
                    "empty_results": True,
                    "title": f'Results for "{clean_query}"',
                    "chart_source": "Online Search",
                    "tracks": [],
                    "category": clean_cat,
                    "query": clean_query,
                    "region": clean_region,
                }
            return {
                "success": False,
                "error": f"No tracks found for {region_label}",
                "tracks": [],
                "category": clean_cat,
                "query": clean_query,
                "region": clean_region,
            }

        for idx, t in enumerate(tracks):
            t["index"] = idx + 1

        feed_title = (
            f'Results for "{clean_query}"'
            if clean_query
            else f"{region_label} · {clean_cat.title()}"
        )
        result = {
            "success": True,
            "title": feed_title,
            "chart_source": "Apple Music Charts & Catalog" if not clean_query else "Online Search",
            "tracks": tracks,
            "category": clean_cat,
            "query": clean_query,
            "region": clean_region,
        }
        self._store_cache(cache_key, result)
        return result

    def _store_cache(self, cache_key: Tuple[str, str, str, int], result: Dict[str, Any]) -> None:
        with self._cache_lock:
            if len(self._cache) >= 48:
                oldest = min(self._cache.items(), key=lambda kv: kv[1][0])[0]
                self._cache.pop(oldest, None)
            cached_copy = dict(result)
            cached_copy["tracks"] = [dict(t) for t in result.get("tracks", [])]
            self._cache[cache_key] = (time.monotonic(), cached_copy)

    def _fetch_rss_trending(self, region: str, limit_val: int, force_refresh: bool = False) -> List[Dict[str, Any]]:
        chart_limit = max(1, min(50, int(limit_val or 25)))
        now = time.monotonic()
        if not force_refresh:
            with self._cache_lock:
                cached = self._chart_cache.get((region, chart_limit))
                if cached and (now - cached[0]) < self._cache_ttl:
                    return [dict(t) for t in cached[1]]

        tracks: List[Dict[str, Any]] = []
        # 1. Primary: Official Apple Music Most-Played streaming chart
        modern_url = f"https://rss.marketingtools.apple.com/api/v2/{region}/music/most-played/{chart_limit}/songs.json"
        for attempt_timeout in ((12, 22), (15, 25)):
            try:
                modern_resp = self._http_get(modern_url, timeout=attempt_timeout)
                if modern_resp.status_code == 200:
                    payload = modern_resp.json() or {}
                    feed = payload.get("feed") if isinstance(payload, dict) else {}
                    if isinstance(feed, dict) and isinstance(feed.get("results"), list):
                        tracks = self._parse_apple_most_played_results(feed["results"], region)
                    elif isinstance(feed, dict) and feed.get("entry") is not None:
                        tracks = self._parse_legacy_itunes_entries(feed.get("entry"), region)
                break
            except requests.exceptions.Timeout as e:
                logger.warning(f"Apple Music Most-Played timeout for '{region}' (timeout={attempt_timeout}): {e}")
                continue
            except Exception as e:
                logger.warning(f"Apple Music Most-Played chart fetch failed for '{region}': {e}")
                break

        # 2. Fallback: Legacy iTunes Store RSS strictly for the selected region
        if not tracks:
            try:
                rss_url = f"https://itunes.apple.com/{region}/rss/topsongs/limit={chart_limit}/json"
                rss_resp = self._http_get(rss_url, timeout=(5, 10))
                if rss_resp.status_code == 200:
                    payload = rss_resp.json() or {}
                    feed = payload.get("feed") if isinstance(payload, dict) else {}
                    if isinstance(feed, dict) and feed.get("entry") is not None:
                        tracks = self._parse_legacy_itunes_entries(feed.get("entry"), region)
                    elif isinstance(feed, dict) and isinstance(feed.get("results"), list):
                        tracks = self._parse_apple_most_played_results(feed["results"], region)
            except Exception as e:
                logger.warning(f"Fallback RSS trending feed failed for '{region}': {e}")

        if tracks:
            self._hydrate_rss_durations(tracks, region)
            with self._cache_lock:
                self._chart_cache[(region, chart_limit)] = (time.monotonic(), [dict(t) for t in tracks])
        return tracks

    def _parse_apple_most_played_results(self, results: List[Dict[str, Any]], region: str) -> List[Dict[str, Any]]:
        parsed: List[Dict[str, Any]] = []
        for idx, item in enumerate(results):
            if not isinstance(item, dict):
                continue
            title = str(item.get("name") or "").strip()
            artist = str(item.get("artistName") or "").strip()
            if not title:
                continue
            raw_id = str(item.get("id") or f"am_{region}_{idx + 1}")
            genre = self._pick_specific_genre(item.get("genres"), "Music")
            artwork = self._upgrade_artwork(str(item.get("artworkUrl100") or ""))
            parsed.append({
                "index": idx + 1,
                "chart_rank": idx + 1,
                "id": f"discover_{raw_id}",
                "title": title,
                "artist": artist or "Unknown Artist",
                "album": str(item.get("collectionName") or "Top Charts"),
                "genre": genre,
                "release_date": str(item.get("releaseDate") or "")[:10],
                "duration_ms": 0,
                "duration_formatted": "--:--",
                "cover_url": artwork,
                "audio_preview": "",
                "region": region,
                "source": "online",
                "status": "queued",
                "status_message": f"#{idx + 1} Chart",
                "progress": 0,
                "selected": True,
                "duplicate_info": None,
            })
        return parsed

    def _parse_legacy_itunes_entries(self, raw_entries: Any, region: str) -> List[Dict[str, Any]]:
        entries = [raw_entries] if isinstance(raw_entries, dict) else (raw_entries if isinstance(raw_entries, list) else [])
        parsed: List[Dict[str, Any]] = []
        for idx, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            title = (entry.get("im:name") or {}).get("label", "Unknown Title")
            artist = (entry.get("im:artist") or {}).get("label", "Unknown Artist")
            album = ((entry.get("im:collection") or {}).get("im:name") or {}).get("label", "Single")
            genre = ((entry.get("category") or {}).get("attributes") or {}).get("label", "Music")
            raw_id = ((entry.get("id") or {}).get("attributes") or {}).get("im:id") or f"rss_{region}_{idx + 1}"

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
            parsed.append({
                "index": idx + 1,
                "chart_rank": idx + 1,
                "id": f"discover_{raw_id}",
                "title": title,
                "artist": artist,
                "album": album,
                "genre": genre,
                "duration_ms": dur_ms_clean,
                "duration_formatted": dur_fmt,
                "cover_url": artwork,
                "audio_preview": preview_url,
                "region": region,
                "source": "online",
                "status": "queued",
                "status_message": f"#{idx + 1} Chart",
                "progress": 0,
                "selected": True,
                "duplicate_info": None,
            })
        return parsed

    def _hydrate_rss_durations(self, tracks: List[Dict[str, Any]], region: str) -> None:
        """Batch-queries iTunes Lookup API so chart entries carry full track durations, album names, and previews."""
        try:
            raw_ids = [
                t["id"].replace("discover_", "")
                for t in tracks
                if str(t.get("id", "")).startswith("discover_")
            ]
            if not raw_ids:
                return
            lookup_resp = self._http_get(
                "https://itunes.apple.com/lookup",
                params={"id": ",".join(raw_ids[:50]), "country": region},
                timeout=(4, 6),
            )
            if lookup_resp.status_code != 200:
                return
            meta_by_id: Dict[str, Dict[str, Any]] = {}
            for item in lookup_resp.json().get("results", []):
                tid = str(item.get("trackId", ""))
                if tid:
                    meta_by_id[tid] = item
            for t in tracks:
                tid = t["id"].replace("discover_", "")
                item = meta_by_id.get(tid)
                if not item:
                    continue
                real_ms = item.get("trackTimeMillis", 0) or 0
                if real_ms > 31000:
                    t["duration_ms"] = real_ms
                    sec = int(real_ms / 1000)
                    t["duration_formatted"] = f"{sec // 60}:{sec % 60:02d}"
                if not t.get("audio_preview") and item.get("previewUrl"):
                    t["audio_preview"] = item.get("previewUrl", "")
                if item.get("collectionName") and t.get("album") in ("Top Charts", "Single", ""):
                    t["album"] = item.get("collectionName", "")
                if item.get("primaryGenreName") and str(t.get("genre", "")).lower() in _GENERIC_GENRES:
                    t["genre"] = item.get("primaryGenreName", t.get("genre", "Music"))
        except Exception as lookup_err:
            logger.debug(f"Batch duration lookup skipped: {lookup_err}")

    def get_recommendations(
        self,
        seed_artists: Optional[List[str]] = None,
        seed_genres: Optional[List[str]] = None,
        exclude_titles: Optional[List[str]] = None,
        limit: int = 18,
        region: str = "us",
        variation: int = 0,
        _extra_queries: Optional[List[Dict[str, Any]]] = None,
        _max_per_artist: int = 2,
    ) -> Dict[str, Any]:
        """
        High-accuracy personalized mix combining weighted listening seeds (plays, favorites,
        playlists, vault library), collaborator expansion, canonical fuzzy deduplication,
        anti-noise studio filtering, and regional chart taste intersection.
        """
        try:
            limit_val = max(1, min(60, int(limit or 18)))
        except (TypeError, ValueError):
            limit_val = 18

        try:
            var_idx = max(0, int(variation or 0))
        except (TypeError, ValueError):
            var_idx = 0

        clean_region = self.normalize_region(region)

        # Clean & expand multi-artist credits without losing exact priority ordering
        def _coerce_str_list(val: Any) -> List[str]:
            if not val:
                return []
            if isinstance(val, str):
                return [p.strip() for p in val.split(",") if p.strip()]
            if isinstance(val, (list, tuple, set)):
                return [str(x).strip() for x in val if str(x).strip()]
            return []

        raw_artists = _coerce_str_list(seed_artists)
        artists: List[str] = []
        seen_art = set()
        for raw_a in raw_artists:
            for part in self._split_artists(raw_a):
                pl = part.lower()
                if pl not in seen_art and pl not in ("various artists", "unknown", "unknown artist"):
                    seen_art.add(pl)
                    artists.append(part)
                if len(artists) >= 6:
                    break
            if len(artists) >= 6:
                break

        genres: List[str] = []
        seen_gen = set()
        for raw_g in _coerce_str_list(seed_genres):
            gs = str(raw_g).strip()
            gl = gs.lower()
            if gs and gl not in _GENERIC_GENRES and gl not in seen_gen:
                seen_gen.add(gl)
                genres.append(gs)
            if len(genres) >= 4:
                break

        excluded_raw = {t.lower() for t in _coerce_str_list(exclude_titles)}
        excluded_canon = {self._canonical_title(t) for t in excluded_raw if self._canonical_title(t)}

        has_personal_seeds = bool(artists or genres)
        rot_artists = (artists[var_idx % len(artists):] + artists[:var_idx % len(artists)]) if (var_idx > 0 and len(artists) > 1) else artists
        rot_genres = (genres[var_idx % len(genres):] + genres[:var_idx % len(genres)]) if (var_idx > 0 and len(genres) > 1) else genres
        queries: List[Dict[str, Any]] = []
        if isinstance(_extra_queries, list) and _extra_queries:
            queries.extend([q for q in _extra_queries if isinstance(q, dict) and q.get("term")])
        for idx, a in enumerate(rot_artists[:4]):
            # Higher weight to top-ranked favorite/recently played artists
            queries.append({"term": a, "weight": max(3, 6 - idx), "kind": "artist"})
        for g in rot_genres[:2]:
            region_hint = ""
            gl_cur = g.lower()
            if clean_region == "in" and not any(k in gl_cur for k in ("bollywood", "hindi", "desi", "punjabi", "indian")):
                region_hint = "hindi punjabi "
            elif clean_region == "kr" and "k-pop" not in gl_cur and "korean" not in gl_cur:
                region_hint = "korean "
            elif clean_region == "jp" and "j-pop" not in gl_cur and "japanese" not in gl_cur:
                region_hint = "japanese "
            elif clean_region == "gb" and "uk" not in gl_cur and "british" not in gl_cur:
                region_hint = "uk "
            queries.append({"term": f"{region_hint}{g} hits", "weight": 3, "kind": "genre"})
        if not queries:
            if clean_region == "in":
                fallback_pool = [
                    {"term": "hindi romantic hits", "weight": 2, "kind": "discovery"},
                    {"term": "punjabi top hits", "weight": 2, "kind": "discovery"},
                    {"term": "indian indie chill", "weight": 2, "kind": "discovery"},
                    {"term": "bollywood acoustic soulful", "weight": 2, "kind": "discovery"},
                    {"term": "hindi sufi lo-fi", "weight": 2, "kind": "discovery"},
                ]
            elif clean_region == "kr":
                fallback_pool = [
                    {"term": "k-pop top hits", "weight": 2, "kind": "discovery"},
                    {"term": "korean r&b chill", "weight": 2, "kind": "discovery"},
                    {"term": "k-indie acoustic", "weight": 2, "kind": "discovery"},
                ]
            elif clean_region == "jp":
                fallback_pool = [
                    {"term": "j-pop top hits", "weight": 2, "kind": "discovery"},
                    {"term": "japanese city pop chill", "weight": 2, "kind": "discovery"},
                    {"term": "j-rock anime hits", "weight": 2, "kind": "discovery"},
                ]
            elif clean_region == "gb":
                fallback_pool = [
                    {"term": "uk top pop hits", "weight": 2, "kind": "discovery"},
                    {"term": "uk house dance chill", "weight": 2, "kind": "discovery"},
                    {"term": "uk indie alternative", "weight": 2, "kind": "discovery"},
                ]
            else:
                fallback_pool = [
                    {"term": "indie electronic chill", "weight": 2, "kind": "discovery"},
                    {"term": "modern synthwave pop", "weight": 2, "kind": "discovery"},
                    {"term": "modern r&b soul", "weight": 2, "kind": "discovery"},
                    {"term": "alt pop essentials", "weight": 2, "kind": "discovery"},
                    {"term": "chill late night beats", "weight": 2, "kind": "discovery"},
                ]
            rot_start = var_idx % len(fallback_pool)
            queries = (fallback_pool[rot_start:] + fallback_pool[:rot_start])[:3]

        dedup_queries: List[Dict[str, Any]] = []
        seen_terms = set()
        for q_entry in queries:
            tk = str(q_entry.get("term") or "").strip().lower()
            if tk and tk not in seen_terms:
                seen_terms.add(tk)
                dedup_queries.append(q_entry)
        queries = dedup_queries

        candidates: List[Dict[str, Any]] = []
        seen_keys = set()
        seed_artists_lower = {a.lower() for a in artists}
        seed_genres_lower = {g.lower() for g in genres}
        discovered_collabs: Dict[str, int] = {}

        def _is_excluded(title_val: str) -> bool:
            tl = title_val.lower()
            tc = self._canonical_title(title_val)
            return tl in excluded_raw or (tc and tc in excluded_canon)

        def _score_and_append(item_dict: Dict[str, Any], base_weight: int, source_kind: str) -> None:
            title = str(item_dict.get("trackName") or item_dict.get("title") or "").strip()
            artist = str(item_dict.get("artistName") or item_dict.get("artist") or "").strip()
            if not title or not artist or _is_excluded(title):
                return
            if _NOISE_VARIANT_RE.search(title):
                return

            canon_t = self._canonical_title(title)
            primary_a = (self._split_artists(artist) or [artist])[0].lower()
            key = f"{primary_a}|{canon_t or title.lower()}"
            if key in seen_keys:
                return
            seen_keys.add(key)

            if "trackTimeMillis" in item_dict or "trackName" in item_dict:
                dur_ms, dur_fmt = self._format_duration(item_dict.get("trackTimeMillis", 0))
                artwork = self._upgrade_artwork(str(item_dict.get("artworkUrl100") or ""))
                genre = str(item_dict.get("primaryGenreName") or "Music")
                album = str(item_dict.get("collectionName") or "Single")
                preview = str(item_dict.get("previewUrl") or "")
                rel_date = str(item_dict.get("releaseDate") or "")[:10]
                tid = f"rec_{item_dict.get('trackId', len(candidates) + 1)}"
            else:
                dur_ms = int(item_dict.get("duration_ms") or 0)
                dur_fmt = str(item_dict.get("duration_formatted") or "--:--")
                artwork = str(item_dict.get("cover_url") or "")
                genre = str(item_dict.get("genre") or "Music")
                album = str(item_dict.get("album") or "Top Charts")
                preview = str(item_dict.get("audio_preview") or "")
                rel_date = str(item_dict.get("release_date") or "")[:10]
                tid = str(item_dict.get("id") or f"rec_chart_{len(candidates) + 1}")

            score = float(base_weight)
            match_tags: List[str] = []

            artist_parts_low = [p.lower() for p in self._split_artists(artist)]
            matched_seed_art = next((a for a in artists if a.lower() in artist_parts_low or a.lower() in artist.lower()), "")
            if matched_seed_art:
                score += 2.5
                match_tags.append(f"Because you listen to {matched_seed_art}")
                for co in self._split_artists(artist):
                    if co.lower() not in seed_artists_lower:
                        discovered_collabs[co] = discovered_collabs.get(co, 0) + 1

            genre_low = genre.lower()
            matched_seed_gen = next((g for g in genres if g.lower() in genre_low or genre_low in g.lower()), "")
            if matched_seed_gen:
                score += 3.0
                if not match_tags:
                    match_tags.append(f"Matches your {genre} taste")

            if source_kind == "chart":
                score += 2.5
                if not match_tags:
                    match_tags.append(f"Trending in {genre}")

            if dur_ms >= 90000:
                score += 1.0
            if rel_date >= "2024":
                score += 0.8

            candidates.append({
                "id": tid,
                "title": title,
                "artist": artist,
                "album": album,
                "genre": genre,
                "release_date": rel_date,
                "duration_ms": dur_ms,
                "duration_formatted": dur_fmt,
                "cover_url": artwork,
                "audio_preview": preview,
                "match_reason": match_tags[0] if match_tags else (f"Recommended {genre}" if genre.lower() not in _GENERIC_GENRES else "Curated for your mix"),
                "source": "online",
                "status": "queued",
                "status_message": "Recommended",
                "progress": 0,
                "selected": True,
                "duplicate_info": None,
                "_primary_artist": primary_a,
                "_score": score,
            })

        # 1. Fetch seed-based candidates from catalog (parallel keep-alive HTTP in production, sequential when mocked)
        fetch_limit = max(25, min(50, limit_val)) if limit_val > 20 else (16 if var_idx > 0 else 12)
        ok_requests = 0
        failed_requests = 0
        use_parallel = (requests.get is _DEFAULT_REQUESTS_GET) and len(queries) > 1

        def _query_itunes(q_item: Dict[str, Any]) -> Tuple[Dict[str, Any], List[Dict[str, Any]], bool]:
            try:
                resp = self._http_get(
                    "https://itunes.apple.com/search",
                    params={
                        "term": q_item["term"],
                        "entity": "song",
                        "country": clean_region,
                        "limit": fetch_limit,
                    },
                    timeout=(2.5, 4.2),
                )
                if resp.status_code != 200:
                    return q_item, [], False
                results_list = resp.json().get("results", []) or []
                if not results_list and clean_region == "kr":
                    kr_resp = self._http_get(
                        "https://itunes.apple.com/search",
                        params={"term": q_item["term"], "entity": "song", "country": "us", "limit": fetch_limit},
                        timeout=(2.5, 4.2),
                    )
                    if kr_resp.status_code == 200:
                        results_list = kr_resp.json().get("results", []) or []
                return q_item, results_list, True
            except Exception as e:
                logger.debug(f"Recommendation query '{q_item.get('term')}' failed: {e}")
                return q_item, [], False

        stage1_results: List[Tuple[Dict[str, Any], List[Dict[str, Any]], bool]] = []
        if use_parallel:
            with ThreadPoolExecutor(max_workers=min(6, len(queries))) as pool:
                futures = [pool.submit(_query_itunes, q) for q in queries]
                for fut in futures:
                    stage1_results.append(fut.result())
        else:
            for q in queries:
                stage1_results.append(_query_itunes(q))

        for q_item, results_list, is_ok in stage1_results:
            if not is_ok:
                failed_requests += 1
                continue
            ok_requests += 1
            for item in results_list:
                _score_and_append(item, q_item["weight"], q_item["kind"])

        # 2. Expand into frequent collaborating / featured artists for fresh variety (parallel in production)
        ordered_collabs = sorted(discovered_collabs.items(), key=lambda kv: kv[1], reverse=True)
        if var_idx > 0 and len(ordered_collabs) > 2:
            c_shift = var_idx % len(ordered_collabs)
            top_collabs = (ordered_collabs[c_shift:] + ordered_collabs[:c_shift])[:2]
        else:
            top_collabs = ordered_collabs[:2]
        collab_country = "us" if clean_region == "kr" else clean_region
        collab_limit = 18 if limit_val > 24 else 8

        def _query_collab(collab_name: str) -> Tuple[List[Dict[str, Any]], bool]:
            try:
                c_resp = self._http_get(
                    "https://itunes.apple.com/search",
                    params={"term": collab_name, "entity": "song", "country": collab_country, "limit": collab_limit},
                    timeout=(2.2, 3.8),
                )
                if c_resp.status_code == 200:
                    return (c_resp.json().get("results", []) or []), True
                return [], False
            except Exception:
                return [], False

        if top_collabs and len(candidates) < max(limit_val + 10, 26):
            if use_parallel and len(top_collabs) > 1:
                with ThreadPoolExecutor(max_workers=2) as pool:
                    c_futures = [pool.submit(_query_collab, c_name) for c_name, _ in top_collabs]
                    for fut in c_futures:
                        c_items, c_ok = fut.result()
                        if c_ok:
                            ok_requests += 1
                            for item in c_items:
                                _score_and_append(item, 4, "collab")
                        else:
                            failed_requests += 1
            else:
                for collab_name, _cnt in top_collabs:
                    c_items, c_ok = _query_collab(collab_name)
                    if c_ok:
                        ok_requests += 1
                        for item in c_items:
                            _score_and_append(item, 4, "collab")
                    else:
                        failed_requests += 1

        # 3. Blend regional live charts matching user's genres or artists (for freshness)
        try:
            cached_charts = None
            now_mono = time.monotonic()
            with self._cache_lock:
                for (c_reg, _c_lim), (ts, ch_list) in self._chart_cache.items():
                    if c_reg == clean_region and (now_mono - ts) < self._cache_ttl:
                        cached_charts = ch_list
                        break
            if cached_charts:
                for ch in cached_charts:
                    ch_genre = str(ch.get("genre") or "").lower()
                    ch_art = str(ch.get("artist") or "").lower()
                    if (
                        any(a in ch_art for a in seed_artists_lower)
                        or any(g in ch_genre or ch_genre in g for g in seed_genres_lower)
                        or not has_personal_seeds
                    ):
                        _score_and_append(ch, 3, "chart")
        except Exception:
            pass

        if var_idx > 0:
            for c in candidates:
                jitter = ((sum(ord(ch) for ch in c["title"]) + var_idx * 37) % 19) * 0.045
                c["_score"] = float(c.get("_score", 0)) + jitter

        def _assemble_diverse_tracks(pool_items: List[Dict[str, Any]], max_per_art_val: int) -> List[Dict[str, Any]]:
            pool_sorted = sorted(pool_items, key=lambda x: x.get("_score", 0), reverse=True)
            b_map: Dict[str, List[Dict[str, Any]]] = {}
            b_order: List[str] = []
            overflow: List[Dict[str, Any]] = []
            for cand in pool_sorted:
                pa_key = cand.get("_primary_artist") or cand["artist"].lower()
                if pa_key not in b_map:
                    b_map[pa_key] = []
                    b_order.append(pa_key)
                if len(b_map[pa_key]) < max_per_art_val:
                    b_map[pa_key].append(cand)
                else:
                    overflow.append(cand)

            if var_idx > 0 and len(b_order) > 2:
                b_shift = var_idx % min(4, len(b_order))
                b_order = b_order[b_shift:] + b_order[:b_shift]

            out_list: List[Dict[str, Any]] = []
            r_idx = 0
            while len(out_list) < limit_val:
                progressed = False
                for pa_key in b_order:
                    if r_idx < len(b_map[pa_key]):
                        c_clean = {k: v for k, v in b_map[pa_key][r_idx].items() if not k.startswith("_")}
                        c_clean["index"] = len(out_list) + 1
                        out_list.append(c_clean)
                        progressed = True
                        if len(out_list) >= limit_val:
                            break
                if not progressed:
                    break
                r_idx += 1

            # Soft overflow pass if diverse cap still left final list short of requested limit
            if len(out_list) < limit_val and overflow:
                for extra_cand in overflow:
                    c_clean = {k: v for k, v in extra_cand.items() if not k.startswith("_")}
                    c_clean["index"] = len(out_list) + 1
                    out_list.append(c_clean)
                    if len(out_list) >= limit_val:
                        break
            return out_list

        max_per_art = max(1, min(6, int(_max_per_artist or 2)))
        final_tracks: List[Dict[str, Any]] = _assemble_diverse_tracks(candidates, max_per_art)

        # 4. Stage-3 live regional backfill when deep queues (limit >= 20) fall short due to rare seeds/excludes
        if len(final_tracks) < limit_val and limit_val >= 20 and requests.get is _DEFAULT_REQUESTS_GET:
            regional_backfill = {
                "in": ["bollywood top hits", "hindi romantic hits", "punjabi chartbusters", "indian indie hits"],
                "kr": ["k-pop chart hits", "korean r&b hits", "korean ost hits"],
                "jp": ["j-pop top hits", "japanese rock hits", "city pop hits"],
                "gb": ["uk chart hits", "british indie hits", "uk pop essentials"],
                "us": ["top pop hits", "modern r&b hits", "indie chill hits", "alt rock hits"],
            }.get(clean_region, ["top pop hits", "modern r&b hits", "indie chill hits"])
            fill_queries = [
                {"term": term, "weight": 2, "kind": "discovery"}
                for term in regional_backfill
                if term.lower() not in seen_terms
            ][:3]
            if fill_queries:
                try:
                    with ThreadPoolExecutor(max_workers=len(fill_queries)) as pool:
                        futs = [pool.submit(_query_itunes, fq) for fq in fill_queries]
                        for fut in futs:
                            fq_item, fq_res, fq_ok = fut.result()
                            if fq_ok:
                                ok_requests += 1
                                for item in fq_res:
                                    _score_and_append(item, fq_item["weight"], fq_item["kind"])
                            else:
                                failed_requests += 1
                    final_tracks = _assemble_diverse_tracks(candidates, max_per_art)
                except Exception:
                    pass

        if artists and genres:
            reason = f"Inspired by {', '.join(artists[:2])} · {genres[0]}"
        elif artists:
            reason = f"Inspired by {', '.join(artists[:2])}"
        elif has_personal_seeds:
            reason = f"Your {genres[0]} mix"
        else:
            reason = "Curated discovery mix"
        if not final_tracks and failed_requests > 0 and ok_requests == 0:
            return {
                "success": False,
                "error": "Could not reach recommendations while offline or disconnected.",
                "tracks": [],
                "region": clean_region,
            }
        return {"success": True, "tracks": final_tracks, "reason": reason, "region": clean_region}

    @staticmethod
    def _get_time_vibe_meta(clean_region: str, hour: Optional[int] = None) -> Tuple[str, str, str, List[str]]:
        try:
            hr = int(hour) if hour is not None else int(time.localtime().tm_hour)
        except (TypeError, ValueError):
            hr = int(time.localtime().tm_hour)
        hr = hr % 24

        if 5 <= hr < 12:
            slot = "morning"
            title = "Morning Focus & Acoustic"
            subtitle = "Warm acoustic & uplifting starts"
            regional_terms = {
                "in": ["hindi morning acoustic", "indian indie chill", "feel good bollywood"],
                "kr": ["korean indie morning", "k-pop acoustic"],
                "jp": ["japanese acoustic pop", "morning city pop"],
                "gb": ["uk acoustic indie", "morning feel good hits"],
                "us": ["morning acoustic pop", "coffeehouse indie", "feel good chill"],
            }
        elif 12 <= hr < 17:
            slot = "afternoon"
            title = "Afternoon Drive & Energy"
            subtitle = "High-momentum beats & top hits"
            regional_terms = {
                "in": ["punjabi drive hits", "bollywood upbeat dance", "indian pop hits"],
                "kr": ["k-pop upbeat hits", "korean dance energy"],
                "jp": ["j-pop upbeat hits", "j-rock drive"],
                "gb": ["uk upbeat pop", "uk dance energy"],
                "us": ["upbeat pop drive", "workout energy hits", "afternoon groove"],
            }
        elif 17 <= hr < 22:
            slot = "evening"
            title = "Evening Unwind & Soul"
            subtitle = "Smooth R&B, melody & golden hour vibes"
            regional_terms = {
                "in": ["hindi romantic chill", "arijit evening soulful", "indian r&b indie"],
                "kr": ["korean r&b soul", "k-indie evening"],
                "jp": ["japanese r&b city pop", "evening anime ballad"],
                "gb": ["uk soul r&b", "sunset house chill"],
                "us": ["evening r&b soul", "golden hour indie", "smooth sunset pop"],
            }
        else:
            slot = "night"
            title = "Late-Night Chill & Lo-Fi"
            subtitle = "Downtempo, midnight lo-fi & ambient"
            regional_terms = {
                "in": ["hindi lofi chill", "indian sufi night", "bollywood slowed chill"],
                "kr": ["korean lofi midnight", "korean r&b chill"],
                "jp": ["japanese lofi chill", "midnight city pop"],
                "gb": ["uk midnight chill", "uk downtempo electronic"],
                "us": ["late night lo-fi", "midnight chill r&b", "ambient downtempo"],
            }
        return slot, title, subtitle, regional_terms.get(clean_region, regional_terms["us"])

    def get_time_of_day_mix(
        self,
        seed_artists: Optional[List[str]] = None,
        seed_genres: Optional[List[str]] = None,
        exclude_titles: Optional[List[str]] = None,
        limit: int = 14,
        region: str = "us",
        variation: int = 0,
        hour: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Builds a context-aware Morning, Afternoon, Evening, or Late-Night vibe mix."""
        clean_region = self.normalize_region(region)
        slot, title, subtitle, terms = self._get_time_vibe_meta(clean_region, hour)
        var_shift = int(variation or 0) % max(1, len(terms))
        rotated = terms[var_shift:] + terms[:var_shift]
        vibe_queries = [{"term": t, "weight": 5 - idx, "kind": "vibe"} for idx, t in enumerate(rotated[:2])]
        res = self.get_recommendations(
            seed_artists=seed_artists,
            seed_genres=seed_genres,
            exclude_titles=exclude_titles,
            limit=limit,
            region=clean_region,
            variation=variation,
            _extra_queries=vibe_queries,
            _max_per_artist=2,
        )
        res["mix_key"] = slot
        res["mix_title"] = title
        res["mix_subtitle"] = subtitle
        return res

    def get_song_radio(
        self,
        seed_title: str = "",
        seed_artist: str = "",
        seed_genre: str = "",
        exclude_titles: Optional[List[str]] = None,
        limit: int = 45,
        region: str = "us",
        mode: str = "song",
    ) -> Dict[str, Any]:
        """Generates a fast 40-50 track continuous vibe/artist/time-of-day queue inspired by a seed track."""
        try:
            limit_val = max(1, min(60, int(limit or 45)))
        except (TypeError, ValueError):
            limit_val = 45
        clean_title = str(seed_title or "").strip()
        raw_artist = str(seed_artist or "").strip()
        clean_artist = "" if raw_artist.lower() in {"unknown", "unknown artist", "various", "various artists", "n/a", "none", "-"} else raw_artist
        clean_genre = str(seed_genre or "").strip()
        clean_region = self.normalize_region(region)
        clean_mode = "artist" if str(mode or "").strip().lower() == "artist" else "song"

        search_title = re.sub(r"\s*[\(\[](?:official|video|audio|lyrics?|hd|4k|320kbps|flac)[^\)\]]*[\)\]]", "", clean_title, flags=re.IGNORECASE).strip() or clean_title

        excludes: List[str] = []
        if clean_title and clean_mode == "song":
            excludes.append(clean_title)
        if isinstance(exclude_titles, (list, tuple)):
            excludes.extend([str(x).strip() for x in exclude_titles if str(x).strip()])
        excluded_raw = {x.lower() for x in excludes}
        excluded_canon = {self._canonical_title(x) for x in excludes if self._canonical_title(x)}

        artist_parts = self._split_artists(clean_artist) if clean_artist else []
        primary_artist = artist_parts[0] if artist_parts else clean_artist
        vibe_slot, _vtitle, _vsub, time_terms = self._get_time_vibe_meta(clean_region)

        label = (
            f"{primary_artist} Radio"
            if clean_mode == "artist" and primary_artist
            else (f"{clean_title} Radio" if clean_title else (f"{primary_artist} Radio" if primary_artist else "BeatVault Vibe Queue"))
        )

        # Serve sub-5ms from in-memory TTL radio cache when available
        cache_key = (
            self._canonical_title(clean_title) or clean_title.lower(),
            primary_artist.lower(),
            clean_genre.lower(),
            clean_region,
            f"{clean_mode}:{vibe_slot}",
            limit_val,
        )
        now_mono = time.monotonic()
        with self._cache_lock:
            cached = self._radio_cache.get(cache_key)
            if cached and (now_mono - cached[0]) < 300.0 and requests.get is _DEFAULT_REQUESTS_GET:
                filtered_cached = []
                for tr in cached[1].get("tracks", []):
                    t_title = str(tr.get("title") or "").strip()
                    tl = t_title.lower()
                    tc = self._canonical_title(t_title)
                    if tl in excluded_raw or (tc and tc in excluded_canon):
                        continue
                    filtered_cached.append(dict(tr, index=len(filtered_cached) + 1))
                if len(filtered_cached) >= min(10, limit_val):
                    res_copy = dict(cached[1])
                    res_copy["tracks"] = filtered_cached[:limit_val]
                    res_copy["cached"] = True
                    return res_copy

        extra_q: List[Dict[str, Any]] = []
        if search_title and primary_artist and clean_mode == "song":
            extra_q.append({"term": f"{search_title} {primary_artist}", "weight": 4, "kind": "seed"})
        elif search_title and clean_mode == "song":
            extra_q.append({"term": search_title, "weight": 4, "kind": "seed"})
        if primary_artist:
            extra_q.append({"term": f"{primary_artist} top", "weight": 6, "kind": "artist"})
        for co in artist_parts[1:3]:
            extra_q.append({"term": co, "weight": 5, "kind": "collab"})
        if not extra_q and clean_genre:
            extra_q.append({"term": f"{clean_genre} hits", "weight": 4, "kind": "genre"})
        if limit_val >= 25 and time_terms:
            for t_idx, t_term in enumerate(time_terms[:2]):
                extra_q.append({"term": t_term, "weight": max(2, 3 - t_idx), "kind": "vibe"})

        seed_genres_arg = [clean_genre] if (clean_genre and clean_genre.lower() not in _GENERIC_GENRES) else []
        res = self.get_recommendations(
            seed_artists=artist_parts[:2] or ([primary_artist] if primary_artist else []),
            seed_genres=seed_genres_arg,
            exclude_titles=excludes,
            limit=limit_val,
            region=clean_region,
            variation=1 if clean_mode == "song" else 0,
            _extra_queries=extra_q or None,
            _max_per_artist=5 if limit_val >= 35 else 3,
        )
        res["radio_title"] = label
        res["seed_title"] = clean_title
        res["seed_artist"] = clean_artist
        res["mode"] = clean_mode
        res["vibe_slot"] = vibe_slot

        if res.get("success") and res.get("tracks"):
            with self._cache_lock:
                if len(self._radio_cache) >= 32:
                    oldest_key = min(self._radio_cache.items(), key=lambda kv: kv[1][0])[0]
                    self._radio_cache.pop(oldest_key, None)
                self._radio_cache[cache_key] = (time.monotonic(), copy.deepcopy(res))
        return res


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
            "file_path", "filePath", "destination_file", "source", "quality",
            "is_flac", "isFlac", "has_lrc", "bitrate", "size_bytes", "addedAt", "added_at",
        )
        cleaned = {}
        for k in allowed:
            if k not in track or track[k] is None:
                continue
            val = track[k]
            if k == "cover_data_url" and isinstance(val, str) and val.startswith("data:") and len(val) > 1024:
                continue
            cleaned[k] = val
        raw_added = cleaned.pop("added_at", None)
        if "addedAt" not in cleaned and raw_added is not None:
            cleaned["addedAt"] = raw_added
        if "addedAt" in cleaned:
            try:
                added_num = int(float(cleaned["addedAt"]))
                if added_num > 0:
                    cleaned["addedAt"] = added_num
                else:
                    cleaned.pop("addedAt", None)
            except (TypeError, ValueError):
                cleaned.pop("addedAt", None)
        cleaned["title"] = title
        cleaned["artist"] = str(track.get("artist") or "Unknown Artist").strip()
        return cleaned

    @staticmethod
    def _sanitize_playlist_cover(raw_cover: Any) -> str:
        """Sanitizes playlist cover URI or bounded raster image data URL."""
        val = str(raw_cover or "").strip()
        if not val or len(val) > 360000:
            return ""
        low = val.lower()
        if low.startswith(("https://", "http://", "/api/", "assets/", "../assets/")):
            return val
        if low.startswith(("data:image/jpeg;base64,", "data:image/jpg;base64,", "data:image/png;base64,", "data:image/webp;base64,")):
            return val
        return ""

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
            cover_url = cls._sanitize_playlist_cover(item.get("cover_url") or item.get("coverUrl") or item.get("coverDataUrl") or item.get("cover_data_url") or "")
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
            try:
                updated_at = int(item.get("updatedAt") or item.get("updated_at") or created_at)
            except (TypeError, ValueError):
                updated_at = created_at
            entry: Dict[str, Any] = {
                "id": pid,
                "name": name,
                "description": desc,
                "tracks": tracks,
                "createdAt": created_at,
                "updatedAt": updated_at,
            }
            if cover_url:
                entry["cover_url"] = cover_url
            result.append(entry)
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
        dropped_covers = 0
        if isinstance(playlists, list):
            for it in playlists[:200]:
                if isinstance(it, dict):
                    raw_c = str(it.get("cover_url") or it.get("coverUrl") or it.get("coverDataUrl") or it.get("cover_data_url") or "").strip()
                    if raw_c and len(raw_c) > 360000:
                        dropped_covers += 1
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
        return {"success": True, "playlists": clean, "count": len(clean), "dropped_covers": dropped_covers}
