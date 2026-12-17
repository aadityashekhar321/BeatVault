import os
import re
import math
import logging
from typing import Dict, Any, Optional, List, Tuple
import requests
from mutagen.mp3 import MP3
from mutagen.id3 import ID3, USLT, TXXX

logger = logging.getLogger("lyrics_service")


class LyricsService:
    BASE_URL = "https://lrclib.net/api"
    _LRC_TAG_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:\.(\d{1,3}))?\]")
    _LRC_TIMECODE_RE = re.compile(r"\[?(\d{1,3}):(\d{2})(?:\.(\d{1,3}))?\]?(?!\d)")

    @staticmethod
    def clean_text(text: str) -> str:
        """Strips parentheticals and extra tags for better lyric search hits."""
        if not text:
            return ""
        # Remove (feat. ...), [official audio], etc.
        cleaned = re.sub(r"[\(\[\{].*?[\)\]\}]", "", text)
        return cleaned.strip()

    @staticmethod
    def _parse_duration_sec(duration_sec: Any) -> Optional[int]:
        """Safely parses int, float, numeric string, or mm:ss / hh:mm:ss string into positive seconds."""
        if duration_sec is None or isinstance(duration_sec, bool):
            return None
        if isinstance(duration_sec, (int, float)):
            if not math.isfinite(duration_sec) or duration_sec <= 0:
                return None
            return int(round(duration_sec))
        if isinstance(duration_sec, str):
            raw = duration_sec.strip()
            if not raw:
                return None
            if ":" in raw:
                parts = [p.strip() for p in raw.split(":")]
                if len(parts) not in (2, 3):
                    return None
                try:
                    nums = [float(p) for p in parts]
                except ValueError:
                    return None
                if any(not math.isfinite(n) or n < 0 for n in nums):
                    return None
                total = (nums[0] * 60.0 + nums[1]) if len(nums) == 2 else (nums[0] * 3600.0 + nums[1] * 60.0 + nums[2])
                return int(round(total)) if total > 0 else None
            try:
                val = float(raw)
            except ValueError:
                return None
            if not math.isfinite(val) or val <= 0:
                return None
            return int(round(val))
        return None

    @classmethod
    def parse_timecode(cls, tag: str) -> Optional[float]:
        """
        Parses [m:ss.xx], [mm:ss.xx], [mmm:ss.xxx], or mm:ss.xx into total seconds as a float.
        Returns None if format does not match.
        """
        if not tag or not isinstance(tag, str):
            return None
        match = cls._LRC_TIMECODE_RE.search(tag)
        if not match:
            return None
        mins = int(match.group(1))
        secs = int(match.group(2))
        ms_str = match.group(3) or "0"
        ms_val = int(ms_str.ljust(3, "0")[:3])
        return round(mins * 60 + secs + (ms_val / 1000.0), 3)

    @classmethod
    def parse_lrc(cls, lrc_text: str) -> List[Dict[str, Any]]:
        """
        Parses LRC synced lyrics text into structured entries:
        [{'time': float, 'text': str}, ...] sorted by time.
        Handles 1-to-3 digit minutes, multiple tags per line, e.g. [00:10.50][00:20.50]Repeat verse,
        and skips metadata headers like [ar:...], [ti:...].
        """
        if not lrc_text or not isinstance(lrc_text, str):
            return []

        tag_regex = cls._LRC_TAG_RE
        lines = lrc_text.splitlines()
        entries = []

        for line in lines:
            matches = list(tag_regex.finditer(line))
            if not matches:
                continue
            text = tag_regex.sub("", line).strip()
            for m in matches:
                mins = int(m.group(1))
                secs = int(m.group(2))
                ms_str = m.group(3) or "0"
                ms_val = int(ms_str.ljust(3, "0")[:3])
                t = mins * 60 + secs + (ms_val / 1000.0)
                entries.append({"time": round(t, 3), "text": text})

        entries.sort(key=lambda x: x["time"])
        return entries

    @classmethod
    def _extract_sylt_lrc(cls, tags) -> str:
        """Extracts LRC-formatted text from ID3 SYLT synchronized lyric frames."""
        sylt_frames = tags.getall("SYLT") or []
        if not sylt_frames:
            return ""
        # Prefer millisecond-based SYLT frames (format=2) before falling back
        ordered = sorted(sylt_frames, key=lambda f: 0 if getattr(f, "format", 2) == 2 else 1)
        for frame in ordered:
            raw_text = getattr(frame, "text", None)
            if isinstance(raw_text, str):
                txt = raw_text.strip()
                if txt and cls._LRC_TAG_RE.search(txt):
                    return txt
                continue
            if not isinstance(raw_text, (list, tuple)) or not raw_text:
                continue
            entries: List[Tuple[int, str]] = []
            for item in raw_text:
                if not isinstance(item, (list, tuple)) or len(item) < 2:
                    continue
                line_txt, ts_raw = item[0], item[1]
                try:
                    ts_ms = max(0, int(ts_raw))
                except (TypeError, ValueError):
                    continue
                cleaned_line = str(line_txt or "").replace("\r", " ").replace("\n", " ").strip()
                entries.append((ts_ms, cleaned_line))
            if entries:
                entries.sort(key=lambda pair: pair[0])
                lrc_lines = []
                for ts_ms, line in entries:
                    mins = ts_ms // 60000
                    secs = (ts_ms % 60000) // 1000
                    centis = (ts_ms % 1000) // 10
                    lrc_lines.append(f"[{mins:02d}:{secs:02d}.{centis:02d}]{line}")
                return "\n".join(lrc_lines)
        return ""

    @classmethod
    def load_local_lyrics(cls, file_path: Optional[str]) -> Optional[Dict[str, str]]:
        """
        Loads lyrics from a companion .lrc file or embedded ID3/Vorbis tags
        for offline Karaoke playback.
        """
        if not file_path or not isinstance(file_path, str) or not os.path.exists(file_path):
            return None

        synced = ""
        plain = ""

        # 1. Check companion .lrc file alongside audio file
        base_path = os.path.splitext(file_path)[0]
        lrc_path = f"{base_path}.lrc"
        if os.path.isfile(lrc_path):
            try:
                with open(lrc_path, "r", encoding="utf-8") as f:
                    content = f.read().strip()
                if content:
                    if cls._LRC_TAG_RE.search(content):
                        synced = content
                        plain = "\n".join(e["text"] for e in cls.parse_lrc(content) if e.get("text"))
                    else:
                        plain = content
            except Exception as e:
                logger.debug(f"Could not read local LRC file {lrc_path}: {e}")

        # 2. Check embedded audio tags if .lrc didn't provide both
        ext = os.path.splitext(file_path)[1].lower()
        if ext == ".mp3" and (not synced or not plain):
            try:
                tags = ID3(file_path)
                if not synced:
                    for frame in tags.getall("TXXX"):
                        if (getattr(frame, "desc", "") or "").strip().upper() == "LYRICS" and getattr(frame, "text", None):
                            txt = "\n".join(str(x) for x in frame.text).strip()
                            if txt:
                                if cls._LRC_TAG_RE.search(txt):
                                    synced = txt
                                    break
                                elif not plain:
                                    plain = txt
                if not synced:
                    sylt_lrc = cls._extract_sylt_lrc(tags)
                    if sylt_lrc:
                        synced = sylt_lrc
                if not plain:
                    for frame in tags.getall("USLT"):
                        txt = (getattr(frame, "text", "") or "").strip()
                        if txt:
                            plain = txt
                            break
                if synced and not plain:
                    plain = "\n".join(e["text"] for e in cls.parse_lrc(synced) if e.get("text"))
            except Exception as e:
                logger.debug(f"Could not inspect MP3 lyrics tags in {file_path}: {e}")
        elif ext == ".flac" and (not synced or not plain):
            try:
                from mutagen.flac import FLAC
                flac_audio = FLAC(file_path)
                if flac_audio.tags:
                    raw = (flac_audio.tags.get("SYNCEDLYRICS") or flac_audio.tags.get("LYRICS") or [""])[0]
                    raw = str(raw).strip()
                    if raw:
                        if cls._LRC_TAG_RE.search(raw):
                            synced = synced or raw
                            if not plain:
                                plain = "\n".join(e["text"] for e in cls.parse_lrc(raw) if e.get("text"))
                        else:
                            plain = plain or raw
            except Exception as e:
                logger.debug(f"Could not inspect FLAC lyrics tags in {file_path}: {e}")

        if synced or plain:
            return {"plain": plain, "synced": synced}
        return None

    @classmethod
    def fetch_lyrics(
        cls,
        title: str,
        artist: str,
        duration_sec: Any = None,
        file_path: Optional[str] = None,
        force_online: bool = False
    ) -> Optional[Dict[str, str]]:
        """
        Loads local .lrc / embedded tags first (offline) unless force_online=True,
        then queries LRCLIB if synced lyrics are missing.
        Returns dict with 'plain' and 'synced' lyrics if found, else None.
        """
        local_lyrics = None if force_online else cls.load_local_lyrics(file_path)
        if local_lyrics and local_lyrics.get("synced"):
            return local_lyrics

        clean_title = cls.clean_text(title)
        clean_artist = cls.clean_text(artist)
        parsed_duration = cls._parse_duration_sec(duration_sec)

        # 1. Try exact match endpoint
        params: Dict[str, Any] = {
            "track_name": clean_title or title,
            "artist_name": clean_artist or artist
        }
        if parsed_duration and parsed_duration > 0:
            params["duration"] = parsed_duration

        try:
            resp = requests.get(f"{cls.BASE_URL}/get", params=params, timeout=5)
            if resp.status_code == 200:
                data = resp.json()
                plain = data.get("plainLyrics")
                synced = data.get("syncedLyrics")
                if plain or synced:
                    return {"plain": plain or "", "synced": synced or ""}
        except Exception as e:
            logger.debug(f"Direct lyrics fetch error: {e}")

        # 2. Try search endpoint as fallback
        try:
            search_query = f"{clean_artist} {clean_title}".strip()
            if search_query:
                resp = requests.get(f"{cls.BASE_URL}/search", params={"q": search_query}, timeout=5)
                if resp.status_code == 200:
                    results = resp.json()
                    if results and isinstance(results, list):
                        best = results[0]
                        plain = best.get("plainLyrics")
                        synced = best.get("syncedLyrics")
                        if plain or synced:
                            return {"plain": plain or "", "synced": synced or ""}
        except Exception as e:
            logger.debug(f"Search lyrics fetch error: {e}")

        return local_lyrics

    @classmethod
    def embed_lyrics_to_mp3(
        cls,
        mp3_path: str,
        title: str,
        artist: str,
        duration_sec: Optional[int] = None,
        save_lrc_file: bool = True,
        embed_tags: bool = True
    ) -> bool:
        """
        Fetches lyrics, optionally embeds plain/synced lyrics into MP3 ID3 tags,
        and optionally writes a .lrc file in the same directory.
        """
        if not os.path.exists(mp3_path):
            return False

        lyrics = cls.fetch_lyrics(title, artist, duration_sec)
        if not lyrics:
            return False

        plain_lyrics = lyrics.get("plain", "")
        synced_lyrics = lyrics.get("synced", "")

        # Embed into MP3 ID3 tags when requested
        if embed_tags:
            try:
                audio = MP3(mp3_path, ID3=ID3)
                try:
                    audio.add_tags()
                except Exception:
                    pass

                if plain_lyrics:
                    audio.tags.add(USLT(encoding=3, lang="eng", desc="Lyrics", text=plain_lyrics))

                if synced_lyrics:
                    # Also store synced lyrics in standard TXXX:LYRICS tag for players supporting LRC text
                    audio.tags.add(TXXX(encoding=3, desc="LYRICS", text=synced_lyrics))

                audio.save(v2_version=3)
            except Exception as e:
                logger.warning(f"Could not embed lyrics in {mp3_path}: {e}")

        # Write .lrc file alongside MP3 if synced lyrics are available
        if save_lrc_file and synced_lyrics:
            try:
                base_dir = os.path.dirname(mp3_path)
                base_name = os.path.splitext(os.path.basename(mp3_path))[0]
                lrc_path = os.path.join(base_dir, f"{base_name}.lrc")
                with open(lrc_path, "w", encoding="utf-8") as f:
                    f.write(synced_lyrics)
                logger.info(f"Saved synced lyrics file: {lrc_path}")
            except Exception as e:
                logger.warning(f"Could not save .lrc file: {e}")

        return True
