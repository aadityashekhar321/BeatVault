import os
import re
import ssl
import json
import time
import base64
import logging
from typing import Dict, Any, List, Optional, Tuple
import requests
from requests.adapters import HTTPAdapter

logger = logging.getLogger("spotify_service")


class _SafeTlsAdapter(HTTPAdapter):
    """HTTPAdapter that avoids stale SSL session ticket EOF errors on Windows/Android networks."""

    def init_poolmanager(self, *args, **kwargs):
        try:
            ctx = ssl.create_default_context()
            if hasattr(ssl, "OP_NO_TICKET"):
                ctx.options |= ssl.OP_NO_TICKET
            kwargs["ssl_context"] = ctx
        except Exception:
            pass
        return super().init_poolmanager(*args, **kwargs)


class SpotifyService:
    def __init__(self, client_id: Optional[str] = None, client_secret: Optional[str] = None):
        self.client_id = client_id or os.environ.get("SPOTIFY_CLIENT_ID")
        self.client_secret = client_secret or os.environ.get("SPOTIFY_CLIENT_SECRET")
        self.session = requests.Session()
        adapter = _SafeTlsAdapter(pool_connections=8, pool_maxsize=8)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.session.headers.update({
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        })

    @staticmethod
    def parse_spotify_url(url: str) -> Optional[Dict[str, str]]:
        """
        Extracts resource type ('playlist', 'album', 'track') and Spotify ID from a given URL or URI.
        Supports spotify: URIs, open/play/root spotify.com URLs, intl-* locales, /embed/, and /user/*/playlist/*.
        """
        if not url or not isinstance(url, str):
            return None
        url = url.strip()

        uri_match = re.match(r"^spotify:(?:user:[^:]+:)?(playlist|album|track):([a-zA-Z0-9]+)", url)
        if uri_match:
            return {"type": uri_match.group(1), "id": uri_match.group(2)}

        url_match = re.search(
            r"(?:^|//|\.)spotify\.com/(?:embed/)?(?:intl-[a-zA-Z0-9-]+/)?(?:user/[^/?#]+/)?(playlist|album|track)/([a-zA-Z0-9]+)",
            url,
        )
        if url_match:
            return {"type": url_match.group(1), "id": url_match.group(2)}

        return None

    def _resolve_short_url(self, url: str) -> Optional[str]:
        """Resolves mobile/short Spotify share URLs (spotify.link, spoti.fi) to canonical Spotify URLs."""
        if not url or not isinstance(url, str):
            return None
        candidate = url.strip()
        lower = candidate.lower()
        if "spotify.link" not in lower and "spoti.fi" not in lower:
            return None

        if not re.match(r"^https?://", candidate, re.IGNORECASE):
            candidate = f"https://{candidate}"

        try:
            resp = self.session.get(candidate, allow_redirects=True, timeout=10)
            if resp.url and self.parse_spotify_url(resp.url):
                return resp.url
            body = resp.text or ""
            html_match = re.search(
                r"https?://(?:open\.|play\.)?spotify\.com/(?:intl-[a-zA-Z0-9-]+/)?(?:user/[^/\"'\s<>]+/)?(?:playlist|album|track)/[a-zA-Z0-9]+",
                body,
            )
            if html_match:
                return html_match.group(0)
            uri_match = re.search(r"spotify:(?:user:[^:\s\"'<>]+:)?(?:playlist|album|track):[a-zA-Z0-9]+", body)
            if uri_match:
                return uri_match.group(0)
        except requests.RequestException as e:
            logger.warning(f"Failed to resolve Spotify short link '{url}': {e}")
        return None

    @staticmethod
    def format_duration(ms: int) -> str:
        """Formats milliseconds into mm:ss."""
        if not ms or ms <= 0:
            return "0:00"
        total_seconds = int(ms / 1000)
        minutes = total_seconds // 60
        seconds = total_seconds % 60
        return f"{minutes}:{seconds:02d}"

    def _get_client_credentials_token(self) -> Optional[str]:
        """Exchanges optional SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET for an access token."""
        if not (self.client_id and self.client_secret):
            return None
        try:
            creds = base64.b64encode(f"{self.client_id}:{self.client_secret}".encode("utf-8")).decode("ascii")
            resp = self.session.post(
                "https://accounts.spotify.com/api/token",
                data={"grant_type": "client_credentials"},
                headers={"Authorization": f"Basic {creds}"},
                timeout=10,
            )
            if resp.status_code == 200:
                return resp.json().get("access_token")
        except Exception as e:
            logger.debug(f"Spotify client credentials token exchange failed: {e}")
        return None

    @staticmethod
    def _pick_image_url(images: Any, fallback: str = "") -> str:
        if isinstance(images, list) and images:
            if len(images) > 1 and isinstance(images[1], dict) and images[1].get("url"):
                return images[1]["url"]
            for candidate in (images[0], images[-1]):
                if isinstance(candidate, dict) and candidate.get("url"):
                    return candidate["url"]
        return fallback

    def _build_track_dict(
        self,
        index_1based: int,
        track_id: str,
        uri: str,
        title: str,
        artist: str,
        album: str,
        duration_ms: int,
        cover_url: str,
        audio_preview: Optional[str],
    ) -> Dict[str, Any]:
        return {
            "index": index_1based,
            "id": uri or track_id or f"track_{index_1based}",
            "uri": uri,
            "title": (title or f"Track {index_1based}").strip(),
            "artist": (artist or "").strip(),
            "album": (album or "").strip(),
            "duration_ms": duration_ms or 0,
            "duration_formatted": self.format_duration(duration_ms or 0),
            "cover_url": cover_url or "",
            "audio_preview": audio_preview,
            "status": "queued",
            "status_message": "Queued",
            "progress": 0,
            "selected": True,
            "duplicate_info": None,
        }

    def _parse_v1_items(
        self,
        res_type: str,
        items: List[Dict[str, Any]],
        default_cover: str,
        collection_title: str,
        start_index: int = 1,
    ) -> List[Dict[str, Any]]:
        parsed: List[Dict[str, Any]] = []
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            track_obj = item.get("track") if res_type == "playlist" else item
            if not isinstance(track_obj, dict):
                continue
            if item.get("is_local") and not track_obj.get("name"):
                continue

            t_title = track_obj.get("name") or f"Track {start_index + idx}"
            artists = track_obj.get("artists") or []
            t_artist = ", ".join(a.get("name", "") for a in artists if isinstance(a, dict) and a.get("name"))
            dur_ms = int(track_obj.get("duration_ms") or 0)
            uri = track_obj.get("uri") or ""
            tid = track_obj.get("id") or ""
            if res_type == "playlist":
                alb_obj = track_obj.get("album") if isinstance(track_obj.get("album"), dict) else {}
                t_album = alb_obj.get("name") or collection_title
                t_cover = self._pick_image_url(alb_obj.get("images"), default_cover)
            else:
                t_album = collection_title
                t_cover = default_cover
            t_preview = track_obj.get("preview_url")
            parsed.append(
                self._build_track_dict(
                    index_1based=start_index + idx,
                    track_id=tid,
                    uri=uri,
                    title=t_title,
                    artist=t_artist,
                    album=t_album,
                    duration_ms=dur_ms,
                    cover_url=t_cover,
                    audio_preview=t_preview,
                )
            )
        return parsed

    def _request_v1_page(
        self,
        endpoint: str,
        token: str,
        offset: int,
        limit: int,
        fields: Optional[str] = None,
    ) -> Tuple[str, Optional[Dict[str, Any]]]:
        params: Dict[str, Any] = {"offset": offset, "limit": limit}
        if fields:
            params["fields"] = fields

        for attempt in range(3):
            headers = {"Authorization": f"Bearer {token}"}
            try:
                if attempt == 0:
                    resp = self.session.get(endpoint, params=params, headers=headers, timeout=15)
                else:
                    # Bypass pooled keep-alive socket after transient SSLEOFError / reset
                    fresh_headers = dict(self.session.headers)
                    fresh_headers.update(headers)
                    fresh_headers["Connection"] = "close"
                    resp = requests.get(endpoint, params=params, headers=fresh_headers, timeout=15)
            except requests.RequestException as e:
                logger.warning(f"Spotify API page error at offset={offset} (attempt {attempt + 1}): {e}")
                if attempt < 2:
                    time.sleep(0.4 * (attempt + 1))
                    continue
                return ("error", None)

            if resp.status_code == 200:
                try:
                    return ("ok", resp.json())
                except Exception:
                    return ("error", None)
            if resp.status_code == 429:
                retry_after = resp.headers.get("Retry-After", "1")
                try:
                    wait_sec = float(retry_after)
                except ValueError:
                    wait_sec = 2.0
                if attempt < 2 and wait_sec <= 6.0:
                    time.sleep(max(0.5, wait_sec))
                    continue
                return ("rate_limited", None)
            if resp.status_code in (401, 403, 404):
                return ("restricted", None)
            return ("error", None)
        return ("error", None)

    def _fetch_remaining_v1_tracks(
        self,
        res_type: str,
        res_id: str,
        embed_tracks: List[Dict[str, Any]],
        embed_token: Optional[str],
        default_cover: str,
        collection_title: str,
    ) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        """
        Fetches tracks beyond the 100-item embed cap via Spotify Web API pagination,
        reusing the embed tracks for indices 1..100 to minimize API quota usage.
        Returns (extra_tracks, truncation_note_or_none).
        """
        token = embed_token or self._get_client_credentials_token()
        if not token:
            return ([], "Spotify embed metadata stops at 100 tracks; no token available to load remaining pages.")

        if res_type == "playlist":
            endpoint = f"https://api.spotify.com/v1/playlists/{res_id}/tracks"
            page_limit = 100
            fields = "total,next,items(is_local,track(id,uri,name,duration_ms,preview_url,artists(name),album(name,images)))"
        else:
            endpoint = f"https://api.spotify.com/v1/albums/{res_id}/tracks"
            page_limit = 50
            fields = None

        status_100, page_100 = self._request_v1_page(endpoint, token, 100, page_limit, fields)
        if status_100 == "restricted" and embed_token:
            alt_token = self._get_client_credentials_token()
            if alt_token and alt_token != token:
                token = alt_token
                status_100, page_100 = self._request_v1_page(endpoint, token, 100, page_limit, fields)

        if status_100 == "restricted":
            return (
                [],
                "Loaded 100 tracks (Spotify restricts public API access past 100 tracks on some official curated playlists).",
            )
        if status_100 == "rate_limited":
            return (
                [],
                "Loaded first 100 tracks (Spotify rate-limited remaining playlist pages; try again shortly).",
            )
        if status_100 != "ok" or not isinstance(page_100, dict):
            return (
                [],
                "Loaded first 100 tracks (could not reach Spotify API for remaining playlist pages).",
            )

        total = int(page_100.get("total") or 0)
        items_100 = page_100.get("items") or []
        if total <= 100 and not items_100:
            return ([], None)

        pages_by_offset: Dict[int, List[Dict[str, Any]]] = {100: items_100}
        partial_note: Optional[str] = None

        next_offset = 100 + page_limit
        if total > next_offset:
            remaining_offsets = list(range(next_offset, total, page_limit))
            for idx, off in enumerate(remaining_offsets):
                if idx > 0:
                    time.sleep(0.12)
                st, payload = self._request_v1_page(endpoint, token, off, page_limit, fields)
                if st == "ok" and isinstance(payload, dict):
                    pages_by_offset[off] = payload.get("items") or []
                elif st == "rate_limited":
                    partial_note = "Spotify rate-limited some remaining playlist pages."
                    break
                else:
                    if not partial_note:
                        partial_note = "Some remaining playlist pages could not be loaded."
        elif not total and page_100.get("next"):
            cursor = 100 + len(items_100)
            while True:
                st, payload = self._request_v1_page(endpoint, token, cursor, page_limit, fields)
                if st != "ok" or not isinstance(payload, dict):
                    if st == "rate_limited":
                        partial_note = "Spotify rate-limited some remaining playlist pages."
                    break
                p_items = payload.get("items") or []
                if not p_items:
                    break
                pages_by_offset[cursor] = p_items
                cursor += len(p_items)
                if not payload.get("next"):
                    break

        combined_extra_items: List[Dict[str, Any]] = []
        for off in sorted(pages_by_offset.keys()):
            combined_extra_items.extend(pages_by_offset[off])

        parsed_extra = self._parse_v1_items(
            res_type,
            combined_extra_items,
            default_cover,
            collection_title,
            start_index=len(embed_tracks) + 1,
        )

        # Deduplicate across the embed -> v1 page boundary (in case unavailable tracks shifted offsets)
        seen_keys = set()
        for t in embed_tracks:
            k = t.get("uri") or f"{t.get('title', '').lower()}|{t.get('artist', '').lower()}"
            if k:
                seen_keys.add(k)

        deduped_extra: List[Dict[str, Any]] = []
        for t in parsed_extra:
            k = t.get("uri") or f"{t.get('title', '').lower()}|{t.get('artist', '').lower()}"
            if k and k in seen_keys:
                continue
            if k:
                seen_keys.add(k)
            deduped_extra.append(t)

        if partial_note and total:
            loaded_est = len(embed_tracks) + len(deduped_extra)
            partial_note = f"Loaded {loaded_est} of {total} tracks ({partial_note})"

        return (deduped_extra, partial_note)

    def fetch_playlist_metadata(self, url: str) -> Dict[str, Any]:
        """
        Fetches metadata and full tracklist (paginating beyond 100 tracks when applicable)
        for a Spotify playlist, album, or track without requiring user API keys.
        """
        parsed = self.parse_spotify_url(url)
        if not parsed:
            resolved_url = self._resolve_short_url(url)
            if resolved_url:
                parsed = self.parse_spotify_url(resolved_url)
        if not parsed:
            raise ValueError(
                "Invalid Spotify URL. Please provide a valid playlist URL like "
                "https://open.spotify.com/playlist/..."
            )

        res_type = parsed["type"]
        res_id = parsed["id"]

        embed_url = f"https://open.spotify.com/embed/{res_type}/{res_id}"
        logger.info(f"Fetching Spotify embed metadata from {embed_url}")

        try:
            resp = self.session.get(embed_url, timeout=15)
        except requests.RequestException as e:
            raise ConnectionError(f"Network error connecting to Spotify: {str(e)}")

        if resp.status_code == 404:
            raise ValueError("The requested Spotify playlist or album could not be found (404). It may be private or deleted.")
        elif resp.status_code != 200:
            raise ValueError(f"Spotify returned status code {resp.status_code}. Please check the URL.")

        match = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', resp.text, re.DOTALL)
        if not match:
            match = re.search(r'data-resource="([^"]+)"', resp.text)
            if not match:
                raise ValueError("Could not extract track data from Spotify playlist page.")

        try:
            data = json.loads(match.group(1))
        except Exception as e:
            raise ValueError(f"Failed to parse Spotify metadata JSON: {str(e)}")

        props = data.get("props", {}).get("pageProps", {})
        state = props.get("state", {})
        entity = state.get("data", {}).get("entity", {})

        if not entity:
            raise ValueError("Playlist data was empty. The playlist might be private or empty.")

        title = entity.get("title") or entity.get("name") or "Untitled Playlist"
        subtitle = entity.get("subtitle") or ""
        authors = entity.get("authors", [])
        author_name = authors[0].get("name", "") if authors else subtitle

        visual = entity.get("visualIdentity", {})
        images = visual.get("image", []) or entity.get("images", [])
        cover_url = self._pick_image_url(images, "")

        raw_tracks = entity.get("trackList", [])
        if not raw_tracks and res_type == "track":
            raw_tracks = [entity]

        tracks: List[Dict[str, Any]] = []
        default_album = title.strip() if res_type == "album" else ""
        for index, item in enumerate(raw_tracks):
            track_title = item.get("title") or item.get("name") or f"Track {index + 1}"
            track_artist = item.get("subtitle") or ""
            if not track_artist and "artists" in item:
                artists_list = item.get("artists", [])
                track_artist = ", ".join(a.get("name", "") for a in artists_list if isinstance(a, dict))

            duration_ms = item.get("duration", 0)
            uri = item.get("uri", "")

            item_cover = ""
            item_visual = item.get("visualIdentity", {}) if isinstance(item.get("visualIdentity"), dict) else {}
            item_imgs = item_visual.get("image") or item.get("images") or []
            if isinstance(item_imgs, list) and item_imgs:
                item_cover = item_imgs[0].get("url", "") if isinstance(item_imgs[0], dict) else ""
            elif isinstance(item.get("image"), str):
                item_cover = item.get("image", "")
            resolved_item_cover = item_cover or cover_url

            audio_preview = item.get("audioPreview", {}).get("url") if isinstance(item.get("audioPreview"), dict) else None

            tracks.append(
                self._build_track_dict(
                    index_1based=index + 1,
                    track_id=uri or f"track_{index + 1}",
                    uri=uri,
                    title=track_title,
                    artist=track_artist,
                    album=default_album,
                    duration_ms=duration_ms,
                    cover_url=resolved_item_cover,
                    audio_preview=audio_preview,
                )
            )

        session_info = state.get("settings", {}).get("session", {})
        embed_token = session_info.get("accessToken") if isinstance(session_info, dict) else None
        truncation_note: Optional[str] = None
        is_truncated = False

        if res_type in ("playlist", "album") and len(raw_tracks) >= 100:
            extra_tracks, truncation_note = self._fetch_remaining_v1_tracks(
                res_type=res_type,
                res_id=res_id,
                embed_tracks=tracks,
                embed_token=embed_token,
                default_cover=cover_url,
                collection_title=title.strip(),
            )
            if extra_tracks:
                tracks.extend(extra_tracks)
                for idx, tr in enumerate(tracks):
                    tr["index"] = idx + 1
            if truncation_note:
                is_truncated = True

        result: Dict[str, Any] = {
            "type": res_type,
            "id": res_id,
            "title": title.strip(),
            "author": author_name.strip(),
            "cover_url": cover_url,
            "total_tracks": len(tracks),
            "tracks": tracks,
        }
        if is_truncated and truncation_note:
            result["is_truncated"] = True
            result["truncation_note"] = truncation_note
        return result
