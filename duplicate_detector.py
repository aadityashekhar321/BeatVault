import json
import os
import re
import tempfile
import threading
import unicodedata
from collections import Counter
from difflib import SequenceMatcher
from typing import Any, Dict, FrozenSet, List, Optional, Set, Tuple
import mutagen
from mutagen.easyid3 import EasyID3

_DISK_CACHE_LOCK = threading.RLock()

SUPPORTED_AUDIO_EXTENSIONS = (".mp3", ".flac", ".m4a", ".opus", ".ogg", ".wav")

_GENERIC_ARTIST_TOKENS = frozenset({
    "dj", "the", "mc", "mr", "ms", "mrs", "dr", "official", "music",
    "records", "topic", "vevo", "channel", "presents", "ft", "feat", "and",
})

_ARTIST_NOISE_TAIL_RX = re.compile(
    r"(?:\s*-\s*|\s+)(?:official(?:\s+(?:music|channel|artist))?|vevo|topic|channel)$",
    re.IGNORECASE,
)

_PART_NUMBER_RX = re.compile(
    r"(?:^|\b)(?:part|pt\.?|vol\.?|volume|chapter|episode|ep\.?|act)\s*(?:\d+|iv|v?i{1,3})\b",
    re.IGNORECASE,
)

_TRAILING_VERSION_NUM_RX = re.compile(r"\s+(?:[2-9]|ii|iii|iv)$", re.IGNORECASE)

_EDITION_PATTERNS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("slowed", re.compile(r"\bslowed\b", re.IGNORECASE)),
    ("reverb", re.compile(r"\breverb(?:ed)?\b", re.IGNORECASE)),
    ("lofi", re.compile(r"\blo[\s\-]?fi\b", re.IGNORECASE)),
    ("remix", re.compile(r"\b(?:remix(?:ed)?|bootleg|club\s+mix|dj\s+mix)\b", re.IGNORECASE)),
    ("sped_up", re.compile(r"\b(?:sped[\s\-]?up|speed[\s\-]?up|nightcore)\b", re.IGNORECASE)),
    ("instrumental", re.compile(r"\b(?:instrumental|karaoke|minus\s+one)\b", re.IGNORECASE)),
    ("acoustic", re.compile(r"\b(?:acoustic|unplugged)\b", re.IGNORECASE)),
    ("8d", re.compile(r"\b8d(?:\s+audio)?\b", re.IGNORECASE)),
    ("mashup", re.compile(r"\bmashup\b", re.IGNORECASE)),
    ("reprise", re.compile(r"\breprise\b", re.IGNORECASE)),
    ("cover", re.compile(r"\b(?:cover\s+version|piano\s+cover|guitar\s+cover)\b", re.IGNORECASE)),
)

_NOISE_SEGMENT_RX = re.compile(
    r"^(?:"
    r"from\b.*|"
    r"(?:official\s*)?(?:music\s*)?(?:video|audio|lyric\s*video|lyrics|visualizer|mv)|"
    r"lyric(?:s)?(?:\s*video)?|"
    r"full\s*(?:audio|video|song)|"
    r"audio(?:\s*only)?|video\s*song|music\s*video|"
    r"topic|vevo|soundtrack|original\s*motion\s*picture.*|ost|"
    r"(?:(?:19|20)\d{2}\s*)?remaster(?:ed)?(?:\s*(?:19|20)\d{2})?|"
    r"(?:19|20)\d{2}(?:\s*(?:remaster(?:ed)?|version|mix|edit))?|"
    r"(?:single|album|movie|film|ost|radio|extended|original|bonus|title)\s*(?:version|edit|track|mix)?|"
    r"title\s*track|theme\s*song|"
    r"(?:hd|4k|uhd|hq|stereo|mono|explicit|clean|deluxe(?:\s*edition)?)|"
    r"(?:\d{2,3}\s*kbps)"
    r")$",
    re.IGNORECASE,
)

_BARE_END_NOISE_RX = re.compile(
    r"(?<=\S)\s+(?:"
    r"official\s+(?:music\s+)?(?:video|audio|lyric\s*video|visualizer|mv)|"
    r"lyric\s*video|full\s+(?:song|audio|video)|audio\s+only|music\s+video|"
    r"(?:slowed\s*(?:and|&|\+)?\s*reverb(?:ed)?)|"
    r"(?:lo[\s\-]?fi(?:\s+(?:mix|version|beats))?)|"
    r"remaster(?:ed)?(?:\s+(?:19|20)\d{2})?"
    r")\s*$",
    re.IGNORECASE,
)

_ARTIST_SPLIT_RX = re.compile(
    r"\s*(?:,|&|/|;|\+|•|\||\bfeat(?:\.(?!\w)|\b)|\bft(?:\.(?!\w)|\b)|\bfeaturing\b|\bwith\b|\bvs(?:\.(?!\w)|\b))\s*|\s+(?-i:x)\s+",
    re.IGNORECASE,
)


class DuplicateDetector:
    def __init__(
        self,
        target_directory: str,
        extra_entries: Optional[List[Dict[str, Any]]] = None,
        meta_cache_path: Optional[str] = None,
    ):
        self.target_directory = target_directory
        self._extra_entries: List[Dict[str, Any]] = list(extra_entries or [])
        self._meta_cache_path = meta_cache_path
        self._disk_id3_cache: Dict[str, Dict[str, Any]] = self._load_disk_cache()
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._cache_initialized = False
        self._cached_dir_mtime = None

        self._entries: Tuple[Dict[str, Any], ...] = ()
        self._id3_entries: Tuple[Dict[str, Any], ...] = ()
        self._id3_exact_index: Dict[Tuple[str, str], List[int]] = {}
        self._core_title_index: Dict[str, List[int]] = {}
        self._stem_index: Dict[str, List[int]] = {}
        self._trigram_index: Dict[str, Set[int]] = {}
        self._bigram_index: Dict[str, Set[int]] = {}
        self._token_index: Dict[str, Set[int]] = {}
        self.refresh_cache()

    def _load_disk_cache(self) -> Dict[str, Dict[str, Any]]:
        if not self._meta_cache_path or not os.path.isfile(self._meta_cache_path):
            return {}
        with _DISK_CACHE_LOCK:
            try:
                with open(self._meta_cache_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    return data if isinstance(data, dict) else {}
            except Exception:
                return {}

    def _save_disk_cache(self) -> None:
        if not self._meta_cache_path:
            return
        with _DISK_CACHE_LOCK:
            tmp_path = None
            try:
                parent = os.path.dirname(os.path.abspath(self._meta_cache_path))
                os.makedirs(parent, exist_ok=True)
                merged: Dict[str, Dict[str, Any]] = {}
                if os.path.isfile(self._meta_cache_path):
                    try:
                        with open(self._meta_cache_path, "r", encoding="utf-8") as existing_f:
                            existing = json.load(existing_f)
                            if isinstance(existing, dict):
                                merged.update(existing)
                    except Exception:
                        pass
                merged.update(self._disk_id3_cache)
                self._disk_id3_cache = merged
                fd, tmp_path = tempfile.mkstemp(prefix=".id3cache_", suffix=".tmp", dir=parent)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(merged, f, ensure_ascii=False)
                os.replace(tmp_path, self._meta_cache_path)
            except Exception:
                if tmp_path and os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except OSError:
                        pass

    @staticmethod
    def sanitize_filename(name: str) -> str:
        """Removes illegal Windows characters from filename."""
        clean = re.sub(r'[\\/*?:"<>|]', "", name)
        clean = re.sub(r"\s+", " ", clean).strip()
        return clean or "untitled"

    @staticmethod
    def normalize_text(text: str) -> str:
        """Normalizes a title or artist string for fuzzy comparison."""
        if not text:
            return ""
        text = unicodedata.normalize("NFKD", str(text)).encode("ASCII", "ignore").decode("utf-8")
        text = text.lower()
        stripped = re.sub(r"[\(\[\{].*?[\)\]\}]", " ", text)
        norm = re.sub(r"[^a-z0-9\s]", " ", stripped)
        norm = re.sub(r"\s+", " ", norm).strip()
        if not norm:
            fallback = re.sub(r"[\(\)\[\]\{\}]", " ", text)
            norm = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", fallback)).strip()
        return norm

    @staticmethod
    def _fold_contractions_and_ascii(text: str) -> str:
        if not text:
            return ""
        folded = unicodedata.normalize("NFKD", str(text)).encode("ASCII", "ignore").decode("utf-8")
        folded = re.sub(r"(?<=[A-Za-z0-9])['’](?=[A-Za-z0-9])", "", folded)
        return folded

    @staticmethod
    def _collapse_initials(norm_text: str) -> str:
        """Merges spaced single-letter initials like 'a r rahman' -> 'ar rahman'."""
        if not norm_text:
            return ""
        tokens = norm_text.split()
        out: List[str] = []
        buf: List[str] = []
        for tok in tokens:
            if len(tok) == 1 and tok.isalpha():
                buf.append(tok)
            else:
                if len(buf) >= 2:
                    out.append("".join(buf))
                elif buf:
                    out.extend(buf)
                buf = []
                out.append(tok)
        if len(buf) >= 2:
            out.append("".join(buf))
        elif buf:
            out.extend(buf)
        return " ".join(out)

    @staticmethod
    def _extract_part_tokens(segment: str) -> Set[str]:
        parts: Set[str] = set()
        if not segment:
            return parts
        roman_map = {"i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5"}
        kind_map = {"pt": "part", "chapter": "part", "ep": "episode", "volume": "vol"}
        for raw_kind, raw_num in re.findall(
            r"(?:^|\b)(part|pt\.?|vol\.?|volume|chapter|episode|ep\.?|act)\s*(\d+|iv|v?i{1,3})\b",
            segment,
            re.IGNORECASE,
        ):
            k = raw_kind.rstrip(".").lower()
            k = kind_map.get(k, k)
            n = roman_map.get(raw_num.lower(), raw_num.lower())
            parts.add(f"{k}_{n}")
        return parts

    @classmethod
    def _extract_editions_from_segment(cls, segment: str) -> Set[str]:
        found: Set[str] = set()
        if not segment:
            return found
        ascii_seg = unicodedata.normalize("NFKD", str(segment)).encode("ASCII", "ignore").decode("utf-8")
        for tag, rx in _EDITION_PATTERNS:
            if rx.search(ascii_seg):
                found.add(tag)
        found.update(cls._extract_part_tokens(ascii_seg))
        return found

    @classmethod
    def _extract_bracket_context_editions(cls, segment: str) -> Set[str]:
        found = cls._extract_editions_from_segment(segment)
        if not segment:
            return found
        ascii_seg = unicodedata.normalize("NFKD", str(segment)).encode("ASCII", "ignore").decode("utf-8")
        if re.search(r"\blive(?:\s+(?:at|in|from|version|performance|session|recording))?\b", ascii_seg, re.IGNORECASE):
            found.add("live")
        if re.search(r"\bdemo(?:\s+(?:version|mix|tape))?\b", ascii_seg, re.IGNORECASE):
            found.add("demo")
        if re.search(r"\bradio\s*edit\b", ascii_seg, re.IGNORECASE):
            found.add("radio_edit")
        return found

    @classmethod
    def _editions_compatible(cls, ed_a: FrozenSet[str], ed_b: FrozenSet[str]) -> bool:
        """Ensures remix/slowed/lofi/acoustic/instrumental variants do not collide with originals."""
        if not ed_a and not ed_b:
            return True
        if bool(ed_a) != bool(ed_b):
            return False
        if ed_a == ed_b:
            return True
        slow_family = {"slowed", "reverb"}
        if ed_a.issubset(slow_family) and ed_b.issubset(slow_family) and bool(ed_a & ed_b):
            return True
        return False

    @classmethod
    def extract_title_features(cls, raw_title: str) -> Dict[str, Any]:
        """
        Extracts metadata-cleaned core title, compact form, separator lead title,
        and explicit remix/slowed/acoustic edition markers without breaking real titles.
        """
        if not raw_title or not str(raw_title).strip():
            return {
                "core": "",
                "compact": "",
                "lead": "",
                "editions": frozenset(),
                "has_part": False,
                "words": frozenset(),
            }

        ascii_raw = cls._fold_contractions_and_ascii(str(raw_title)).strip()
        editions: Set[str] = set()
        editions.update(cls._extract_part_tokens(ascii_raw))
        for chunk in re.findall(r"[\(\[\{](.*?)[\)\]\}]", ascii_raw):
            editions.update(cls._extract_bracket_context_editions(chunk))

        # Remove bracketed segments and inline feat./ft. tails outside brackets
        stripped = re.sub(r"[\(\[\{].*?[\)\]\}]", " ", ascii_raw)
        if not re.sub(r"[^a-z0-9]", "", stripped.lower()):
            stripped = re.sub(r"[\(\)\[\]\{\}]", " ", ascii_raw).strip()
        stripped = re.sub(
            r"(?:^|\s)(?:feat\.?|ft\.?|featuring)\s+.*$",
            " ",
            stripped,
            flags=re.IGNORECASE,
        ).strip()

        # Check edition markers inside trailing separators (' - ', ' | ', ' • ', ' // ')
        sep_parts = re.split(r"\s+(?:-|–|—|\||•|//)\s+", stripped)
        if len(sep_parts) > 1:
            for seg in sep_parts[1:]:
                seg_editions = cls._extract_bracket_context_editions(seg)
                editions.update(seg_editions)

        # Iteratively strip trailing noise/edition separator chunks
        work = stripped
        while True:
            m = re.match(r"^(.+?)\s+(?:-|–|—|\||•|//)\s+([^|•]+)$", work)
            if not m:
                break
            left_part, tail_part = m.group(1).strip(), m.group(2).strip()
            if not left_part:
                break
            tail_clean = re.sub(r"[\"'`]+", "", tail_part).strip()
            is_noise = bool(_NOISE_SEGMENT_RX.match(tail_clean))
            is_edition = bool(cls._extract_editions_from_segment(tail_part))
            if (is_noise or is_edition) and not _PART_NUMBER_RX.search(tail_part):
                work = left_part
                continue
            break

        # Also handle ' | ' / ' • ' YouTube-style context suffixes when pipe remains
        if "|" in work or "•" in work:
            pipe_parts = [p.strip() for p in re.split(r"\s*(?:\||•)\s*", work) if p.strip()]
            if pipe_parts and len(pipe_parts[0]) >= 3:
                for tail in pipe_parts[1:]:
                    editions.update(cls._extract_editions_from_segment(tail))
                work = pipe_parts[0]

        # Strip unseparated bare end noise (only when >= 1 word precedes it)
        bare_clean = _BARE_END_NOISE_RX.sub("", work).strip()
        if bare_clean:
            bare_editions = cls._extract_editions_from_segment(work[len(bare_clean):])
            editions.update(bare_editions)
            work = bare_clean

        norm_core = re.sub(r"[^a-z0-9\s]", " ", work.lower())
        norm_core = re.sub(r"\s+", " ", norm_core).strip()
        norm_core = cls._collapse_initials(norm_core)
        compact_core = norm_core.replace(" ", "")

        # Lead title (before remaining ' - ' or ': ') only used safely with artist confirmation & no sequel mismatch
        lead_raw = work
        if " - " in work:
            lead_raw = work.split(" - ", 1)[0].strip()
        elif ": " in work:
            lead_raw = work.split(": ", 1)[0].strip()
        norm_lead = re.sub(r"[^a-z0-9\s]", " ", lead_raw.lower())
        norm_lead = cls._collapse_initials(re.sub(r"\s+", " ", norm_lead).strip())
        if len(norm_lead) < 5 or norm_lead == norm_core:
            norm_lead = ""

        has_part = bool(_PART_NUMBER_RX.search(ascii_raw) or _TRAILING_VERSION_NUM_RX.search(norm_core))
        core_words = frozenset(w for w in norm_core.split() if w)

        return {
            "core": norm_core,
            "compact": compact_core,
            "lead": norm_lead,
            "editions": frozenset(editions),
            "has_part": has_part,
            "words": core_words,
        }

    @staticmethod
    def _contains_phrase(phrase: str, haystack: str) -> bool:
        """Checks if phrase appears in haystack on whole-word/token boundaries."""
        if not phrase or not haystack:
            return False
        return bool(re.search(rf"(?:^|\s){re.escape(phrase)}(?:$|\s)", haystack))

    @classmethod
    def _clean_artist_token(cls, token_raw: str) -> str:
        if not token_raw:
            return ""
        folded = cls._fold_contractions_and_ascii(token_raw).strip()
        while True:
            updated = _ARTIST_NOISE_TAIL_RX.sub("", folded).strip()
            if updated == folded or not updated:
                break
            folded = updated
        norm = cls.normalize_text(folded)
        return cls._collapse_initials(norm)

    @classmethod
    def _split_artists(cls, artist: str) -> List[str]:
        """Splits multi-artist credits into individual normalized artist names."""
        if not artist:
            return []
        parts = _ARTIST_SPLIT_RX.split(str(artist))
        normalized: List[str] = []
        for p in parts:
            n = cls.normalize_text(p)
            if n and n not in normalized:
                normalized.append(n)
        return normalized

    @classmethod
    def _build_artist_profile(cls, artist: str) -> Dict[str, Any]:
        if not artist or not str(artist).strip():
            return {
                "norm": "",
                "canon": "",
                "tokens": [],
                "canon_tokens": [],
                "canon_set": frozenset(),
                "sig_word_sets": [],
            }
        raw_str = str(artist)
        norm = cls.normalize_text(raw_str)
        canon = cls._clean_artist_token(raw_str)
        tokens = cls._split_artists(raw_str)
        canon_tokens: List[str] = []
        for p in _ARTIST_SPLIT_RX.split(raw_str):
            cleaned = cls._clean_artist_token(p)
            if cleaned and cleaned not in canon_tokens:
                canon_tokens.append(cleaned)
        if canon and canon not in canon_tokens:
            canon_tokens.insert(0, canon)

        sig_word_sets: List[Set[str]] = []
        for ct in canon_tokens:
            ws = {w for w in ct.split() if w and w not in _GENERIC_ARTIST_TOKENS}
            if ws:
                sig_word_sets.append(ws)

        return {
            "norm": norm,
            "canon": canon,
            "tokens": tokens,
            "canon_tokens": canon_tokens,
            "canon_set": frozenset(canon_tokens),
            "sig_word_sets": sig_word_sets,
        }

    @staticmethod
    def similarity_ratio(a: str, b: str) -> float:
        """Returns SequenceMatcher ratio between two normalized strings."""
        if a == b:
            return 1.0
        if not a or not b:
            return 0.0
        return SequenceMatcher(None, a, b).ratio()

    @staticmethod
    def _can_reach_ratio(len_a: int, len_b: int, threshold: float) -> bool:
        """Fast mathematical upper-bound check for SequenceMatcher.ratio() >= threshold."""
        if len_a == 0 or len_b == 0:
            return False
        min_l = len_a if len_a < len_b else len_b
        return (2 * min_l) >= threshold * (len_a + len_b)

    @staticmethod
    def _char_profile(text: str) -> Tuple[Dict[str, int], List[Tuple[str, int]], int]:
        if not text:
            return {}, [], 0
        counts = dict(Counter(text))
        ordered = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)
        mask = 0
        for ch in counts:
            o = ord(ch)
            if 97 <= o <= 122:
                mask |= 1 << (o - 97)
            elif 48 <= o <= 57:
                mask |= 1 << (26 + o - 48)
            else:
                mask |= 1 << 36
        return counts, ordered, mask

    @staticmethod
    def _can_reach_similarity(
        len_a: int,
        chars_a: List[Tuple[str, int]],
        mask_a: int,
        len_b: int,
        chars_b: Dict[str, int],
        mask_b: int,
        threshold: float,
    ) -> bool:
        """Lossless mathematical upper bound for SequenceMatcher(None, a, b).ratio()."""
        total = len_a + len_b
        if total == 0:
            return True
        need = threshold * total * 0.5
        if len_a < need or len_b < need:
            return False
        if (total - (mask_a ^ mask_b).bit_count()) * 0.5 < need:
            return False
        allowed_miss = len_a - need
        miss = 0
        for ch, cnt in chars_a:
            bcnt = chars_b.get(ch, 0)
            if cnt > bcnt:
                miss += cnt - bcnt
                if miss > allowed_miss:
                    return False
        return True

    @classmethod
    def _artist_profile_similarity(cls, q_prof: Dict[str, Any], c_prof: Dict[str, Any]) -> float:
        """Scores collaborator, initial, noise-tail, and spelling similarity between artists."""
        q_norm = q_prof["norm"]
        c_norm = c_prof["norm"]
        if not q_norm:
            return 1.0
        if not c_norm:
            return 0.0

        if q_prof["canon"] == c_prof["canon"] or (q_prof["canon_set"] & c_prof["canon_set"]):
            return 1.0

        # Word-subset containment for additions like 'Yo Yo Honey Singh' vs 'Honey Singh'
        # or 'Pritam Chakraborty' vs 'Pritam'
        for qw in q_prof["sig_word_sets"]:
            for cw in c_prof["sig_word_sets"]:
                smaller, larger = (qw, cw) if len(qw) <= len(cw) else (cw, qw)
                if smaller <= larger:
                    if len(smaller) >= 2 or (len(smaller) == 1 and len(next(iter(smaller))) >= 6):
                        return 0.92

        best = cls.similarity_ratio(q_prof["canon"] or q_norm, c_prof["canon"] or c_norm)
        if best >= 0.90:
            return best

        for qt in q_prof["canon_tokens"] or q_prof["tokens"]:
            for ct in c_prof["canon_tokens"] or c_prof["tokens"]:
                if not cls._can_reach_ratio(len(qt), len(ct), max(0.72, best)):
                    continue
                r = cls.similarity_ratio(qt, ct)
                if r > best:
                    best = r
        return best

    @classmethod
    def _best_artist_ratio(
        cls,
        norm_artist: str,
        artist_tokens: List[str],
        cand_artist: str,
        cand_tokens: List[str],
    ) -> float:
        if not norm_artist:
            return 1.0
        if not cand_artist:
            return 0.0
        ratio = cls.similarity_ratio(norm_artist, cand_artist)
        if ratio < 0.75 and artist_tokens and cand_tokens:
            token_ratio = max(
                cls.similarity_ratio(a1, a2)
                for a1 in artist_tokens
                for a2 in cand_tokens
            )
            if token_ratio > ratio:
                ratio = token_ratio
        return ratio

    @classmethod
    def _strip_artist_from_text(
        cls,
        haystack: str,
        norm_artist: str,
        artist_tokens: List[str],
    ) -> str:
        remaining = haystack
        candidates: List[str] = []
        if norm_artist:
            candidates.append(norm_artist)
        for tok in sorted(artist_tokens, key=len, reverse=True):
            if tok and tok not in candidates:
                candidates.append(tok)
        for cand in candidates:
            updated = re.sub(rf"(?:^|\s){re.escape(cand)}(?:$|\s)", " ", remaining)
            updated = re.sub(r"\s+", " ", updated).strip()
            if updated != remaining:
                remaining = updated
                break
        return remaining

    @classmethod
    def _generate_stem_interpretations(cls, clean_stem: str) -> List[Tuple[str, str]]:
        """Generates plausible (title_raw, artist_raw) pairs from single/multi-hyphen filenames."""
        if " - " not in clean_stem:
            return []
        parts = [p.strip() for p in clean_stem.split(" - ") if p.strip()]
        if len(parts) < 2:
            return []
        out: List[Tuple[str, str]] = []
        seen: Set[Tuple[str, str]] = set()

        def add_pair(t_raw: str, a_raw: str):
            key = (t_raw, a_raw)
            if t_raw and key not in seen:
                seen.add(key)
                out.append(key)

        if len(parts) == 2:
            add_pair(parts[0], parts[1])
            add_pair(parts[1], parts[0])
        else:
            # e.g. 'Title - From Movie - Artist' or '01 - Title - Artist' or 'Artist - Title - Tag'
            add_pair(" - ".join(parts[:-1]), parts[-1])
            add_pair(parts[0], " - ".join(parts[1:]))
            add_pair(" - ".join(parts[1:]), parts[0])
            add_pair(parts[1], parts[0])
            add_pair(parts[1], parts[-1])
        return out

    def _build_file_info(
        self,
        file_path: str,
        name: str,
        size_bytes: int,
        mtime: float,
        id3_title: str,
        id3_artist: str,
    ) -> Dict[str, Any]:
        stem = os.path.splitext(name)[0]
        clean_stem = re.sub(r"^\d{1,3}\.\s*", "", stem)
        if clean_stem == stem:
            clean_stem = re.sub(r"^\d{1,3}\s+-\s+", "", stem)
        normalized_name = self.normalize_text(stem)
        clean_normalized_name = self.normalize_text(clean_stem)

        norm_id3_title = self.normalize_text(id3_title)
        norm_id3_artist = self.normalize_text(id3_artist)
        id3_artist_tokens = self._split_artists(id3_artist)
        id3_title_feat = self.extract_title_features(id3_title)
        id3_artist_profile = self._build_artist_profile(id3_artist)

        stem_parts: Optional[Tuple[str, str]] = None
        if " - " in clean_stem:
            raw_left, raw_right = clean_stem.split(" - ", 1)
            stem_parts = (self.normalize_text(raw_left), self.normalize_text(raw_right))

        stem_candidates: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        raw_pairs = self._generate_stem_interpretations(clean_stem)
        for t_raw, a_raw in raw_pairs:
            t_feat = self.extract_title_features(t_raw)
            a_prof = self._build_artist_profile(a_raw)
            if t_feat["core"]:
                sc_chars, _, sc_mask = self._char_profile(t_feat["core"])
                t_feat["chars"] = sc_chars
                t_feat["mask"] = sc_mask
                stem_candidates.append((t_feat, a_prof))

        # Handle title-only filenames (e.g. 'Bohemian Rhapsody (2011 Remaster).mp3') cleanly without guessing an artist
        whole_stem_feat = self.extract_title_features(clean_stem)
        filename_artist_fallback = ""
        filename_artist_tokens_fallback: List[str] = []
        filename_artist_fallback_profile: Optional[Dict[str, Any]] = None

        if norm_id3_title and not norm_id3_artist:
            if stem_candidates:
                id3_core = id3_title_feat["core"] or norm_id3_title
                for t_feat, a_prof in stem_candidates:
                    cand_c = t_feat["core"]
                    if cand_c and self._can_reach_ratio(len(cand_c), len(id3_core), 0.80) and self.similarity_ratio(cand_c, id3_core) >= 0.80:
                        filename_artist_fallback = a_prof["norm"]
                        filename_artist_tokens_fallback = a_prof["tokens"]
                        filename_artist_fallback_profile = a_prof
                        break
            elif self._contains_phrase(norm_id3_title, clean_normalized_name):
                leftover = re.sub(
                    rf"(?:^|\s){re.escape(norm_id3_title)}(?:$|\s)",
                    " ",
                    clean_normalized_name,
                )
                leftover = re.sub(r"\s+", " ", leftover).strip()
                if leftover:
                    filename_artist_fallback = leftover
                    filename_artist_tokens_fallback = self._split_artists(leftover)
                    filename_artist_fallback_profile = self._build_artist_profile(leftover)

        id3_core = id3_title_feat["core"]
        id3_counts, _, id3_mask = self._char_profile(norm_id3_title)
        core_counts, _, core_mask = self._char_profile(id3_core)
        fn_counts, _, fn_mask = self._char_profile(normalized_name)

        return {
            "path": file_path,
            "name": name,
            "size": size_bytes,
            "size_formatted": self.format_file_size(size_bytes),
            "mtime": mtime,
            "id3_title": id3_title,
            "id3_artist": id3_artist,
            "norm_id3_title": norm_id3_title,
            "chars_id3_title": id3_counts,
            "mask_id3_title": id3_mask,
            "norm_id3_artist": norm_id3_artist,
            "id3_artist_tokens": id3_artist_tokens,
            "id3_title_feat": id3_title_feat,
            "chars_id3_core": core_counts,
            "mask_id3_core": core_mask,
            "id3_artist_profile": id3_artist_profile,
            "normalized_name": normalized_name,
            "chars_filename": fn_counts,
            "mask_filename": fn_mask,
            "clean_normalized_name": clean_normalized_name,
            "padded_clean_name": f" {clean_normalized_name} " if clean_normalized_name else " ",
            "filename_tokens": frozenset(clean_normalized_name.split()) if clean_normalized_name else frozenset(),
            "stem_parts": stem_parts,
            "padded_stem_parts": (f" {stem_parts[0]} ", f" {stem_parts[1]} ") if stem_parts else None,
            "stem_candidates": stem_candidates,
            "whole_stem_feat": whole_stem_feat,
            "filename_artist_fallback": filename_artist_fallback,
            "filename_artist_tokens_fallback": filename_artist_tokens_fallback,
            "filename_artist_fallback_profile": filename_artist_fallback_profile,
        }

    def _read_audio_tags(self, file_path: str, name: str, size_b: int, mtime: float, disk_dirty_flag: List[bool]) -> Tuple[str, str]:
        disk_hit = self._disk_id3_cache.get(file_path)
        if (
            isinstance(disk_hit, dict)
            and disk_hit.get("size") == size_b
            and disk_hit.get("mtime") == mtime
        ):
            return str(disk_hit.get("id3_title") or ""), str(disk_hit.get("id3_artist") or "")

        id3_title = ""
        id3_artist = ""
        try:
            if name.lower().endswith(".mp3"):
                audio = EasyID3(file_path)
            else:
                audio = mutagen.File(file_path, easy=True)
            if audio:
                id3_title = audio.get("title", [""])[0] or ""
                id3_artist = audio.get("artist", [""])[0] or ""
        except Exception:
            pass

        self._disk_id3_cache[file_path] = {
            "size": size_b,
            "mtime": mtime,
            "id3_title": id3_title,
            "id3_artist": id3_artist,
        }
        disk_dirty_flag[0] = True
        return id3_title, id3_artist

    @staticmethod
    def _ngrams(text: str, n: int) -> Set[str]:
        if not text or len(text) < n:
            return set()
        return {text[i:i + n] for i in range(len(text) - n + 1)}

    def _rebuild_indexes(self) -> None:
        entries = tuple(self._cache.values())
        id3_entries: List[Dict[str, Any]] = []
        id3_idx: Dict[Tuple[str, str], List[int]] = {}
        core_idx: Dict[str, List[int]] = {}
        stem_idx: Dict[str, List[int]] = {}
        tri_idx: Dict[str, Set[int]] = {}
        bi_idx: Dict[str, Set[int]] = {}
        tok_idx: Dict[str, Set[int]] = {}

        def add_core_key(k: str, idx: int) -> None:
            if not k:
                return
            bucket = core_idx.setdefault(k, [])
            if idx not in bucket:
                bucket.append(idx)

        for idx, info in enumerate(entries):
            nt = info["norm_id3_title"]
            na = info["norm_id3_artist"]
            id3_feat = info["id3_title_feat"]
            if nt:
                id3_entries.append(info)
                if na:
                    id3_idx.setdefault((nt, na), []).append(idx)
                for tok in info["id3_artist_tokens"]:
                    if tok:
                        id3_idx.setdefault((nt, tok), []).append(idx)
                for ct in info["id3_artist_profile"]["canon_tokens"]:
                    if ct:
                        id3_idx.setdefault((nt, ct), []).append(idx)

            add_core_key(id3_feat["core"], idx)
            if len(id3_feat["compact"]) >= 5:
                add_core_key(id3_feat["compact"], idx)
            if id3_feat["lead"]:
                add_core_key(id3_feat["lead"], idx)

            for t_feat, _ in info["stem_candidates"]:
                add_core_key(t_feat["core"], idx)
                if len(t_feat["compact"]) >= 5:
                    add_core_key(t_feat["compact"], idx)
                if t_feat["lead"]:
                    add_core_key(t_feat["lead"], idx)

            for key in (info["normalized_name"], info["clean_normalized_name"]):
                if key:
                    bucket = stem_idx.setdefault(key, [])
                    if idx not in bucket:
                        bucket.append(idx)

            seen_tris: Set[str] = set()
            seen_bis: Set[str] = set()
            seen_toks: Set[str] = set(info["filename_tokens"])
            seen_toks.update(id3_feat["words"])
            seen_toks.update(info["id3_artist_profile"]["canon"].split())
            for text_src in (
                nt,
                id3_feat["core"],
                na,
                info["clean_normalized_name"],
                info["normalized_name"],
            ):
                if not text_src:
                    continue
                compact_src = text_src.replace(" ", "")
                seen_tris.update(self._ngrams(compact_src, 3))
                seen_bis.update(self._ngrams(compact_src, 2))
                seen_toks.update(text_src.split())

            for g in seen_tris:
                tri_idx.setdefault(g, set()).add(idx)
            for g in seen_bis:
                bi_idx.setdefault(g, set()).add(idx)
            for t in seen_toks:
                if t:
                    tok_idx.setdefault(t, set()).add(idx)

        self._entries = entries
        self._id3_entries = tuple(id3_entries)
        self._id3_exact_index = id3_idx
        self._core_title_index = core_idx
        self._stem_index = stem_idx
        self._trigram_index = tri_idx
        self._bigram_index = bi_idx
        self._token_index = tok_idx

    def _candidate_indices_for_query(
        self,
        norm_title: str,
        title_feat: Dict[str, Any],
        artist_prof: Dict[str, Any],
    ) -> List[int]:
        """Selects candidate entry indexes via O(1) buckets and inverted n-gram/token indexes."""
        n_entries = len(self._entries)
        q_core = title_feat["core"] or norm_title
        if n_entries <= 32 or not q_core:
            return list(range(n_entries))

        candidates: Set[int] = set()
        for k in (norm_title, q_core, title_feat["compact"], title_feat["lead"]):
            if k:
                candidates.update(self._core_title_index.get(k, ()))
                candidates.update(self._stem_index.get(k, ()))

        for w in title_feat["words"]:
            if len(w) >= 3:
                candidates.update(self._token_index.get(w, ()))

        sources = (norm_title,) if (not q_core or q_core == norm_title) else (norm_title, q_core)
        for src in sources:
            if not src:
                continue
            compact_src = src.replace(" ", "")
            l_compact = len(compact_src)
            if l_compact >= 3:
                q_tris = self._ngrams(compact_src, 3)
                if q_tris:
                    min_hits = max(2, len(q_tris) // 3) if l_compact >= 7 else max(1, len(q_tris) // 2)
                    counts: Counter = Counter()
                    for g in q_tris:
                        for idx in self._trigram_index.get(g, ()):
                            counts[idx] += 1
                    for idx, c in counts.items():
                        if c >= min_hits:
                            candidates.add(idx)
            if len(src) <= 6:
                for tok in src.split():
                    candidates.update(self._token_index.get(tok, ()))
                q_bis = self._ngrams(compact_src, 2)
                if q_bis:
                    min_bi = max(1, len(q_bis) // 2)
                    bi_counts: Counter = Counter()
                    for g in q_bis:
                        for idx in self._bigram_index.get(g, ()):
                            bi_counts[idx] += 1
                    for idx, c in bi_counts.items():
                        if c >= min_bi:
                            candidates.add(idx)

        norm_artist = artist_prof["norm"]
        compact_artist = norm_artist.replace(" ", "")
        if compact_artist and len(compact_artist) >= 3:
            a_tris = self._ngrams(compact_artist, 3)
            if a_tris:
                min_a_hits = max(2, len(a_tris) // 3)
                a_counts: Counter = Counter()
                for g in a_tris:
                    for idx in self._trigram_index.get(g, ()):
                        a_counts[idx] += 1
                for idx, c in a_counts.items():
                    if c >= min_a_hits:
                        candidates.add(idx)
        for tok in artist_prof["canon_tokens"] or artist_prof["tokens"]:
            for w in tok.split():
                if len(w) >= 3 and w not in _GENERIC_ARTIST_TOKENS:
                    candidates.update(self._token_index.get(w, ()))

        return sorted(candidates)

    def refresh_cache(self, extra_entries: Optional[List[Dict[str, Any]]] = None):
        """Scans target directory and optional SAF/MediaStore entries for duplicate detection."""
        if extra_entries is not None:
            self._extra_entries = list(extra_entries)

        has_dir = bool(self.target_directory and os.path.exists(self.target_directory))
        if not has_dir and not self._extra_entries:
            self._cache = {}
            self._cache_initialized = False
            self._cached_dir_mtime = None
            self._rebuild_indexes()
            return

        prev_cache = self._cache
        disk_dirty = [False]
        current_files: Dict[str, Dict[str, Any]] = {}

        if has_dir:
            try:
                self._cached_dir_mtime = os.stat(self.target_directory).st_mtime
                for entry in os.scandir(self.target_directory):
                    if entry.is_file() and entry.name.lower().endswith(SUPPORTED_AUDIO_EXTENSIONS):
                        stat = entry.stat()
                        prev = prev_cache.get(entry.path)
                        if prev and prev.get("size") == stat.st_size and prev.get("mtime") == stat.st_mtime:
                            current_files[entry.path] = prev
                            continue
                        id3_t, id3_a = self._read_audio_tags(entry.path, entry.name, stat.st_size, stat.st_mtime, disk_dirty)
                        current_files[entry.path] = self._build_file_info(
                            entry.path, entry.name, stat.st_size, stat.st_mtime, id3_t, id3_a
                        )
                self._cache_initialized = True
            except Exception:
                pass
        else:
            self._cached_dir_mtime = None
            self._cache_initialized = bool(self._extra_entries)

        if disk_dirty[0]:
            self._save_disk_cache()

        for extra in self._extra_entries:
            name = str(extra.get("name") or "")
            uri = str(extra.get("uri") or "")
            if not name or not uri or not name.lower().endswith(SUPPORTED_AUDIO_EXTENSIONS):
                continue
            size_b = int(extra.get("size_bytes", 0) or 0)
            mtime_s = float(extra.get("last_modified_ms", 0) or 0) / 1000.0
            e_title = str(extra.get("title") or "").strip()
            e_artist = str(extra.get("artist") or "").strip()
            prev = prev_cache.get(uri)
            if (
                prev
                and prev.get("size") == size_b
                and prev.get("mtime") == mtime_s
                and prev.get("id3_title") == e_title
                and prev.get("id3_artist") == e_artist
            ):
                current_files[uri] = prev
                continue
            if not e_title:
                stem = os.path.splitext(name)[0]
                clean_stem = re.sub(r"^\d{1,3}\.\s*", "", stem)
                if " - " in clean_stem:
                    e_title, e_artist = [p.strip() for p in clean_stem.split(" - ", 1)]
                else:
                    e_title, e_artist = clean_stem, e_artist
            current_files[uri] = self._build_file_info(uri, name, size_b, mtime_s, e_title, e_artist)

        self._cache = current_files
        self._rebuild_indexes()

    def update_file_in_cache(self, file_path: str):
        """Incrementally updates or removes a single file in the cache without rescanning the folder."""
        if not file_path or not self.target_directory or str(file_path).startswith("content://"):
            return
        if not self._cache_initialized:
            self.refresh_cache()
            return
        disk_dirty = [False]
        norm_target = os.path.normcase(os.path.abspath(file_path))
        stale_keys = [
            k for k in list(self._cache.keys())
            if os.path.normcase(os.path.abspath(k)) == norm_target
        ]
        for k in stale_keys:
            self._cache.pop(k, None)
        if os.path.isfile(file_path) and file_path.lower().endswith(SUPPORTED_AUDIO_EXTENSIONS):
            try:
                stat = os.stat(file_path)
                name = os.path.basename(file_path)
                id3_t, id3_a = self._read_audio_tags(file_path, name, stat.st_size, stat.st_mtime, disk_dirty)
                self._cache[file_path] = self._build_file_info(file_path, name, stat.st_size, stat.st_mtime, id3_t, id3_a)
            except Exception:
                pass
        if disk_dirty[0]:
            self._save_disk_cache()
        try:
            if os.path.exists(self.target_directory):
                self._cached_dir_mtime = os.stat(self.target_directory).st_mtime
        except Exception:
            pass
        self._rebuild_indexes()

    def _ensure_fresh_cache(self) -> bool:
        if self.target_directory:
            try:
                dir_mtime = os.stat(self.target_directory).st_mtime
                if not self._cache_initialized or self._cached_dir_mtime != dir_mtime:
                    self.refresh_cache()
                return True
            except OSError:
                return bool(self._extra_entries)
        elif self._extra_entries:
            if not self._cache_initialized:
                self.refresh_cache()
            return True
        return False

    @staticmethod
    def format_file_size(bytes_val: int) -> str:
        """Formats byte count to human-readable string (KB, MB)."""
        if bytes_val < 1024:
            return f"{bytes_val} B"
        elif bytes_val < 1024 * 1024:
            return f"{bytes_val / 1024:.1f} KB"
        else:
            return f"{bytes_val / (1024 * 1024):.2f} MB"

    @staticmethod
    def _result_dict(
        match_type: str,
        confidence: float,
        path: str,
        info: Dict[str, Any],
        reason: str,
    ) -> Dict[str, Any]:
        return {
            "is_duplicate": True,
            "match_type": match_type,
            "match_confidence": round(confidence, 2),
            "existing_file_path": path,
            "existing_file_name": info["name"],
            "existing_file_size": info["size_formatted"],
            "existing_file_bytes": info["size"],
            "reason": reason,
        }

    def _entry_id3_artist_score(self, q_artist_prof: Dict[str, Any], info: Dict[str, Any]) -> float:
        if not q_artist_prof["norm"]:
            return 1.0
        if info["norm_id3_artist"]:
            return self._artist_profile_similarity(q_artist_prof, info["id3_artist_profile"])
        fb_prof = info["filename_artist_fallback_profile"]
        if fb_prof is not None and fb_prof["norm"]:
            return self._artist_profile_similarity(q_artist_prof, fb_prof)
        return 0.0

    def _match_track_against_cache(self, title: str, artist: str) -> Optional[Dict[str, Any]]:
        if not self._cache:
            return None

        norm_title = self.normalize_text(title)
        q_title_feat = self.extract_title_features(title)
        q_artist_prof = self._build_artist_profile(artist)
        norm_artist = q_artist_prof["norm"]
        artist_tokens = q_artist_prof["tokens"]
        primary_artist = artist_tokens[0] if artist_tokens else norm_artist
        q_core = q_title_feat["core"]
        q_compact = q_title_feat["compact"]
        q_lead = q_title_feat["lead"]
        q_editions = q_title_feat["editions"]
        q_has_part = q_title_feat["has_part"]
        len_title = len(norm_title)
        len_core = len(q_core)

        # Tier 1: O(1) exact normalized ID3 lookup
        if norm_title and norm_artist:
            lookup_artists = [norm_artist] + [
                a for a in (q_artist_prof["canon_tokens"] + artist_tokens) if a and a != norm_artist
            ]
            for a_key in lookup_artists:
                for idx in self._id3_exact_index.get((norm_title, a_key), ()):
                    info = self._entries[idx]
                    if self._editions_compatible(q_editions, info["id3_title_feat"]["editions"]):
                        return self._result_dict(
                            "id3_tags",
                            1.0,
                            info["path"],
                            info,
                            f"Matches audio tags: '{info['id3_title']}' by '{info['id3_artist']}'",
                        )

        # Tier 2: O(1) smart core-title / collaborator / stripped-noise lookup across ID3 and filename stems
        if q_core:
            core_keys = [q_core]
            if len(q_compact) >= 5 and q_compact != q_core:
                core_keys.append(q_compact)
            if q_lead and not q_has_part and norm_artist:
                core_keys.append(q_lead)

            seen_idxs: Set[int] = set()
            for c_key in core_keys:
                for idx in self._core_title_index.get(c_key, ()):
                    if idx in seen_idxs:
                        continue
                    seen_idxs.add(idx)
                    info = self._entries[idx]

                    # 2a. Match via ID3 core / lead title
                    id3_f = info["id3_title_feat"]
                    id3_matched = (
                        id3_f["core"] == c_key
                        or (len(id3_f["compact"]) >= 5 and id3_f["compact"] == c_key)
                        or (norm_artist and id3_f["lead"] == q_core and not id3_f["has_part"] and not q_has_part)
                    )
                    if id3_matched and self._editions_compatible(q_editions, id3_f["editions"]):
                        a_score = self._entry_id3_artist_score(q_artist_prof, info)
                        if a_score >= 0.72:
                            return self._result_dict(
                                "id3_tags",
                                min(0.99, (0.98 + a_score) / 2),
                                info["path"],
                                info,
                                f"Matches audio tags: '{info['id3_title']}' by '{info['id3_artist']}'",
                            )

                    # 2b. Match via parsed filename stem + artist
                    if info["norm_id3_artist"] and self._artist_profile_similarity(q_artist_prof, info["id3_artist_profile"]) < 0.72:
                        continue
                    for t_feat, a_prof in info["stem_candidates"]:
                        stem_hit = (
                            t_feat["core"] == c_key
                            or (len(t_feat["compact"]) >= 5 and t_feat["compact"] == c_key)
                            or (norm_artist and t_feat["lead"] == q_core and not t_feat["has_part"] and not q_has_part)
                        )
                        if not stem_hit or not self._editions_compatible(q_editions, t_feat["editions"]):
                            continue
                        if not norm_artist:
                            a_ok = True
                            a_conf = 0.95
                        else:
                            a_conf = self._artist_profile_similarity(q_artist_prof, a_prof)
                            a_ok = a_conf >= 0.72
                        if a_ok:
                            return self._result_dict(
                                "filename_exact",
                                min(0.97, (0.95 + a_conf) / 2),
                                info["path"],
                                info,
                                f"Filename '{info['name']}' matches song title and artist",
                            )

        # Tier 2c: Fast O(1) exact filename stem lookup (e.g. short title_only template)
        if norm_title:
            stem_candidates_keys: List[str] = []
            if norm_artist:
                for ak in [norm_artist] + [a for a in artist_tokens if a != norm_artist]:
                    stem_candidates_keys.append(f"{norm_title} {ak}")
                    stem_candidates_keys.append(f"{ak} {norm_title}")
            if len_title <= 6 and not norm_artist:
                stem_candidates_keys.append(norm_title)
            for s_key in stem_candidates_keys:
                for idx in self._stem_index.get(s_key, ()):
                    info = self._entries[idx]
                    if not self._editions_compatible(q_editions, info["whole_stem_feat"]["editions"]):
                        continue
                    if norm_artist and info["norm_id3_artist"]:
                        if self._artist_profile_similarity(q_artist_prof, info["id3_artist_profile"]) < 0.65:
                            continue
                    if len_title <= 6 and s_key == norm_title:
                        if norm_artist and self._entry_id3_artist_score(q_artist_prof, info) < 0.65:
                            continue
                        return self._result_dict(
                            "filename_exact",
                            0.96,
                            info["path"],
                            info,
                            f"Filename '{info['name']}' matches song title",
                        )
                    return self._result_dict(
                        "filename_exact",
                        0.95,
                        info["path"],
                        info,
                        f"Filename '{info['name']}' matches song title and artist",
                    )

        # Precompute fuzzy targets across full + primary + individual collaborator artist tokens
        fuzzy_targets: List[str] = []
        if norm_artist:
            for ak in [norm_artist] + [a for a in artist_tokens if a != norm_artist]:
                fuzzy_targets.append(f"{ak} {norm_title}".strip())
                fuzzy_targets.append(f"{norm_title} {ak}".strip())
                if q_core and q_core != norm_title:
                    fuzzy_targets.append(f"{ak} {q_core}".strip())
                    fuzzy_targets.append(f"{q_core} {ak}".strip())
        if len_title > 6:
            fuzzy_targets.append(norm_title)
        elif len_core > 6:
            fuzzy_targets.append(q_core)
        fuzzy_target_lens = [len(c) for c in fuzzy_targets if c]

        padded_title = f" {norm_title} " if norm_title else ""
        artist_phrase_cands = [
            a for a in ([norm_artist] + q_artist_prof["canon_tokens"] + artist_tokens) if a
        ]
        padded_artists = [f" {a} " for a in artist_phrase_cands]

        _, ordered_q_core, mask_q_core = self._char_profile(q_core)
        _, ordered_q_title, mask_q_title = self._char_profile(norm_title)

        best_match: Optional[Dict[str, Any]] = None
        highest_score = 0.0

        candidate_idxs = self._candidate_indices_for_query(norm_title, q_title_feat, q_artist_prof)
        for idx in candidate_idxs:
            info = self._entries[idx]

            # Step 3a: Near-exact / fuzzy core ID3 tag match
            norm_id3_title = info["norm_id3_title"]
            id3_f = info["id3_title_feat"]
            v_id3_core = id3_f["core"]
            id3_artist_conflicts = False

            if norm_id3_title:
                if norm_artist and info["norm_id3_artist"]:
                    if self._artist_profile_similarity(q_artist_prof, info["id3_artist_profile"]) < 0.65:
                        id3_artist_conflicts = True

                if not id3_artist_conflicts and self._editions_compatible(q_editions, id3_f["editions"]):
                    a_score = self._entry_id3_artist_score(q_artist_prof, info)
                    # Near-exact ID3 normalized title match
                    if self._can_reach_similarity(
                        len_title, ordered_q_title, mask_q_title,
                        len(norm_id3_title), info["chars_id3_title"], info["mask_id3_title"], 0.88
                    ):
                        title_ratio = self.similarity_ratio(norm_title, norm_id3_title)
                        if title_ratio >= 0.88 and a_score >= 0.72:
                            return self._result_dict(
                                "id3_tags",
                                (title_ratio + a_score) / 2,
                                info["path"],
                                info,
                                f"Matches audio tags: '{info['id3_title']}' by '{info['id3_artist']}'",
                            )

                    # Smart core-title similarity (higher flexibility when artist confirms strongly)
                    if q_core and v_id3_core and a_score >= 0.75:
                        core_thresh = 0.99 if min(len_core, len(v_id3_core)) <= 5 else (0.84 if a_score >= 0.78 else 0.88)
                        if self._can_reach_similarity(
                            len_core, ordered_q_core, mask_q_core,
                            len(v_id3_core), info["chars_id3_core"], info["mask_id3_core"], core_thresh
                        ):
                            c_ratio = self.similarity_ratio(q_core, v_id3_core)
                            if c_ratio >= core_thresh:
                                return self._result_dict(
                                    "id3_tags",
                                    (c_ratio + a_score) / 2,
                                    info["path"],
                                    info,
                                    f"Matches audio tags: '{info['id3_title']}' by '{info['id3_artist']}'",
                                )

            if id3_artist_conflicts:
                continue

            # Step 3b: Filename exact & stem-split smart match (edition-protected)
            norm_filename = info["normalized_name"]
            clean_filename = info["clean_normalized_name"]
            padded_clean = info["padded_clean_name"]
            stem_parts = info["stem_parts"]
            padded_parts = info["padded_stem_parts"]
            editions_ok = self._editions_compatible(q_editions, info["whole_stem_feat"]["editions"])

            if editions_ok and norm_title and len_title <= 6 and clean_filename == norm_title:
                if not norm_artist or self._entry_id3_artist_score(q_artist_prof, info) >= 0.65:
                    return self._result_dict(
                        "filename_exact",
                        0.96,
                        info["path"],
                        info,
                        f"Filename '{info['name']}' matches song title",
                    )

            if editions_ok and norm_title:
                exact_match = False
                if stem_parts is not None and padded_parts is not None:
                    p1, p2 = stem_parts
                    pp1, pp2 = padded_parts
                    if p1 == norm_title and (not padded_artists or any(pa in pp2 for pa in padded_artists)):
                        exact_match = True
                    elif p2 == norm_title and (not padded_artists or any(pa in pp1 for pa in padded_artists)):
                        exact_match = True
                elif padded_title in padded_clean and (not padded_artists or any(pa in padded_clean for pa in padded_artists)):
                    if not norm_artist:
                        exact_match = clean_filename == norm_title
                    else:
                        leftover = self._strip_artist_from_text(clean_filename, norm_artist, artist_tokens)
                        exact_match = leftover == norm_title

                if exact_match:
                    return self._result_dict(
                        "filename_exact",
                        0.95,
                        info["path"],
                        info,
                        f"Filename '{info['name']}' matches song title and artist",
                    )

            # Smart separated stem fuzzy check (title bound-check first for O(1) rejection)
            stem_short_guard_reject = False
            if info["stem_candidates"] and q_core:
                best_stem_score = 0.0
                for t_feat, a_prof in info["stem_candidates"]:
                    v_c = t_feat["core"]
                    if not v_c or not self._editions_compatible(q_editions, t_feat["editions"]):
                        continue
                    thresh = 0.99 if min(len_core, len(v_c)) <= 5 else 0.84
                    if not self._can_reach_similarity(
                        len_core, ordered_q_core, mask_q_core,
                        len(v_c), t_feat["chars"], t_feat["mask"], thresh
                    ):
                        continue
                    sc = self.similarity_ratio(q_core, v_c)
                    if sc < thresh:
                        continue
                    a_conf = 1.0 if not norm_artist else self._artist_profile_similarity(q_artist_prof, a_prof)
                    if a_conf >= 0.75:
                        combined = (sc + a_conf) / 2.0
                        if combined > best_stem_score:
                            best_stem_score = combined
                if best_stem_score > 0.0:
                    if best_stem_score > highest_score:
                        highest_score = best_stem_score
                        best_match = self._result_dict(
                            "filename_fuzzy",
                            best_stem_score,
                            info["path"],
                            info,
                            f"Filename '{info['name']}' matches '{title} - {artist}' ({int(best_stem_score * 100)}% match)",
                        )
                    continue

            # Guard against short-title false inflation when a 2-part stem clearly isolates a non-matching title
            if stem_parts is not None and padded_parts is not None and norm_title:
                p1, p2 = stem_parts
                pp1, pp2 = padded_parts
                if norm_artist:
                    p2_is_art = any(pa in pp2 for pa in padded_artists) or (
                        self._can_reach_ratio(len(norm_artist), len(p2), 0.75)
                        and self.similarity_ratio(norm_artist, p2) >= 0.75
                    )
                    p1_is_art = any(pa in pp1 for pa in padded_artists) or (
                        self._can_reach_ratio(len(norm_artist), len(p1), 0.75)
                        and self.similarity_ratio(norm_artist, p1) >= 0.75
                    )
                    if p2_is_art and not p1_is_art:
                        cand_title = p1
                    elif p1_is_art and not p2_is_art:
                        cand_title = p2
                    else:
                        cand_title = p1 if self.similarity_ratio(norm_title, p1) >= self.similarity_ratio(norm_title, p2) else p2
                else:
                    cand_title = p1 if self.similarity_ratio(norm_title, p1) >= self.similarity_ratio(norm_title, p2) else p2
                min_title_thresh = 0.85 if len_title <= 6 else 0.78
                if not self._can_reach_ratio(len_title, len(cand_title), min_title_thresh) or self.similarity_ratio(norm_title, cand_title) < min_title_thresh:
                    stem_short_guard_reject = True

            if stem_short_guard_reject:
                continue

            if not self._editions_compatible(q_editions, info["whole_stem_feat"]["editions"]):
                continue

            # Step 3c: Generic fuzzy filename fallback (preserves remastered title-only files like 'Bohemian Rhapsody (2011 Remaster).mp3')
            if norm_title and norm_artist and len_title <= 6 and any(pa in padded_clean for pa in padded_artists):
                leftover = self._strip_artist_from_text(clean_filename, norm_artist, artist_tokens)
                if leftover and self.similarity_ratio(norm_title, leftover) < 0.85:
                    continue

            len_fn = len(norm_filename)
            fuzzy_floor = max(0.83, highest_score)
            if not fuzzy_target_lens or not any(self._can_reach_ratio(tl, len_fn, fuzzy_floor) for tl in fuzzy_target_lens):
                continue

            max_score = 0.0
            for target_str in fuzzy_targets:
                if not target_str:
                    continue
                if not self._can_reach_ratio(len(target_str), len_fn, max(fuzzy_floor, max_score)):
                    continue
                sc = self.similarity_ratio(target_str, norm_filename)
                if sc > max_score:
                    max_score = sc

            if max_score > highest_score and max_score >= 0.83:
                highest_score = max_score
                best_match = self._result_dict(
                    "filename_fuzzy",
                    max_score,
                    info["path"],
                    info,
                    f"Filename '{info['name']}' is very similar to '{title} - {artist}' ({int(max_score * 100)}% match)",
                )

        return best_match

    def check_duplicate(self, title: str, artist: str) -> Optional[Dict[str, Any]]:
        """Checks if a song with the given title and artist already exists in the vault."""
        if not self._ensure_fresh_cache():
            return None
        return self._match_track_against_cache(title, artist)

    def check_duplicates_batch(self, tracks: List[Dict[str, Any]]) -> List[Optional[Dict[str, Any]]]:
        """Checks an entire playlist in one pass with O(1) indexes and single stat check."""
        if not isinstance(tracks, list):
            return []
        if not self._ensure_fresh_cache():
            return [None for _ in tracks]
        return [
            self._match_track_against_cache(str(t.get("title", "")), str(t.get("artist", "")))
            if isinstance(t, dict)
            else None
            for t in tracks
        ]

    def get_destination_filename(
        self,
        title: str,
        artist: str,
        track_index: int = 1,
        template: str = "title_artist",
        allow_copy: bool = True,
        existing_names: Optional[set] = None,
        ext: str = ".mp3",
        allow_overwrite: Optional[bool] = None,
    ) -> Tuple[str, str]:
        """
        Determines the output filename based on user-selected naming template:
        - 'title_artist': 'Song - Artist.mp3' (Default)
        - 'artist_title': 'Artist - Song.mp3'
        - 'track_title_artist' / 'index_title_artist' / 'track_title': '01. Song - Artist.mp3'
        - 'title_only' / 'title': 'Song.mp3'
        """
        clean_artist = self.sanitize_filename(artist) if artist and str(artist).strip() else ""
        clean_title = self.sanitize_filename(title) or "untitled"

        if template == "artist_title" and clean_artist:
            base_name = f"{clean_artist} - {clean_title}"
        elif template in ("track_title_artist", "index_title_artist", "track_title"):
            prefix = f"{int(track_index):02d}. " if track_index else ""
            if clean_artist:
                base_name = f"{prefix}{clean_title} - {clean_artist}"
            else:
                base_name = f"{prefix}{clean_title}"
        elif template in ("title_only", "title"):
            base_name = clean_title
        else:
            if clean_artist:
                base_name = f"{clean_title} - {clean_artist}"
            else:
                base_name = clean_title

        norm_ext = str(ext or ".mp3").strip().lower()
        if not norm_ext.startswith("."):
            norm_ext = f".{norm_ext}"
        filename = f"{base_name}{norm_ext}"
        full_path = os.path.join(self.target_directory, filename)
        lower_existing = {str(n).lower() for n in (existing_names or ())}

        must_avoid_collision = allow_copy or (allow_overwrite is False)
        if not must_avoid_collision or (not os.path.exists(full_path) and filename.lower() not in lower_existing):
            return full_path, filename

        counter = 1
        while True:
            candidate_filename = f"{base_name} ({counter}){norm_ext}"
            candidate_path = os.path.join(self.target_directory, candidate_filename)
            if not os.path.exists(candidate_path) and candidate_filename.lower() not in lower_existing:
                return candidate_path, candidate_filename
            counter += 1
