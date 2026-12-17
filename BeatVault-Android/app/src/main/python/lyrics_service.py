import os
import re
import logging
from typing import Dict, Any, Optional, List, Tuple
import requests
from mutagen.mp3 import MP3
from mutagen.id3 import ID3, USLT, TXXX

logger = logging.getLogger("lyrics_service")

_LRC_TAG_REGEX = re.compile(r"\[(\d{1,3}):(\d{2})(?:\.(\d{1,3}))?\]")
_LRC_TIMECODE_REGEX = re.compile(r"\[?(\d{1,3}):(\d{2})(?:\.(\d{1,3}))?\]?")


class LyricsService:
    BASE_URL = "https://lrclib.net/api"

    @staticmethod
    def clean_text(text: str) -> str:
        """Strips parentheticals and extra tags for better lyric search hits."""
        if not text:
            return ""
        # Remove (feat. ...), [official audio], etc.
        cleaned = re.sub(r"[\(\[\{].*?[\)\]\}]", "", text)
        return cleaned.strip()

    @staticmethod
    def _parse_duration_seconds(duration_sec: Any) -> Optional[int]:
        """Parses int, float, or 'mm:ss' / 'hh:mm:ss' duration strings into whole seconds."""
        if duration_sec is None or isinstance(duration_sec, bool):
            return None
        if isinstance(duration_sec, (int, float)):
            val = int(round(duration_sec))
            return val if val > 0 else None
        if isinstance(duration_sec, str):
            raw = duration_sec.strip()
            if not raw:
                return None
            try:
                if ":" in raw:
                    parts = [p.strip() for p in raw.split(":")]
                    if len(parts) == 2:
                        total = int(round(float(parts[0]) * 60.0 + float(parts[1])))
                        return total if total > 0 else None
                    if len(parts) == 3:
                        total = int(round(float(parts[0]) * 3600.0 + float(parts[1]) * 60.0 + float(parts[2])))
                        return total if total > 0 else None
                    return None
                val = int(round(float(raw)))
                return val if val > 0 else None
            except (ValueError, TypeError):
                return None
        return None

    @staticmethod
    def parse_timecode(tag: str) -> Optional[float]:
        """
        Parses [m:ss.x], [mm:ss.xx], [mm:ss.xxx], or mm:ss.xx into total seconds as a float.
        Returns None if format does not match.
        """
        if not tag or not isinstance(tag, str):
            return None
        match = _LRC_TIMECODE_REGEX.search(tag)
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
        Handles multiple tags per line, e.g. [00:10.50][00:20.50]Repeat verse
        and skips metadata headers like [ar:...], [ti:...].
        """
        if not lrc_text or not isinstance(lrc_text, str):
            return []

        lines = lrc_text.splitlines()
        entries = []

        for line in lines:
            matches = list(_LRC_TAG_REGEX.finditer(line))
            if not matches:
                continue
            text = _LRC_TAG_REGEX.sub("", line).strip()
            for m in matches:
                mins = int(m.group(1))
                secs = int(m.group(2))
                ms_str = m.group(3) or "0"
                ms_val = int(ms_str.ljust(3, "0")[:3])
                t = mins * 60 + secs + (ms_val / 1000.0)
                entries.append({"time": round(t, 3), "text": text})

        entries.sort(key=lambda x: x["time"])
        return entries

    @staticmethod
    def _sylt_frame_to_lrc(frame: Any) -> Tuple[str, str]:
        """Converts an ID3 SYLT frame into (synced_lrc, plain_text)."""
        raw_items = getattr(frame, "text", None)
        if not raw_items or not isinstance(raw_items, (list, tuple)):
            return "", ""
        # SYLT format == 2 denotes millisecond timestamps (ID3v2 standard for synced lyrics)
        fmt = getattr(frame, "format", 2)
        if fmt not in (2, None):
            return "", ""

        parsed_rows: List[Tuple[int, str]] = []
        for entry in raw_items:
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                continue
            txt = str(entry[0] or "").replace("\r", " ").replace("\n", " ").strip()
            try:
                ts_ms = max(0, int(entry[1]))
            except (TypeError, ValueError):
                continue
            if txt:
                parsed_rows.append((ts_ms, txt))

        if not parsed_rows:
            return "", ""

        parsed_rows.sort(key=lambda pair: pair[0])
        lrc_lines = []
        plain_lines = []
        for ts_ms, txt in parsed_rows:
            mins, rem_ms = divmod(ts_ms, 60000)
            secs, ms = divmod(rem_ms, 1000)
            frac = f"{ms:03d}" if (ms % 10) != 0 else f"{ms // 10:02d}"
            lrc_lines.append(f"[{mins:02d}:{secs:02d}.{frac}]{txt}")
            plain_lines.append(txt)
        return "\n".join(lrc_lines), "\n".join(plain_lines)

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
                    if _LRC_TAG_REGEX.search(content):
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
                    for frame in tags.getall("SYLT"):
                        sylt_synced, sylt_plain = cls._sylt_frame_to_lrc(frame)
                        if sylt_synced:
                            synced = sylt_synced
                            if not plain and sylt_plain:
                                plain = sylt_plain
                            break
                if not synced or not plain:
                    for frame in tags.getall("TXXX"):
                        if (getattr(frame, "desc", "") or "").upper() == "LYRICS" and getattr(frame, "text", None):
                            txt = "\n".join(str(x) for x in frame.text).strip()
                            if txt:
                                if _LRC_TAG_REGEX.search(txt):
                                    if not synced:
                                        synced = txt
                                    if not plain:
                                        plain = "\n".join(e["text"] for e in cls.parse_lrc(txt) if e.get("text"))
                                elif not plain:
                                    plain = txt
                                break
                if not plain:
                    for frame in tags.getall("USLT"):
                        txt = (getattr(frame, "text", "") or "").strip()
                        if txt:
                            plain = txt
                            break
            except Exception as e:
                logger.debug(f"Could not inspect MP3 lyrics tags in {file_path}: {e}")
        elif ext == ".flac" and (not synced or not plain):
            try:
                from mutagen.flac import FLAC
                flac_audio = FLAC(file_path)
                if flac_audio.tags:
                    raw_synced = str((flac_audio.tags.get("SYNCEDLYRICS") or [""])[0] or "").strip()
                    raw_lyrics = str((flac_audio.tags.get("LYRICS") or [""])[0] or "").strip()
                    if raw_synced:
                        if _LRC_TAG_REGEX.search(raw_synced):
                            synced = synced or raw_synced
                        else:
                            plain = plain or raw_synced
                    if raw_lyrics:
                        if _LRC_TAG_REGEX.search(raw_lyrics):
                            synced = synced or raw_lyrics
                        else:
                            plain = plain or raw_lyrics
                    if synced and not plain:
                        plain = "\n".join(e["text"] for e in cls.parse_lrc(synced) if e.get("text"))
            except Exception as e:
                logger.debug(f"Could not inspect FLAC lyrics tags in {file_path}: {e}")

        if synced or plain:
            return {"plain": plain, "synced": synced, "source": "Local Vault"}
        return None

    @classmethod
    def fetch_lyrics(
        cls,
        title: str,
        artist: str,
        duration_sec: Optional[Any] = None,
        file_path: Optional[str] = None,
        force_online: bool = False,
    ) -> Optional[Dict[str, str]]:
        """
        Loads local .lrc / embedded tags first (offline) unless force_online=True,
        then queries LRCLIB if synced lyrics are missing or online refresh is requested.
        Returns dict with 'plain' and 'synced' lyrics if found, else None.
        """
        local_lyrics = None if force_online else cls.load_local_lyrics(file_path)
        if not force_online and local_lyrics and local_lyrics.get("synced"):
            return local_lyrics

        clean_title = cls.clean_text(title)
        clean_artist = cls.clean_text(artist)

        # 1. Try exact match endpoint
        params: Dict[str, Any] = {
            "track_name": clean_title or title,
            "artist_name": clean_artist or artist,
        }
        parsed_duration = cls._parse_duration_seconds(duration_sec)
        if parsed_duration and parsed_duration > 0:
            params["duration"] = parsed_duration

        try:
            resp = requests.get(f"{cls.BASE_URL}/get", params=params, timeout=5)
            if resp.status_code == 200:
                data = resp.json()
                plain = data.get("plainLyrics")
                synced = data.get("syncedLyrics")
                if plain or synced:
                    return {"plain": plain or "", "synced": synced or "", "source": "LRCLIB"}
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
                            return {"plain": plain or "", "synced": synced or "", "source": "LRCLIB"}
        except Exception as e:
            logger.debug(f"Search lyrics fetch error: {e}")

        if force_online and local_lyrics is None:
            local_lyrics = cls.load_local_lyrics(file_path)
        return local_lyrics

    @classmethod
    def embed_lyrics_to_mp3(
        cls,
        mp3_path: str,
        title: str,
        artist: str,
        duration_sec: Optional[Any] = None,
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
