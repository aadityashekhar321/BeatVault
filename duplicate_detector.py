import os
import re
import unicodedata
from collections import Counter
from difflib import SequenceMatcher
from typing import Dict, Any, Optional, List, Tuple, Set
import mutagen
from mutagen.easyid3 import EasyID3

SUPPORTED_AUDIO_EXTENSIONS = (".mp3", ".flac", ".m4a", ".opus", ".ogg", ".wav")


class DuplicateDetector:
    def __init__(self, target_directory: str):
        self.target_directory = target_directory
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._cache_initialized = False
        self._cached_dir_mtime = None
        self._id3_exact_index: Dict[Tuple[str, str], List[str]] = {}
        self._stem_index: Dict[str, List[str]] = {}
        self._trigram_index: Dict[str, Set[str]] = {}
        self._bigram_index: Dict[str, Set[str]] = {}
        self._token_index: Dict[str, Set[str]] = {}
        self.refresh_cache()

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
        """Checks if phrase appears in haystack on whole-word/token boundaries."""
        if not phrase or not haystack:
            return False
        return bool(re.search(rf"(?:^|\s){re.escape(phrase)}(?:$|\s)", haystack))

    @staticmethod
    def _split_artists(artist: str) -> List[str]:
        """Splits multi-artist credits into individual normalized artist names."""
        if not artist:
            return []
        parts = re.split(
            r"\s*(?:,|&|/|\bfeat\.?|\bft\.?)\s*|\s+x\s+",
            str(artist),
            flags=re.IGNORECASE,
        )
        normalized = []
        for p in parts:
            n = DuplicateDetector.normalize_text(p)
            if n and n not in normalized:
                normalized.append(n)
        return normalized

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
    def _artist_matches_text(
        cls,
        norm_artist: str,
        primary_artist: str,
        artist_tokens: List[str],
        haystack: str,
    ) -> bool:
        if not norm_artist:
            return True
        if not haystack:
            return False
        if cls._contains_phrase(norm_artist, haystack):
            return True
        if primary_artist and cls._contains_phrase(primary_artist, haystack):
            return True
        return any(cls._contains_phrase(a, haystack) for a in artist_tokens)

    @classmethod
    def _strip_artist_from_text(
        cls,
        haystack: str,
        norm_artist: str,
        artist_tokens: List[str],
    ) -> str:
        remaining = haystack
        candidates = []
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

    def _build_file_info(self, file_path: str, name: str, stat: os.stat_result) -> Dict[str, Any]:
        stem = os.path.splitext(name)[0]
        clean_stem = re.sub(r"^\d+\.\s*", "", stem)
        normalized_name = self.normalize_text(stem)
        clean_normalized_name = self.normalize_text(clean_stem)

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

        norm_id3_title = self.normalize_text(id3_title)
        norm_id3_artist = self.normalize_text(id3_artist)
        id3_artist_tokens = self._split_artists(id3_artist)

        stem_parts: Optional[Tuple[str, str]] = None
        stem_tokens_pair: Optional[Tuple[List[str], List[str]]] = None
        if " - " in clean_stem:
            raw_left, raw_right = clean_stem.split(" - ", 1)
            norm_left = self.normalize_text(raw_left)
            norm_right = self.normalize_text(raw_right)
            stem_parts = (norm_left, norm_right)
            stem_tokens_pair = (self._split_artists(raw_left), self._split_artists(raw_right))

        filename_artist_fallback = ""
        filename_artist_tokens_fallback: List[str] = []
        if norm_id3_title and not norm_id3_artist:
            if stem_parts and stem_tokens_pair:
                p1, p2 = stem_parts
                t1, t2 = stem_tokens_pair
                if p1 and self._can_reach_ratio(len(p1), len(norm_id3_title), 0.80) and self.similarity_ratio(p1, norm_id3_title) >= 0.80:
                    filename_artist_fallback = p2
                    filename_artist_tokens_fallback = t2
                elif p2 and self._can_reach_ratio(len(p2), len(norm_id3_title), 0.80) and self.similarity_ratio(p2, norm_id3_title) >= 0.80:
                    filename_artist_fallback = p1
                    filename_artist_tokens_fallback = t1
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

        return {
            "path": file_path,
            "name": name,
            "size": stat.st_size,
            "size_formatted": self.format_file_size(stat.st_size),
            "mtime": stat.st_mtime,
            "id3_title": id3_title,
            "id3_artist": id3_artist,
            "norm_id3_title": norm_id3_title,
            "norm_id3_artist": norm_id3_artist,
            "id3_artist_tokens": id3_artist_tokens,
            "normalized_name": normalized_name,
            "clean_normalized_name": clean_normalized_name,
            "padded_clean_name": f" {clean_normalized_name} " if clean_normalized_name else " ",
            "filename_tokens": set(clean_normalized_name.split()) if clean_normalized_name else set(),
            "stem_parts": stem_parts,
            "padded_stem_parts": (f" {stem_parts[0]} ", f" {stem_parts[1]} ") if stem_parts else None,
            "filename_artist_fallback": filename_artist_fallback,
            "filename_artist_tokens_fallback": filename_artist_tokens_fallback,
        }

    @staticmethod
    def _ngrams(text: str, n: int) -> Set[str]:
        if not text or len(text) < n:
            return set()
        return {text[i:i + n] for i in range(len(text) - n + 1)}

    def _rebuild_indexes(self):
        id3_idx: Dict[Tuple[str, str], List[str]] = {}
        stem_idx: Dict[str, List[str]] = {}
        tri_idx: Dict[str, Set[str]] = {}
        bi_idx: Dict[str, Set[str]] = {}
        tok_idx: Dict[str, Set[str]] = {}

        for path, info in self._cache.items():
            nt = info.get("norm_id3_title", "")
            na = info.get("norm_id3_artist", "")
            if nt:
                if na:
                    id3_idx.setdefault((nt, na), []).append(path)
                for tok in info.get("id3_artist_tokens", []):
                    if tok:
                        id3_idx.setdefault((nt, tok), []).append(path)
            for key in (info.get("normalized_name", ""), info.get("clean_normalized_name", "")):
                if key:
                    bucket = stem_idx.setdefault(key, [])
                    if path not in bucket:
                        bucket.append(path)

            # Build inverted n-gram & token indexes across ID3 fields + filename
            seen_tris: Set[str] = set()
            seen_bis: Set[str] = set()
            seen_toks: Set[str] = set(info.get("filename_tokens", ()))
            for text_src in (nt, na, info.get("clean_normalized_name", ""), info.get("normalized_name", "")):
                if not text_src:
                    continue
                seen_tris.update(self._ngrams(text_src, 3))
                seen_bis.update(self._ngrams(text_src, 2))
                seen_toks.update(text_src.split())

            for g in seen_tris:
                tri_idx.setdefault(g, set()).add(path)
            for g in seen_bis:
                bi_idx.setdefault(g, set()).add(path)
            for t in seen_toks:
                tok_idx.setdefault(t, set()).add(path)

        self._id3_exact_index = id3_idx
        self._stem_index = stem_idx
        self._trigram_index = tri_idx
        self._bigram_index = bi_idx
        self._token_index = tok_idx

    def _candidate_paths_for_query(self, norm_title: str, norm_artist: str, artist_tokens: List[str]) -> List[str]:
        """Selects candidate file paths using inverted trigram/bigram/token indexes for O(1)-like batch speed."""
        if len(self._cache) <= 40 or not norm_title:
            return list(self._cache.keys())

        candidates: Set[str] = set()
        len_title = len(norm_title)

        if len_title >= 3:
            q_tris = self._ngrams(norm_title, 3)
            if q_tris:
                min_hits = max(1, len(q_tris) // 4)
                counts: Counter = Counter()
                for g in q_tris:
                    for p in self._trigram_index.get(g, ()):
                        counts[p] += 1
                for p, c in counts.items():
                    if c >= min_hits:
                        candidates.add(p)

        if len_title <= 6:
            # Also include short-title token hits and bigram overlap
            for tok in norm_title.split():
                candidates.update(self._token_index.get(tok, ()))
            q_bis = self._ngrams(norm_title, 2)
            if q_bis:
                min_bi = max(1, len(q_bis) // 2)
                bi_counts: Counter = Counter()
                for g in q_bis:
                    for p in self._bigram_index.get(g, ()):
                        bi_counts[p] += 1
                for p, c in bi_counts.items():
                    if c >= min_bi:
                        candidates.add(p)

        if norm_artist and len(norm_artist) >= 3:
            a_tris = self._ngrams(norm_artist, 3)
            if a_tris:
                min_a_hits = max(2, len(a_tris) // 3)
                a_counts: Counter = Counter()
                for g in a_tris:
                    for p in self._trigram_index.get(g, ()):
                        a_counts[p] += 1
                for p, c in a_counts.items():
                    if c >= min_a_hits:
                        candidates.add(p)
        elif artist_tokens:
            for tok in artist_tokens:
                if len(tok) >= 3:
                    candidates.update(self._token_index.get(tok, ()))

        return [p for p in candidates if p in self._cache]

    def refresh_cache(self):
        """Scans the target directory and caches existing audio file metadata."""
        if not self.target_directory or not os.path.exists(self.target_directory):
            self._cache = {}
            self._cache_initialized = False
            self._cached_dir_mtime = None
            self._id3_exact_index = {}
            self._stem_index = {}
            self._trigram_index = {}
            self._bigram_index = {}
            self._token_index = {}
            return

        current_files: Dict[str, Dict[str, Any]] = {}
        try:
            self._cached_dir_mtime = os.stat(self.target_directory).st_mtime
            for entry in os.scandir(self.target_directory):
                if entry.is_file() and entry.name.lower().endswith(SUPPORTED_AUDIO_EXTENSIONS):
                    stat = entry.stat()
                    current_files[entry.path] = self._build_file_info(entry.path, entry.name, stat)
            self._cache_initialized = True
        except Exception:
            pass

        self._cache = current_files
        self._rebuild_indexes()

    def update_file_in_cache(self, file_path: str):
        """Incrementally updates or removes a single file in the cache without rescanning the folder."""
        if not file_path or not self.target_directory:
            return
        if not self._cache_initialized:
            self.refresh_cache()
            return
        if os.path.isfile(file_path) and file_path.lower().endswith(SUPPORTED_AUDIO_EXTENSIONS):
            try:
                stat = os.stat(file_path)
                name = os.path.basename(file_path)
                self._cache[file_path] = self._build_file_info(file_path, name, stat)
            except Exception:
                pass
        else:
            self._cache.pop(file_path, None)
        try:
            if os.path.exists(self.target_directory):
                self._cached_dir_mtime = os.stat(self.target_directory).st_mtime
        except Exception:
            pass
        self._rebuild_indexes()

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

    def check_duplicate(self, title: str, artist: str) -> Optional[Dict[str, Any]]:
        """
        Checks if a song with the given title and artist already exists in the target directory.
        Returns details of the duplicate if found, or None.
        """
        if not self.target_directory or not os.path.exists(self.target_directory):
            return None

        # Refresh automatically if directory contents changed since last scan
        try:
            dir_mtime = os.stat(self.target_directory).st_mtime
            if not self._cache_initialized or self._cached_dir_mtime != dir_mtime:
                self.refresh_cache()
        except Exception:
            if not self._cache_initialized:
                self.refresh_cache()

        if not self._cache:
            return None

        norm_title = self.normalize_text(title)
        norm_artist = self.normalize_text(artist)
        artist_tokens = self._split_artists(artist)
        primary_artist = artist_tokens[0] if artist_tokens else norm_artist
        len_title = len(norm_title)

        # Fast-path O(1) index lookup for exact ID3 matches
        if norm_title and norm_artist:
            lookup_artists = [norm_artist] + [tok for tok in artist_tokens if tok and tok != norm_artist]
            for a_key in lookup_artists:
                for path in self._id3_exact_index.get((norm_title, a_key), ()):
                    info = self._cache.get(path)
                    if info:
                        return self._result_dict(
                            "id3_tags",
                            1.0,
                            path,
                            info,
                            f"Matches audio tags: '{info['id3_title']}' by '{info['id3_artist']}'",
                        )

        # Fast-path O(1) index lookup for exact filename stems
        if norm_title:
            stem_candidates = []
            if norm_artist:
                stem_candidates.append(f"{norm_title} {norm_artist}")
                stem_candidates.append(f"{norm_artist} {norm_title}")
                if primary_artist and primary_artist != norm_artist:
                    stem_candidates.append(f"{norm_title} {primary_artist}")
                    stem_candidates.append(f"{primary_artist} {norm_title}")
            if len_title <= 6:
                stem_candidates.append(norm_title)
            for s_key in stem_candidates:
                for path in self._stem_index.get(s_key, ()):
                    info = self._cache.get(path)
                    if not info:
                        continue
                    id3_na = info.get("norm_id3_artist", "")
                    if norm_artist and id3_na:
                        if self._best_artist_ratio(norm_artist, artist_tokens, id3_na, info.get("id3_artist_tokens", [])) < 0.65:
                            continue
                    if len_title <= 6 and s_key == norm_title:
                        return self._result_dict(
                            "filename_exact",
                            0.96,
                            path,
                            info,
                            f"Filename '{info['name']}' matches song title",
                        )
                    return self._result_dict(
                        "filename_exact",
                        0.95,
                        path,
                        info,
                        f"Filename '{info['name']}' matches song title and artist",
                    )

        target_combo_1 = f"{norm_artist} {norm_title}".strip()
        target_combo_2 = f"{norm_title} {norm_artist}".strip()
        target_combo_primary_1 = f"{primary_artist} {norm_title}".strip() if primary_artist else target_combo_1
        target_combo_primary_2 = f"{norm_title} {primary_artist}".strip() if primary_artist else target_combo_2
        target_combo_3 = norm_title
        fuzzy_targets = [target_combo_1, target_combo_2, target_combo_primary_1, target_combo_primary_2]
        if len_title > 6:
            fuzzy_targets.append(target_combo_3)
        fuzzy_target_lens = [len(c) for c in fuzzy_targets if c]

        best_match = None
        highest_score = 0.0
        padded_title = f" {norm_title} " if norm_title else ""
        padded_artists = [f" {a} " for a in ([norm_artist] + ([primary_artist] if primary_artist else []) + artist_tokens) if a]

        candidate_paths = self._candidate_paths_for_query(norm_title, norm_artist, artist_tokens)
        for path in candidate_paths:
            info = self._cache[path]
            # 1. Exact or near-exact ID3 / Tag match
            norm_id3_title = info["norm_id3_title"]
            norm_id3_artist = info["norm_id3_artist"]
            id3_artist_tokens = info["id3_artist_tokens"]
            id3_artist_conflicts = False

            if norm_id3_title:
                if norm_artist and norm_id3_artist:
                    if self._best_artist_ratio(norm_artist, artist_tokens, norm_id3_artist, id3_artist_tokens) < 0.65:
                        id3_artist_conflicts = True

                if self._can_reach_ratio(len_title, len(norm_id3_title), 0.88):
                    title_ratio = self.similarity_ratio(norm_title, norm_id3_title)
                    if title_ratio >= 0.88:
                        if not norm_artist:
                            artist_ratio = 1.0
                        elif norm_id3_artist:
                            artist_ratio = self._best_artist_ratio(
                                norm_artist, artist_tokens, norm_id3_artist, id3_artist_tokens
                            )
                        else:
                            # Existing file lacks ID3 artist: verify via artist extracted from filename
                            fb_artist = info["filename_artist_fallback"]
                            fb_tokens = info["filename_artist_tokens_fallback"]
                            artist_ratio = (
                                self._best_artist_ratio(norm_artist, artist_tokens, fb_artist, fb_tokens)
                                if fb_artist
                                else 0.0
                            )

                        if artist_ratio >= 0.75:
                            return self._result_dict(
                                "id3_tags",
                                (title_ratio + artist_ratio) / 2,
                                path,
                                info,
                                f"Matches audio tags: '{info['id3_title']}' by '{info['id3_artist']}'",
                            )

            if id3_artist_conflicts:
                continue

            # 2. Filename exact match
            norm_filename = info["normalized_name"]
            clean_filename = info["clean_normalized_name"]
            padded_clean = info["padded_clean_name"]
            stem_parts = info["stem_parts"]
            padded_parts = info["padded_stem_parts"]

            # Exact stem match for short titles (<= 6 chars) saved under title_only template
            if norm_title and len_title <= 6 and clean_filename == norm_title:
                return self._result_dict(
                    "filename_exact",
                    0.96,
                    path,
                    info,
                    f"Filename '{info['name']}' matches song title",
                )

            if norm_title:
                exact_match = False
                if stem_parts is not None and padded_parts is not None:
                    p1, p2 = stem_parts
                    pp1, pp2 = padded_parts
                    if p1 == norm_title and (not padded_artists or any(pa in pp2 for pa in padded_artists)):
                        exact_match = True
                    elif p2 == norm_title and (not padded_artists or any(pa in pp1 for pa in padded_artists)):
                        exact_match = True
                else:
                    if (
                        padded_title in padded_clean
                        and (not padded_artists or any(pa in padded_clean for pa in padded_artists))
                    ):
                        if not norm_artist:
                            exact_match = clean_filename == norm_title
                        else:
                            leftover = self._strip_artist_from_text(clean_filename, norm_artist, artist_tokens)
                            exact_match = leftover == norm_title

                if exact_match:
                    return self._result_dict(
                        "filename_exact",
                        0.95,
                        path,
                        info,
                        f"Filename '{info['name']}' matches song title and artist",
                    )

            # 3. Fuzzy filename match (guarded by length upper-bound & title similarity)
            len_fn = len(norm_filename)
            if not fuzzy_target_lens or not any(self._can_reach_ratio(tl, len_fn, 0.83) for tl in fuzzy_target_lens):
                continue

            if stem_parts is not None and padded_parts is not None and norm_title:
                p1, p2 = stem_parts
                pp1, pp2 = padded_parts
                if norm_artist:
                    p2_is_artist = (
                        any(pa in pp2 for pa in padded_artists)
                        or (self._can_reach_ratio(len(norm_artist), len(p2), 0.75) and self.similarity_ratio(norm_artist, p2) >= 0.75)
                    )
                    p1_is_artist = (
                        any(pa in pp1 for pa in padded_artists)
                        or (self._can_reach_ratio(len(norm_artist), len(p1), 0.75) and self.similarity_ratio(norm_artist, p1) >= 0.75)
                    )
                    if p2_is_artist and not p1_is_artist:
                        cand_title = p1
                    elif p1_is_artist and not p2_is_artist:
                        cand_title = p2
                    else:
                        cand_title = p1 if self.similarity_ratio(norm_title, p1) >= self.similarity_ratio(norm_title, p2) else p2
                else:
                    cand_title = p1 if self.similarity_ratio(norm_title, p1) >= self.similarity_ratio(norm_title, p2) else p2

                min_title_thresh = 0.85 if len_title <= 6 else 0.78
                if not self._can_reach_ratio(len_title, len(cand_title), min_title_thresh):
                    continue
                if self.similarity_ratio(norm_title, cand_title) < min_title_thresh:
                    continue
            elif norm_title and norm_artist and len_title <= 6:
                if any(pa in padded_clean for pa in padded_artists):
                    leftover = self._strip_artist_from_text(clean_filename, norm_artist, artist_tokens)
                    if leftover and self.similarity_ratio(norm_title, leftover) < 0.85:
                        continue

            score1 = self.similarity_ratio(target_combo_1, norm_filename)
            score2 = self.similarity_ratio(target_combo_2, norm_filename)
            score_p1 = self.similarity_ratio(target_combo_primary_1, norm_filename)
            score_p2 = self.similarity_ratio(target_combo_primary_2, norm_filename)
            score3 = self.similarity_ratio(target_combo_3, norm_filename) if len_title > 6 else 0.0

            max_score = max(score1, score2, score_p1, score_p2, score3)
            if max_score > highest_score and max_score >= 0.83:
                highest_score = max_score
                best_match = self._result_dict(
                    "filename_fuzzy",
                    max_score,
                    path,
                    info,
                    f"Filename '{info['name']}' is very similar to '{title} - {artist}' ({int(max_score * 100)}% match)",
                )

        return best_match

    def get_destination_filename(
        self,
        title: str,
        artist: str,
        track_index: int = 1,
        template: str = "title_artist",
        allow_copy: bool = True
    ) -> Tuple[str, str]:
        """
        Determines the output filename based on user-selected naming template:
        - 'title_artist': 'Song - Artist.mp3' (Default)
        - 'artist_title': 'Artist - Song.mp3'
        - 'track_title_artist' / 'track_title': '01. Song - Artist.mp3'
        - 'title_only' / 'title': 'Song.mp3'
        If allow_copy is True and the file already exists, appends (1), (2), etc.
        Guarantees existing files are never overwritten without explicit permission.
        Returns (full_path, basename).
        """
        clean_artist = self.sanitize_filename(artist) if artist and str(artist).strip() else ""
        clean_title = self.sanitize_filename(title) or "untitled"

        if template == "artist_title" and clean_artist:
            base_name = f"{clean_artist} - {clean_title}"
        elif template in ("track_title_artist", "track_title"):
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

        ext = ".mp3"
        filename = f"{base_name}{ext}"
        full_path = os.path.join(self.target_directory, filename)

        if not allow_copy or not os.path.exists(full_path):
            return full_path, filename

        # Find safe incremental suffix
        counter = 1
        while True:
            candidate_filename = f"{base_name} ({counter}){ext}"
            candidate_path = os.path.join(self.target_directory, candidate_filename)
            if not os.path.exists(candidate_path):
                return candidate_path, candidate_filename
            counter += 1
