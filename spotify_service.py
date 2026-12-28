import os
import re
import ssl
import json
import time
import base64
import logging
import threading
from urllib.parse import urlparse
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
    _PATHFINDER_URL = "https://api-partner.spotify.com/pathfinder/v2/query"
    _DEFAULT_PF_HASHES = {
        "fetchPlaylist": "9d10e82a075b6d371a5a8161fc8b1b802ca55971d52bb79d127a0251a432c57e",
        "fetchPlaylistLegacy": "7982b11e21535cd2594badc40030b745671b61a1fa66766e569d45e6364f3422",
        "queryAlbumTracks": "0b6ce3511e1b02e4a40fa95440f992acbe85080eb308af9194322d708fc1914f",
    }

    def __init__(self, client_id: Optional[str] = None, client_secret: Optional[str] = None):
        self.client_id = client_id or os.environ.get("SPOTIFY_CLIENT_ID")
        self.client_secret = client_secret or os.environ.get("SPOTIFY_CLIENT_SECRET")
        self._pf_hashes: Dict[str, str] = dict(self._DEFAULT_PF_HASHES)
        self._pf_hashes_refreshed = False
        self._pf_lock = threading.Lock()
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
        if not candidate:
            return None
        if not re.match(r"^https?://", candidate, re.IGNORECASE):
            candidate = f"https://{candidate}"
        try:
            parsed = urlparse(candidate)
            host = (parsed.hostname or "").lower()
            if parsed.scheme.lower() not in ("http", "https"):
                return None
            if host not in ("spotify.link", "spoti.fi") and not host.endswith(".spotify.link"):
                return None
        except Exception:
            return None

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

    def _refresh_pathfinder_hashes(self, page_url: str) -> bool:
        """Refreshes persisted GraphQL hashes from Spotify's public web-player bundle if needed."""
        with self._pf_lock:
            if self._pf_hashes_refreshed:
                return False
            try:
                r_page = self.session.get(page_url, timeout=12)
                if r_page.status_code != 200 or not r_page.text:
                    return False
                js_urls = re.findall(
                    r"https://open\.spotifycdn\.com/cdn/build/web-player/web-player\.[a-f0-9]+\.js",
                    r_page.text,
                )
                if not js_urls:
                    return False
                r_js = self.session.get(js_urls[0], timeout=15)
                if r_js.status_code != 200 or not r_js.text:
                    return False
                updated = False
                for op in ("fetchPlaylist", "queryAlbumTracks"):
                    matches = re.findall(rf'"{op}","query","([a-f0-9]{{64}})"', r_js.text)
                    if matches:
                        self._pf_hashes[op] = matches[0]
                        updated = True
                if updated:
                    self._pf_hashes_refreshed = True
                return updated
            except Exception as e:
                logger.debug(f"Could not refresh Spotify query hashes: {e}")
                return False

    def _post_pathfinder_page(
        self,
        op_name: str,
        variables: Dict[str, Any],
        token: str,
        page_url: str,
    ) -> Optional[Dict[str, Any]]:
        with self._pf_lock:
            hash_candidates = [self._pf_hashes.get(op_name, "")]
        if op_name == "fetchPlaylist":
            hash_candidates.append(self._DEFAULT_PF_HASHES["fetchPlaylistLegacy"])

        tried = set()
        for attempt in range(2):
            for q_hash in [h for h in hash_candidates if h and h not in tried]:
                tried.add(q_hash)
                payload = {
                    "variables": variables,
                    "operationName": op_name,
                    "extensions": {"persistedQuery": {"version": 1, "sha256Hash": q_hash}},
                }
                try:
                    resp = self.session.post(
                        self._PATHFINDER_URL,
                        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                        json=payload,
                        timeout=15,
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        if isinstance(data, dict) and not data.get("errors"):
                            return data
                        errs = json.dumps(data.get("errors", ""))
                        if "PersistedQueryNotFound" in errs and not self._pf_hashes_refreshed:
                            refreshed_ok = self._refresh_pathfinder_hashes(page_url)
                            with self._pf_lock:
                                new_h = self._pf_hashes.get(op_name, "")
                            if new_h and new_h not in tried:
                                hash_candidates.insert(0, new_h)
                            if refreshed_ok or (new_h and new_h not in tried):
                                break
                except Exception as e:
                    logger.debug(f"Pathfinder {op_name} offset={variables.get('offset')} failed: {e}")
            with self._pf_lock:
                still_unrefreshed = not self._pf_hashes_refreshed
            if attempt == 0 and still_unrefreshed:
                break
        return None

    def _parse_pathfinder_items(
        self,
        res_type: str,
        raw_items: List[Dict[str, Any]],
        default_cover: str,
        collection_title: str,
        start_index: int = 1,
    ) -> List[Dict[str, Any]]:
        parsed: List[Dict[str, Any]] = []
        for idx, item in enumerate(raw_items):
            if not isinstance(item, dict):
                continue
            if res_type == "playlist":
                track_obj = (item.get("itemV2") or {}).get("data")
            else:
                track_obj = item.get("track") or item
            if not isinstance(track_obj, dict):
                continue
            t_name = track_obj.get("name")
            if not t_name:
                continue

            artist_items = (track_obj.get("artists") or {}).get("items") or []
            artist_names = [
                (a.get("profile") or {}).get("name") or a.get("name") or ""
                for a in artist_items
                if isinstance(a, dict)
            ]
            t_artist = ", ".join(name for name in artist_names if name)

            dur_obj = track_obj.get("trackDuration") or track_obj.get("duration") or {}
            dur_ms = int(dur_obj.get("totalMilliseconds") or 0) if isinstance(dur_obj, dict) else 0
            uri = track_obj.get("uri") or ""

            if res_type == "playlist":
                alb_obj = track_obj.get("albumOfTrack") if isinstance(track_obj.get("albumOfTrack"), dict) else {}
                t_album = alb_obj.get("name") or collection_title
                sources = (alb_obj.get("coverArt") or {}).get("sources") or []
                t_cover = self._pick_image_url(sources, default_cover)
            else:
                t_album = collection_title
                t_cover = default_cover

            parsed.append(
                self._build_track_dict(
                    index_1based=start_index + idx,
                    track_id=uri,
                    uri=uri,
                    title=t_name,
                    artist=t_artist,
                    album=t_album,
                    duration_ms=dur_ms,
                    cover_url=t_cover,
                    audio_preview=None,
                )
            )
        return parsed

    def _fetch_remaining_pathfinder_tracks(
        self,
        res_type: str,
        res_id: str,
        embed_tracks: List[Dict[str, Any]],
        embed_token: Optional[str],
        default_cover: str,
        collection_title: str,
    ) -> Tuple[List[Dict[str, Any]], Optional[str], bool]:
        """
        Paginates beyond 100 tracks via Spotify's web Pathfinder GraphQL query.
        Returns (extra_tracks, partial_note_or_none, succeeded_flag).
        """
        if not embed_token:
            return ([], None, False)

        op_name = "fetchPlaylist" if res_type == "playlist" else "queryAlbumTracks"
        page_url = f"https://open.spotify.com/{res_type}/{res_id}"
        base_vars: Dict[str, Any] = {"uri": f"spotify:{res_type}:{res_id}", "limit": 100}
        if res_type == "playlist":
            base_vars["enableWatchFeedEntrypoint"] = False

        def _extract_content(payload: Optional[Dict[str, Any]]) -> Tuple[Optional[int], List[Dict[str, Any]]]:
            if not isinstance(payload, dict):
                return (None, [])
            data = payload.get("data") or {}
            if res_type == "playlist":
                content = (data.get("playlistV2") or {}).get("content") or {}
            else:
                content = (data.get("albumUnion") or {}).get("tracksV2") or {}
            return (content.get("totalCount"), content.get("items") or [])

        first_payload = self._post_pathfinder_page(
            op_name, dict(base_vars, offset=100), embed_token, page_url
        )
        total_count, first_items = _extract_content(first_payload)
        if first_payload is None:
            return ([], None, False)
        if not first_items:
            if isinstance(total_count, int) and total_count <= max(100, len(embed_tracks)):
                return ([], None, True)
            return ([], None, False)

        all_extra_raw: List[Dict[str, Any]] = list(first_items)
        partial_note: Optional[str] = None
        offset = 100 + len(first_items)
        while first_items and (not isinstance(total_count, int) or offset < total_count):
            time.sleep(0.08)
            next_payload = self._post_pathfinder_page(
                op_name, dict(base_vars, offset=offset), embed_token, page_url
            )
            page_total, page_items = _extract_content(next_payload)
            if isinstance(page_total, int) and not isinstance(total_count, int):
                total_count = page_total
            if next_payload is None:
                loaded_est = len(embed_tracks) + len(all_extra_raw)
                if isinstance(total_count, int):
                    partial_note = f"Loaded {loaded_est} of {total_count} tracks (remaining page request failed)."
                else:
                    partial_note = f"Loaded {loaded_est} tracks (remaining page request failed)."
                break
            if not page_items:
                break
            all_extra_raw.extend(page_items)
            offset += len(page_items)

        parsed_extra = self._parse_pathfinder_items(
            res_type,
            all_extra_raw,
            default_cover,
            collection_title,
            start_index=len(embed_tracks) + 1,
        )
        deduped = self._dedup_extra_tracks(embed_tracks, parsed_extra)
        return (deduped, partial_note, True)

    @staticmethod
    def _dedup_extra_tracks(
        base_tracks: List[Dict[str, Any]],
        extra_tracks: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        seen_keys = set()
        for t in base_tracks:
            k = t.get("uri") or f"{t.get('title', '').lower()}|{t.get('artist', '').lower()}"
            if k:
                seen_keys.add(k)

        deduped: List[Dict[str, Any]] = []
        for t in extra_tracks:
            k = t.get("uri") or f"{t.get('title', '').lower()}|{t.get('artist', '').lower()}"
            if k and k in seen_keys:
                continue
            if k:
                seen_keys.add(k)
            deduped.append(t)
        return deduped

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
            track_obj = item.get("track") or item.get("item") if res_type == "playlist" else item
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
        Secondary fallback paginating via Spotify Web API v1 endpoints when Pathfinder is unavailable.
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
        deduped_extra = self._dedup_extra_tracks(embed_tracks, parsed_extra)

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
            extra_tracks, truncation_note, pf_ok = self._fetch_remaining_pathfinder_tracks(
                res_type=res_type,
                res_id=res_id,
                embed_tracks=tracks,
                embed_token=embed_token,
                default_cover=cover_url,
                collection_title=title.strip(),
            )
            if not pf_ok:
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
