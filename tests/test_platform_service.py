import os
import sys
import json
import unittest
from unittest.mock import patch, MagicMock

# Ensure project root is in sys.path
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from platform_service import PlatformService
from spotify_service import SpotifyService


class TestSpotifyUrlParsing(unittest.TestCase):
    """Tests for SpotifyService.parse_spotify_url and duration formatting."""

    def test_spotify_uri_parsing(self):
        self.assertEqual(
            SpotifyService.parse_spotify_url("spotify:track:4cOdK2wGLETKBW3PvgPWqT"),
            {"type": "track", "id": "4cOdK2wGLETKBW3PvgPWqT"}
        )
        self.assertEqual(
            SpotifyService.parse_spotify_url("spotify:album:4aawyAB9vmqN3uQ7FjRGTy"),
            {"type": "album", "id": "4aawyAB9vmqN3uQ7FjRGTy"}
        )
        self.assertEqual(
            SpotifyService.parse_spotify_url("spotify:playlist:37i9dQZF1DXcBWIGoYBM5M"),
            {"type": "playlist", "id": "37i9dQZF1DXcBWIGoYBM5M"}
        )

    def test_spotify_web_urls(self):
        self.assertEqual(
            SpotifyService.parse_spotify_url("https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT"),
            {"type": "track", "id": "4cOdK2wGLETKBW3PvgPWqT"}
        )
        self.assertEqual(
            SpotifyService.parse_spotify_url("https://open.spotify.com/album/4aawyAB9vmqN3uQ7FjRGTy?si=abc123"),
            {"type": "album", "id": "4aawyAB9vmqN3uQ7FjRGTy"}
        )
        self.assertEqual(
            SpotifyService.parse_spotify_url("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"),
            {"type": "playlist", "id": "37i9dQZF1DXcBWIGoYBM5M"}
        )

    def test_spotify_localized_intl_urls(self):
        self.assertEqual(
            SpotifyService.parse_spotify_url("https://open.spotify.com/intl-de/track/4cOdK2wGLETKBW3PvgPWqT"),
            {"type": "track", "id": "4cOdK2wGLETKBW3PvgPWqT"}
        )
        self.assertEqual(
            SpotifyService.parse_spotify_url("https://open.spotify.com/intl-ja/playlist/37i9dQZF1DXcBWIGoYBM5M?si=foo"),
            {"type": "playlist", "id": "37i9dQZF1DXcBWIGoYBM5M"}
        )
        self.assertEqual(
            SpotifyService.parse_spotify_url("https://open.spotify.com/intl-en-GB/playlist/37i9dQZF1DXcBWIGoYBM5M"),
            {"type": "playlist", "id": "37i9dQZF1DXcBWIGoYBM5M"}
        )

    def test_spotify_extended_web_and_user_playlist_urls(self):
        self.assertEqual(
            SpotifyService.parse_spotify_url("https://spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=xyz"),
            {"type": "playlist", "id": "37i9dQZF1DXcBWIGoYBM5M"}
        )
        self.assertEqual(
            SpotifyService.parse_spotify_url("https://play.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"),
            {"type": "playlist", "id": "37i9dQZF1DXcBWIGoYBM5M"}
        )
        self.assertEqual(
            SpotifyService.parse_spotify_url("https://open.spotify.com/user/spotify/playlist/37i9dQZF1DXcBWIGoYBM5M"),
            {"type": "playlist", "id": "37i9dQZF1DXcBWIGoYBM5M"}
        )
        self.assertEqual(
            SpotifyService.parse_spotify_url("https://open.spotify.com/embed/playlist/37i9dQZF1DXcBWIGoYBM5M"),
            {"type": "playlist", "id": "37i9dQZF1DXcBWIGoYBM5M"}
        )
        self.assertEqual(
            SpotifyService.parse_spotify_url("spotify:user:spotify:playlist:37i9dQZF1DXcBWIGoYBM5M"),
            {"type": "playlist", "id": "37i9dQZF1DXcBWIGoYBM5M"}
        )

    def test_spotify_short_link_resolution(self):
        service = SpotifyService()
        mock_redirect_resp = MagicMock()
        mock_redirect_resp.url = "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=short"
        mock_redirect_resp.text = ""

        mock_html_resp = MagicMock()
        mock_html_resp.url = "https://spotify.link/abc123"
        mock_html_resp.text = '<meta property="og:url" content="https://open.spotify.com/playlist/5ABHKGoOzxkaa28ttQV9sE?si=12">'

        with patch.object(service.session, "get", side_effect=[mock_redirect_resp, mock_html_resp]):
            self.assertEqual(
                service._resolve_short_url("https://spotify.link/abc123"),
                "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=short"
            )
            resolved_html_url = service._resolve_short_url("spoti.fi/xyz999")
            self.assertEqual(
                resolved_html_url,
                "https://open.spotify.com/playlist/5ABHKGoOzxkaa28ttQV9sE"
            )
            self.assertEqual(
                SpotifyService.parse_spotify_url(resolved_html_url),
                {"type": "playlist", "id": "5ABHKGoOzxkaa28ttQV9sE"}
            )

    def test_invalid_or_unsupported_spotify_urls(self):
        # Artist pages are not supported directly by parse_spotify_url
        self.assertIsNone(SpotifyService.parse_spotify_url("https://open.spotify.com/artist/06HL4z0CvFAxyc27GXpf02"))
        self.assertIsNone(SpotifyService.parse_spotify_url("https://evilspotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"))
        self.assertIsNone(SpotifyService.parse_spotify_url("https://google.com"))
        self.assertIsNone(SpotifyService.parse_spotify_url(""))
        self.assertIsNone(SpotifyService.parse_spotify_url(None))

    def test_format_duration(self):
        self.assertEqual(SpotifyService.format_duration(0), "0:00")
        self.assertEqual(SpotifyService.format_duration(-100), "0:00")
        self.assertEqual(SpotifyService.format_duration(60000), "1:00")
        self.assertEqual(SpotifyService.format_duration(185000), "3:05")
        self.assertEqual(SpotifyService.format_duration(212000), "3:32")


class TestPlatformDetection(unittest.TestCase):
    """Tests for PlatformService.detect_platform."""

    def setUp(self):
        self.service = PlatformService()

    def test_detect_spotify(self):
        self.assertEqual(self.service.detect_platform("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"), "spotify")
        self.assertEqual(self.service.detect_platform("spotify:track:4cOdK2wGLETKBW3PvgPWqT"), "spotify")
        self.assertEqual(self.service.detect_platform("https://open.spotify.com/intl-es/album/123"), "spotify")
        self.assertEqual(self.service.detect_platform("https://spotify.link/abc123"), "spotify")
        self.assertEqual(self.service.detect_platform("https://spoti.fi/xyz"), "spotify")

    def test_detect_youtube(self):
        self.assertEqual(self.service.detect_platform("https://www.youtube.com/watch?v=dQw4w9WgXcQ"), "youtube")
        self.assertEqual(self.service.detect_platform("https://youtu.be/dQw4w9WgXcQ"), "youtube")
        self.assertEqual(self.service.detect_platform("https://www.youtube.com/playlist?list=PL1234567890"), "youtube")
        self.assertEqual(self.service.detect_platform("https://music.youtube.com/watch?v=dQw4w9WgXcQ"), "youtube")
        self.assertEqual(self.service.detect_platform("https://music.youtube.com/playlist?list=OLAK5uy_k123"), "youtube")

    def test_detect_apple_music(self):
        self.assertEqual(self.service.detect_platform("https://music.apple.com/us/album/nevermind/1440783617"), "apple_music")
        self.assertEqual(self.service.detect_platform("https://music.apple.com/gb/playlist/todays-hits/pl.123"), "apple_music")
        self.assertEqual(self.service.detect_platform("https://itunes.apple.com/us/album/foo/12345"), "apple_music")

    def test_detect_soundcloud(self):
        self.assertEqual(self.service.detect_platform("https://soundcloud.com/artist/track-name"), "soundcloud")
        self.assertEqual(self.service.detect_platform("https://soundcloud.com/artist/sets/album-name"), "soundcloud")

    def test_detect_unknown(self):
        self.assertEqual(self.service.detect_platform("https://vimeo.com/123456"), "unknown")
        self.assertEqual(self.service.detect_platform("https://example.com/music"), "unknown")
        self.assertEqual(self.service.detect_platform(""), "unknown")
        self.assertEqual(self.service.detect_platform(None), "unknown")


class TestCleanYouTubeTitle(unittest.TestCase):
    """Tests for PlatformService._clean_youtube_title."""

    def test_cleans_artist_dash_title_with_official_tags(self):
        title, artist = PlatformService._clean_youtube_title(
            "The Weeknd - Blinding Lights (Official Video)", "Default Artist"
        )
        self.assertEqual(title, "Blinding Lights")
        self.assertEqual(artist, "The Weeknd")

    def test_cleans_brackets_and_visualizer_tags(self):
        title, artist = PlatformService._clean_youtube_title(
            "Dua Lipa - Levitating [Official Lyric Video]", "Default Artist"
        )
        self.assertEqual(title, "Levitating")
        self.assertEqual(artist, "Dua Lipa")

    def test_cleans_audio_hd_tags(self):
        title, artist = PlatformService._clean_youtube_title(
            "Queen - Bohemian Rhapsody (Audio) (4K)", "Default Artist"
        )
        self.assertEqual(title, "Bohemian Rhapsody")
        self.assertEqual(artist, "Queen")

    def test_no_dash_separator_uses_default_artist(self):
        title, artist = PlatformService._clean_youtube_title(
            "Blinding Lights (Official Music Video)", "The Weeknd"
        )
        self.assertEqual(title, "Blinding Lights")
        self.assertEqual(artist, "The Weeknd")

    def test_empty_title_returns_unknown(self):
        title, artist = PlatformService._clean_youtube_title("", "Fallback Artist")
        self.assertEqual(title, "Unknown Title")
        self.assertEqual(artist, "Fallback Artist")


class TestParseIso8601Duration(unittest.TestCase):
    """Tests for PlatformService._parse_iso8601_duration."""

    def test_minutes_and_seconds(self):
        self.assertEqual(PlatformService._parse_iso8601_duration("PT3M45S"), 225)
        self.assertEqual(PlatformService._parse_iso8601_duration("PT0M30S"), 30)

    def test_seconds_only(self):
        self.assertEqual(PlatformService._parse_iso8601_duration("PT45S"), 45)

    def test_hours_minutes_seconds(self):
        self.assertEqual(PlatformService._parse_iso8601_duration("PT1H2M3S"), 3723)

    def test_minutes_only(self):
        self.assertEqual(PlatformService._parse_iso8601_duration("PT5M"), 300)

    def test_empty_or_invalid(self):
        self.assertEqual(PlatformService._parse_iso8601_duration(""), 0)
        self.assertEqual(PlatformService._parse_iso8601_duration("INVALID"), 0)
        self.assertEqual(PlatformService._parse_iso8601_duration(None), 0)


class TestFetchMetadataRouter(unittest.TestCase):
    """Tests for unified PlatformService.fetch_metadata router dispatching."""

    def setUp(self):
        self.service = PlatformService()

    def test_empty_url_raises_value_error(self):
        with self.assertRaises(ValueError):
            self.service.fetch_metadata("")
        with self.assertRaises(ValueError):
            self.service.fetch_metadata("   ")

    @patch.object(SpotifyService, "fetch_playlist_metadata")
    def test_routes_to_spotify(self, mock_fetch):
        mock_fetch.return_value = {
            "title": "Top Hits",
            "tracks": [{"title": "Song 1", "artist": "Artist 1"}]
        }
        url = "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
        result = self.service.fetch_metadata(url)

        self.assertEqual(result["platform"], "spotify")
        self.assertEqual(result["platform_name"], "Spotify")
        self.assertEqual(result["platform_badge"], "🟢 Spotify")
        self.assertEqual(result["tracks"][0]["platform"], "spotify")
        self.assertIsNone(result["tracks"][0]["direct_source_url"])

    @patch.object(PlatformService, "_fetch_youtube_metadata")
    def test_routes_to_youtube(self, mock_yt):
        mock_yt.return_value = {"platform": "youtube", "title": "YT Video", "tracks": []}
        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        result = self.service.fetch_metadata(url)
        mock_yt.assert_called_once_with(url)
        self.assertEqual(result["platform"], "youtube")

    @patch.object(PlatformService, "_fetch_apple_music_metadata")
    def test_routes_to_apple_music(self, mock_apple):
        mock_apple.return_value = {"platform": "apple_music", "title": "Album", "tracks": []}
        url = "https://music.apple.com/us/album/nevermind/1440783617"
        result = self.service.fetch_metadata(url)
        mock_apple.assert_called_once_with(url)
        self.assertEqual(result["platform"], "apple_music")

    @patch.object(PlatformService, "_fetch_soundcloud_metadata")
    def test_routes_to_soundcloud(self, mock_sc):
        mock_sc.return_value = {"platform": "soundcloud", "title": "SoundCloud Track", "tracks": []}
        url = "https://soundcloud.com/artist/track-name"
        result = self.service.fetch_metadata(url)
        mock_sc.assert_called_once_with(url)
        self.assertEqual(result["platform"], "soundcloud")

    @patch.object(PlatformService, "_fetch_youtube_metadata", side_effect=Exception("Failed"))
    def test_unsupported_link_raises_value_error(self, mock_yt):
        with self.assertRaises(ValueError) as ctx:
            self.service.fetch_metadata("https://unsupported-site.com/media/123")
        self.assertIn("Unsupported or invalid link", str(ctx.exception))


class TestPlatformScraperParsers(unittest.TestCase):
    """Tests for YouTube, Apple Music, and SoundCloud internal parsing logic with mocks."""

    def setUp(self):
        self.service = PlatformService()

    @patch("yt_dlp.YoutubeDL")
    def test_youtube_single_video_parsing(self, mock_ydl_cls):
        mock_ydl = MagicMock()
        mock_ydl.extract_info.return_value = {
            "title": "The Weeknd - Blinding Lights (Official Video)",
            "uploader": "The Weeknd",
            "duration": 200,
            "id": "4NRXx6U8ABQ",
            "webpage_url": "https://www.youtube.com/watch?v=4NRXx6U8ABQ",
            "thumbnails": [{"url": "https://img.youtube.com/vi/4NRXx6U8ABQ/hqdefault.jpg"}]
        }
        mock_ydl_cls.return_value.__enter__.return_value = mock_ydl

        res = self.service._fetch_youtube_metadata("https://www.youtube.com/watch?v=4NRXx6U8ABQ")
        self.assertEqual(res["platform"], "youtube")
        self.assertEqual(res["track_count"], 1)
        track = res["tracks"][0]
        self.assertEqual(track["title"], "Blinding Lights")
        self.assertEqual(track["artist"], "The Weeknd")
        self.assertEqual(track["duration_formatted"], "3:20")
        self.assertEqual(track["direct_source_url"], "https://www.youtube.com/watch?v=4NRXx6U8ABQ")

    @patch("yt_dlp.YoutubeDL")
    def test_youtube_playlist_parsing(self, mock_ydl_cls):
        mock_ydl = MagicMock()
        mock_ydl.extract_info.return_value = {
            "title": "My Favorite Playlist",
            "uploader": "Curator",
            "entries": [
                {
                    "title": "Dua Lipa - Levitating",
                    "uploader": "Dua Lipa",
                    "duration": 203,
                    "id": "TUVcZfQe-Kw",
                    "thumbnails": [{"url": "https://img.youtube.com/thumb1.jpg"}]
                },
                {
                    "title": "Queen - Radio Ga Ga",
                    "uploader": "Queen",
                    "duration": 344,
                    "id": "azdwsXLmrHE",
                    "thumbnails": [{"url": "https://img.youtube.com/thumb2.jpg"}]
                }
            ]
        }
        mock_ydl_cls.return_value.__enter__.return_value = mock_ydl

        res = self.service._fetch_youtube_metadata("https://www.youtube.com/playlist?list=PL123")
        self.assertEqual(res["track_count"], 2)
        self.assertEqual(res["tracks"][0]["title"], "Levitating")
        self.assertEqual(res["tracks"][1]["title"], "Radio Ga Ga")
        self.assertEqual(res["tracks"][1]["duration_formatted"], "5:44")

    def test_apple_music_json_ld_parsing(self):
        sample_html = """
        <!DOCTYPE html>
        <html>
        <head>
          <script type="application/ld+json">
          {
            "@type": "MusicAlbum",
            "name": "Nevermind",
            "byArtist": [{"name": "Nirvana"}],
            "tracks": [
              {
                "name": "Smells Like Teen Spirit",
                "duration": "PT5M01S",
                "audio": {
                  "thumbnailUrl": "https://apple.com/cover.jpg",
                  "contentUrl": "https://apple.com/preview.mp3"
                }
              }
            ]
          }
          </script>
        </head>
        </html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = sample_html

        with patch.object(self.service.session, "get", return_value=mock_resp):
            res = self.service._fetch_apple_music_metadata("https://music.apple.com/us/album/nevermind/1440783617")

            self.assertEqual(res["platform"], "apple_music")
            self.assertEqual(res["title"], "Nevermind")
            self.assertEqual(res["owner"], "Nirvana")
            self.assertEqual(res["track_count"], 1)
            track = res["tracks"][0]
            self.assertEqual(track["title"], "Smells Like Teen Spirit")
            self.assertEqual(track["duration_formatted"], "5:01")
            self.assertEqual(track["audio_preview"], "https://apple.com/preview.mp3")

    def test_apple_music_single_track_parsing(self):
        sample_html = """
        <!DOCTYPE html>
        <html>
        <head>
          <script type="application/ld+json">
          {
            "@type": "MusicComposition",
            "name": "Smells Like Teen Spirit",
            "timeRequired": "PT5M1S",
            "image": "https://apple.com/song_cover.jpg",
            "audio": {
              "@type": "MusicRecording",
              "byArtist": [{"name": "Nirvana"}],
              "inAlbum": {"name": "Nevermind"},
              "audio": {
                "contentUrl": "https://apple.com/preview_single.mp3"
              }
            }
          }
          </script>
        </head>
        </html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = sample_html

        with patch.object(self.service.session, "get", return_value=mock_resp):
            res = self.service._fetch_apple_music_metadata("https://music.apple.com/us/album/smells-like-teen-spirit/1440783617?i=1440783625")

            self.assertEqual(res["platform"], "apple_music")
            self.assertEqual(res["track_count"], 1)
            track = res["tracks"][0]
            self.assertEqual(track["title"], "Smells Like Teen Spirit")
            self.assertEqual(track["artist"], "Nirvana")
            self.assertEqual(track["album"], "Nevermind")
            self.assertEqual(track["duration_formatted"], "5:01")
            self.assertEqual(track["cover_url"], "https://apple.com/song_cover.jpg")

    def test_apple_music_playlist_parsing(self):
        sample_html = """
        <!DOCTYPE html>
        <html>
        <head>
          <script type="application/ld+json">
          {
            "@type": "MusicPlaylist",
            "name": "Today's Hits",
            "author": {"name": "Apple Music Hits"},
            "track": [
              {
                "@type": "MusicRecording",
                "name": "stupid song",
                "duration": "PT3M29S",
                "audio": {
                  "thumbnailUrl": "https://apple.com/thumb.jpg"
                }
              }
            ]
          }
          </script>
        </head>
        </html>
        """
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = sample_html

        with patch.object(self.service.session, "get", return_value=mock_resp):
            res = self.service._fetch_apple_music_metadata("https://music.apple.com/us/playlist/todays-hits/pl.123")

            self.assertEqual(res["platform"], "apple_music")
            self.assertEqual(res["title"], "Today's Hits")
            self.assertEqual(res["track_count"], 1)
            track = res["tracks"][0]
            self.assertEqual(track["title"], "stupid song")
            self.assertEqual(track["duration_formatted"], "3:29")
            self.assertEqual(track["cover_url"], "https://apple.com/thumb.jpg")

    def test_apple_music_tracklockup_expands_beyond_100(self):
        ld_tracks = [
            {"name": f"LD Track {i}", "duration": "PT3M00S", "audio": {"thumbnailUrl": "https://apple.com/c.jpg"}}
            for i in range(1, 101)
        ]
        lockup_items = [
            {
                "title": f"Lockup Track {i}",
                "artistName": f"Artist {i}",
                "duration": 185000,
                "previewUrl": f"https://apple.com/p{i}.m4a",
                "artwork": {"template": "https://apple.com/{w}x{h}.{f}"},
            }
            for i in range(1, 141)
        ]
        sample_html = f"""<!DOCTYPE html><html><head>
        <script type="application/ld+json">{json.dumps({"@type": "MusicPlaylist", "name": "Mega Apple List", "track": ld_tracks})}</script>
        <script id="serialized-server-data">{json.dumps({"data": {"itemKind": "trackLockup", "items": lockup_items}})}</script>
        </head></html>"""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.text = sample_html
        with patch.object(self.service.session, "get", return_value=mock_resp):
            res = self.service._fetch_apple_music_metadata("https://music.apple.com/us/playlist/mega/pl.123")
            self.assertEqual(res["track_count"], 140)
            self.assertEqual(len(res["tracks"]), 140)
            self.assertEqual(res["tracks"][100]["index"], 101)
            self.assertEqual(res["tracks"][139]["title"], "Lockup Track 140")
            self.assertEqual(res["tracks"][139]["artist"], "Artist 140")
            self.assertEqual(res["tracks"][139]["cover_url"], "https://apple.com/600x600.jpg")


class TestSpotifyOver100Pagination(unittest.TestCase):
    """Tests for Spotify playlist and album pagination past the 100-track embed limit."""

    def setUp(self):
        self.spotify = SpotifyService()

    @staticmethod
    def _make_embed_html(res_type: str, track_count: int, title: str = "Big Collection", token: str = "tok_anon_123") -> str:
        track_list = [
            {
                "uri": f"spotify:track:t{i}",
                "title": f"Song {i}",
                "subtitle": f"Artist {i}",
                "duration": 180000,
            }
            for i in range(1, track_count + 1)
        ]
        next_data = {
            "props": {
                "pageProps": {
                    "state": {
                        "settings": {"session": {"accessToken": token}},
                        "data": {
                            "entity": {
                                "title": title,
                                "authors": [{"name": "Curator"}],
                                "visualIdentity": {"image": [{"url": "https://i.scdn.co/cover_big.jpg"}]},
                                "trackList": track_list,
                            }
                        },
                    }
                }
            }
        }
        return f'<html><script id="__NEXT_DATA__">{json.dumps(next_data)}</script></html>'

    def test_playlist_over_100_fetches_all_235_tracks_and_dedups_boundary(self):
        embed_html = self._make_embed_html("playlist", 100, "Mega 235 Playlist")
        api_calls = []

        def fake_get(url, params=None, headers=None, **kwargs):
            resp = MagicMock()
            if "open.spotify.com/embed/playlist/" in url:
                resp.status_code = 200
                resp.text = embed_html
                return resp
            if "api.spotify.com/v1/playlists/" in url:
                offset = int((params or {}).get("offset", 0))
                api_calls.append(offset)
                resp.status_code = 200
                if offset == 100:
                    # Include Song 100 (duplicate across boundary) + Song 101..199 + one unavailable null track
                    items = [{"is_local": False, "track": {"id": "t100", "uri": "spotify:track:t100", "name": "Song 100", "duration_ms": 180000, "artists": [{"name": "Artist 100"}], "album": {"name": "Alb 100", "images": []}}}]
                    items.extend(
                        {"is_local": False, "track": {"id": f"t{i}", "uri": f"spotify:track:t{i}", "name": f"Song {i}", "duration_ms": 181000, "artists": [{"name": f"Artist {i}"}], "album": {"name": f"Alb {i}", "images": [{"url": f"https://i.scdn.co/{i}.jpg"}]}}}
                        for i in range(101, 200)
                    )
                    items.append({"is_local": False, "track": None})
                    resp.json.return_value = {"total": 235, "next": "https://api.spotify.com/next", "items": items}
                elif offset == 200:
                    items = [
                        {"is_local": False, "track": {"id": f"t{i}", "uri": f"spotify:track:t{i}", "name": f"Song {i}", "duration_ms": 182000, "artists": [{"name": f"Artist {i}"}], "album": {"name": f"Alb {i}", "images": []}}}
                        for i in range(200, 236)
                    ]
                    resp.json.return_value = {"total": 235, "next": None, "items": items}
                return resp
            raise AssertionError(f"Unexpected URL {url}")

        with patch.object(self.spotify.session, "get", side_effect=fake_get), \
             patch.object(self.spotify.session, "post", return_value=MagicMock(status_code=404)):
            res = self.spotify.fetch_playlist_metadata("https://open.spotify.com/playlist/43jxtwPh1S722jast7zfne")

        self.assertEqual(api_calls, [100, 200])
        self.assertEqual(res["total_tracks"], 235)
        self.assertEqual(len(res["tracks"]), 235)
        self.assertFalse(res.get("is_truncated", False))
        self.assertEqual(res["tracks"][0]["index"], 1)
        self.assertEqual(res["tracks"][100]["title"], "Song 101")
        self.assertEqual(res["tracks"][100]["index"], 101)
        self.assertEqual(res["tracks"][100]["album"], "Alb 101")
        self.assertEqual(res["tracks"][234]["title"], "Song 235")
        self.assertEqual(res["tracks"][234]["index"], 235)

    def test_album_over_100_paginates_all_135_tracks(self):
        embed_html = self._make_embed_html("album", 100, "Box Set 135")

        def fake_get(url, params=None, headers=None, **kwargs):
            resp = MagicMock()
            if "open.spotify.com/embed/album/" in url:
                resp.status_code = 200
                resp.text = embed_html
                return resp
            if "api.spotify.com/v1/albums/" in url:
                resp.status_code = 200
                items = [
                    {"id": f"t{i}", "uri": f"spotify:track:t{i}", "name": f"Song {i}", "duration_ms": 150000, "artists": [{"name": "Composer"}]}
                    for i in range(101, 136)
                ]
                resp.json.return_value = {"total": 135, "next": None, "items": items}
                return resp
            raise AssertionError(f"Unexpected URL {url}")

        with patch.object(self.spotify.session, "get", side_effect=fake_get), \
             patch.object(self.spotify.session, "post", return_value=MagicMock(status_code=404)):
            res = self.spotify.fetch_playlist_metadata("https://open.spotify.com/album/7abc123")

        self.assertEqual(res["total_tracks"], 135)
        self.assertEqual(len(res["tracks"]), 135)
        self.assertEqual(res["tracks"][134]["title"], "Song 135")
        self.assertEqual(res["tracks"][134]["album"], "Box Set 135")

    def test_under_100_skips_v1_api_and_restricted_editorial_keeps_100(self):
        small_html = self._make_embed_html("playlist", 45, "Short List")
        with patch.object(self.spotify.session, "get", return_value=MagicMock(status_code=200, text=small_html)) as mock_get:
            res_small = self.spotify.fetch_playlist_metadata("https://open.spotify.com/playlist/short123")
        self.assertEqual(mock_get.call_count, 1)
        self.assertEqual(res_small["total_tracks"], 45)

        ed_html = self._make_embed_html("playlist", 100, "Editorial 150")

        def fake_restricted(url, params=None, headers=None, **kwargs):
            if "open.spotify.com/embed/" in url:
                return MagicMock(status_code=200, text=ed_html)
            return MagicMock(status_code=404, text="{}")

        with patch.object(self.spotify.session, "get", side_effect=fake_restricted), \
             patch.object(self.spotify.session, "post", return_value=MagicMock(status_code=404)):
            res_ed = self.spotify.fetch_playlist_metadata("https://open.spotify.com/playlist/37i9dQZF1DX4o1oenSJRJd")
        self.assertEqual(res_ed["total_tracks"], 100)
        self.assertTrue(res_ed.get("is_truncated"))
        self.assertIn("100 tracks", res_ed.get("truncation_note", ""))

    def test_pathfinder_playlist_382_and_hash_refresh_and_album(self):
        embed_html = self._make_embed_html("playlist", 100, "Liked ones 382")
        fresh_hash = "b" * 64
        new_album_hash = "c" * 64
        bundle_js = f'"fetchPlaylist","query","{fresh_hash}" "queryAlbumTracks","query","{new_album_hash}"'
        page_html = '<script src="https://open.spotifycdn.com/cdn/build/web-player/web-player.1234abcd.js"></script>'

        def fake_get(url, **kwargs):
            if "open.spotify.com/embed/playlist/" in url:
                return MagicMock(status_code=200, text=embed_html)
            if "open.spotify.com/embed/album/" in url:
                return MagicMock(status_code=200, text=self._make_embed_html("album", 100, "Large Album 140"))
            if "open.spotify.com/playlist/" in url:
                return MagicMock(status_code=200, text=page_html)
            if "open.spotifycdn.com/cdn/build/web-player/" in url:
                return MagicMock(status_code=200, text=bundle_js)
            raise AssertionError(f"v1 GET should not run when Pathfinder succeeds: {url}")

        pf_offsets = []

        def fake_post(url, headers=None, json=None, **kwargs):
            op = (json or {}).get("operationName")
            q_hash = ((json or {}).get("extensions") or {}).get("persistedQuery", {}).get("sha256Hash")
            vars_dict = (json or {}).get("variables") or {}
            off = int(vars_dict.get("offset", 0))
            if op == "fetchPlaylist":
                if q_hash != fresh_hash:
                    return MagicMock(status_code=200, json=lambda: {"errors": [{"message": "PersistedQueryNotFound"}]})
                pf_offsets.append(off)
                end = min(off + 100, 382)
                items = [
                    {
                        "itemV2": {
                            "data": {
                                "__typename": "Track",
                                "name": f"Song {i}",
                                "uri": f"spotify:track:t{i}",
                                "trackDuration": {"totalMilliseconds": 180000},
                                "artists": {"items": [{"profile": {"name": f"Artist {i}"}}]},
                                "albumOfTrack": {"name": f"Album {i}", "coverArt": {"sources": [{"url": f"https://i.scdn.co/{i}.jpg"}]}},
                            }
                        }
                    }
                    for i in range(off + 1, end + 1)
                ]
                return MagicMock(status_code=200, json=lambda: {"data": {"playlistV2": {"content": {"totalCount": 382, "items": items}}}})
            if op == "queryAlbumTracks":
                items = [
                    {
                        "track": {
                            "name": f"Song {i}",
                            "uri": f"spotify:track:t{i}",
                            "duration": {"totalMilliseconds": 160000},
                            "artists": {"items": [{"profile": {"name": "Composer"}}]},
                        }
                    }
                    for i in range(101, 141)
                ]
                return MagicMock(status_code=200, json=lambda: {"data": {"albumUnion": {"tracksV2": {"totalCount": 140, "items": items}}}})
            raise AssertionError(f"Unexpected POST: {op}")

        with patch.object(self.spotify.session, "get", side_effect=fake_get), \
             patch.object(self.spotify.session, "post", side_effect=fake_post):
            res = self.spotify.fetch_playlist_metadata("https://open.spotify.com/playlist/0SUSZVMfI4APPr2nA10zBt")
            alb_res = self.spotify.fetch_playlist_metadata("https://open.spotify.com/album/7largealbum")

        self.assertEqual(pf_offsets, [100, 200, 300])
        self.assertEqual(res["total_tracks"], 382)
        self.assertEqual(len(res["tracks"]), 382)
        self.assertFalse(res.get("is_truncated", False))
        self.assertEqual(res["tracks"][381]["title"], "Song 382")
        self.assertEqual(res["tracks"][381]["album"], "Album 382")

        self.assertEqual(alb_res["total_tracks"], 140)
        self.assertEqual(alb_res["tracks"][139]["title"], "Song 140")

    def test_discover_split_artists_and_apple_shelf_single_track_fixes(self):
        from discover_service import DiscoverService

        self.assertEqual(
            DiscoverService._split_artists("Lil Nas X, Billy Ray Cyrus"),
            ["Lil Nas X", "Billy Ray Cyrus"],
        )
        self.assertEqual(
            DiscoverService._split_artists("Lil Nas X feat. Jack Harlow"),
            ["Lil Nas X", "Jack Harlow"],
        )

        # Apple Music: prefers overlapping trackLockup shelf over larger unrelated shelf & honors ?i= songId
        ps = PlatformService()
        album_jsonld = json.dumps({
            "@type": "MusicAlbum",
            "name": "Target Album",
            "byArtist": {"name": "Main Artist"},
            "track": [{"name": "Alpha"}, {"name": "Beta"}],
            "image": [{"url": "https://is1-ssl.mzstatic.com/{w}x{h}{c}.{f}"}],
        })
        server_data = json.dumps({
            "sections": [
                {
                    "itemKind": "trackLockup",
                    "items": [
                        {"title": f"Unrelated {i}", "id": f"9{i}", "duration": 120000}
                        for i in range(5)
                    ],
                },
                {
                    "itemKind": "trackLockup",
                    "items": [
                        {"title": "Alpha", "id": "111", "duration": 180000, "artistName": "Main Artist"},
                        {"title": "Beta", "id": "222", "duration": 195000, "artistName": "Main Artist"},
                        {"title": "Gamma", "id": "333", "duration": 210000, "artistName": "Main Artist"},
                    ],
                },
            ]
        })
        album_html = (
            f'<script type="application/ld+json">{album_jsonld}</script>'
            f'<script>{server_data}</script>'
        )
        with patch.object(ps.session, "get", return_value=MagicMock(status_code=200, text=album_html)):
            res_single_param = ps._fetch_apple_music_metadata(
                "https://music.apple.com/us/album/target-album/123?i=222"
            )
        self.assertEqual(res_single_param["track_count"], 1)
        self.assertEqual(res_single_param["tracks"][0]["title"], "Beta")
        self.assertEqual(res_single_param["cover_url"], "https://is1-ssl.mzstatic.com/600x600bb.jpg")

        # Single-track MusicRecording reads inAlbum + resolves list artwork template
        single_jsonld = json.dumps({
            "@graph": [
                {
                    "@type": "MusicRecording",
                    "name": "Solo Hit",
                    "byArtist": {"name": "Star Artist"},
                    "inAlbum": {"name": "Starboy"},
                    "duration": "PT3M10S",
                    "image": [{"template": "https://cdn.example/{w}x{h}.{f}"}],
                    "audio": {"contentUrl": "https://cdn.example/prev.m4a"},
                }
            ]
        })
        single_html = f'<script type="application/ld+json">{single_jsonld}</script>'
        with patch.object(ps.session, "get", return_value=MagicMock(status_code=200, text=single_html)):
            single_res = ps._fetch_apple_music_metadata("https://music.apple.com/us/song/solo-hit/456")
        self.assertEqual(single_res["tracks"][0]["album"], "Starboy")
        self.assertEqual(single_res["tracks"][0]["cover_url"], "https://cdn.example/600x600.jpg")


if __name__ == "__main__":
    unittest.main()
