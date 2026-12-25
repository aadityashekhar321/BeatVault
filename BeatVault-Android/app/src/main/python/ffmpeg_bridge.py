"""
Android Native Bridge Hooks for BeatVault Chaquopy Backend.
Connects pure-Python downloader & local router to Kotlin FFmpegKit, MediaStore,
SAF Document Trees (user-chosen folders), ForegroundService notifications,
ConnectivityManager, and APK AssetManager.
"""

import os
import json
import base64
import logging
from typing import Optional, Callable, Tuple, Dict, Any, List

logger = logging.getLogger("ffmpeg_bridge")

_android_host: Any = None
_ffmpeg_runner: Optional[Callable[[str, str, str, str], bool]] = None
_ffmpeg_canceller: Optional[Callable[[], None]] = None
_mediastore_exporter: Optional[Callable[..., Optional[str]]] = None
_mediastore_deleter: Optional[Callable[[str, str, str], bool]] = None
_companion_exporter: Optional[Callable[[str, str, str], Optional[str]]] = None
_saf_lister: Optional[Callable[[str], List[Dict[str, Any]]]] = None
_saf_materializer: Optional[Callable[[str, str], bool]] = None
_saf_deleter: Optional[Callable[[str, str], bool]] = None
_foreground_notifier: Optional[Callable[[bool, str, int, int], None]] = None
_asset_reader: Optional[Callable[[str], Optional[bytes]]] = None
_connectivity_checker: Optional[Callable[[], Dict[str, bool]]] = None
_silence_detector: Optional[Callable[[str], float]] = None


def set_android_silence_detector(detector: Optional[Callable[[str], float]]) -> None:
    global _silence_detector
    _silence_detector = detector


def detect_leading_silence(file_path: str) -> float:
    """Detects leading digital silence duration in seconds via Android FFmpegKit JNI."""
    if not file_path or not os.path.isfile(file_path):
        return 0.0
    if _android_host is not None:
        try:
            val = float(_android_host.detectLeadingSilenceSec(file_path) or 0.0)
            return max(0.0, val)
        except Exception as e:
            logger.debug(f"detectLeadingSilenceSec warning: {e}")
            return 0.0
    if _silence_detector is not None:
        try:
            return max(0.0, float(_silence_detector(file_path) or 0.0))
        except Exception:
            return 0.0
    return 0.0


def register_android_host(host: Any) -> None:
    """Called once at startup from Kotlin to register AndroidHostBridge."""
    global _android_host
    _android_host = host


def set_android_ffmpeg_runner(runner: Optional[Callable[[str, str, str, str], bool]]) -> None:
    global _ffmpeg_runner
    _ffmpeg_runner = runner


def set_android_mediastore_exporter(exporter: Optional[Callable[..., Optional[str]]] = None) -> None:
    global _mediastore_exporter
    _mediastore_exporter = exporter


def set_android_mediastore_deleter(deleter: Optional[Callable[[str, str, str], bool]] = None) -> None:
    global _mediastore_deleter
    _mediastore_deleter = deleter


def set_android_ffmpeg_canceller(canceller: Optional[Callable[[], None]] = None) -> None:
    global _ffmpeg_canceller
    _ffmpeg_canceller = canceller


def set_android_saf_handlers(
    list_fn: Optional[Callable[[str], List[Dict[str, Any]]]] = None,
    copy_fn: Optional[Callable[[str, str], bool]] = None,
    delete_fn: Optional[Callable[[str, str], bool]] = None,
    companion_fn: Optional[Callable[[str, str, str], Optional[str]]] = None,
) -> None:
    global _saf_lister, _saf_materializer, _saf_deleter, _companion_exporter
    _saf_lister = list_fn
    _saf_materializer = copy_fn
    _saf_deleter = delete_fn
    _companion_exporter = companion_fn


def set_android_foreground_notifier(notifier: Optional[Callable[[bool, str, int, int], None]]) -> None:
    global _foreground_notifier
    _foreground_notifier = notifier


def set_android_asset_reader(reader: Optional[Callable[[str], Optional[bytes]]]) -> None:
    global _asset_reader
    _asset_reader = reader


def set_android_connectivity_checker(checker: Optional[Callable[[], Dict[str, bool]]]) -> None:
    global _connectivity_checker
    _connectivity_checker = checker


def convert_audio(
    input_path: str,
    output_path: str,
    codec: str = "mp3",
    bitrate: str = "192",
) -> Tuple[bool, str]:
    """
    Converts raw downloaded audio stream to MP3 or FLAC.
    On Android, delegates in-process to Kotlin FFmpegKit via JNI (zero execve).
    Falls back cleanly to desktop/CLI ffmpeg when running tests off-device.
    """
    if not input_path or not os.path.exists(input_path):
        return False, f"Input audio file missing: {input_path}"

    os.makedirs(os.path.dirname(os.path.abspath(output_path)), exist_ok=True)
    norm_codec = "flac" if str(codec).strip().lower() in ("flac", "lossless") else "mp3"
    norm_bitrate = str(bitrate or "192").strip()
    if not norm_bitrate.isdigit():
        norm_bitrate = "192"

    if _android_host is not None:
        try:
            ok = bool(_android_host.convertAudio(input_path, output_path, norm_codec, norm_bitrate))
            if ok and os.path.exists(output_path) and os.path.getsize(output_path) > 0:
                return True, ""
            return False, "Android FFmpegKit conversion returned failure or empty file"
        except Exception as e:
            logger.error(f"Android FFmpegKit host bridge error: {e}")
            return False, str(e)

    if _ffmpeg_runner is not None:
        try:
            ok = bool(_ffmpeg_runner(input_path, output_path, norm_codec, norm_bitrate))
            if ok and os.path.exists(output_path) and os.path.getsize(output_path) > 0:
                return True, ""
            return False, "FFmpegKit runner returned failure or empty file"
        except Exception as e:
            logger.error(f"FFmpeg runner error: {e}")
            return False, str(e)

    return False, "Android FFmpegKit host bridge is not initialized"


def export_to_mediastore(
    file_path: str,
    title: str = "",
    artist: str = "",
    album: str = "",
    tree_uri: str = "",
    subfolder: str = "",
) -> Optional[str]:
    """Publishes finished audio file to user-chosen SAF tree OR MediaStore Music subfolder."""
    if not file_path or not os.path.exists(file_path):
        return None
    if _android_host is not None:
        try:
            if tree_uri or subfolder:
                res = _android_host.exportToDestination(
                    file_path, title or "", artist or "", album or "", tree_uri or "", subfolder or ""
                )
            else:
                res = _android_host.exportToMediaStore(file_path, title or "", artist or "", album or "")
            return str(res) if res else None
        except Exception as e:
            logger.warning(f"Android export warning: {e}")
            return None
    if _mediastore_exporter is not None:
        try:
            try:
                return _mediastore_exporter(file_path, title or "", artist or "", album or "", tree_uri or "", subfolder or "")
            except TypeError:
                return _mediastore_exporter(file_path, title or "", artist or "", album or "")
        except Exception as e:
            logger.warning(f"MediaStore export warning: {e}")
            return None
    return None


def export_companion_to_tree(
    file_path: str,
    tree_uri: str,
    mime_type: str = "application/octet-stream",
) -> Optional[str]:
    if not file_path or not tree_uri or not os.path.exists(file_path):
        return None
    if _android_host is not None:
        try:
            res = _android_host.exportCompanionToTree(file_path, tree_uri, mime_type)
            return str(res) if res else None
        except Exception as e:
            logger.warning(f"SAF companion export warning: {e}")
            return None
    if _companion_exporter is not None:
        try:
            return _companion_exporter(file_path, tree_uri, mime_type)
        except Exception as e:
            logger.warning(f"Mock companion export warning: {e}")
    return None


def list_saf_files(tree_uri: str) -> List[Dict[str, Any]]:
    if not tree_uri:
        return []
    if _android_host is not None:
        try:
            raw = str(_android_host.listSafAudioFilesJson(tree_uri) or "[]")
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, list) else []
        except Exception as e:
            logger.warning(f"list_saf_files warning: {e}")
            return []
    if _saf_lister is not None:
        try:
            items = _saf_lister(tree_uri)
            return list(items) if items else []
        except Exception as e:
            logger.warning(f"Mock list_saf_files warning: {e}")
    return []


_content_uri_resolver: Optional[Callable[[str], Optional[Dict[str, Any]]]] = None
_uri_cover_extractor: Optional[Callable[[str], Optional[Tuple[bytes, str]]]] = None


def set_content_uri_resolver(callback: Optional[Callable[[str], Optional[Dict[str, Any]]]]) -> None:
    """Register a host/test resolver for content:// document metadata."""
    global _content_uri_resolver
    _content_uri_resolver = callback


def set_uri_cover_extractor(callback: Optional[Callable[[str], Optional[Tuple[bytes, str]]]]) -> None:
    """Register a host/test extractor returning (cover_bytes, mime) for content:// URIs."""
    global _uri_cover_extractor
    _uri_cover_extractor = callback


def extract_uri_cover_bytes(doc_uri: str) -> Optional[Tuple[bytes, str]]:
    """Extracts cover artwork bytes directly from any accessible content:// audio URI via Android APIs."""
    if not doc_uri or not str(doc_uri).startswith("content://"):
        return None
    if _android_host is not None:
        try:
            raw = _android_host.extractUriCoverJson(str(doc_uri))
            if isinstance(raw, str) and raw.strip():
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed.get("found") and parsed.get("data_b64"):
                    img_bytes = base64.b64decode(str(parsed["data_b64"]))
                    if img_bytes:
                        mime = str(parsed.get("mime") or "image/jpeg").strip() or "image/jpeg"
                        return img_bytes, mime
        except Exception as e:
            logger.debug(f"extract_uri_cover_bytes warning: {e}")
            return None
    if _uri_cover_extractor is not None:
        try:
            res = _uri_cover_extractor(str(doc_uri))
            if isinstance(res, tuple) and len(res) >= 2 and res[0]:
                return bytes(res[0]), str(res[1] or "image/jpeg")
        except Exception:
            return None
    return None


def resolve_content_uri_meta(doc_uri: str) -> Optional[Dict[str, Any]]:
    """Resolve filename and byte size for any accessible content:// URI."""
    if not doc_uri or not str(doc_uri).startswith("content://"):
        return None
    if _android_host is not None:
        try:
            raw = _android_host.resolveContentUriMetaJson(str(doc_uri))
            if isinstance(raw, str) and raw.strip():
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and parsed.get("found"):
                    return parsed
        except Exception as e:
            logger.warning(f"resolve_content_uri_meta warning: {e}")
            return None
    if _content_uri_resolver is not None:
        try:
            res = _content_uri_resolver(str(doc_uri))
            if isinstance(res, dict) and (res.get("found") or res.get("uri") or res.get("name")):
                return res
        except Exception:
            return None
    return None


def materialize_saf_file(doc_uri: str, dest_path: str) -> bool:
    if not doc_uri or not dest_path:
        return False
    if _android_host is not None:
        try:
            return bool(_android_host.copySafUriToFile(doc_uri, dest_path))
        except Exception as e:
            logger.warning(f"materialize_saf_file warning: {e}")
            return False
    if _saf_materializer is not None:
        try:
            return bool(_saf_materializer(doc_uri, dest_path))
        except Exception:
            return False
    return False


def delete_saf_file(audio_doc_uri: str, lrc_doc_uri: str = "") -> bool:
    if not audio_doc_uri:
        return False
    if _android_host is not None:
        try:
            return bool(_android_host.deleteSafFile(audio_doc_uri, lrc_doc_uri or ""))
        except Exception as e:
            logger.warning(f"delete_saf_file warning: {e}")
            return False
    if _saf_deleter is not None:
        try:
            return bool(_saf_deleter(audio_doc_uri, lrc_doc_uri or ""))
        except Exception:
            return False
    return False


def cancel_active_ffmpeg() -> None:
    if _android_host is not None:
        try:
            _android_host.cancelActiveFfmpeg()
            return
        except Exception as e:
            logger.debug(f"cancelActiveFfmpeg warning: {e}")
    if _ffmpeg_canceller is not None:
        try:
            _ffmpeg_canceller()
        except Exception:
            pass


def delete_mediastore_track(file_name: str, subfolder: str = "BeatVault", stored_uri: str = "") -> bool:
    if _android_host is not None:
        try:
            return bool(_android_host.deleteMediaStoreTrack(file_name or "", subfolder or "BeatVault", stored_uri or ""))
        except Exception as e:
            logger.debug(f"deleteMediaStoreTrack warning: {e}")
            return False
    if _mediastore_deleter is not None:
        try:
            return bool(_mediastore_deleter(file_name or "", subfolder or "BeatVault", stored_uri or ""))
        except Exception:
            return False
    return False


def update_foreground_notification(active: bool, message: str, current: int = 0, total: int = 0) -> None:
    if _android_host is not None:
        try:
            _android_host.updateNotification(bool(active), str(message or ""), int(current), int(total))
            return
        except Exception as e:
            logger.debug(f"Android notification warning: {e}")
    if _foreground_notifier is not None:
        try:
            _foreground_notifier(bool(active), str(message or ""), int(current), int(total))
        except Exception as e:
            logger.debug(f"Foreground notifier warning: {e}")


def read_android_asset(rel_path: str) -> Optional[bytes]:
    if _android_host is not None:
        try:
            b64 = _android_host.readAssetBase64(rel_path)
            if b64:
                return base64.b64decode(str(b64))
        except Exception:
            return None
    if _asset_reader is not None:
        try:
            data = _asset_reader(rel_path)
            return bytes(data) if data is not None else None
        except Exception:
            return None
    return None


def get_network_state() -> Dict[str, Any]:
    if _android_host is not None:
        try:
            raw = _android_host.getNetworkJson()
            if raw:
                return json.loads(str(raw))
        except Exception:
            pass
    if _connectivity_checker is not None:
        try:
            res = _connectivity_checker()
            return dict(res) if res else {"connected": True, "is_wifi": True, "is_metered": False}
        except Exception:
            pass
    return {"connected": True, "is_wifi": True, "is_metered": False}
