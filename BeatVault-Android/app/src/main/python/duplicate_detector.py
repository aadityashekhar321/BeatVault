import os
import re
import json
import unicodedata
from collections import Counter
from difflib import SequenceMatcher
from typing import Dict, Any, Optional, List, Tuple
import mutagen
from mutagen.easyid3 import EasyID3

SUPPORTED_AUDIO_EXTENSIONS = (".mp3", ".flac", ".m4a", ".opus", ".ogg", ".wav")


class DuplicateDetector:
    def __init__(
        self,
        target_directory: str,
        extra_entries: Optional[List[Dict[str, Any]]] = None,
        meta_cache_path: Optional[str] = None,
    ):
        self.target_directory = target_directory
        self._extra_entries = list(extra_entries or [])
        self._meta_cache_path = meta_cache_path
        self._disk_id3_cache: Dict[str, Dict[str, Any]] = self._load_disk_cache()
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._entries: Tuple[Dict[str, Any], ...] = ()
        self._id3_entries: Tuple[Dict[str, Any], ...] = ()
        self._exact_id3_by_title: Dict[str, List[Dict[str, Any]]] = {}
        self._exact_short_stems: Dict[str, Dict[str, Any]] = {}
        self._cached_dir_mtime = None
        self.refresh_cache()

    def _load_disk_cache(self) -> Dict[str, Dict[str, Any]]:
        if not self._meta_cache_path or not os.path.isfile(self._meta_cache_path):
            return {}
        try:
            with open(self._meta_cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_disk_cache(self) -> None:
        if not self._meta_cache_path:
            return
        try:
            os.makedirs(os.path.dirname(os.path.abspath(self._meta_cache_path)), exist_ok=True)
            with open(self._meta_cache_path, "w", encoding="utf-8") as f:
                json.dump(self._disk_id3_cache, f, ensure_ascii=False)
        except Exception:
            pass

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
        """
        Lossless mathematical upper bound for SequenceMatcher(None, a, b).ratio():
        ratio = 2*M / (|a| + |b|).
        M <= |a| - sum(max(0, ca[ch] - cb[ch])). Stops as soon as accumulated
        excess misses exceed allowed_miss = |a| - (threshold * (|a| + |b|) / 2).
        Never rejects any pair whose true SequenceMatcher ratio >= threshold.
        """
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
        # Decompose unicode characters (e.g. accents)
        text = unicodedata.normalize("NFKD", text).encode("ASCII", "ignore").decode("utf-8")
        text = text.lower()
        # Remove parenthetical extras like (feat. xyz), [official video], (lyrics), etc.
        text = re.sub(r"[\(\[\{].*?[\)\]\}]", " ", text)
        # Remove punctuation
        text = re.sub(r"[^a-z0-9\s]", " ", text)
        # Collapse whitespace
        text = re.sub(r"\s+", " ", text).strip()
        return text

    @staticmethod
    def _contains_phrase(phrase: str, haystack: str) -> bool:
        """Checks if phrase appears in haystack using whole-word boundaries."""
        if not phrase or not haystack:
            return False
        return bool(re.search(rf"(?:^|\s){re.escape(phrase)}(?:$|\s)", haystack))

    @classmethod
    def _compute_artist_similarity(
        cls,
        norm_artist: str,
        artist_tokens: List[str],
        norm_id3_artist: str,
        id3_artist_tokens: List[str],
    ) -> float:
        """Computes artist similarity; missing ID3 artist only matches empty query artist."""
        if not norm_artist and not norm_id3_artist:
            return 1.0
        if not norm_artist or not norm_id3_artist:
            return 0.0
        ratio = cls.similarity_ratio(norm_artist, norm_id3_artist)
        if ratio < 0.75 and artist_tokens and id3_artist_tokens:
            ratio = max(
                cls.similarity_ratio(a1, a2)
                for a1 in artist_tokens
                for a2 in id3_artist_tokens
            )
        return ratio

    @staticmethod
    def _split_artists(artist: str) -> List[str]:
        """Splits multi-artist credits into individual normalized artist names."""
        if not artist:
            return []
        parts = re.split(r"\s*(?:,|&|/|feat\.?|ft\.?|x)\s*", str(artist), flags=re.IGNORECASE)
        normalized = []
        for p in parts:
            n = DuplicateDetector.normalize_text(p)
            if n and n not in normalized:
                normalized.append(n)
        return normalized

    @staticmethod
    def similarity_ratio(a: str, b: str) -> float:
        """Returns SequenceMatcher ratio between two normalized strings."""
        return SequenceMatcher(None, a, b).ratio()

    def _finalize_entry(self, info: Dict[str, Any]) -> Dict[str, Any]:
        norm_title = self.normalize_text(info["id3_title"])
        norm_artist = self.normalize_text(info["id3_artist"])
        norm_filename = info["normalized_name"]
        id3_counts, _, id3_mask = self._char_profile(norm_title)
        fn_counts, _, fn_mask = self._char_profile(norm_filename)
        stem = os.path.splitext(info["name"])[0]
        clean_stem = re.sub(r"^\d+\.\s+", "", stem)
        if " - " in clean_stem:
            stem_parts = tuple(
                part for part in (self.normalize_text(p) for p in clean_stem.split(" - ")) if part
            )
        else:
            stem_parts = ()

        info["norm_id3_title"] = norm_title
        info["len_id3_title"] = len(norm_title)
        info["chars_id3_title"] = id3_counts
        info["mask_id3_title"] = id3_mask
        info["norm_id3_artist"] = norm_artist
        info["id3_artist_tokens"] = self._split_artists(info["id3_artist"])
        info["len_filename"] = len(norm_filename)
        info["chars_filename"] = fn_counts
        info["mask_filename"] = fn_mask
        info["filename_words"] = frozenset(norm_filename.split()) if norm_filename else frozenset()
        info["stem_parts"] = stem_parts
        return info

    def refresh_cache(self, extra_entries: Optional[List[Dict[str, Any]]] = None):
        """Scans the target directory and optional SAF tree entries for duplicate detection."""
        if extra_entries is not None:
            self._extra_entries = list(extra_entries)

        prev_cache = self._cache
        disk_cache_dirty = False
        current_files: Dict[str, Dict[str, Any]] = {}

        if self.target_directory and os.path.exists(self.target_directory):
            try:
                self._cached_dir_mtime = os.stat(self.target_directory).st_mtime
                for entry in os.scandir(self.target_directory):
                    if entry.is_file() and entry.name.lower().endswith(SUPPORTED_AUDIO_EXTENSIONS):
                        stat = entry.stat()
                        prev = prev_cache.get(entry.path)
                        if prev and prev.get("size") == stat.st_size and prev.get("mtime") == stat.st_mtime:
                            current_files[entry.path] = prev
                            continue

                        disk_hit = self._disk_id3_cache.get(entry.path)
                        if (
                            isinstance(disk_hit, dict)
                            and disk_hit.get("size") == stat.st_size
                            and disk_hit.get("mtime") == stat.st_mtime
                        ):
                            id3_title = str(disk_hit.get("id3_title") or "")
                            id3_artist = str(disk_hit.get("id3_artist") or "")
                        else:
                            id3_title = ""
                            id3_artist = ""
                            try:
                                if entry.name.lower().endswith(".mp3"):
                                    audio = EasyID3(entry.path)
                                else:
                                    audio = mutagen.File(entry.path, easy=True)
                                if audio:
                                    id3_title = audio.get("title", [""])[0]
                                    id3_artist = audio.get("artist", [""])[0]
                            except Exception:
                                pass
                            self._disk_id3_cache[entry.path] = {
                                "size": stat.st_size,
                                "mtime": stat.st_mtime,
                                "id3_title": id3_title,
                                "id3_artist": id3_artist,
                            }
                            disk_cache_dirty = True

                        file_info = self._finalize_entry({
                            "path": entry.path,
                            "name": entry.name,
                            "size": stat.st_size,
                            "size_formatted": self.format_file_size(stat.st_size),
                            "mtime": stat.st_mtime,
                            "id3_title": id3_title,
                            "id3_artist": id3_artist,
                            "normalized_name": self.normalize_text(os.path.splitext(entry.name)[0]),
                        })
                        current_files[entry.path] = file_info
            except Exception:
                pass
        else:
            self._cached_dir_mtime = None

        if disk_cache_dirty:
            self._save_disk_cache()

        for saf in self._extra_entries:
            name = saf.get("name", "")
            uri = saf.get("uri", "")
            if not name or not uri or not name.lower().endswith(SUPPORTED_AUDIO_EXTENSIONS):
                continue
            size_b = int(saf.get("size_bytes", 0) or 0)
            mtime_s = (saf.get("last_modified_ms", 0) or 0) / 1000.0
            saf_title = str(saf.get("title") or "").strip()
            saf_artist = str(saf.get("artist") or "").strip()
            if saf_title:
                s_title, s_artist = saf_title, saf_artist
            else:
                stem = os.path.splitext(name)[0]
                clean_stem = re.sub(r"^\d+\.\s+", "", stem)
                if " - " in clean_stem:
                    s_title, s_artist = [p.strip() for p in clean_stem.split(" - ", 1)]
                else:
                    s_title, s_artist = clean_stem, ""
            stem_for_norm = os.path.splitext(name)[0]
            current_files[uri] = self._finalize_entry({
                "path": uri,
                "name": name,
                "size": size_b,
                "size_formatted": self.format_file_size(size_b),
                "mtime": mtime_s,
                "id3_title": s_title,
                "id3_artist": s_artist,
                "normalized_name": self.normalize_text(stem_for_norm),
            })

        exact_id3_by_title: Dict[str, List[Dict[str, Any]]] = {}
        exact_short_stems: Dict[str, Dict[str, Any]] = {}
        entries = tuple(current_files.values())
        id3_entries = []
        for info in entries:
            nt = info["norm_id3_title"]
            if nt:
                exact_id3_by_title.setdefault(nt, []).append(info)
                id3_entries.append(info)
            nf = info["normalized_name"]
            if nf and len(nf) <= 6 and nf not in exact_short_stems:
                exact_short_stems[nf] = info

        self._cache = current_files
        self._entries = entries
        self._id3_entries = tuple(id3_entries)
        self._exact_id3_by_title = exact_id3_by_title
        self._exact_short_stems = exact_short_stems

    @staticmethod
    def format_file_size(bytes_val: int) -> str:
        """Formats byte count to human-readable string (KB, MB)."""
        if bytes_val < 1024:
            return f"{bytes_val} B"
        elif bytes_val < 1024 * 1024:
            return f"{bytes_val / 1024:.1f} KB"
        else:
            return f"{bytes_val / (1024 * 1024):.2f} MB"

    def _ensure_fresh_cache(self) -> None:
        if self.target_directory and os.path.exists(self.target_directory):
            try:
                dir_mtime = os.stat(self.target_directory).st_mtime
                if not self._cache or self._cached_dir_mtime != dir_mtime:
                    self.refresh_cache()
            except Exception:
                if not self._cache:
                    self.refresh_cache()
        elif not self._cache and self._extra_entries:
            self.refresh_cache()

    @staticmethod
    def _build_phrase_matcher(phrases: List[str]):
        """Builds a reusable whole-word matcher for a list of normalized phrases."""
        single_words = set()
        multi_regexes = []
        seen = set()
        for p in phrases:
            if not p or p in seen:
                continue
            seen.add(p)
            if " " not in p:
                single_words.add(p)
            else:
                multi_regexes.append(re.compile(rf"(?:^|\s){re.escape(p)}(?:$|\s)"))
        return single_words, multi_regexes

    @staticmethod
    def _matches_precompiled(words: frozenset, text: str, single_words: set, multi_regexes: list) -> bool:
        if single_words and not single_words.isdisjoint(words):
            return True
        if multi_regexes:
            for rx in multi_regexes:
                if rx.search(text):
                    return True
        return False

    def _match_track_against_cache(self, title: str, artist: str) -> Optional[Dict[str, Any]]:
        if not self._cache:
            return None

        norm_title = self.normalize_text(title)
        norm_artist = self.normalize_text(artist)
        artist_tokens = self._split_artists(artist)
        primary_artist = artist_tokens[0] if artist_tokens else norm_artist

        len_norm_title = len(norm_title)
        _, ordered_norm_title, mask_norm_title = self._char_profile(norm_title)

        # 1a. Fast O(1) exact ID3 title check first
        if norm_title and norm_title in self._exact_id3_by_title:
            for info in self._exact_id3_by_title[norm_title]:
                artist_ratio = self._compute_artist_similarity(
                    norm_artist,
                    artist_tokens,
                    info["norm_id3_artist"],
                    info["id3_artist_tokens"],
                )
                if artist_ratio >= 0.75:
                    return {
                        "is_duplicate": True,
                        "match_type": "id3_tags",
                        "match_confidence": round((1.0 + artist_ratio) / 2, 2),
                        "existing_file_path": info["path"],
                        "existing_file_name": info["name"],
                        "existing_file_size": info["size_formatted"],
                        "existing_file_bytes": info["size"],
                        "reason": f"Matches audio tags: '{info['id3_title']}' by '{info['id3_artist']}'"
                    }

        # 1b. Fast O(1) exact short stem match (<= 6 chars) for title_only templates
        if norm_title and len_norm_title <= 6:
            short_hit = self._exact_short_stems.get(norm_title)
            if short_hit is not None:
                return {
                    "is_duplicate": True,
                    "match_type": "filename_exact",
                    "match_confidence": 0.96,
                    "existing_file_path": short_hit["path"],
                    "existing_file_name": short_hit["name"],
                    "existing_file_size": short_hit["size_formatted"],
                    "existing_file_bytes": short_hit["size"],
                    "reason": f"Filename '{short_hit['name']}' matches song title"
                }

        # Precompute fuzzy combination metrics once per queried track (c1/c2 and p1/p2 share char profiles)
        target_combo_1 = f"{norm_artist} {norm_title}".strip()
        target_combo_2 = f"{norm_title} {norm_artist}".strip()
        target_combo_primary_1 = f"{primary_artist} {norm_title}".strip() if primary_artist else target_combo_1
        target_combo_primary_2 = f"{norm_title} {primary_artist}".strip() if primary_artist else target_combo_2

        c_len = len(target_combo_1)
        _, c_ordered, c_mask = self._char_profile(target_combo_1)
        same_primary = (primary_artist == norm_artist)
        if same_primary:
            p_len, p_ordered, p_mask = c_len, c_ordered, c_mask
        else:
            p_len = len(target_combo_primary_1)
            _, p_ordered, p_mask = self._char_profile(target_combo_primary_1)

        title_single_word = norm_title if (norm_title and " " not in norm_title) else None
        title_phrase_regex = (
            re.compile(rf"(?:^|\s){re.escape(norm_title)}(?:$|\s)")
            if (norm_title and title_single_word is None)
            else None
        )
        artist_candidates = [norm_artist]
        if primary_artist:
            artist_candidates.append(primary_artist)
        artist_candidates.extend(artist_tokens)
        artist_single_words, artist_multi_regexes = self._build_phrase_matcher(artist_candidates)

        best_match = None
        highest_score = 0.0
        can_reach = self._can_reach_similarity
        sim = self.similarity_ratio

        # 1c. Near-exact ID3 / Tag match (scans only entries with non-empty ID3 title)
        if self._id3_entries:
            for info in self._id3_entries:
                id3_t_len = info["len_id3_title"]
                id3_tot = len_norm_title + id3_t_len
                if id3_tot == 0 or (len_norm_title >= 0.44 * id3_tot and id3_t_len >= 0.44 * id3_tot):
                    if can_reach(
                        len_norm_title,
                        ordered_norm_title,
                        mask_norm_title,
                        id3_t_len,
                        info["chars_id3_title"],
                        info["mask_id3_title"],
                        0.88,
                    ):
                        title_ratio = sim(norm_title, info["norm_id3_title"])
                        if title_ratio >= 0.88:
                            artist_ratio = self._compute_artist_similarity(
                                norm_artist,
                                artist_tokens,
                                info["norm_id3_artist"],
                                info["id3_artist_tokens"],
                            )
                            if artist_ratio >= 0.75:
                                return {
                                    "is_duplicate": True,
                                    "match_type": "id3_tags",
                                    "match_confidence": round((title_ratio + artist_ratio) / 2, 2),
                                    "existing_file_path": info["path"],
                                    "existing_file_name": info["name"],
                                    "existing_file_size": info["size_formatted"],
                                    "existing_file_bytes": info["size"],
                                    "reason": f"Matches audio tags: '{info['id3_title']}' by '{info['id3_artist']}'"
                                }

        for info in self._entries:
            # 2. Filename match
            norm_filename = info["normalized_name"]
            stem_parts = info["stem_parts"]
            fn_words = info["filename_words"]

            if len(stem_parts) == 2 and norm_title:
                p0, p1 = stem_parts
                if p0 == norm_title:
                    artist_matched = not norm_artist or self._matches_precompiled(
                        frozenset(p1.split()), p1, artist_single_words, artist_multi_regexes
                    )
                    if artist_matched:
                        return {
                            "is_duplicate": True,
                            "match_type": "filename_exact",
                            "match_confidence": 0.95,
                            "existing_file_path": info["path"],
                            "existing_file_name": info["name"],
                            "existing_file_size": info["size_formatted"],
                            "existing_file_bytes": info["size"],
                            "reason": f"Filename '{info['name']}' matches song title and artist"
                        }
                elif p1 == norm_title:
                    artist_matched = not norm_artist or self._matches_precompiled(
                        frozenset(p0.split()), p0, artist_single_words, artist_multi_regexes
                    )
                    if artist_matched:
                        return {
                            "is_duplicate": True,
                            "match_type": "filename_exact",
                            "match_confidence": 0.95,
                            "existing_file_path": info["path"],
                            "existing_file_name": info["name"],
                            "existing_file_size": info["size_formatted"],
                            "existing_file_bytes": info["size"],
                            "reason": f"Filename '{info['name']}' matches song title and artist"
                        }
            elif norm_title:
                if not norm_artist:
                    title_matched = (norm_filename == norm_title)
                    artist_matched = True
                else:
                    if title_single_word is not None:
                        title_matched = title_single_word in fn_words
                    elif title_phrase_regex is not None:
                        title_matched = bool(title_phrase_regex.search(norm_filename))
                    else:
                        title_matched = False
                    artist_matched = title_matched and self._matches_precompiled(
                        fn_words, norm_filename, artist_single_words, artist_multi_regexes
                    )
                if title_matched and artist_matched:
                    return {
                        "is_duplicate": True,
                        "match_type": "filename_exact",
                        "match_confidence": 0.95,
                        "existing_file_path": info["path"],
                        "existing_file_name": info["name"],
                        "existing_file_size": info["size_formatted"],
                        "existing_file_bytes": info["size"],
                        "reason": f"Filename '{info['name']}' matches song title and artist"
                    }

            # 3. Fuzzy filename match (inline fast bitmask + lossless upper bound; dedup c1/c2 and p1/p2)
            # If filename clearly separates two parts ("Title - Artist" or "Artist - Title") and one side
            # matches the artist, ensure the remaining title side is genuinely similar so long artist names
            # cannot falsely inflate distinct titles (e.g. "Hello" vs "Helloween" or "Hello World").
            if len(stem_parts) == 2 and norm_title and norm_artist:
                p0, p1 = stem_parts
                p0_is_artist = self._matches_precompiled(
                    frozenset(p0.split()), p0, artist_single_words, artist_multi_regexes
                )
                p1_is_artist = self._matches_precompiled(
                    frozenset(p1.split()), p1, artist_single_words, artist_multi_regexes
                )
                if p1_is_artist and not p0_is_artist and sim(norm_title, p0) < 0.80:
                    continue
                if p0_is_artist and not p1_is_artist and sim(norm_title, p1) < 0.80:
                    continue

            nf_len = info["len_filename"]
            nf_chars = info["chars_filename"]
            nf_mask = info["mask_filename"]
            fuzzy_thresh = max(0.83, highest_score)
            max_score = 0.0

            c_tot = c_len + nf_len
            c_need = fuzzy_thresh * c_tot * 0.5
            reach_c = (
                (c_tot == 0)
                or (
                    c_len >= c_need
                    and nf_len >= c_need
                    and (c_tot - (c_mask ^ nf_mask).bit_count()) * 0.5 >= c_need
                    and can_reach(c_len, c_ordered, c_mask, nf_len, nf_chars, nf_mask, fuzzy_thresh)
                )
            )
            if reach_c:
                max_score = max(
                    sim(target_combo_1, norm_filename),
                    sim(target_combo_2, norm_filename),
                )

            p_thresh = max(fuzzy_thresh, max_score)
            if same_primary:
                if reach_c and target_combo_primary_1 != target_combo_1:
                    max_score = max(
                        max_score,
                        sim(target_combo_primary_1, norm_filename),
                        sim(target_combo_primary_2, norm_filename),
                    )
            else:
                p_tot = p_len + nf_len
                p_need = p_thresh * p_tot * 0.5
                if (
                    (p_tot == 0)
                    or (
                        p_len >= p_need
                        and nf_len >= p_need
                        and (p_tot - (p_mask ^ nf_mask).bit_count()) * 0.5 >= p_need
                        and can_reach(p_len, p_ordered, p_mask, nf_len, nf_chars, nf_mask, p_thresh)
                    )
                ):
                    max_score = max(
                        max_score,
                        sim(target_combo_primary_1, norm_filename),
                        sim(target_combo_primary_2, norm_filename),
                    )

            if len_norm_title > 6:
                t_thresh = max(fuzzy_thresh, max_score)
                t_tot = len_norm_title + nf_len
                t_need = t_thresh * t_tot * 0.5
                if (
                    len_norm_title >= t_need
                    and nf_len >= t_need
                    and (t_tot - (mask_norm_title ^ nf_mask).bit_count()) * 0.5 >= t_need
                    and can_reach(len_norm_title, ordered_norm_title, mask_norm_title, nf_len, nf_chars, nf_mask, t_thresh)
                ):
                    max_score = max(max_score, sim(norm_title, norm_filename))

            if max_score > highest_score and max_score >= 0.83:
                highest_score = max_score
                best_match = {
                    "is_duplicate": True,
                    "match_type": "filename_fuzzy",
                    "match_confidence": round(max_score, 2),
                    "existing_file_path": info["path"],
                    "existing_file_name": info["name"],
                    "existing_file_size": info["size_formatted"],
                    "existing_file_bytes": info["size"],
                    "reason": f"Filename '{info['name']}' is very similar to '{title} - {artist}' ({int(max_score * 100)}% match)"
                }

        return best_match

    def check_duplicate(self, title: str, artist: str) -> Optional[Dict[str, Any]]:
        """
        Checks if a song with the given title and artist already exists in the target directory.
        Returns details of the duplicate if found, or None.
        """
        has_dir = bool(self.target_directory and os.path.exists(self.target_directory))
        if not has_dir and not self._extra_entries:
            return None
        self._ensure_fresh_cache()
        return self._match_track_against_cache(title, artist)

    def check_duplicates_batch(self, tracks: List[Dict[str, Any]]) -> List[Optional[Dict[str, Any]]]:
        """Checks an entire playlist in one pass without redundant directory stat syscalls."""
        has_dir = bool(self.target_directory and os.path.exists(self.target_directory))
        if not has_dir and not self._extra_entries:
            return [None for _ in tracks]
        self._ensure_fresh_cache()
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
    ) -> Tuple[str, str]:
        """
        Determines the output filename based on user-selected naming template:
        - 'title_artist': 'Song - Artist.mp3' (Default)
        - 'artist_title': 'Artist - Song.mp3'
        - 'track_title_artist' / 'index_title_artist' / 'track_title': '01. Song - Artist.mp3'
        - 'title_only' / 'title': 'Song.mp3'
        If allow_copy is True and the file already exists, appends (1), (2), etc.
        Guarantees existing files are never overwritten without explicit permission.
        Returns (full_path, basename).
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
        else:  # default 'title_artist'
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

        if not allow_copy or (not os.path.exists(full_path) and filename.lower() not in lower_existing):
            return full_path, filename

        # Find safe incremental suffix
        counter = 1
        while True:
            candidate_filename = f"{base_name} ({counter}){norm_ext}"
            candidate_path = os.path.join(self.target_directory, candidate_filename)
            if not os.path.exists(candidate_path) and candidate_filename.lower() not in lower_existing:
                return candidate_path, candidate_filename
            counter += 1
