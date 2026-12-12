import os
import re
import unicodedata
from difflib import SequenceMatcher
from typing import Dict, Any, Optional, List, Tuple
import mutagen
from mutagen.easyid3 import EasyID3
from mutagen.mp3 import MP3

SUPPORTED_AUDIO_EXTENSIONS = (".mp3", ".flac", ".m4a", ".opus", ".ogg", ".wav")


class DuplicateDetector:
    def __init__(self, target_directory: str, extra_entries: Optional[List[Dict[str, Any]]] = None):
        self.target_directory = target_directory
        self._extra_entries = list(extra_entries or [])
        self._cache = {}
        self._cached_dir_mtime = None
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
        """Checks if phrase appears in haystack, using word boundaries for short phrases."""
        if not phrase or not haystack:
            return False
        if len(phrase) < 5:
            return bool(re.search(rf"(?:^|\s){re.escape(phrase)}(?:$|\s)", haystack))
        return phrase in haystack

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

    def refresh_cache(self, extra_entries: Optional[List[Dict[str, Any]]] = None):
        """Scans the target directory and optional SAF tree entries for duplicate detection."""
        if extra_entries is not None:
            self._extra_entries = list(extra_entries)

        current_files = {}
        if self.target_directory and os.path.exists(self.target_directory):
            try:
                self._cached_dir_mtime = os.stat(self.target_directory).st_mtime
                for entry in os.scandir(self.target_directory):
                    if entry.is_file() and entry.name.lower().endswith(SUPPORTED_AUDIO_EXTENSIONS):
                        stat = entry.stat()
                        file_info = {
                            "path": entry.path,
                            "name": entry.name,
                            "size": stat.st_size,
                            "size_formatted": self.format_file_size(stat.st_size),
                            "mtime": stat.st_mtime,
                            "id3_title": "",
                            "id3_artist": "",
                            "normalized_name": self.normalize_text(os.path.splitext(entry.name)[0])
                        }

                        # Read embedded tags if available
                        try:
                            if entry.name.lower().endswith(".mp3"):
                                audio = EasyID3(entry.path)
                            else:
                                audio = mutagen.File(entry.path, easy=True)
                            if audio:
                                file_info["id3_title"] = audio.get("title", [""])[0]
                                file_info["id3_artist"] = audio.get("artist", [""])[0]
                        except Exception:
                            pass

                        current_files[entry.path] = file_info
            except Exception:
                pass
        else:
            self._cached_dir_mtime = None

        for saf in self._extra_entries:
            name = saf.get("name", "")
            uri = saf.get("uri", "")
            if not name or not uri or not name.lower().endswith(SUPPORTED_AUDIO_EXTENSIONS):
                continue
            size_b = int(saf.get("size_bytes", 0) or 0)
            stem = os.path.splitext(name)[0]
            clean_stem = re.sub(r"^\d+\.\s+", "", stem)
            if " - " in clean_stem:
                s_title, s_artist = [p.strip() for p in clean_stem.split(" - ", 1)]
            else:
                s_title, s_artist = clean_stem, ""
            current_files[uri] = {
                "path": uri,
                "name": name,
                "size": size_b,
                "size_formatted": self.format_file_size(size_b),
                "mtime": (saf.get("last_modified_ms", 0) or 0) / 1000.0,
                "id3_title": s_title,
                "id3_artist": s_artist,
                "normalized_name": self.normalize_text(stem),
            }

        self._cache = current_files

    @staticmethod
    def format_file_size(bytes_val: int) -> str:
        """Formats byte count to human-readable string (KB, MB)."""
        if bytes_val < 1024:
            return f"{bytes_val} B"
        elif bytes_val < 1024 * 1024:
            return f"{bytes_val / 1024:.1f} KB"
        else:
            return f"{bytes_val / (1024 * 1024):.2f} MB"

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
            if not self._cache or self._cached_dir_mtime != dir_mtime:
                self.refresh_cache()
        except Exception:
            if not self._cache:
                self.refresh_cache()

        norm_title = self.normalize_text(title)
        norm_artist = self.normalize_text(artist)
        artist_tokens = self._split_artists(artist)
        primary_artist = artist_tokens[0] if artist_tokens else norm_artist

        best_match = None
        highest_score = 0.0

        for path, info in self._cache.items():
            # 1. Exact or near-exact ID3 / Tag match
            if info["id3_title"]:
                norm_id3_title = self.normalize_text(info["id3_title"])
                norm_id3_artist = self.normalize_text(info["id3_artist"])
                id3_artist_tokens = self._split_artists(info["id3_artist"])

                title_ratio = self.similarity_ratio(norm_title, norm_id3_title)
                artist_ratio = self.similarity_ratio(norm_artist, norm_id3_artist) if norm_artist and norm_id3_artist else 1.0
                if artist_ratio < 0.75 and artist_tokens and id3_artist_tokens:
                    artist_ratio = max(
                        self.similarity_ratio(a1, a2)
                        for a1 in artist_tokens
                        for a2 in id3_artist_tokens
                    )

                if title_ratio >= 0.88 and artist_ratio >= 0.75:
                    return {
                        "is_duplicate": True,
                        "match_type": "id3_tags",
                        "match_confidence": round((title_ratio + artist_ratio) / 2, 2),
                        "existing_file_path": path,
                        "existing_file_name": info["name"],
                        "existing_file_size": info["size_formatted"],
                        "existing_file_bytes": info["size"],
                        "reason": f"Matches audio tags: '{info['id3_title']}' by '{info['id3_artist']}'"
                    }

            # 2. Filename match
            norm_filename = info["normalized_name"]

            # Exact stem match for short titles (<= 6 chars) saved under title_only template
            if norm_title and len(norm_title) <= 6 and norm_filename == norm_title:
                return {
                    "is_duplicate": True,
                    "match_type": "filename_exact",
                    "match_confidence": 0.96,
                    "existing_file_path": path,
                    "existing_file_name": info["name"],
                    "existing_file_size": info["size_formatted"],
                    "existing_file_bytes": info["size"],
                    "reason": f"Filename '{info['name']}' matches song title"
                }

            # Check if both title and artist (full or primary collaborating artist) are contained in filename
            title_matched = self._contains_phrase(norm_title, norm_filename)
            artist_matched = (
                not norm_artist
                or self._contains_phrase(norm_artist, norm_filename)
                or (primary_artist and self._contains_phrase(primary_artist, norm_filename))
                or any(self._contains_phrase(a, norm_filename) for a in artist_tokens)
            )
            if title_matched and artist_matched:
                return {
                    "is_duplicate": True,
                    "match_type": "filename_exact",
                    "match_confidence": 0.95,
                    "existing_file_path": path,
                    "existing_file_name": info["name"],
                    "existing_file_size": info["size_formatted"],
                    "existing_file_bytes": info["size"],
                    "reason": f"Filename '{info['name']}' matches song title and artist"
                }

            # 3. Fuzzy filename match
            target_combo_1 = f"{norm_artist} {norm_title}".strip()
            target_combo_2 = f"{norm_title} {norm_artist}".strip()
            target_combo_primary_1 = f"{primary_artist} {norm_title}".strip() if primary_artist else target_combo_1
            target_combo_primary_2 = f"{norm_title} {primary_artist}".strip() if primary_artist else target_combo_2
            target_combo_3 = norm_title

            score1 = self.similarity_ratio(target_combo_1, norm_filename)
            score2 = self.similarity_ratio(target_combo_2, norm_filename)
            score_p1 = self.similarity_ratio(target_combo_primary_1, norm_filename)
            score_p2 = self.similarity_ratio(target_combo_primary_2, norm_filename)
            score3 = self.similarity_ratio(target_combo_3, norm_filename) if len(norm_title) > 6 else 0.0

            max_score = max(score1, score2, score_p1, score_p2, score3)
            if max_score > highest_score and max_score >= 0.83:
                highest_score = max_score
                best_match = {
                    "is_duplicate": True,
                    "match_type": "filename_fuzzy",
                    "match_confidence": round(max_score, 2),
                    "existing_file_path": path,
                    "existing_file_name": info["name"],
                    "existing_file_size": info["size_formatted"],
                    "existing_file_bytes": info["size"],
                    "reason": f"Filename '{info['name']}' is very similar to '{title} - {artist}' ({int(max_score * 100)}% match)"
                }

        return best_match

    def get_destination_filename(
        self,
        title: str,
        artist: str,
        track_index: int = 1,
        template: str = "title_artist",
        allow_copy: bool = True,
        existing_names: Optional[set] = None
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

        ext = ".mp3"
        filename = f"{base_name}{ext}"
        full_path = os.path.join(self.target_directory, filename)
        lower_existing = {str(n).lower() for n in (existing_names or ())}

        if not allow_copy or (not os.path.exists(full_path) and filename.lower() not in lower_existing):
            return full_path, filename

        # Find safe incremental suffix
        counter = 1
        while True:
            candidate_filename = f"{base_name} ({counter}){ext}"
            candidate_path = os.path.join(self.target_directory, candidate_filename)
            if not os.path.exists(candidate_path) and candidate_filename.lower() not in lower_existing:
                return candidate_path, candidate_filename
            counter += 1
