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
    r"\s*[\(\[](?:feat\.?|ft\.?|with|from|remix|slowed|reverb|sped[\s-]?up|lofi|lo-fi|acoustic|unplugged|"
    r"live|deluxe|bonus(?:\s+track)?|extended|instrumental|remaster(?:ed)?|radio\s*edit|version|explicit|clean)[^\)\]]*[\)\]]",
    re.IGNORECASE,
)

_MOOD_AUDIO_KEYWORDS: Dict[str, Tuple[Tuple[str, ...], Tuple[str, ...]]] = {
    "focus": (
        ("lofi", "lo-fi", "instrumental", "ambient", "piano", "study", "focus", "calm", "soft", "flute", "meditation", "classical", "synth", "chill"),
        ("workout", "gym", "club", "party", "bhangra", "phonk", "heavy metal", "hardstyle", "headbang", "dj mix"),
    ),
    "sleep": (
        ("sleep", "ambient", "lullaby", "meditation", "piano", "calm", "flute", "relaxing", "peaceful", "soft", "rain", "acoustic"),
        ("workout", "gym", "party", "dance", "club", "edm", "bhangra", "trap", "rap", "rock", "metal", "phonk"),
    ),
    "acoustic": (
        ("acoustic", "unplugged", "folk", "singer/songwriter", "ballad", "guitar", "sufi", "soulful", "indie", "warm"),
        ("edm", "hardstyle", "club", "dj mix", "phonk", "heavy metal", "techno"),
    ),
    "chill": (
        ("chill", "lofi", "lo-fi", "r&b", "soul", "indie", "downtempo", "midnight", "late night", "mellow", "acoustic", "smooth", "sufi"),
        ("gym", "workout", "hardstyle", "heavy metal", "phonk", "edm"),
    ),
    "workout": (
        ("workout", "gym", "cardio", "running", "pump", "hip-hop", "hip hop", "rap", "trap", "edm", "dance", "punjabi", "bhangra", "rock", "energy", "phonk"),
        ("sleep", "lullaby", "meditation", "ambient", "lofi", "study"),
    ),
    "party": (
        ("party", "dance", "club", "disco", "bhangra", "punjabi", "bollywood", "edm", "pop", "upbeat", "house", "groove"),
        ("sleep", "lullaby", "meditation", "ambient", "sad"),
    ),
    "romantic": (
        ("romantic", "love", "valentine", "soul", "ballad", "acoustic", "r&b", "bollywood", "melody", "duet", "ishq", "pyar"),
        ("heavy metal", "gym", "phonk", "hardstyle", "workout"),
    ),
    "sad": (
        ("sad", "heartbreak", "slowed", "ballad", "lonely", "melancholy", "rain", "acoustic", "sufi", "unplugged", "broken"),
        ("party", "club", "bhangra", "workout", "gym", "edm"),
    ),
}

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
        self._daily_mix_cache: Dict[Tuple[Any, ...], Tuple[float, Dict[str, Any]]] = {}
        self._radar_cache: Dict[Tuple[Any, ...], Tuple[float, Dict[str, Any]]] = {}
        self._mood_cache: Dict[Tuple[Any, ...], Tuple[float, Dict[str, Any]]] = {}
        self._artist_hub_cache: Dict[Tuple[str, str, int], Tuple[float, Dict[str, Any]]] = {}
        self._home_playlists_cache: Dict[Tuple[Any, ...], Tuple[float, Dict[str, Any]]] = {}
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
        s = re.sub(
            r"\s*-\s*(?:slowed|reverb|remix|sped[\s-]?up|lofi|lo-fi|acoustic|unplugged|live|"
            r"deluxe|instrumental|remaster(?:ed)?|radio\s*edit|version|from\b).*$",
            "",
            s,
            flags=re.IGNORECASE,
        )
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

    @staticmethod
    def _estimate_audio_profile(track: Dict[str, Any]) -> Tuple[float, float, float]:
        """Infers lightweight (energy, valence, acousticness) coordinates for smooth playlist sequencing."""
        hay = " ".join([
            str(track.get("genre") or ""),
            str(track.get("title") or ""),
            str(track.get("album") or ""),
            str(track.get("match_reason") or ""),
        ]).lower()
        dur_ms = int(track.get("duration_ms") or 0)
        if not dur_ms and track.get("duration_sec"):
            try:
                dur_ms = int(float(track.get("duration_sec") or 0) * 1000)
            except (TypeError, ValueError):
                dur_ms = 0

        energy = 0.56
        valence = 0.54
        acoustic = 0.34

        if any(k in hay for k in ("workout", "gym", "edm", "dance", "house", "techno", "bhangra", "trap", "phonk", "metal", "party", "upbeat")):
            energy += 0.28
            acoustic -= 0.20
            valence += 0.14
        elif any(k in hay for k in ("hip-hop", "hip hop", "rap", "punjabi", "rock", "punk", "pop")):
            energy += 0.14
            acoustic -= 0.12

        if any(k in hay for k in ("sleep", "ambient", "lullaby", "meditation", "piano", "flute", "classical")):
            energy -= 0.32
            acoustic += 0.42
            valence -= 0.06
        elif any(k in hay for k in ("lofi", "lo-fi", "chill", "acoustic", "unplugged", "indie", "folk", "singer/songwriter", "sufi", "ghazal", "ballad")):
            energy -= 0.20
            acoustic += 0.32

        if any(k in hay for k in ("sad", "heartbreak", "lonely", "dark", "melancholy", "slowed")):
            valence -= 0.24
            energy -= 0.08
        elif any(k in hay for k in ("romantic", "love", "sunny", "feel good", "happy", "celebrat")):
            valence += 0.22

        if 120000 <= dur_ms <= 205000:
            energy += 0.04
        elif dur_ms >= 310000:
            energy -= 0.04

        return (
            max(0.05, min(0.98, energy)),
            max(0.05, min(0.98, valence)),
            max(0.05, min(0.98, acoustic)),
        )

    @classmethod
    def _audio_transition_cost(cls, prev_track: Dict[str, Any], cand_track: Dict[str, Any]) -> float:
        e1, v1, a1 = prev_track.get("_audio_vec") or cls._estimate_audio_profile(prev_track)
        e2, v2, a2 = cand_track.get("_audio_vec") or cls._estimate_audio_profile(cand_track)
        genre_same = str(prev_track.get("genre") or "").lower() == str(cand_track.get("genre") or "").lower()
        cost = 0.55 * abs(e1 - e2) + 0.28 * abs(a1 - a2) + 0.17 * abs(v1 - v2)
        if genre_same and str(cand_track.get("genre") or "").lower() not in _GENERIC_GENRES:
            cost -= 0.06
        return max(0.0, cost)

    @staticmethod
    def _mood_congruence_bonus(item_dict: Dict[str, Any], mood_constraint: str) -> float:
        mc = str(mood_constraint or "").strip().lower()
        spec = _MOOD_AUDIO_KEYWORDS.get(mc)
        if not spec:
            return 0.0
        pos_kws, neg_kws = spec
        hay = " ".join([
            str(item_dict.get("trackName") or item_dict.get("title") or ""),
            str(item_dict.get("primaryGenreName") or item_dict.get("genre") or ""),
            str(item_dict.get("collectionName") or item_dict.get("album") or ""),
            str(item_dict.get("artistName") or item_dict.get("artist") or ""),
        ]).lower()
        delta = 0.0
        for kw in pos_kws:
            if kw in hay:
                delta += 1.4
                break
        if sum(1 for kw in pos_kws if kw in hay) >= 2:
            delta += 0.9
        if any(nkw in hay for nkw in neg_kws):
            delta -= 6.2
        return delta

    @classmethod
    def _sequence_tracks_with_pacing(
        cls,
        pool_items: List[Dict[str, Any]],
        limit_val: int,
        max_per_art_val: int,
        mix_mode: str = "balanced",
        var_idx: int = 0,
    ) -> List[Dict[str, Any]]:
        """
        Spotify/YouTube-style playlist sequencer:
        1) Enforces explore/exploit artist budgets,
        2) Applies multi-step artist cooldown window (3 tracks when catalog allows),
        3) Interleaves familiar anchors & discovery gems by mix_mode,
        4) Smooths adjacent energy/acoustic jumps along an engaging listening arc.
        """
        clean_mode = mix_mode if mix_mode in ("balanced", "familiar", "discover") else "balanced"
        annotated: List[Dict[str, Any]] = []
        for raw in (pool_items or []):
            c = dict(raw)
            sc = float(c.get("_score", 0.0))
            is_fam = bool(c.get("_is_top_seed") or str(c.get("_source_kind", "")).startswith(("artist", "seed")))
            is_fresh = bool(str(c.get("_source_kind", "")) in ("collab", "discovery", "chart"))
            if clean_mode == "familiar":
                sc += (1.8 if is_fam else (-0.8 if is_fresh else 0.0))
            elif clean_mode == "discover":
                sc += (1.9 if is_fresh else (-1.3 if is_fam else 0.2))
            c["_eff_score"] = sc
            c["_is_fam"] = is_fam
            c["_audio_vec"] = c.get("_audio_vec") or cls._estimate_audio_profile(c)
            annotated.append(c)

        pool_sorted = sorted(annotated, key=lambda x: x.get("_eff_score", 0.0), reverse=True)
        b_map: Dict[str, List[Dict[str, Any]]] = {}
        b_order: List[str] = []
        overflow: List[Dict[str, Any]] = []
        eff_art_cap = max(1, max_per_art_val - 1) if (clean_mode == "discover" and max_per_art_val >= 2) else max_per_art_val

        for cand in pool_sorted:
            pa_key = cand.get("_primary_artist") or str(cand.get("artist") or "").lower()
            art_budget = eff_art_cap
            if clean_mode != "discover" and limit_val >= 35 and cand.get("_is_top_seed"):
                art_budget = eff_art_cap + 1
            if pa_key not in b_map:
                b_map[pa_key] = []
                b_order.append(pa_key)
            if len(b_map[pa_key]) < art_budget:
                b_map[pa_key].append(cand)
            else:
                overflow.append(cand)

        if var_idx > 0 and len(b_order) > 2:
            b_shift = var_idx % min(5, len(b_order))
            b_order = b_order[b_shift:] + b_order[:b_shift]

        diverse_pool: List[Dict[str, Any]] = []
        r_idx = 0
        max_pool_size = min(len(pool_sorted), max(limit_val + 12, limit_val * 2))
        while len(diverse_pool) < max_pool_size:
            progressed = False
            for pa_key in b_order:
                if r_idx < len(b_map[pa_key]):
                    diverse_pool.append(b_map[pa_key][r_idx])
                    progressed = True
                    if len(diverse_pool) >= max_pool_size:
                        break
            if not progressed:
                break
            r_idx += 1

        if len(diverse_pool) < limit_val and overflow:
            for extra in overflow:
                diverse_pool.append(extra)
                if len(diverse_pool) >= limit_val + 6:
                    break

        unique_arts = len({c.get("_primary_artist") or str(c.get("artist") or "").lower() for c in diverse_pool})
        cooldown = 3 if unique_arts >= 6 else (2 if unique_arts >= 3 else 1)

        if var_idx > 0 and len(diverse_pool) > 3:
            rot = (var_idx * 2) % min(len(diverse_pool) - 1, 7)
            diverse_pool = diverse_pool[rot:] + diverse_pool[:rot]

        pending = diverse_pool[:]
        spaced: List[Dict[str, Any]] = []
        max_raw_score = max([float(x.get("_eff_score", 1.0)) for x in pending] or [1.0]) or 1.0

        while pending and len(spaced) < limit_val:
            pos = len(spaced)
            # Determine explore/exploit pacing target for this slot
            want_familiar = True if pos < 2 else (
                True if clean_mode == "familiar" and (pos % 4 != 3) else
                (False if clean_mode == "discover" and (pos % 4 != 0) else (pos % 3 != 2))
            )
            recent_artists = {
                (spaced[-k].get("_primary_artist") or str(spaced[-k].get("artist") or "").lower())
                for k in range(1, min(cooldown, len(spaced)) + 1)
            }
            last_art = (spaced[-1].get("_primary_artist") or str(spaced[-1].get("artist") or "").lower()) if spaced else ""

            eligible = [i for i, it in enumerate(pending) if (it.get("_primary_artist") or str(it.get("artist") or "").lower()) not in recent_artists]
            if not eligible and cooldown > 1:
                eligible = [i for i, it in enumerate(pending) if (it.get("_primary_artist") or str(it.get("artist") or "").lower()) != last_art]
            if not eligible:
                eligible = list(range(len(pending)))

            prev_tr = spaced[-1] if spaced else None
            best_i = eligible[0]
            best_val = -1e9
            for idx_cand in eligible[:min(len(eligible), 18)]:
                cand = pending[idx_cand]
                norm_sc = float(cand.get("_eff_score", 0.0)) / max_raw_score
                val = norm_sc
                if pos > 0:
                    val += (0.22 if cand.get("_is_fam") == want_familiar else -0.05)
                if prev_tr is not None:
                    val -= 0.42 * cls._audio_transition_cost(prev_tr, cand)
                # Subtle position stability so strong opening hooks sit near the front
                val -= idx_cand * 0.018
                if val > best_val:
                    best_val = val
                    best_i = idx_cand

            picked = pending.pop(best_i)
            spaced.append(picked)

        out: List[Dict[str, Any]] = []
        for idx_out, item in enumerate(spaced, start=1):
            c_clean = {k: v for k, v in item.items() if not k.startswith("_")}
            c_clean["index"] = idx_out
            out.append(c_clean)
        return out

    @staticmethod
    def _parse_playlist_prompt(prompt: str, vibe_key: str, region: str) -> Dict[str, Any]:
        """Extracts mood, era decade, energy style, discovery intent, and scene hints from a playlist prompt."""
        raw = str(prompt or "").strip()
        vb = str(vibe_key or "").strip().lower()
        hay = f"{vb} {raw}".lower()

        mood_map = [
            ("workout", ("workout", "gym", "running", "run", "cardio", "pump", "beast", "fitness", "hype")),
            ("focus", ("focus", "study", "coding", "work", "reading", "deep work", "concentrate")),
            ("sleep", ("sleep", "meditation", "calm", "bedtime", "peace", "lullaby", "ambient")),
            ("party", ("party", "dance", "club", "dj", "saturday", "bhangra", "celebrat")),
            ("romantic", ("romantic", "love", "date", "valentine", "crush", "pyar", "ishq")),
            ("sad", ("sad", "heartbreak", "breakup", "cry", "lonely", "alone", "dard", "bewafa")),
            ("acoustic", ("acoustic", "unplugged", "rain", "rainy", "coffee", "guitar", "folk")),
            ("chill", ("chill", "lofi", "lo-fi", "night", "drive", "midnight", "relax", "sunset", "evening", "late")),
        ]
        detected_mood = ""
        for mk, kws in mood_map:
            if any(re.search(rf"\b{re.escape(kw)}\b", hay) if len(kw) <= 4 else (kw in hay) for kw in kws):
                detected_mood = mk
                break

        era_year = ""
        if re.search(r"\b(?:19)?70s\b", hay):
            era_year = "1970s"
        elif re.search(r"\b(?:19)?80s\b", hay):
            era_year = "1980s"
        elif re.search(r"\b(?:19)?90s\b|\bclassic\b|\bretro\b|\bpurane\b|\bold\s+songs?\b", hay):
            era_year = "1990s"
        elif re.search(r"\b2000s\b|\b00s\b", hay):
            era_year = "2000s"
        elif re.search(r"\b2010s\b|\b10s\b", hay):
            era_year = "2010s"

        wants_discover = any(w in hay for w in ("discover", "new", "fresh", "hidden", "radar", "unknown"))
        scene_terms: List[str] = []
        if raw:
            scene_terms.append(raw)
        elif vb and vb not in ("taste", "my_taste", "balanced", "discover", "discovery"):
            scene_terms.append(f"{vb} hits")

        if era_year and not raw:
            base_lang = "bollywood hindi" if region == "in" else ("k-pop" if region == "kr" else ("j-pop" if region == "jp" else ""))
            scene_terms.append(f"{era_year} {base_lang} hits".strip())
        elif era_year and era_year not in hay:
            scene_terms.append(f"{era_year} hits")

        return {
            "mood": detected_mood,
            "era": era_year,
            "wants_discover": wants_discover,
            "scene_terms": scene_terms,
        }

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
                if item.get("releaseDate") and not t.get("release_date"):
                    t["release_date"] = str(item.get("releaseDate") or "")[:10]
        except Exception as lookup_err:
            logger.debug(f"Batch duration lookup skipped: {lookup_err}")

    def get_recommendations(
        self,
        seed_artists: Optional[List[str]] = None,
        seed_genres: Optional[List[str]] = None,
        exclude_titles: Optional[List[str]] = None,
        limit: int = 50,
        region: str = "us",
        variation: int = 0,
        _extra_queries: Optional[List[Dict[str, Any]]] = None,
        _max_per_artist: int = 3,
        avoid_artists: Optional[List[str]] = None,
        artist_profiles: Optional[List[Dict[str, Any]]] = None,
        mix_mode: str = "balanced",
        _mood_constraint: str = "",
        _era_hint: str = "",
    ) -> Dict[str, Any]:
        """
        High-accuracy personalized mix combining weighted listening seeds (plays, favorites,
        playlists, vault library), collaborator expansion, multi-signal rank reinforcement,
        canonical fuzzy deduplication, mood congruence, skip suppression, and smooth energy pacing.
        """
        try:
            limit_val = max(1, min(60, int(limit or 50)))
        except (TypeError, ValueError):
            limit_val = 50

        try:
            var_idx = max(0, int(variation or 0))
        except (TypeError, ValueError):
            var_idx = 0

        clean_mix_mode = str(mix_mode or "balanced").strip().lower()
        if clean_mix_mode not in ("balanced", "familiar", "discover"):
            clean_mix_mode = "balanced"
        clean_mood_c = str(_mood_constraint or "").strip().lower()
        clean_era = str(_era_hint or "").strip()

        clean_region = self.normalize_region(region)

        def _coerce_str_list(val: Any) -> List[str]:
            if not val:
                return []
            if isinstance(val, str):
                return [p.strip() for p in val.split(",") if p.strip()]
            if isinstance(val, (list, tuple, set)):
                return [str(x).strip() for x in val if str(x).strip()]
            return []

        avoid_artists_lower = set()
        for raw_av in _coerce_str_list(avoid_artists):
            avoid_artists_lower.add(raw_av.lower())
            for part in self._split_artists(raw_av):
                if part:
                    avoid_artists_lower.add(part.lower())

        profile_weights: Dict[str, float] = {}
        slot_weights: Dict[str, float] = {}
        for p_entry in (artist_profiles or []):
            if isinstance(p_entry, dict):
                pa = str(p_entry.get("artist") or p_entry.get("name") or "").strip()
                try:
                    ps = float(p_entry.get("score") or p_entry.get("weight") or 2.0)
                except (TypeError, ValueError):
                    ps = 2.0
                try:
                    ss = float(p_entry.get("slot_score") or 0.0)
                except (TypeError, ValueError):
                    ss = 0.0
                if pa and pa.lower() not in avoid_artists_lower:
                    for part in self._split_artists(pa):
                        pl = part.lower()
                        profile_weights[pl] = max(profile_weights.get(pl, 0.0), ps)
                        if ss > 0:
                            slot_weights[pl] = max(slot_weights.get(pl, 0.0), ss)

        raw_artists = _coerce_str_list(seed_artists)
        artists: List[str] = []
        seen_art = set()
        max_seed_artists = 8 if limit_val >= 25 else 6
        for raw_a in raw_artists:
            for part in self._split_artists(raw_a):
                pl = part.lower()
                if pl not in seen_art and pl not in avoid_artists_lower and pl not in ("various artists", "unknown", "unknown artist"):
                    seen_art.add(pl)
                    artists.append(part)
                if len(artists) >= max_seed_artists:
                    break
            if len(artists) >= max_seed_artists:
                break

        genres: List[str] = []
        seen_gen = set()
        max_seed_genres = 6 if limit_val >= 25 else 4
        for raw_g in _coerce_str_list(seed_genres):
            gs = str(raw_g).strip()
            gl = gs.lower()
            if gs and gl not in _GENERIC_GENRES and gl not in seen_gen:
                seen_gen.add(gl)
                genres.append(gs)
            if len(genres) >= max_seed_genres:
                break

        excluded_raw = {t.lower() for t in _coerce_str_list(exclude_titles)}
        excluded_canon = {self._canonical_title(t) for t in excluded_raw if self._canonical_title(t)}

        has_personal_seeds = bool(artists or genres)
        rot_artists = (artists[var_idx % len(artists):] + artists[:var_idx % len(artists)]) if (var_idx > 0 and len(artists) > 1) else artists
        rot_genres = (genres[var_idx % len(genres):] + genres[:var_idx % len(genres)]) if (var_idx > 0 and len(genres) > 1) else genres
        queries: List[Dict[str, Any]] = []
        if isinstance(_extra_queries, list) and _extra_queries:
            queries.extend([q for q in _extra_queries if isinstance(q, dict) and q.get("term")])
        seed_q_cap = 5 if limit_val >= 25 else 4
        for idx, a in enumerate(rot_artists[:seed_q_cap]):
            # Higher weight to top-ranked favorite/recently played artists
            queries.append({"term": a, "weight": max(3, 6 - idx), "kind": "artist"})
        genre_q_cap = 3 if limit_val >= 25 else 2
        for g in rot_genres[:genre_q_cap]:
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
                    {"term": "korean drama ost hits", "weight": 2, "kind": "discovery"},
                ]
            elif clean_region == "jp":
                fallback_pool = [
                    {"term": "j-pop top hits", "weight": 2, "kind": "discovery"},
                    {"term": "japanese city pop chill", "weight": 2, "kind": "discovery"},
                    {"term": "j-rock anime hits", "weight": 2, "kind": "discovery"},
                    {"term": "japanese indie pop", "weight": 2, "kind": "discovery"},
                ]
            elif clean_region == "gb":
                fallback_pool = [
                    {"term": "uk top pop hits", "weight": 2, "kind": "discovery"},
                    {"term": "uk house dance chill", "weight": 2, "kind": "discovery"},
                    {"term": "uk indie alternative", "weight": 2, "kind": "discovery"},
                    {"term": "british r&b soul", "weight": 2, "kind": "discovery"},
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
            fb_take = 4 if limit_val >= 25 else 3
            queries = (fallback_pool[rot_start:] + fallback_pool[:rot_start])[:fb_take]

        dedup_queries: List[Dict[str, Any]] = []
        seen_terms = set()
        for q_entry in queries:
            tk = str(q_entry.get("term") or "").strip().lower()
            if tk and tk not in seen_terms:
                seen_terms.add(tk)
                dedup_queries.append(q_entry)
        queries = dedup_queries

        candidates_map: Dict[str, Dict[str, Any]] = {}
        seed_artists_lower = {a.lower() for a in artists}
        top_seed_lower = {a.lower() for a in artists[:3]}
        seed_genres_lower = {g.lower() for g in genres}
        discovered_collabs: Dict[str, int] = {}

        def _is_excluded(title_val: str) -> bool:
            tl = title_val.lower()
            tc = self._canonical_title(title_val)
            return tl in excluded_raw or (tc and tc in excluded_canon)

        def _score_and_append(item_dict: Dict[str, Any], base_weight: float, source_kind: str, rank_idx: int = 0) -> None:
            title = str(item_dict.get("trackName") or item_dict.get("title") or "").strip()
            artist = str(item_dict.get("artistName") or item_dict.get("artist") or "").strip()
            if not title or not artist or _is_excluded(title):
                return
            if _NOISE_VARIANT_RE.search(title):
                return
            split_parts = self._split_artists(artist)
            if avoid_artists_lower and (
                artist.lower() in avoid_artists_lower
                or any(p.lower() in avoid_artists_lower for p in split_parts)
            ):
                return

            if "trackTimeMillis" in item_dict or "trackName" in item_dict:
                dur_ms, dur_fmt = self._format_duration(item_dict.get("trackTimeMillis", 0))
                artwork = self._upgrade_artwork(str(item_dict.get("artworkUrl100") or ""))
                genre = str(item_dict.get("primaryGenreName") or "Music")
                album = str(item_dict.get("collectionName") or "Single")
                preview = str(item_dict.get("previewUrl") or "")
                rel_date = str(item_dict.get("releaseDate") or "")[:10]
                tid = f"rec_{item_dict.get('trackId', len(candidates_map) + 1)}"
            else:
                dur_ms = int(item_dict.get("duration_ms") or 0)
                dur_fmt = str(item_dict.get("duration_formatted") or "--:--")
                artwork = str(item_dict.get("cover_url") or "")
                genre = str(item_dict.get("genre") or "Music")
                album = str(item_dict.get("album") or "Top Charts")
                preview = str(item_dict.get("audio_preview") or "")
                rel_date = str(item_dict.get("release_date") or "")[:10]
                tid = str(item_dict.get("id") or f"rec_chart_{len(candidates_map) + 1}")

            # Filter short ringtones/intros & extra-long megamixes when real duration exists
            if 0 < dur_ms < 55000 or dur_ms > 840000:
                return

            canon_t = self._canonical_title(title)
            primary_a = (split_parts or [artist])[0].lower()
            key = f"{primary_a}|{canon_t or title.lower()}"

            score = float(base_weight) + max(0.0, 2.2 - rank_idx * 0.06)
            match_tags: List[str] = []

            artist_parts_low = [p.lower() for p in split_parts]
            matched_seed_art = next((a for a in artists if a.lower() in artist_parts_low or a.lower() in artist.lower()), "")
            if matched_seed_art:
                aff = profile_weights.get(matched_seed_art.lower(), 0.0)
                s_aff = slot_weights.get(matched_seed_art.lower(), 0.0)
                score += 2.6 + (min(1.6, aff * 0.14) if aff > 0 else 0.0) + (min(1.4, s_aff * 0.28) if s_aff > 0 else 0.0)
                match_tags.append(f"Because you listen to {matched_seed_art}")
                for co in split_parts:
                    cl = co.lower()
                    if cl not in seed_artists_lower and cl not in avoid_artists_lower:
                        discovered_collabs[co] = discovered_collabs.get(co, 0) + 1
            elif clean_mix_mode == "discover" and source_kind in ("collab", "discovery"):
                score += 0.9

            if clean_mix_mode != "discover" and album and album.lower() not in ("single", "top charts", "music", "unknown"):
                # Soundtrack / movie album clustering cue (JioSaavn-style composer/film cohesion)
                if any(a.lower() in album.lower() for a in artists[:4]):
                    score += 0.45

            genre_low = genre.lower()
            matched_seed_gen = next((g for g in genres if g.lower() in genre_low or genre_low in g.lower()), "")
            if matched_seed_gen:
                score += 3.0
                if not match_tags:
                    match_tags.append(f"Matches your {genre} taste")

            if source_kind == "chart":
                score += 2.6
                if not match_tags:
                    match_tags.append(f"Trending in {genre}")
            elif source_kind == "collab":
                score += 1.4
                if not match_tags:
                    match_tags.append(f"Similar vibe in {genre}" if genre.lower() not in _GENERIC_GENRES else "Similar vibe match")

            if 120000 <= dur_ms <= 360000:
                score += 0.8
            elif dur_ms >= 90000:
                score += 0.5
            if clean_era and len(clean_era) >= 3 and rel_date.startswith(clean_era[:3]):
                score += 2.1
            elif not clean_era:
                if rel_date >= "2025":
                    score += (1.6 if clean_mix_mode == "discover" else 1.0)
                elif rel_date >= "2023":
                    score += (0.9 if clean_mix_mode == "discover" else 0.6)

            if clean_mood_c:
                m_delta = self._mood_congruence_bonus(item_dict, clean_mood_c)
                if m_delta <= -5.0 and not matched_seed_art:
                    return
                score += m_delta

            best_reason = match_tags[0] if match_tags else (f"Recommended {genre}" if genre.lower() not in _GENERIC_GENRES else "Curated for your mix")

            if key in candidates_map:
                existing = candidates_map[key]
                # Cross-signal reinforcement boosts tracks validated across multiple seeds/charts
                existing["_score"] = float(existing.get("_score", 0.0)) + min(2.4, score * 0.42)
                if source_kind in ("artist", "seed"):
                    existing["_is_top_seed"] = True
                if match_tags and str(existing.get("match_reason", "")).startswith(("Recommended", "Curated")):
                    existing["match_reason"] = best_reason
                if not existing.get("cover_url") and artwork:
                    existing["cover_url"] = artwork
                if not existing.get("audio_preview") and preview:
                    existing["audio_preview"] = preview
                return

            c_entry = {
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
                "match_reason": best_reason,
                "source": "online",
                "status": "queued",
                "status_message": "Recommended",
                "progress": 0,
                "selected": True,
                "duplicate_info": None,
                "_primary_artist": primary_a,
                "_is_top_seed": bool(primary_a in top_seed_lower or source_kind in ("artist", "seed")),
                "_source_kind": source_kind,
                "_score": score,
            }
            c_entry["_audio_vec"] = self._estimate_audio_profile(c_entry)
            candidates_map[key] = c_entry

        # 1. Fetch seed-based candidates from catalog (parallel keep-alive HTTP in production, sequential when mocked)
        fetch_limit = 50 if limit_val >= 25 else (max(25, min(50, limit_val)) if limit_val > 20 else (16 if var_idx > 0 else 12))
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
                    timeout=(2.5, 4.5),
                )
                if resp.status_code != 200:
                    return q_item, [], False
                results_list = resp.json().get("results", []) or []
                if not results_list and clean_region == "kr":
                    kr_resp = self._http_get(
                        "https://itunes.apple.com/search",
                        params={"term": q_item["term"], "entity": "song", "country": "us", "limit": fetch_limit},
                        timeout=(2.5, 4.5),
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
            for r_i, item in enumerate(results_list):
                _score_and_append(item, q_item["weight"], q_item["kind"], rank_idx=r_i)

        # 2. Expand into frequent collaborating / featured artists for fresh variety (parallel in production)
        ordered_collabs = sorted(discovered_collabs.items(), key=lambda kv: kv[1], reverse=True)
        collab_pick_cap = 4 if limit_val >= 25 else 2
        if var_idx > 0 and len(ordered_collabs) > 2:
            c_shift = var_idx % len(ordered_collabs)
            top_collabs = (ordered_collabs[c_shift:] + ordered_collabs[:c_shift])[:collab_pick_cap]
        else:
            top_collabs = ordered_collabs[:collab_pick_cap]
        collab_country = "us" if clean_region == "kr" else clean_region
        collab_limit = 22 if limit_val >= 25 else 8

        def _query_collab(collab_name: str) -> Tuple[List[Dict[str, Any]], bool]:
            try:
                c_resp = self._http_get(
                    "https://itunes.apple.com/search",
                    params={"term": collab_name, "entity": "song", "country": collab_country, "limit": collab_limit},
                    timeout=(2.2, 4.0),
                )
                if c_resp.status_code == 200:
                    return (c_resp.json().get("results", []) or []), True
                return [], False
            except Exception:
                return [], False

        if top_collabs and len(candidates_map) < max(limit_val * 2, 32):
            if use_parallel and len(top_collabs) > 1:
                with ThreadPoolExecutor(max_workers=min(4, len(top_collabs))) as pool:
                    c_futures = [pool.submit(_query_collab, c_name) for c_name, _ in top_collabs]
                    for fut in c_futures:
                        c_items, c_ok = fut.result()
                        if c_ok:
                            ok_requests += 1
                            for r_i, item in enumerate(c_items):
                                _score_and_append(item, 4.0, "collab", rank_idx=r_i)
                        else:
                            failed_requests += 1
            else:
                for collab_name, _cnt in top_collabs:
                    c_items, c_ok = _query_collab(collab_name)
                    if c_ok:
                        ok_requests += 1
                        for r_i, item in enumerate(c_items):
                            _score_and_append(item, 4.0, "collab", rank_idx=r_i)
                    else:
                        failed_requests += 1

        # 3. Blend regional live charts matching user's genres or artists (skipped for tranquil focus/sleep moods)
        if clean_mood_c not in ("focus", "sleep", "acoustic"):
            try:
                cached_charts = None
                now_mono = time.monotonic()
                with self._cache_lock:
                    for (c_reg, _c_lim), (ts, ch_list) in self._chart_cache.items():
                        if c_reg == clean_region and (now_mono - ts) < self._cache_ttl:
                            cached_charts = ch_list
                            break
                if not cached_charts and limit_val >= 25 and len(candidates_map) < limit_val + 16 and requests.get is _DEFAULT_REQUESTS_GET:
                    cached_charts = self._fetch_rss_trending(clean_region, 50, force_refresh=False)
                if cached_charts:
                    for r_i, ch in enumerate(cached_charts):
                        ch_genre = str(ch.get("genre") or "").lower()
                        ch_art = str(ch.get("artist") or "").lower()
                        if (
                            any(a in ch_art for a in seed_artists_lower)
                            or any(g in ch_genre or ch_genre in g for g in seed_genres_lower)
                            or not has_personal_seeds
                            or len(candidates_map) < limit_val
                        ):
                            _score_and_append(ch, 3.0, "chart", rank_idx=r_i)
            except Exception:
                pass

        candidates = list(candidates_map.values())
        if var_idx > 0:
            for c in candidates:
                jitter = ((sum(ord(ch) for ch in c["title"]) + var_idx * 37) % 19) * 0.045
                c["_score"] = float(c.get("_score", 0)) + jitter

        def _assemble_diverse_tracks(pool_items: List[Dict[str, Any]], max_per_art_val: int) -> List[Dict[str, Any]]:
            return self._sequence_tracks_with_pacing(
                pool_items,
                limit_val=limit_val,
                max_per_art_val=max_per_art_val,
                mix_mode=clean_mix_mode,
                var_idx=var_idx,
            )

        base_cap = int(_max_per_artist or (3 if limit_val >= 25 else 2))
        max_per_art = max(1, min(6, max(3, base_cap) if limit_val >= 35 else base_cap))
        final_tracks: List[Dict[str, Any]] = _assemble_diverse_tracks(candidates, max_per_art)

        # 4. Stage-3 live regional backfill when deep queues (limit >= 20) fall short due to rare seeds/excludes
        if len(final_tracks) < limit_val and limit_val >= 20 and requests.get is _DEFAULT_REQUESTS_GET:
            regional_backfill = {
                "in": ["bollywood top hits", "hindi romantic hits", "punjabi chartbusters", "indian indie hits", "hindi soulful melodies"],
                "kr": ["k-pop chart hits", "korean r&b hits", "korean ost hits", "k-indie pop"],
                "jp": ["j-pop top hits", "japanese rock hits", "city pop hits", "anime soundtracks"],
                "gb": ["uk chart hits", "british indie hits", "uk pop essentials", "uk dance hits"],
                "us": ["top pop hits", "modern r&b hits", "indie chill hits", "alt rock hits", "viral top hits"],
            }.get(clean_region, ["top pop hits", "modern r&b hits", "indie chill hits", "viral pop hits"])
            fill_queries = [
                {"term": term, "weight": 2.4, "kind": "discovery"}
                for term in regional_backfill
                if term.lower() not in seen_terms
            ][:4]
            if fill_queries:
                try:
                    with ThreadPoolExecutor(max_workers=len(fill_queries)) as pool:
                        futs = [pool.submit(_query_itunes, fq) for fq in fill_queries]
                        for fut in futs:
                            fq_item, fq_res, fq_ok = fut.result()
                            if fq_ok:
                                ok_requests += 1
                                for r_i, item in enumerate(fq_res):
                                    _score_and_append(item, fq_item["weight"], fq_item["kind"], rank_idx=r_i)
                            else:
                                failed_requests += 1
                    candidates = list(candidates_map.values())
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
        return {"success": True, "tracks": final_tracks, "reason": reason, "region": clean_region, "mix_mode": clean_mix_mode}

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
        limit: int = 50,
        region: str = "us",
        variation: int = 0,
        hour: Optional[int] = None,
        avoid_artists: Optional[List[str]] = None,
        artist_profiles: Optional[List[Dict[str, Any]]] = None,
        mix_mode: str = "balanced",
    ) -> Dict[str, Any]:
        """Builds a context-aware Morning, Afternoon, Evening, or Late-Night vibe mix (45-60 target)."""
        clean_region = self.normalize_region(region)
        slot, title, subtitle, terms = self._get_time_vibe_meta(clean_region, hour)
        var_shift = int(variation or 0) % max(1, len(terms))
        rotated = terms[var_shift:] + terms[:var_shift]
        vibe_queries = [{"term": t, "weight": 5 - idx, "kind": "vibe"} for idx, t in enumerate(rotated[:3])]
        time_mood = {"morning": "acoustic", "afternoon": "workout", "evening": "chill", "night": "chill"}.get(slot, "")
        res = self.get_recommendations(
            seed_artists=seed_artists,
            seed_genres=seed_genres,
            exclude_titles=exclude_titles,
            limit=limit,
            region=clean_region,
            variation=variation,
            _extra_queries=vibe_queries,
            _max_per_artist=3,
            avoid_artists=avoid_artists,
            artist_profiles=artist_profiles,
            mix_mode=mix_mode,
            _mood_constraint=time_mood,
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
        limit: int = 50,
        region: str = "us",
        mode: str = "song",
        avoid_artists: Optional[List[str]] = None,
        mix_mode: str = "balanced",
    ) -> Dict[str, Any]:
        """Generates a fast 45-60 track continuous vibe/artist/time-of-day queue inspired by a seed track."""
        try:
            limit_val = max(1, min(60, int(limit or 50)))
        except (TypeError, ValueError):
            limit_val = 50
        clean_title = str(seed_title or "").strip()
        raw_artist = str(seed_artist or "").strip()
        clean_artist = "" if raw_artist.lower() in {"unknown", "unknown artist", "various", "various artists", "n/a", "none", "-"} else raw_artist
        clean_genre = str(seed_genre or "").strip()
        clean_region = self.normalize_region(region)
        clean_mode = "artist" if str(mode or "").strip().lower() == "artist" else "song"
        clean_mix_mode = str(mix_mode or "balanced").strip().lower()
        if clean_mix_mode not in ("balanced", "familiar", "discover"):
            clean_mix_mode = "balanced"

        search_title = re.sub(r"\s*[\(\[](?:official|video|audio|lyrics?|hd|4k|320kbps|flac)[^\)\]]*[\)\]]", "", clean_title, flags=re.IGNORECASE).strip() or clean_title

        excludes: List[str] = []
        if clean_title and clean_mode == "song":
            excludes.append(clean_title)
        if isinstance(exclude_titles, (list, tuple)):
            excludes.extend([str(x).strip() for x in exclude_titles if str(x).strip()])
        excluded_raw = {x.lower() for x in excludes}
        excluded_canon = {self._canonical_title(x) for x in excludes if self._canonical_title(x)}
        avoid_set = set()
        for raw_av in (avoid_artists or []):
            s_av = str(raw_av or "").strip()
            if s_av:
                avoid_set.add(s_av.lower())
                for part in self._split_artists(s_av):
                    avoid_set.add(part.lower())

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
            f"{clean_mode}:{clean_mix_mode}:{vibe_slot}",
            limit_val,
        )
        now_mono = time.monotonic()
        with self._cache_lock:
            cached = self._radio_cache.get(cache_key)
            if cached and (now_mono - cached[0]) < 300.0 and requests.get is _DEFAULT_REQUESTS_GET:
                filtered_cached = []
                for tr in cached[1].get("tracks", []):
                    t_title = str(tr.get("title") or "").strip()
                    t_art = str(tr.get("artist") or "").strip()
                    tl = t_title.lower()
                    tc = self._canonical_title(t_title)
                    if tl in excluded_raw or (tc and tc in excluded_canon):
                        continue
                    if avoid_set and (
                        t_art.lower() in avoid_set
                        or any(p.lower() in avoid_set for p in self._split_artists(t_art))
                    ):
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
        if primary_artist and primary_artist.lower() not in avoid_set:
            extra_q.append({"term": f"{primary_artist} top", "weight": 6, "kind": "artist"})
        for co in artist_parts[1:3]:
            if co.lower() not in avoid_set:
                extra_q.append({"term": co, "weight": 5, "kind": "collab"})
        if not extra_q and clean_genre:
            extra_q.append({"term": f"{clean_genre} hits", "weight": 4, "kind": "genre"})
        if limit_val >= 25 and time_terms:
            for t_idx, t_term in enumerate(time_terms[:2]):
                extra_q.append({"term": t_term, "weight": max(2, 3 - t_idx), "kind": "vibe"})

        seed_genres_arg = [clean_genre] if (clean_genre and clean_genre.lower() not in _GENERIC_GENRES) else []
        res = self.get_recommendations(
            seed_artists=[a for a in (artist_parts[:2] or ([primary_artist] if primary_artist else [])) if a.lower() not in avoid_set],
            seed_genres=seed_genres_arg,
            exclude_titles=excludes,
            limit=limit_val,
            region=clean_region,
            variation=1 if clean_mode == "song" else 0,
            _extra_queries=extra_q or None,
            _max_per_artist=5 if limit_val >= 35 else 3,
            avoid_artists=avoid_artists,
            mix_mode=clean_mix_mode,
        )
        res["radio_title"] = label
        res["seed_title"] = clean_title
        res["seed_artist"] = clean_artist
        res["mode"] = clean_mode
        res["mix_mode"] = clean_mix_mode
        res["vibe_slot"] = vibe_slot

        if res.get("success") and res.get("tracks"):
            with self._cache_lock:
                if len(self._radio_cache) >= 32:
                    oldest_key = min(self._radio_cache.items(), key=lambda kv: kv[1][0])[0]
                    self._radio_cache.pop(oldest_key, None)
                self._radio_cache[cache_key] = (time.monotonic(), copy.deepcopy(res))
        return res

    def get_daily_mixes(
        self,
        artist_profiles: Optional[List[Dict[str, Any]]] = None,
        exclude_titles: Optional[List[str]] = None,
        avoid_artists: Optional[List[str]] = None,
        limit_per_mix: int = 50,
        region: str = "us",
        variation: int = 0,
    ) -> Dict[str, Any]:
        """Builds 3 distinct artist/vibe-clustered Daily Mixes (45-60 songs each) without duplicate tracks."""
        try:
            lim = max(4, min(60, int(limit_per_mix or 50)))
        except (TypeError, ValueError):
            lim = 50
        try:
            var_idx = max(0, int(variation or 0))
        except (TypeError, ValueError):
            var_idx = 0
        clean_region = self.normalize_region(region)

        avoid_set = set()
        for raw_av in (avoid_artists or []):
            s_av = str(raw_av or "").strip()
            if s_av:
                avoid_set.add(s_av.lower())
                for part in self._split_artists(s_av):
                    avoid_set.add(part.lower())

        base_excludes: List[str] = [str(x).strip() for x in (exclude_titles or []) if str(x).strip()]
        excluded_raw = {x.lower() for x in base_excludes}
        excluded_canon = {self._canonical_title(x) for x in base_excludes if self._canonical_title(x)}

        profiles_norm: List[Dict[str, Any]] = []
        seen_prof = set()
        for entry in (artist_profiles or []):
            if isinstance(entry, str):
                raw_a, raw_g, raw_w = entry, "", 2.0
            elif isinstance(entry, dict):
                raw_a = str(entry.get("artist") or entry.get("name") or "").strip()
                raw_g = str(entry.get("genre") or "").strip()
                try:
                    raw_w = float(entry.get("score") or entry.get("weight") or 2.0)
                except (TypeError, ValueError):
                    raw_w = 2.0
            else:
                continue
            for part in self._split_artists(raw_a):
                pl = part.lower()
                if pl in seen_prof or pl in avoid_set or pl in ("unknown", "unknown artist", "various artists"):
                    continue
                seen_prof.add(pl)
                profiles_norm.append({"artist": part, "genre": raw_g, "score": max(0.5, raw_w)})
                if len(profiles_norm) >= 18:
                    break
            if len(profiles_norm) >= 18:
                break

        profiles_norm.sort(key=lambda x: x["score"], reverse=True)
        prof_sig = tuple((p["artist"].lower(), p["genre"].lower()) for p in profiles_norm[:12])
        cache_key = (prof_sig, clean_region, lim, var_idx)
        now_mono = time.monotonic()
        with self._cache_lock:
            cached = self._daily_mix_cache.get(cache_key)
            if cached and (now_mono - cached[0]) < 300.0 and requests.get is _DEFAULT_REQUESTS_GET:
                filtered_mixes = []
                for m in cached[1].get("mixes", []):
                    kept = []
                    for tr in m.get("tracks", []):
                        tt = str(tr.get("title") or "").strip()
                        ta = str(tr.get("artist") or "").strip()
                        tl = tt.lower()
                        tc = self._canonical_title(tt)
                        if tl in excluded_raw or (tc and tc in excluded_canon):
                            continue
                        if avoid_set and (ta.lower() in avoid_set or any(p.lower() in avoid_set for p in self._split_artists(ta))):
                            continue
                        kept.append(dict(tr, index=len(kept) + 1))
                    if kept:
                        m_copy = dict(m)
                        m_copy["tracks"] = kept
                        filtered_mixes.append(m_copy)
                if filtered_mixes:
                    return {"success": True, "mixes": filtered_mixes, "region": clean_region, "cached": True}

        cluster_defs = [
            ("hindi", "Hindi & Bollywood", "#10b981", ("hindi", "bollywood", "filmi", "sufi", "ghazal", "arijit", "pritam", "shreya", "atif", "jubin", "mithoon", "mohit", "darshan", "armaan", "sonu nigam", "vishal")),
            ("punjabi", "Punjabi & Desi Beats", "#f59e0b", ("punjabi", "bhangra", "desi hip", "indian hip", "ap dhillon", "diljit", "karan aujla", "shubh", "sidhu", "talwinder", "guru randhawa", "badshah", "divine")),
            ("hiphop", "Hip-Hop & R&B", "#ec4899", ("hip-hop", "hip hop", "rap", "trap", "r&b", "soul", "drake", "weeknd", "kendrick", "kanye", "travis", "sza", "frank ocean", "future", "eminem")),
            ("asian", "K-Pop, J-Pop & OST", "#38bdf8", ("k-pop", "korean", "k-indie", "k-rock", "j-pop", "japanese", "anime", "j-rock", "city pop", "bts", "blackpink", "newjeans", "yoasobi", "kenshi", "radwimps", "tk")),
            ("chill", "Acoustic, Indie & Lo-Fi", "#a855f7", ("lofi", "lo-fi", "chill", "acoustic", "indie", "folk", "singer/songwriter", "ambient", "downtempo", "anuv jain", "prateek kuhad", "surfaces", "jvke", "billie")),
            ("pop", "Pop & Dance Hits", "#06b6d4", ("pop", "dance", "electronic", "edm", "house", "synth", "ed sheeran", "taylor swift", "dua lipa", "justin", "ariana", "coldplay", "imagine dragons")),
            ("rock", "Rock & Alternative", "#ef4444", ("rock", "metal", "punk", "alternative", "grunge", "linkin park", "queen", "arctic", "radiohead")),
        ]

        buckets: Dict[str, Dict[str, Any]] = {}
        for p in profiles_norm:
            hay = f"{p['artist']} {p['genre']}".lower()
            matched_cid = ""
            matched_label = ""
            matched_acc = "#10b981"
            for cid, clabel, cacc, kws in cluster_defs:
                if any(kw in hay for kw in kws):
                    matched_cid, matched_label, matched_acc = cid, clabel, cacc
                    break
            if not matched_cid:
                g_clean = p["genre"].strip()
                if g_clean and g_clean.lower() not in _GENERIC_GENRES:
                    matched_cid = f"genre:{g_clean.lower()}"
                    matched_label = g_clean
                    matched_acc = "#38bdf8"
                else:
                    matched_cid = "signature"
                    matched_label = "Artist Blend"
                    matched_acc = "#10b981"
            if matched_cid not in buckets:
                buckets[matched_cid] = {
                    "id": matched_cid,
                    "label": matched_label,
                    "accent": matched_acc,
                    "artists": [],
                    "genres": [],
                    "score": 0.0,
                }
            b = buckets[matched_cid]
            b["score"] += p["score"]
            if len(b["artists"]) < 4:
                b["artists"].append(p["artist"])
            if p["genre"] and p["genre"].lower() not in _GENERIC_GENRES and p["genre"] not in b["genres"] and len(b["genres"]) < 2:
                b["genres"].append(p["genre"])

        cluster_vibes: Dict[str, List[str]] = {
            "hindi": ["hindi romantic hits", "bollywood soulful melodies", "indian acoustic hits"],
            "punjabi": ["punjabi top hits", "punjabi pop bhangra", "desi hip hop punjabi"],
            "hiphop": ["modern r&b hip hop", "hip hop essentials", "midnight r&b soul"],
            "asian": ["k-pop top hits", "j-pop top hits", "anime ost hits"],
            "chill": ["indie chill lofi", "acoustic unplugged chill", "bedroom pop chill"],
            "pop": ["today top pop hits", "modern dance pop", "upbeat pop hits"],
            "rock": ["modern alt rock", "classic rock anthems", "indie rock hits"],
            "signature": ["top hits essentials", "modern pop soul", "chill acoustic gems"],
        }

        ordered_clusters = sorted(buckets.values(), key=lambda x: x["score"], reverse=True)
        selected_specs: List[Dict[str, Any]] = ordered_clusters[:3]

        for sp in selected_specs:
            if not sp.get("extra"):
                cid = sp.get("id", "")
                if cid in cluster_vibes:
                    vterms = cluster_vibes[cid]
                elif cid.startswith("genre:"):
                    gname = cid.split(":", 1)[1]
                    vterms = [f"{gname} hits", f"best {gname} songs"]
                else:
                    vterms = cluster_vibes["signature"]
                sp["extra"] = [{"term": vt, "weight": 3.2 - i * 0.4, "kind": "vibe"} for i, vt in enumerate(vterms[:3])]

        regional_defaults: Dict[str, List[Dict[str, Any]]] = {
            "in": [
                {"id": "fb_in_1", "cluster_id": "hindi", "label": "Bollywood & Romantic", "accent": "#10b981", "artists": [], "genres": ["Bollywood", "Hindi"], "extra": [{"term": "hindi romantic hits", "weight": 5, "kind": "vibe"}, {"term": "bollywood top melodies", "weight": 4, "kind": "vibe"}]},
                {"id": "fb_in_2", "cluster_id": "punjabi", "label": "Punjabi & Desi Beats", "accent": "#f59e0b", "artists": [], "genres": ["Punjabi Pop", "Desi Hip-Hop"], "extra": [{"term": "punjabi top hits", "weight": 5, "kind": "vibe"}, {"term": "desi hip hop hits", "weight": 4, "kind": "vibe"}]},
                {"id": "fb_in_3", "cluster_id": "chill", "label": "Acoustic, Indie & Lo-Fi", "accent": "#a855f7", "artists": [], "genres": ["Indian Indie", "Lo-Fi"], "extra": [{"term": "indian indie chill", "weight": 5, "kind": "vibe"}, {"term": "hindi acoustic chill", "weight": 4, "kind": "vibe"}]},
                {"id": "fb_in_4", "cluster_id": "pop", "label": "Global Pop Spotlight", "accent": "#06b6d4", "artists": [], "genres": ["Pop", "Dance"], "extra": [{"term": "today top pop hits", "weight": 5, "kind": "vibe"}, {"term": "modern dance pop", "weight": 4, "kind": "vibe"}]},
            ],
            "kr": [
                {"id": "fb_kr_1", "cluster_id": "asian", "label": "K-Pop Spotlight", "accent": "#38bdf8", "artists": [], "genres": ["K-Pop"], "extra": [{"term": "k-pop top hits", "weight": 5, "kind": "vibe"}, {"term": "korean pop chart hits", "weight": 4, "kind": "vibe"}]},
                {"id": "fb_kr_2", "cluster_id": "hiphop", "label": "Korean R&B & Soul", "accent": "#ec4899", "artists": [], "genres": ["R&B/Soul"], "extra": [{"term": "korean r&b chill", "weight": 5, "kind": "vibe"}, {"term": "korean hip hop hits", "weight": 4, "kind": "vibe"}]},
                {"id": "fb_kr_3", "cluster_id": "chill", "label": "K-Indie Acoustic", "accent": "#a855f7", "artists": [], "genres": ["Indie"], "extra": [{"term": "korean indie acoustic", "weight": 5, "kind": "vibe"}, {"term": "korean drama ost ballad", "weight": 4, "kind": "vibe"}]},
                {"id": "fb_kr_4", "cluster_id": "pop", "label": "Pop & Dance Hits", "accent": "#06b6d4", "artists": [], "genres": ["Pop"], "extra": [{"term": "modern dance pop", "weight": 5, "kind": "vibe"}]},
            ],
            "jp": [
                {"id": "fb_jp_1", "cluster_id": "asian", "label": "J-Pop & Chart Hits", "accent": "#38bdf8", "artists": [], "genres": ["J-Pop"], "extra": [{"term": "j-pop top hits", "weight": 5, "kind": "vibe"}, {"term": "japanese chart hits", "weight": 4, "kind": "vibe"}]},
                {"id": "fb_jp_2", "cluster_id": "rock", "label": "Anime & J-Rock", "accent": "#ef4444", "artists": [], "genres": ["J-Rock"], "extra": [{"term": "anime rock hits", "weight": 5, "kind": "vibe"}, {"term": "japanese rock essentials", "weight": 4, "kind": "vibe"}]},
                {"id": "fb_jp_3", "cluster_id": "chill", "label": "Midnight City Pop", "accent": "#a855f7", "artists": [], "genres": ["City Pop"], "extra": [{"term": "japanese city pop chill", "weight": 5, "kind": "vibe"}, {"term": "japanese acoustic chill", "weight": 4, "kind": "vibe"}]},
                {"id": "fb_jp_4", "cluster_id": "pop", "label": "Electronic & Dance", "accent": "#06b6d4", "artists": [], "genres": ["Electronic"], "extra": [{"term": "japanese electronic pop", "weight": 5, "kind": "vibe"}]},
            ],
            "gb": [
                {"id": "fb_gb_1", "cluster_id": "pop", "label": "UK Top Charts", "accent": "#06b6d4", "artists": [], "genres": ["Pop"], "extra": [{"term": "uk top pop hits", "weight": 5, "kind": "vibe"}, {"term": "british pop dance", "weight": 4, "kind": "vibe"}]},
                {"id": "fb_gb_2", "cluster_id": "hiphop", "label": "UK Rap & R&B", "accent": "#ec4899", "artists": [], "genres": ["Hip-Hop/Rap"], "extra": [{"term": "uk rap r&b", "weight": 5, "kind": "vibe"}, {"term": "uk grime hip hop", "weight": 4, "kind": "vibe"}]},
                {"id": "fb_gb_3", "cluster_id": "chill", "label": "British Indie", "accent": "#a855f7", "artists": [], "genres": ["Indie"], "extra": [{"term": "uk indie alternative", "weight": 5, "kind": "vibe"}, {"term": "british acoustic chill", "weight": 4, "kind": "vibe"}]},
                {"id": "fb_gb_4", "cluster_id": "rock", "label": "UK Rock & Alt", "accent": "#ef4444", "artists": [], "genres": ["Rock"], "extra": [{"term": "british rock classics", "weight": 5, "kind": "vibe"}]},
            ],
            "us": [
                {"id": "fb_us_1", "cluster_id": "pop", "label": "Pop & Modern Hits", "accent": "#06b6d4", "artists": [], "genres": ["Pop"], "extra": [{"term": "today top pop hits", "weight": 5, "kind": "vibe"}, {"term": "modern pop anthems", "weight": 4, "kind": "vibe"}]},
                {"id": "fb_us_2", "cluster_id": "hiphop", "label": "Hip-Hop & R&B Blend", "accent": "#ec4899", "artists": [], "genres": ["Hip-Hop/Rap"], "extra": [{"term": "modern r&b hip hop", "weight": 5, "kind": "vibe"}, {"term": "hip hop essentials", "weight": 4, "kind": "vibe"}]},
                {"id": "fb_us_3", "cluster_id": "chill", "label": "Chill Indie & Lo-Fi", "accent": "#a855f7", "artists": [], "genres": ["Alternative"], "extra": [{"term": "indie chill lofi", "weight": 5, "kind": "vibe"}, {"term": "chill acoustic indie", "weight": 4, "kind": "vibe"}]},
                {"id": "fb_us_4", "cluster_id": "rock", "label": "Alt & Classic Rock", "accent": "#ef4444", "artists": [], "genres": ["Rock"], "extra": [{"term": "modern alt rock", "weight": 5, "kind": "vibe"}]},
            ],
        }
        fb_pool = regional_defaults.get(clean_region, regional_defaults["us"])
        used_ids = {s.get("id") for s in selected_specs}
        for fb in fb_pool:
            if len(selected_specs) >= 3:
                break
            cid = fb.get("cluster_id") or fb["id"]
            if fb["id"] not in used_ids and cid not in used_ids:
                selected_specs.append(fb)
                used_ids.add(fb["id"])
                used_ids.add(cid)

        rolling_excludes = list(base_excludes)
        seen_across_mixes = {self._canonical_title(x) for x in rolling_excludes if self._canonical_title(x)}
        mixes_out: List[Dict[str, Any]] = []
        failed_all = True
        last_err = ""
        fetch_lim = min(60, lim + 14)

        _daily_roles = {
            1: ("familiar", "Familiar Favorites"),
            2: ("balanced", "Balanced Blend"),
            3: ("discover", "Fresh Discovery"),
        }

        def _build_single_mix(idx_spec: Tuple[int, Dict[str, Any]]) -> Tuple[int, Dict[str, Any], Dict[str, Any]]:
            m_idx, m_spec = idx_spec
            role_mode, _ = _daily_roles.get(m_idx, ("balanced", "Balanced Blend"))
            m_res = self.get_recommendations(
                seed_artists=m_spec.get("artists") or [],
                seed_genres=m_spec.get("genres") or [],
                exclude_titles=base_excludes,
                limit=fetch_lim,
                region=clean_region,
                variation=var_idx + m_idx - 1,
                _extra_queries=m_spec.get("extra"),
                _max_per_artist=3 if lim >= 25 else 2,
                avoid_artists=avoid_artists,
                artist_profiles=profiles_norm,
                mix_mode=role_mode,
            )
            return m_idx, m_spec, m_res

        indexed_specs = list(enumerate(selected_specs[:3], start=1))
        raw_mix_results: List[Tuple[int, Dict[str, Any], Dict[str, Any]]] = []
        if requests.get is _DEFAULT_REQUESTS_GET and len(indexed_specs) > 1:
            with ThreadPoolExecutor(max_workers=len(indexed_specs)) as dm_pool:
                futs = [dm_pool.submit(_build_single_mix, item) for item in indexed_specs]
                for fut in futs:
                    raw_mix_results.append(fut.result())
            raw_mix_results.sort(key=lambda tup: tup[0])
        else:
            for item in indexed_specs:
                raw_mix_results.append(_build_single_mix(item))

        for idx, spec, m_res in raw_mix_results:
            raw_tracks = (m_res.get("tracks") or []) if m_res.get("success") else []
            tracks: List[Dict[str, Any]] = []
            for tr in raw_tracks:
                tt = str(tr.get("title") or "").strip()
                tc = self._canonical_title(tt) or tt.lower()
                if not tc or tc in seen_across_mixes:
                    continue
                seen_across_mixes.add(tc)
                t_copy = dict(tr)
                t_copy["index"] = len(tracks) + 1
                tracks.append(t_copy)
                if len(tracks) >= lim:
                    break
            if tracks:
                failed_all = False
                seeds = spec.get("artists") or []
                role_mode, role_label = _daily_roles.get(idx, ("balanced", "Balanced Blend"))
                sub = f"{', '.join(seeds[:2])}{' & more' if len(seeds) >= 2 else ''}" if seeds else spec.get("label", "")
                mixes_out.append({
                    "id": f"daily_mix_{idx}",
                    "number": idx,
                    "title": f"Daily Mix {idx}",
                    "mix_role": role_mode,
                    "mix_role_label": role_label,
                    "vibe_label": spec.get("label", f"Mix {idx}"),
                    "subtitle": sub,
                    "accent": spec.get("accent", "#10b981"),
                    "seed_artists": seeds[:3],
                    "tracks": tracks,
                })
            elif m_res.get("error"):
                last_err = m_res.get("error", "")

        if not mixes_out and failed_all:
            return {
                "success": False,
                "error": last_err or "Could not build Daily Mixes while offline or disconnected.",
                "mixes": [],
                "region": clean_region,
            }

        result = {"success": True, "mixes": mixes_out, "region": clean_region}
        if mixes_out:
            with self._cache_lock:
                if len(self._daily_mix_cache) >= 16:
                    oldest_key = min(self._daily_mix_cache.items(), key=lambda kv: kv[1][0])[0]
                    self._daily_mix_cache.pop(oldest_key, None)
                self._daily_mix_cache[cache_key] = (time.monotonic(), copy.deepcopy(result))
        return result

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
        """Builds a zero-repeat Fresh For You radar (45-60 target) plus 'Because You Listened To [Artist]' shelf."""
        try:
            lim = max(4, min(60, int(limit or 45)))
        except (TypeError, ValueError):
            lim = 45
        try:
            var_idx = max(0, int(variation or 0))
        except (TypeError, ValueError):
            var_idx = 0
        clean_region = self.normalize_region(region)

        avoid_set = set()
        for raw_av in (avoid_artists or []):
            s_av = str(raw_av or "").strip()
            if s_av:
                avoid_set.add(s_av.lower())
                for part in self._split_artists(s_av):
                    avoid_set.add(part.lower())

        clean_seeds: List[str] = []
        seen_seed = set()
        for raw_a in (seed_artists or []):
            for part in self._split_artists(str(raw_a or "").strip()):
                pl = part.lower()
                if pl and pl not in seen_seed and pl not in avoid_set and pl not in ("unknown", "unknown artist", "various artists"):
                    seen_seed.add(pl)
                    clean_seeds.append(part)
                    if len(clean_seeds) >= 6:
                        break
            if len(clean_seeds) >= 6:
                break

        clean_genres = [str(g).strip() for g in (seed_genres or []) if str(g).strip() and str(g).strip().lower() not in _GENERIC_GENRES][:4]

        excluded_raw = {str(x).strip().lower() for x in (exclude_titles or []) if str(x).strip()}
        excluded_canon = {self._canonical_title(x) for x in (exclude_titles or []) if self._canonical_title(x)}

        strict_keys = set()
        strict_titles = set(excluded_canon)
        for pk in (played_keys or []) + (vault_keys or []):
            s = str(pk or "").strip().lower()
            if not s:
                continue
            strict_keys.add(s)
            t_part = s.split("|", 1)[0].strip()
            if len(t_part) >= 4:
                strict_titles.add(t_part)

        cache_key = (
            tuple(a.lower() for a in clean_seeds[:4]),
            tuple(g.lower() for g in clean_genres[:2]),
            clean_region,
            lim,
            var_idx,
        )
        now_mono = time.monotonic()

        def _is_avoided(artist_str: str) -> bool:
            if not avoid_set:
                return False
            al = artist_str.lower()
            if al in avoid_set:
                return True
            return any(p.lower() in avoid_set for p in self._split_artists(artist_str))

        def _is_already_known(title_str: str, artist_str: str) -> bool:
            tl = title_str.strip().lower()
            tc = self._canonical_title(title_str)
            if tl in excluded_raw or (tc and tc in strict_titles):
                return True
            main_a = (self._split_artists(artist_str)[0] if self._split_artists(artist_str) else artist_str).strip().lower()
            if tc and main_a and f"{tc}|{main_a}" in strict_keys:
                return True
            return False

        with self._cache_lock:
            cached = self._radar_cache.get(cache_key)
            if cached and (now_mono - cached[0]) < 300.0 and requests.get is _DEFAULT_REQUESTS_GET:
                raw_data = cached[1]
                rf_tracks = [
                    dict(tr, index=i + 1)
                    for i, tr in enumerate(
                        [
                            t for t in raw_data.get("fresh_tracks", [])
                            if not _is_avoided(str(t.get("artist") or ""))
                            and not _is_already_known(str(t.get("title") or ""), str(t.get("artist") or ""))
                        ][:lim]
                    )
                ]
                bs = raw_data.get("because_shelf") or {}
                b_tracks = [
                    dict(tr, index=i + 1)
                    for i, tr in enumerate(
                        [
                            t for t in (bs.get("tracks") or [])
                            if not _is_avoided(str(t.get("artist") or ""))
                            and str(t.get("title") or "").strip().lower() not in excluded_raw
                            and (self._canonical_title(str(t.get("title") or "")) not in excluded_canon)
                        ][:lim]
                    )
                ]
                if rf_tracks or b_tracks:
                    bs_copy = dict(bs)
                    bs_copy["tracks"] = b_tracks
                    return {
                        "success": True,
                        "fresh_tracks": rf_tracks,
                        "because_shelf": bs_copy,
                        "region": clean_region,
                        "cached": True,
                    }

        # 1. Build Fresh Radar queries (zero-repeat against Vault + Played + Exclude)
        fresh_queries: List[Tuple[str, float, str]] = []
        for idx_a, art in enumerate(clean_seeds[:4]):
            fresh_queries.append((f"{art} new", 3.5 - idx_a * 0.35, f"Fresh pick near {art}"))
        for idx_g, g in enumerate(clean_genres[:3]):
            fresh_queries.append((f"new {g} hits", 2.9 - idx_g * 0.35, f"New in {g}"))
        if not fresh_queries or lim >= 25:
            reg_term = "new hindi bollywood hits" if clean_region == "in" else ("new k-pop hits" if clean_region == "kr" else ("new j-pop hits" if clean_region == "jp" else "new pop releases"))
            fresh_queries.append((reg_term, 2.8, "Fresh regional drops"))

        fresh_candidates: Dict[str, Dict[str, Any]] = {}
        try:
            chart = self._fetch_rss_trending(clean_region, 50 if lim >= 25 else 30, force_refresh=False)
            for idx_c, ct in enumerate(chart[:36 if lim >= 25 else 20]):
                t_title = str(ct.get("title") or "").strip()
                t_art = str(ct.get("artist") or "").strip()
                if not t_title or _is_avoided(t_art) or _is_already_known(t_title, t_art):
                    continue
                canon = self._canonical_title(t_title) or t_title.lower()
                if canon not in fresh_candidates:
                    copy_t = dict(ct)
                    copy_t["match_reason"] = "Fresh chart release"
                    copy_t["_score"] = max(1.0, 2.9 - idx_c * 0.06)
                    fresh_candidates[canon] = copy_t
        except Exception:
            pass

        last_err = ""
        fr_fetch_lim = 35 if lim >= 25 else 20
        fq_slice = fresh_queries[:7]

        def _fetch_fr_term(fq_tup: Tuple[str, float, str]) -> Tuple[Tuple[str, float, str], List[Dict[str, Any]], str]:
            f_term, _bw, _rl = fq_tup
            try:
                r = self._http_get(
                    "https://itunes.apple.com/search",
                    params={
                        "term": f_term,
                        "media": "music",
                        "entity": "song",
                        "country": clean_region,
                        "limit": fr_fetch_lim,
                    },
                    timeout=(2.8, 5.5),
                )
                if r.status_code != 200:
                    return fq_tup, [], ""
                return fq_tup, (r.json().get("results", []) or []), ""
            except Exception as ex:
                return fq_tup, [], str(ex)

        fr_batches: List[Tuple[Tuple[str, float, str], List[Dict[str, Any]], str]] = []
        if requests.get is _DEFAULT_REQUESTS_GET and len(fq_slice) > 1:
            with ThreadPoolExecutor(max_workers=min(5, len(fq_slice))) as fr_pool:
                for fut in [fr_pool.submit(_fetch_fr_term, fq) for fq in fq_slice]:
                    fr_batches.append(fut.result())
        else:
            for fq in fq_slice:
                fr_batches.append(_fetch_fr_term(fq))

        for (term, base_w, reason_lbl), fr_items, err_s in fr_batches:
            if err_s:
                last_err = err_s
                continue
            for rank_i, item in enumerate(fr_items):
                tr_title = str(item.get("trackName") or "").strip()
                tr_art = str(item.get("artistName") or "Unknown Artist").strip()
                if not tr_title or _is_avoided(tr_art) or _is_already_known(tr_title, tr_art):
                    continue
                canon = self._canonical_title(tr_title) or tr_title.lower()
                dur_ms, dur_fmt = self._format_duration(item.get("trackTimeMillis", 0))
                if 0 < dur_ms < 55000 or dur_ms > 840000:
                    continue
                artwork = self._upgrade_artwork(item.get("artworkUrl100", ""))
                if not artwork:
                    continue
                rel_date = str(item.get("releaseDate") or "")[:4]
                recency_bonus = 0.9 if rel_date >= "2025" else (0.35 if rel_date >= "2022" else 0.0)
                sc = base_w + recency_bonus + max(0.0, 1.4 - rank_i * 0.05)
                if canon in fresh_candidates:
                    fresh_candidates[canon]["_score"] += sc * 0.45
                else:
                    fresh_candidates[canon] = {
                        "index": 0,
                        "id": str(item.get("trackId") or f"fr_{abs(hash(canon)) % 999999}"),
                        "title": tr_title,
                        "artist": tr_art,
                        "album": str(item.get("collectionName") or "Single"),
                        "genre": str(item.get("primaryGenreName") or "Music"),
                        "duration_ms": dur_ms,
                        "duration_formatted": dur_fmt,
                        "cover_url": artwork,
                        "audio_preview": str(item.get("previewUrl") or ""),
                        "url": str(item.get("trackViewUrl") or f"ytsearch1:{tr_art} - {tr_title}"),
                        "match_reason": reason_lbl,
                        "release_date": str(item.get("releaseDate") or "")[:10],
                        "_score": sc,
                    }

        fresh_ranked = sorted(fresh_candidates.values(), key=lambda x: x.get("_score", 0.0), reverse=True)
        if var_idx > 0 and len(fresh_ranked) > 3:
            shift = (var_idx * 3) % max(1, len(fresh_ranked) // 2)
            fresh_ranked = fresh_ranked[shift:] + fresh_ranked[:shift]

        fresh_out: List[Dict[str, Any]] = []
        fresh_overflow: List[Dict[str, Any]] = []
        artist_caps: Dict[str, int] = {}
        fr_art_limit = 3 if lim >= 25 else 2
        for c in fresh_ranked:
            main_a = (self._split_artists(c.get("artist", ""))[0] if self._split_artists(c.get("artist", "")) else c.get("artist", "")).lower()
            if artist_caps.get(main_a, 0) >= fr_art_limit:
                fresh_overflow.append(c)
                continue
            artist_caps[main_a] = artist_caps.get(main_a, 0) + 1
            clean_c = {k: v for k, v in c.items() if not k.startswith("_")}
            clean_c["index"] = len(fresh_out) + 1
            fresh_out.append(clean_c)
            if len(fresh_out) >= lim:
                break
        if len(fresh_out) < lim and fresh_overflow:
            for c in fresh_overflow:
                clean_c = {k: v for k, v in c.items() if not k.startswith("_")}
                clean_c["index"] = len(fresh_out) + 1
                fresh_out.append(clean_c)
                if len(fresh_out) >= lim:
                    break

        # 2. Build dynamic "Because You Listened To [Artist]" shelf
        spotlight_artist = clean_seeds[var_idx % len(clean_seeds)] if clean_seeds else ""
        because_tracks: List[Dict[str, Any]] = []
        if not spotlight_artist and fresh_out:
            spotlight_artist = self._split_artists(fresh_out[0].get("artist", ""))[0] if fresh_out[0].get("artist") else ""

        if spotlight_artist:
            fresh_title_set = {self._canonical_title(t.get("title", "")) for t in fresh_out}
            radio_res = self.get_song_radio(
                seed_title="",
                seed_artist=spotlight_artist,
                seed_genre=clean_genres[0] if clean_genres else "",
                exclude_titles=list(exclude_titles or []) + [t.get("title", "") for t in fresh_out],
                limit=lim,
                region=clean_region,
                mode="artist",
                avoid_artists=avoid_artists,
            )
            if radio_res.get("success") and radio_res.get("tracks"):
                for tr in radio_res["tracks"]:
                    tc = self._canonical_title(tr.get("title", ""))
                    if tc and tc in fresh_title_set:
                        continue
                    copy_tr = dict(tr)
                    copy_tr["match_reason"] = f"Inspired by {spotlight_artist}"
                    copy_tr["index"] = len(because_tracks) + 1
                    because_tracks.append(copy_tr)
                    if len(because_tracks) >= lim:
                        break

        because_shelf = {
            "artist": spotlight_artist,
            "title": f"Because You Listened To {spotlight_artist}" if spotlight_artist else "Artist Spotlight",
            "subtitle": f"Similar artists & deeper cuts from {spotlight_artist}" if spotlight_artist else "Inspired by your taste",
            "tracks": because_tracks,
        }

        if not fresh_out and not because_tracks:
            return {
                "success": False,
                "error": last_err or "Could not reach Fresh Radar while offline.",
                "fresh_tracks": [],
                "because_shelf": because_shelf,
                "region": clean_region,
            }

        res_payload = {
            "success": True,
            "fresh_tracks": fresh_out,
            "because_shelf": because_shelf,
            "region": clean_region,
        }
        with self._cache_lock:
            if len(self._radar_cache) >= 20:
                oldest_k = min(self._radar_cache.items(), key=lambda kv: kv[1][0])[0]
                self._radar_cache.pop(oldest_k, None)
            self._radar_cache[cache_key] = (time.monotonic(), copy.deepcopy(res_payload))
        return res_payload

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
        """Builds an instant 45-60 song mood-aligned playlist for Focus, Chill, Workout, Acoustic, Party, or Sleep."""
        clean_mood = str(mood_key or "chill").strip().lower()
        clean_region = self.normalize_region(region)
        try:
            lim = max(4, min(60, int(limit or 50)))
        except (TypeError, ValueError):
            lim = 50
        try:
            var_idx = max(0, int(variation or 0))
        except (TypeError, ValueError):
            var_idx = 0

        mood_catalog: Dict[str, Dict[str, Any]] = {
            "focus": {
                "title": "Morning Focus",
                "subtitle": "Clean instrumentals & steady rhythms to lock in",
                "accent": "#38bdf8",
                "genres": ["Instrumental", "Electronic", "Lo-Fi"],
                "queries": ["lofi beats study instrumental", "ambient focus music", "soft piano concentration"],
                "in_queries": ["hindi lofi chill beats", "indian instrumental calm"],
            },
            "chill": {
                "title": "Late Night Chill",
                "subtitle": "Warm, mellow downtempo vibes to unwind",
                "accent": "#a855f7",
                "genres": ["R&B/Soul", "Indie", "Lo-Fi"],
                "queries": ["late night chill r&b", "mellow indie soul", "midnight downtempo pop"],
                "in_queries": ["hindi midnight chill", "indian indie calm"],
            },
            "workout": {
                "title": "Workout & Gym",
                "subtitle": "High-tempo beats and heavy drops to keep pushing",
                "accent": "#ef4444",
                "genres": ["Hip-Hop/Rap", "Electronic", "Dance"],
                "queries": ["workout pump up hits", "high energy gym hip hop", "running cardio dance edm"],
                "in_queries": ["punjabi gym workout hits", "bollywood high energy dance"],
            },
            "acoustic": {
                "title": "Rainy Acoustic",
                "subtitle": "Unplugged vocals, warm strings & heartfelt ballads",
                "accent": "#10b981",
                "genres": ["Singer/Songwriter", "Acoustic", "Folk"],
                "queries": ["acoustic unplugged coffeehouse", "rainy day acoustic indie", "warm guitar ballad"],
                "in_queries": ["hindi unplugged acoustic", "bollywood soulful acoustic"],
            },
            "party": {
                "title": "Party & Desi",
                "subtitle": "Upbeat floorfillers & celebratory anthems",
                "accent": "#f59e0b",
                "genres": ["Dance", "Pop", "Punjabi Pop"],
                "queries": ["party dance club hits", "feel good upbeat pop", "saturday night dance hits"],
                "in_queries": ["bollywood party hits", "punjabi bhangra dance hits"],
            },
            "sleep": {
                "title": "Sleep & Ambient",
                "subtitle": "Peaceful soundscapes & gentle notes for rest",
                "accent": "#6366f1",
                "genres": ["Ambient", "Classical", "New Age"],
                "queries": ["peaceful ambient sleep", "soft piano lullaby calm", "deep sleep relaxing ambient"],
                "in_queries": ["indian flute meditation calm", "peaceful ambient sleep"],
            },
        }
        meta = mood_catalog.get(clean_mood, mood_catalog["chill"])
        queries = list(meta["in_queries"] + meta["queries"]) if clean_region == "in" else list(meta["queries"])
        if var_idx > 0 and len(queries) > 1:
            q_rot = var_idx % len(queries)
            queries = queries[q_rot:] + queries[:q_rot]
        extra_q = [{"term": q, "weight": 4.8 - i * 0.4, "kind": "vibe"} for i, q in enumerate(queries[:5])]

        # Only blend top 3 artists for melodic/chill/party moods so Focus/Sleep remain tranquil
        use_artists = (seed_artists or [])[:3] if clean_mood not in ("focus", "sleep") else []
        rec_res = self.get_recommendations(
            seed_artists=use_artists,
            seed_genres=meta["genres"],
            exclude_titles=exclude_titles,
            limit=lim,
            region=clean_region,
            variation=var_idx,
            _extra_queries=extra_q,
            _max_per_artist=3,
            avoid_artists=avoid_artists,
            artist_profiles=artist_profiles,
            mix_mode=mix_mode,
            _mood_constraint=clean_mood,
        )
        if not rec_res.get("success"):
            return {
                "success": False,
                "error": rec_res.get("error") or f"Could not load {meta['title']} right now.",
                "mood_key": clean_mood,
                "mood_title": meta["title"],
                "mood_subtitle": meta["subtitle"],
                "accent": meta["accent"],
                "tracks": [],
                "region": clean_region,
            }
        tracks = []
        for idx_t, tr in enumerate(rec_res.get("tracks") or [], start=1):
            c = dict(tr)
            c["index"] = idx_t
            c["match_reason"] = meta["title"]
            tracks.append(c)
        return {
            "success": True,
            "mood_key": clean_mood,
            "mood_title": meta["title"],
            "mood_subtitle": meta["subtitle"],
            "accent": meta["accent"],
            "tracks": tracks,
            "region": clean_region,
        }

    def get_artist_hub(
        self,
        artist_name: str = "",
        region: str = "us",
        avoid_artists: Optional[List[str]] = None,
        limit: int = 18,
    ) -> Dict[str, Any]:
        """Fetches top songs, albums, genres, and similar/collaborating artists for Artist Hub."""
        raw_artist = str(artist_name or "").strip()
        parts = self._split_artists(raw_artist)
        clean_artist = parts[0] if parts else raw_artist
        if not clean_artist or clean_artist.lower() in ("unknown", "unknown artist", "various artists"):
            return {"success": False, "error": "Select a valid artist name to open Artist Hub."}

        clean_region = self.normalize_region(region)
        try:
            lim = max(5, min(30, int(limit or 18)))
        except (TypeError, ValueError):
            lim = 18

        avoid_set = set()
        for raw_av in (avoid_artists or []):
            s_av = str(raw_av or "").strip()
            if s_av:
                avoid_set.add(s_av.lower())
                for sp in self._split_artists(s_av):
                    avoid_set.add(sp.lower())

        cache_key = (clean_artist.lower(), clean_region, lim)
        now_mono = time.monotonic()
        with self._cache_lock:
            cached = self._artist_hub_cache.get(cache_key)
            if cached and (now_mono - cached[0]) < 300.0 and requests.get is _DEFAULT_REQUESTS_GET:
                out_c = copy.deepcopy(cached[1])
                if avoid_set:
                    out_c["similar_artists"] = [
                        sa for sa in (out_c.get("similar_artists") or [])
                        if str(sa.get("name") or "").lower() not in avoid_set
                    ]
                out_c["cached"] = True
                return out_c

        target_low = clean_artist.lower()
        top_tracks: List[Dict[str, Any]] = []
        seen_titles = set()
        albums_map: Dict[str, Dict[str, Any]] = {}
        genres: List[str] = []
        seen_genres = set()
        sim_map: Dict[str, Dict[str, Any]] = {}
        hero_cover = ""
        last_err = ""

        try:
            s_resp = self._http_get(
                "https://itunes.apple.com/search",
                params={
                    "term": clean_artist,
                    "media": "music",
                    "entity": "song",
                    "attribute": "artistTerm",
                    "country": clean_region,
                    "limit": 35,
                },
                timeout=9,
            )
            if s_resp.status_code == 200:
                items = s_resp.json().get("results", []) or []
                for item in items:
                    tr_title = str(item.get("trackName") or "").strip()
                    tr_art = str(item.get("artistName") or "").strip()
                    if not tr_title or not tr_art:
                        continue
                    art_parts = self._split_artists(tr_art)
                    art_lows = {p.lower() for p in art_parts} | {tr_art.lower()}
                    is_exact = target_low in art_lows or any(target_low in al for al in art_lows)
                    if not is_exact:
                        continue
                    canon = self._canonical_title(tr_title) or tr_title.lower()
                    if canon in seen_titles:
                        continue
                    seen_titles.add(canon)

                    artwork = self._upgrade_artwork(item.get("artworkUrl100", ""))
                    if not hero_cover and artwork and "icon" not in artwork:
                        hero_cover = artwork
                    dur_ms, dur_fmt = self._format_duration(item.get("trackTimeMillis", 0))
                    g_str = str(item.get("primaryGenreName") or "").strip()
                    if g_str and g_str.lower() not in _GENERIC_GENRES and g_str.lower() not in seen_genres:
                        seen_genres.add(g_str.lower())
                        genres.append(g_str)

                    col_name = str(item.get("collectionName") or "").strip()
                    if col_name and "single" not in col_name.lower() and col_name.lower() not in albums_map and artwork:
                        albums_map[col_name.lower()] = {
                            "id": str(item.get("collectionId") or f"alb_{len(albums_map) + 1}"),
                            "title": col_name,
                            "artist": clean_artist,
                            "cover_url": artwork,
                            "year": str(item.get("releaseDate") or "")[:4],
                            "genre": g_str or "Music",
                            "track_count": int(item.get("trackCount") or 0),
                            "url": str(item.get("collectionViewUrl") or ""),
                        }

                    for co in art_parts:
                        cl = co.lower()
                        if cl != target_low and cl not in avoid_set and cl not in ("unknown", "various artists"):
                            if cl not in sim_map:
                                sim_map[cl] = {"name": co, "cover_url": artwork, "relation": "Collaborator"}

                    top_tracks.append({
                        "index": len(top_tracks) + 1,
                        "id": str(item.get("trackId") or f"ah_{len(top_tracks) + 1}"),
                        "title": tr_title,
                        "artist": tr_art,
                        "album": col_name or "Single",
                        "genre": g_str or "Music",
                        "duration_ms": dur_ms,
                        "duration_formatted": dur_fmt,
                        "cover_url": artwork,
                        "audio_preview": str(item.get("previewUrl") or ""),
                        "url": str(item.get("trackViewUrl") or f"ytsearch1:{tr_art} - {tr_title}"),
                        "release_date": str(item.get("releaseDate") or "")[:10],
                    })
                    if len(top_tracks) >= lim + 6:
                        break
        except Exception as e:
            last_err = str(e)

        # Fetch official albums to enrich Albums row when sparse
        if len(albums_map) < 6:
            try:
                a_resp = self._http_get(
                    "https://itunes.apple.com/search",
                    params={
                        "term": clean_artist,
                        "media": "music",
                        "entity": "album",
                        "attribute": "artistTerm",
                        "country": clean_region,
                        "limit": 12,
                    },
                    timeout=8,
                )
                if a_resp.status_code == 200:
                    for al_it in (a_resp.json().get("results", []) or []):
                        c_name = str(al_it.get("collectionName") or "").strip()
                        c_art = str(al_it.get("artistName") or "").strip()
                        if not c_name or target_low not in c_art.lower():
                            continue
                        ck = c_name.lower()
                        artwork = self._upgrade_artwork(al_it.get("artworkUrl100", ""))
                        if not artwork:
                            continue
                        if not hero_cover:
                            hero_cover = artwork
                        if ck not in albums_map:
                            albums_map[ck] = {
                                "id": str(al_it.get("collectionId") or f"alb_{len(albums_map) + 1}"),
                                "title": c_name,
                                "artist": c_art,
                                "cover_url": artwork,
                                "year": str(al_it.get("releaseDate") or "")[:4],
                                "genre": str(al_it.get("primaryGenreName") or "Music"),
                                "track_count": int(al_it.get("trackCount") or 0),
                                "url": str(al_it.get("collectionViewUrl") or ""),
                            }
            except Exception:
                pass

        # Enrich Similar Artists using top genre or sibling artists
        if len(sim_map) < 6 and genres:
            try:
                g_resp = self._http_get(
                    "https://itunes.apple.com/search",
                    params={
                        "term": f"{genres[0]} hits",
                        "media": "music",
                        "entity": "song",
                        "country": clean_region,
                        "limit": 24,
                    },
                    timeout=8,
                )
                if g_resp.status_code == 200:
                    for git in (g_resp.json().get("results", []) or []):
                        g_art = str(git.get("artistName") or "").strip()
                        artwork = self._upgrade_artwork(git.get("artworkUrl100", ""))
                        for sp in self._split_artists(g_art):
                            sl = sp.lower()
                            if sl and sl != target_low and sl not in avoid_set and sl not in ("unknown", "various artists") and sl not in sim_map:
                                sim_map[sl] = {"name": sp, "cover_url": artwork, "relation": genres[0]}
                                if len(sim_map) >= 10:
                                    break
                        if len(sim_map) >= 10:
                            break
            except Exception:
                pass

        albums = sorted(albums_map.values(), key=lambda x: str(x.get("year") or "0"), reverse=True)[:10]
        similar_artists = list(sim_map.values())[:8]

        if not top_tracks and not albums:
            return {
                "success": False,
                "error": last_err or f"Could not load catalog for {clean_artist} right now.",
                "artist": clean_artist,
                "cover_url": "",
                "genres": [],
                "top_tracks": [],
                "albums": [],
                "similar_artists": [],
                "region": clean_region,
            }

        res_hub = {
            "success": True,
            "artist": clean_artist,
            "cover_url": hero_cover,
            "genres": genres[:4],
            "top_tracks": top_tracks[:lim],
            "albums": albums,
            "similar_artists": similar_artists,
            "region": clean_region,
        }
        with self._cache_lock:
            if len(self._artist_hub_cache) >= 24:
                oldest_k = min(self._artist_hub_cache.items(), key=lambda kv: kv[1][0])[0]
                self._artist_hub_cache.pop(oldest_k, None)
            self._artist_hub_cache[cache_key] = (time.monotonic(), copy.deepcopy(res_hub))
        return res_hub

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
        """
        Generates an instant sequenced playlist from natural-language prompts, vibe pills,
        era filters, local Vault gems, and online catalog recommendations.
        """
        try:
            lim = max(10, min(60, int(limit or 35)))
        except (TypeError, ValueError):
            lim = 35
        try:
            var_idx = max(0, int(variation or 0))
        except (TypeError, ValueError):
            var_idx = 0

        clean_region = self.normalize_region(region)
        raw_prompt = str(prompt or "").strip()
        parsed = self._parse_playlist_prompt(raw_prompt, vibe_key, clean_region)
        mood = parsed["mood"]
        era = parsed["era"]
        scene_terms = parsed["scene_terms"]

        clean_mix_mode = str(mix_mode or "balanced").strip().lower()
        if clean_mix_mode not in ("balanced", "familiar", "discover"):
            clean_mix_mode = "balanced"
        if parsed["wants_discover"] and clean_mix_mode == "balanced":
            clean_mix_mode = "discover"

        avoid_set = set()
        for raw_av in (avoid_artists or []):
            s_av = str(raw_av or "").strip()
            if s_av:
                avoid_set.add(s_av.lower())
                for part in self._split_artists(s_av):
                    if part:
                        avoid_set.add(part.lower())

        excl_raw = {str(x).strip().lower() for x in (exclude_titles or []) if str(x).strip()}
        excl_canon = {self._canonical_title(x) for x in excl_raw if self._canonical_title(x)}

        accent_map = {
            "workout": "#ef4444", "focus": "#38bdf8", "sleep": "#6366f1", "acoustic": "#10b981",
            "party": "#f59e0b", "romantic": "#ec4899", "sad": "#818cf8", "chill": "#a855f7",
        }
        badge = (mood or era or ("DISCOVER" if clean_mix_mode == "discover" else "SMART")).upper()[:10]
        accent = accent_map.get(mood, "#10b981")

        # 1. Score matching tracks from offline Vault so generated playlists work offline too
        prompt_tokens = [
            tok for tok in re.findall(r"[\w']{3,}", f"{raw_prompt} {vibe_key}".lower())
            if tok not in {"songs", "music", "mix", "playlist", "for", "with", "and", "the", "vibe", "vibes", "best", "hits"}
        ]
        seed_art_set = {str(a).strip().lower() for a in (seed_artists or []) if str(a).strip()}
        seed_gen_set = {str(g).strip().lower() for g in (seed_genres or []) if str(g).strip()}

        pool_items: List[Dict[str, Any]] = []
        seen_keys = set()

        for lt in (local_tracks or []):
            if not isinstance(lt, dict):
                continue
            t_title = str(lt.get("title") or "").strip()
            t_art = str(lt.get("artist") or "").strip()
            if not t_title or not t_art:
                continue
            tc = self._canonical_title(t_title) or t_title.lower()
            if t_title.lower() in excl_raw or (tc and tc in excl_canon):
                continue
            parts = self._split_artists(t_art)
            if avoid_set and (t_art.lower() in avoid_set or any(p.lower() in avoid_set for p in parts)):
                continue
            pa = (parts[0] if parts else t_art).lower()
            d_key = f"{pa}|{tc}"
            if d_key in seen_keys:
                continue

            hay = " ".join([
                t_title, t_art, str(lt.get("album") or ""), str(lt.get("genre") or ""), str(lt.get("mood") or "")
            ]).lower()
            v_score = 0.0
            for pt in prompt_tokens:
                if pt in hay:
                    v_score += 2.2
            if mood:
                v_score += self._mood_congruence_bonus(lt, mood)
            if era:
                yr_str = str(lt.get("year") or lt.get("release_date") or "")[:3]
                if yr_str == era[:3]:
                    v_score += 2.6
                elif yr_str:
                    v_score -= 1.2
            if any(p.lower() in seed_art_set for p in parts):
                v_score += 2.0
            if any(sg in hay for sg in seed_gen_set):
                v_score += 1.2

            # Include Vault items that clearly align (or when no narrow prompt filter was typed)
            has_narrow_filter = bool(prompt_tokens or mood or era)
            if (not has_narrow_filter and v_score > -1.0) or v_score >= 1.8:
                seen_keys.add(d_key)
                c_lt = dict(lt)
                c_lt["match_reason"] = f"Vault Match · {mood.title() if mood else 'Your Library'}"
                c_lt["_primary_artist"] = pa
                c_lt["_is_top_seed"] = True
                c_lt["_source_kind"] = "artist"
                c_lt["_score"] = max(2.2, 3.6 + v_score)
                c_lt["_audio_vec"] = self._estimate_audio_profile(c_lt)
                pool_items.append(c_lt)

        # Keep local Vault fraction balanced (~30% max of final list when online is expected)
        vault_cap = max(4, lim // 3)
        pool_items = sorted(pool_items, key=lambda x: x.get("_score", 0.0), reverse=True)[:vault_cap]
        vault_count_pool = len(pool_items)
        seen_keys = {
            f"{it.get('_primary_artist', '')}|{self._canonical_title(it.get('title', '')) or str(it.get('title', '')).lower()}"
            for it in pool_items
        }

        # 2. Fetch tailored online tracks
        extra_q: List[Dict[str, Any]] = []
        for i_s, term in enumerate(scene_terms[:3]):
            extra_q.append({"term": term, "weight": 5.6 - i_s * 0.5, "kind": "vibe"})
        if mood and mood in _MOOD_AUDIO_KEYWORDS and len(extra_q) < 3:
            mood_hint_q = {
                "workout": "high energy workout gym hits",
                "focus": "instrumental lofi study focus",
                "sleep": "peaceful ambient sleep piano",
                "acoustic": "unplugged acoustic chill melodies",
                "party": "upbeat dance party hits",
                "romantic": "romantic soulful love songs",
                "sad": "heartbreak sad acoustic ballads",
                "chill": "late night chill lofi r&b",
            }.get(mood, f"{mood} music hits")
            if clean_region == "in" and "hindi" not in raw_prompt.lower() and mood in ("romantic", "sad", "chill", "acoustic", "party"):
                extra_q.append({"term": f"hindi {mood} hits", "weight": 4.8, "kind": "vibe"})
            extra_q.append({"term": mood_hint_q, "weight": 4.5, "kind": "vibe"})

        # Only feed user seed_artists when compatible with the requested vibe/era
        use_artists = (seed_artists or [])[:6] if not raw_prompt and mood not in ("focus", "sleep") else (seed_artists or [])[:2]
        use_genres = seed_genres or []

        rec_res = self.get_recommendations(
            seed_artists=use_artists,
            seed_genres=use_genres,
            exclude_titles=exclude_titles,
            limit=max(20, lim),
            region=clean_region,
            variation=var_idx,
            _extra_queries=extra_q or None,
            _max_per_artist=3,
            avoid_artists=avoid_artists,
            artist_profiles=artist_profiles,
            mix_mode=clean_mix_mode,
            _mood_constraint=mood,
            _era_hint=era,
        )

        if rec_res.get("success") and rec_res.get("tracks"):
            for r_i, ot in enumerate(rec_res["tracks"]):
                tt = str(ot.get("title") or "").strip()
                ta = str(ot.get("artist") or "").strip()
                tc = self._canonical_title(tt) or tt.lower()
                parts = self._split_artists(ta)
                pa = (parts[0] if parts else ta).lower()
                dk = f"{pa}|{tc}"
                if not tc or dk in seen_keys:
                    continue
                seen_keys.add(dk)
                c_ot = dict(ot)
                c_ot["_primary_artist"] = pa
                c_ot["_is_top_seed"] = bool(pa in seed_art_set)
                c_ot["_source_kind"] = "discovery"
                c_ot["_score"] = max(1.0, 5.2 - r_i * 0.08)
                c_ot["_audio_vec"] = self._estimate_audio_profile(c_ot)
                pool_items.append(c_ot)

        if not pool_items:
            return {
                "success": False,
                "error": (rec_res.get("error") if isinstance(rec_res, dict) else "") or "Could not generate playlist tracks right now.",
                "tracks": [],
                "region": clean_region,
            }

        sequenced = self._sequence_tracks_with_pacing(
            pool_items,
            limit_val=lim,
            max_per_art_val=3,
            mix_mode=clean_mix_mode,
            var_idx=var_idx,
        )

        vault_final = sum(1 for t in sequenced if t.get("file_path"))
        gen_title = raw_prompt.title()[:50] if raw_prompt else (
            f"{era} Classics Mix" if era else (f"{mood.title()} Mix" if mood else ("Fresh Discovery Mix" if clean_mix_mode == "discover" else "Personal Signature Mix"))
        )
        gen_desc = (
            f"Curated for \"{raw_prompt}\"" if raw_prompt else f"{len(sequenced)} songs sequenced smoothly ({clean_mix_mode} blend)"
        )
        return {
            "success": True,
            "title": gen_title,
            "description": gen_desc,
            "subtitle": gen_desc,
            "badge": badge,
            "accent": accent,
            "mood_key": mood,
            "era": era,
            "mix_mode": clean_mix_mode,
            "tracks": sequenced,
            "vault_count": vault_final,
            "online_count": max(0, len(sequenced) - vault_final),
            "region": clean_region,
            "_vault_pool_matched": vault_count_pool,
        }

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
        """
        Analyzes the collective centroid of a user's playlist (artists, genres, era) and returns
        12+ fresh, duplicate-free companion tracks from local Vault + online catalog.
        """
        try:
            lim = max(4, min(30, int(limit or 12)))
        except (TypeError, ValueError):
            lim = 12
        try:
            var_idx = max(0, int(variation or 0))
        except (TypeError, ValueError):
            var_idx = 0

        clean_region = self.normalize_region(region)
        pl_items = [t for t in (playlist_tracks or []) if isinstance(t, dict) and (t.get("title") or t.get("artist"))]

        avoid_set = set()
        for raw_av in (avoid_artists or []):
            s_av = str(raw_av or "").strip()
            if s_av:
                avoid_set.add(s_av.lower())
                for part in self._split_artists(s_av):
                    avoid_set.add(part.lower())

        artist_weights: Dict[str, float] = {}
        artist_display: Dict[str, str] = {}
        genre_weights: Dict[str, float] = {}
        existing_pair_keys = set()
        existing_canon_titles = set()
        existing_ids = set()
        existing_paths = set()
        all_excludes: List[str] = [str(x).strip() for x in (exclude_titles or []) if str(x).strip()]

        for tr in pl_items:
            t_title = str(tr.get("title") or "").strip()
            t_art = str(tr.get("artist") or "").strip()
            t_gen = str(tr.get("genre") or "").strip()
            tc = self._canonical_title(t_title) or t_title.lower()
            parts = self._split_artists(t_art)
            pa = (parts[0] if parts else t_art).lower()
            if tc:
                existing_canon_titles.add(tc)
                existing_pair_keys.add(f"{pa}|{tc}")
                if t_title:
                    all_excludes.append(t_title)
            if tr.get("id"):
                existing_ids.add(str(tr["id"]))
            if tr.get("file_path"):
                existing_paths.add(str(tr["file_path"]))

            for idx_p, p_art in enumerate(parts):
                pl_key = p_art.lower()
                if pl_key and pl_key not in avoid_set and pl_key not in ("unknown", "unknown artist", "various artists"):
                    artist_weights[pl_key] = artist_weights.get(pl_key, 0.0) + (1.2 if idx_p == 0 else 0.7)
                    artist_display.setdefault(pl_key, p_art)
            if t_gen and t_gen.lower() not in _GENERIC_GENRES:
                genre_weights[t_gen] = genre_weights.get(t_gen, 0.0) + 1.0

        for x in (exclude_titles or []):
            tcx = self._canonical_title(x)
            if tcx:
                existing_canon_titles.add(tcx)

        top_artists_ranked = sorted(artist_weights.items(), key=lambda kv: kv[1], reverse=True)
        seed_artists = [artist_display[k] for k, _ in top_artists_ranked[:8]]
        seed_genres = [g for g, _ in sorted(genre_weights.items(), key=lambda kv: kv[1], reverse=True)[:5]]
        artist_profiles = [
            {"artist": artist_display[k], "genre": seed_genres[0] if seed_genres else "", "score": round(w, 2)}
            for k, w in top_artists_ranked[:16]
        ]

        # Build Vault suggestions first
        pool: List[Dict[str, Any]] = []
        seen_cands = set()

        def _is_already_in_pl(cand_t: str, cand_a: str, cid: str = "", cpath: str = "") -> bool:
            if cid and cid in existing_ids:
                return True
            if cpath and cpath in existing_paths:
                return True
            tc_v = self._canonical_title(cand_t) or cand_t.lower()
            parts_v = self._split_artists(cand_a)
            pa_v = (parts_v[0] if parts_v else cand_a).lower()
            if f"{pa_v}|{tc_v}" in existing_pair_keys:
                return True
            if tc_v and tc_v in existing_canon_titles:
                return True
            return False

        for lt in (local_tracks or []):
            if not isinstance(lt, dict):
                continue
            t_t = str(lt.get("title") or "").strip()
            t_a = str(lt.get("artist") or "").strip()
            if not t_t or not t_a:
                continue
            if _is_already_in_pl(t_t, t_a, str(lt.get("id") or ""), str(lt.get("file_path") or "")):
                continue
            parts = self._split_artists(t_a)
            if avoid_set and (t_a.lower() in avoid_set or any(p.lower() in avoid_set for p in parts)):
                continue
            pa = (parts[0] if parts else t_a).lower()
            tc = self._canonical_title(t_t) or t_t.lower()
            dk = f"{pa}|{tc}"
            if dk in seen_cands:
                continue

            fit = 0.0
            reason_v = "From your offline Vault"
            for p in parts:
                if p.lower() in artist_weights:
                    fit += 2.6 + min(2.0, artist_weights[p.lower()] * 0.4)
                    reason_v = f"In Vault · {p}"
                    break
            lt_g = str(lt.get("genre") or "").lower()
            if lt_g and any(sg.lower() in lt_g or lt_g in sg.lower() for sg in seed_genres):
                fit += 1.6
            if fit > 0:
                seen_cands.add(dk)
                c_lt = dict(lt)
                c_lt["match_reason"] = reason_v
                c_lt["_primary_artist"] = pa
                c_lt["_is_top_seed"] = False
                c_lt["_source_kind"] = "discovery"
                c_lt["_score"] = fit + 2.0
                c_lt["_audio_vec"] = self._estimate_audio_profile(c_lt)
                pool.append(c_lt)

        extra_q = []
        clean_pl_name = str(playlist_name or "").strip()
        if not seed_artists and clean_pl_name:
            extra_q.append({"term": clean_pl_name, "weight": 4.2, "kind": "vibe"})

        rec = self.get_recommendations(
            seed_artists=seed_artists,
            seed_genres=seed_genres,
            exclude_titles=all_excludes[:140],
            limit=max(20, lim * 2),
            region=clean_region,
            variation=var_idx,
            _extra_queries=extra_q or None,
            _max_per_artist=2,
            avoid_artists=avoid_artists,
            artist_profiles=artist_profiles,
            mix_mode="discover",
        )
        if rec.get("success") and rec.get("tracks"):
            for r_i, tr in enumerate(rec["tracks"]):
                tt = str(tr.get("title") or "").strip()
                ta = str(tr.get("artist") or "").strip()
                if not tt or not ta or _is_already_in_pl(tt, ta, str(tr.get("id") or "")):
                    continue
                parts = self._split_artists(ta)
                pa = (parts[0] if parts else ta).lower()
                tc = self._canonical_title(tt) or tt.lower()
                dk = f"{pa}|{tc}"
                if dk in seen_cands:
                    continue
                seen_cands.add(dk)
                c_tr = dict(tr)
                c_tr["_primary_artist"] = pa
                c_tr["_is_top_seed"] = bool(pa in artist_weights)
                c_tr["_source_kind"] = "discovery"
                c_tr["_score"] = max(1.0, 5.0 - r_i * 0.12)
                c_tr["_audio_vec"] = self._estimate_audio_profile(c_tr)
                pool.append(c_tr)

        if not pool:
            return {
                "success": False,
                "error": (rec.get("error") if isinstance(rec, dict) else "") or "No new suggestions found right now.",
                "tracks": [],
                "centroid_artists": seed_artists[:4],
                "centroid_genres": seed_genres[:3],
            }

        ordered = self._sequence_tracks_with_pacing(
            pool,
            limit_val=lim,
            max_per_art_val=2,
            mix_mode="discover",
            var_idx=var_idx,
        )
        return {
            "success": True,
            "tracks": ordered,
            "centroid_artists": seed_artists[:4],
            "centroid_genres": seed_genres[:3],
            "reason": f"Matched to {', '.join(seed_artists[:3])}" if seed_artists else (clean_pl_name or "Matched to playlist vibe"),
        }

    def get_home_playlists(
        self,
        seed_artists: Optional[List[str]] = None,
        seed_genres: Optional[List[str]] = None,
        avoid_artists: Optional[List[str]] = None,
        region: str = "us",
        local_tracks: Optional[List[Dict[str, Any]]] = None,
        variation: int = 0,
    ) -> Dict[str, Any]:
        """Builds Spotify-style Home circular Favorite Artists, Artist Mix playlists ('This Is X'), and Top Charts/Throwback playlists."""
        clean_region = self.normalize_region(region)
        try:
            var_idx = max(0, int(variation or 0))
        except (TypeError, ValueError):
            var_idx = 0

        avoid_set = set()
        for raw_av in (avoid_artists or []):
            s_av = str(raw_av or "").strip()
            if s_av:
                avoid_set.add(s_av.lower())
                for sp in self._split_artists(s_av):
                    avoid_set.add(sp.lower())

        def _is_art_avoided(raw_a: str) -> bool:
            if not avoid_set:
                return False
            al = str(raw_a or "").strip().lower()
            if al in avoid_set:
                return True
            return any(p.lower() in avoid_set for p in self._split_artists(raw_a))

        seed_art_list: List[str] = []
        seen_sa = set()
        for raw_a in (seed_artists or []):
            for part in self._split_artists(str(raw_a or "").strip()):
                pl = part.lower()
                if pl and pl not in seen_sa and pl not in avoid_set and pl not in ("unknown", "unknown artist", "various artists"):
                    seen_sa.add(pl)
                    seed_art_list.append(part)
                    if len(seed_art_list) >= 8:
                        break
            if len(seed_art_list) >= 8:
                break

        local_pool: List[Dict[str, Any]] = []
        local_by_artist: Dict[str, List[Dict[str, Any]]] = {}
        local_artist_counts: Dict[str, Tuple[str, int, str]] = {}
        for lt in (local_tracks or [])[:300]:
            if not isinstance(lt, dict) or not lt.get("title"):
                continue
            la = str(lt.get("artist") or "").strip()
            if not la or _is_art_avoided(la):
                continue
            local_pool.append(lt)
            for part in self._split_artists(la)[:2]:
                pl = part.lower()
                if pl in ("unknown", "unknown artist", "various artists"):
                    continue
                local_by_artist.setdefault(pl, []).append(lt)
                prev_name, prev_cnt, prev_cov = local_artist_counts.get(pl, (part, 0, ""))
                cov_cand = str(lt.get("cover_url") or "")
                if cov_cand and "icon_" not in cov_cand:
                    if not prev_cov or (prev_cov.startswith("/api/cover") and not cov_cand.startswith("/api/cover")):
                        prev_cov = cov_cand
                local_artist_counts[pl] = (prev_name, prev_cnt + 1, prev_cov)

        cache_key = (
            tuple(a.lower() for a in seed_art_list[:6]),
            clean_region,
            var_idx,
            len(local_pool),
        )
        now_mono = time.monotonic()
        with self._cache_lock:
            cached = self._home_playlists_cache.get(cache_key)
            if cached and (now_mono - cached[0]) < 300.0 and requests.get is _DEFAULT_REQUESTS_GET:
                res_copy = copy.deepcopy(cached[1])
                res_copy["cached"] = True
                return res_copy

        region_labels = {
            "in": "India",
            "us": "USA",
            "gb": "UK",
            "kr": "South Korea",
            "jp": "Japan",
        }
        reg_label = region_labels.get(clean_region, clean_region.upper())
        alt_region = "us" if clean_region != "us" else "gb"
        alt_label = "Global Top" if alt_region == "us" else "UK Top"

        throwback_terms = {
            "in": "2010s bollywood hindi romantic hits",
            "kr": "classic kpop hits",
            "jp": "japanese city pop hits",
            "gb": "2010s british pop hits",
            "us": "2010s pop throwback hits",
        }
        tb_query = throwback_terms.get(clean_region, "2010s pop throwback hits")

        regional_charts: List[Dict[str, Any]] = []
        global_charts: List[Dict[str, Any]] = []
        throwback_online: List[Dict[str, Any]] = []
        artist_tracks_map: Dict[str, List[Dict[str, Any]]] = {}

        def _fetch_chart(reg_code: str, lim_val: int) -> List[Dict[str, Any]]:
            try:
                rows = self._fetch_rss_trending(reg_code, lim_val, force_refresh=False)
                out = [r for r in rows if r and not _is_art_avoided(r.get("artist", ""))]
                return out
            except Exception:
                return []

        def _fetch_artist_songs(art_name: str) -> List[Dict[str, Any]]:
            out: List[Dict[str, Any]] = []
            seen_t = set()
            art_low = art_name.lower()
            for loc_t in local_by_artist.get(art_low, []):
                tc = self._canonical_title(loc_t.get("title", "")) or str(loc_t.get("title", "")).lower()
                if tc and tc not in seen_t:
                    seen_t.add(tc)
                    c_loc = dict(loc_t)
                    c_loc["match_reason"] = f"Saved · {art_name}"
                    out.append(c_loc)
            try:
                resp = self._http_get(
                    "https://itunes.apple.com/search",
                    params={
                        "term": art_name,
                        "media": "music",
                        "entity": "song",
                        "attribute": "artistTerm",
                        "country": clean_region,
                        "limit": 35,
                    },
                    timeout=(2.2, 4.5),
                )
                if resp.status_code == 200:
                    for item in (resp.json().get("results") or []):
                        tt = str(item.get("trackName") or "").strip()
                        ta = str(item.get("artistName") or "").strip()
                        if not tt or not ta or _is_art_avoided(ta):
                            continue
                        parts = self._split_artists(ta)
                        if art_low not in {p.lower() for p in parts} and art_low not in ta.lower():
                            continue
                        tc = self._canonical_title(tt) or tt.lower()
                        if not tc or tc in seen_t:
                            continue
                        seen_t.add(tc)
                        dur_ms, dur_fmt = self._format_duration(item.get("trackTimeMillis", 0))
                        out.append({
                            "id": str(item.get("trackId") or ""),
                            "title": tt,
                            "artist": ta,
                            "album": str(item.get("collectionName") or "Single"),
                            "genre": self._pick_specific_genre(item.get("primaryGenreName"), "Music"),
                            "duration_ms": dur_ms,
                            "duration_formatted": dur_fmt,
                            "cover_url": self._upgrade_artwork(item.get("artworkUrl100", "")),
                            "audio_preview": str(item.get("previewUrl") or ""),
                            "url": str(item.get("trackViewUrl") or f"ytsearch1:{ta} - {tt}"),
                            "match_reason": f"Best of {art_name}",
                        })
            except Exception:
                pass
            return out

        def _fetch_throwback() -> List[Dict[str, Any]]:
            out: List[Dict[str, Any]] = []
            seen_t = set()
            for loc_t in local_pool:
                try:
                    yr = int(loc_t.get("year") or 0)
                except (TypeError, ValueError):
                    yr = 0
                if 1970 <= yr <= 2018:
                    tc = self._canonical_title(loc_t.get("title", "")) or str(loc_t.get("title", "")).lower()
                    if tc and tc not in seen_t:
                        seen_t.add(tc)
                        c_loc = dict(loc_t)
                        c_loc["match_reason"] = f"Vault Throwback ({yr})"
                        out.append(c_loc)
            try:
                resp = self._http_get(
                    "https://itunes.apple.com/search",
                    params={
                        "term": tb_query,
                        "media": "music",
                        "entity": "song",
                        "country": clean_region,
                        "limit": 45,
                    },
                    timeout=(2.2, 4.5),
                )
                if resp.status_code == 200:
                    for item in (resp.json().get("results") or []):
                        tt = str(item.get("trackName") or "").strip()
                        ta = str(item.get("artistName") or "").strip()
                        if not tt or not ta or _is_art_avoided(ta):
                            continue
                        tc = self._canonical_title(tt) or tt.lower()
                        if not tc or tc in seen_t:
                            continue
                        seen_t.add(tc)
                        dur_ms, dur_fmt = self._format_duration(item.get("trackTimeMillis", 0))
                        out.append({
                            "id": str(item.get("trackId") or ""),
                            "title": tt,
                            "artist": ta,
                            "album": str(item.get("collectionName") or "Single"),
                            "genre": self._pick_specific_genre(item.get("primaryGenreName"), "Throwback"),
                            "duration_ms": dur_ms,
                            "duration_formatted": dur_fmt,
                            "cover_url": self._upgrade_artwork(item.get("artworkUrl100", "")),
                            "audio_preview": str(item.get("previewUrl") or ""),
                            "url": str(item.get("trackViewUrl") or f"ytsearch1:{ta} - {tt}"),
                            "match_reason": "Throwback Era Hit",
                        })
            except Exception:
                pass
            return out

        # Stage 1: Fetch charts & throwback quickly, plus initial seed artists
        initial_artists = list(seed_art_list[:4])
        if len(initial_artists) < 4 and local_artist_counts:
            sorted_loc_art = sorted(local_artist_counts.values(), key=lambda x: x[1], reverse=True)
            for nm, _, _ in sorted_loc_art:
                if nm.lower() not in {x.lower() for x in initial_artists}:
                    initial_artists.append(nm)
                if len(initial_artists) >= 4:
                    break

        if requests.get is _DEFAULT_REQUESTS_GET:
            with ThreadPoolExecutor(max_workers=6) as hp_pool:
                fut_reg = hp_pool.submit(_fetch_chart, clean_region, 45)
                fut_alt = hp_pool.submit(_fetch_chart, alt_region, 45)
                fut_tb = hp_pool.submit(_fetch_throwback)
                fut_arts = {a: hp_pool.submit(_fetch_artist_songs, a) for a in initial_artists}
                regional_charts = fut_reg.result()
                global_charts = fut_alt.result()
                throwback_online = fut_tb.result()
                for a_name, f_art in fut_arts.items():
                    artist_tracks_map[a_name] = f_art.result()
        else:
            regional_charts = _fetch_chart(clean_region, 45)
            global_charts = _fetch_chart(alt_region, 45)
            throwback_online = _fetch_throwback()
            for a_name in initial_artists:
                artist_tracks_map[a_name] = _fetch_artist_songs(a_name)

        # Fill top artist mixes from charts if user had fewer than 4 seed/local artists
        extra_chart_artists: List[str] = []
        seen_all_arts = {a.lower() for a in initial_artists}
        for cr in regional_charts + global_charts:
            for part in self._split_artists(cr.get("artist", ""))[:1]:
                pl = part.lower()
                if pl and pl not in seen_all_arts and pl not in avoid_set and pl not in ("unknown", "unknown artist", "various artists"):
                    seen_all_arts.add(pl)
                    extra_chart_artists.append(part)
                    break
            if len(initial_artists) + len(extra_chart_artists) >= 4:
                break

        if extra_chart_artists:
            target_extra = extra_chart_artists[: max(0, 4 - len(initial_artists))]
            if requests.get is _DEFAULT_REQUESTS_GET and len(target_extra) > 1:
                with ThreadPoolExecutor(max_workers=len(target_extra)) as ex_pool:
                    futs = {a: ex_pool.submit(_fetch_artist_songs, a) for a in target_extra}
                    for a_name, f_art in futs.items():
                        artist_tracks_map[a_name] = f_art.result()
            else:
                for a_name in target_extra:
                    artist_tracks_map[a_name] = _fetch_artist_songs(a_name)

        ordered_mix_artists = initial_artists + [a for a in extra_chart_artists if a in artist_tracks_map]
        if var_idx > 0 and len(ordered_mix_artists) > 1:
            rot = var_idx % len(ordered_mix_artists)
            ordered_mix_artists = ordered_mix_artists[rot:] + ordered_mix_artists[:rot]

        accents = ("#10b981", "#8b5cf6", "#f59e0b", "#06b6d4")
        artist_mixes: List[Dict[str, Any]] = []
        for idx, art_name in enumerate(ordered_mix_artists[:4]):
            t_list = list(artist_tracks_map.get(art_name) or [])
            if not t_list:
                continue
            for ti, tr in enumerate(t_list, start=1):
                tr["index"] = ti
            artist_mixes.append({
                "id": f"artist_mix_{idx + 1}_{re.sub(r'[^a-z0-9]+', '_', art_name.lower()).strip('_')[:24]}",
                "badge": "THIS IS",
                "accent": accents[idx % len(accents)],
                "title": f"This Is {art_name}",
                "subtitle": f"Top hits, collaborations & essential tracks by {art_name}",
                "vibe_label": "Artist Spotlight",
                "artist": art_name,
                "tracks": t_list[:45],
            })

        # Build circular Favorite / Suggested Artists list (8-10 artists)
        favorite_artists: List[Dict[str, Any]] = []
        fav_seen = set()

        def _push_artist(art_name: str, cover: str = "", genre: str = "", badge: str = "") -> None:
            clean_nm = str(art_name or "").strip()
            al = clean_nm.lower()
            if not clean_nm or al in fav_seen or al in avoid_set or al in ("unknown", "unknown artist", "various artists"):
                return
            fav_seen.add(al)
            img = cover
            if not img:
                a_tracks = artist_tracks_map.get(clean_nm) or local_by_artist.get(al) or []
                for tr in a_tracks:
                    c_u = str(tr.get("cover_url") or "")
                    if c_u and "icon_" not in c_u and not c_u.startswith("/api/cover"):
                        img = c_u
                        break
            if not img:
                for tr in regional_charts + global_charts:
                    if al in str(tr.get("artist") or "").lower():
                        c_u = str(tr.get("cover_url") or "")
                        if c_u and "icon_" not in c_u:
                            img = c_u
                            break
            favorite_artists.append({
                "name": clean_nm,
                "cover_url": img,
                "genre": genre or "Artist",
                "subtitle": badge or (genre or "Artist"),
            })

        for sa in seed_art_list:
            loc_meta = local_artist_counts.get(sa.lower())
            _push_artist(sa, cover=(loc_meta[2] if loc_meta else ""), badge="Top Listener Pick")
        for loc_nm, loc_cnt, loc_cov in sorted(local_artist_counts.values(), key=lambda x: x[1], reverse=True):
            _push_artist(loc_nm, cover=loc_cov, badge=f"{loc_cnt} in Vault")
        for cr in regional_charts + global_charts:
            for part in self._split_artists(cr.get("artist", ""))[:1]:
                _push_artist(part, cover=str(cr.get("cover_url") or ""), genre=str(cr.get("genre") or ""), badge="Popular Chart Artist")
            if len(favorite_artists) >= 10:
                break

        charts_playlists: List[Dict[str, Any]] = []
        if regional_charts:
            for ri, rt in enumerate(regional_charts[:50], start=1):
                rt["index"] = ri
            charts_playlists.append({
                "id": f"chart_top_{clean_region}",
                "badge": "TOP 50",
                "accent": "#10b981",
                "title": f"Top 50 {reg_label}",
                "subtitle": f"Most-played official hits across {reg_label}",
                "vibe_label": "Regional Charts",
                "tracks": regional_charts[:50],
            })
        if global_charts:
            for gi, gt in enumerate(global_charts[:50], start=1):
                gt["index"] = gi
            charts_playlists.append({
                "id": f"chart_global_{alt_region}",
                "badge": "CHARTS",
                "accent": "#06b6d4",
                "title": f"{alt_label} Hits",
                "subtitle": "Trending international singles & pop anthems",
                "vibe_label": "Global Charts",
                "tracks": global_charts[:50],
            })
        if throwback_online:
            for ti, tt in enumerate(throwback_online[:45], start=1):
                tt["index"] = ti
            charts_playlists.append({
                "id": f"chart_throwback_{clean_region}",
                "badge": "REWIND",
                "accent": "#f59e0b",
                "title": f"{reg_label} Throwback Hits",
                "subtitle": "2010s & nostalgic favorites built for sing-alongs",
                "vibe_label": "Era Mix",
                "tracks": throwback_online[:45],
            })

        result = {
            "success": True,
            "region": clean_region,
            "favorite_artists": favorite_artists[:10],
            "artist_mixes": artist_mixes,
            "charts_playlists": charts_playlists,
        }
        with self._cache_lock:
            if len(self._home_playlists_cache) >= 16:
                oldest_k = min(self._home_playlists_cache.items(), key=lambda kv: kv[1][0])[0]
                self._home_playlists_cache.pop(oldest_k, None)
            self._home_playlists_cache[cache_key] = (time.monotonic(), copy.deepcopy(result))
        return result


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
