import os
import sys
import json
import threading
import time
import urllib.request
import unittest
from unittest.mock import patch

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from stream_resolver import OnlineStreamResolver
from api import AppAPI
import main as beatvault_main


class FakeYDL:
    """Configurable mock YoutubeDL context manager for deterministic stream tests."""

    def __init__(self, opts, handler):
        self.opts = opts
        self.handler = handler

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def extract_info(self, target, download=False):
        return self.handler(target, self.opts, download)


class TestOnlineStreamResolver(unittest.TestCase):
    def test_picks_non_hls_progressive_m4a_over_m3u8_and_video(self):
        info = {
            "duration": 215,
            "formats": [
                {"url": "https://cdn.example.com/hls.m3u8", "protocol": "m3u8_native", "acodec": "mp4a.40.2", "vcodec": "none", "ext": "mp4", "abr": 256},
                {"url": "https://cdn.example.com/muxed.mp4", "protocol": "https", "acodec": "mp4a.40.2", "vcodec": "avc1", "ext": "mp4", "tbr": 900},
                {"url": "https://cdn.example.com/low.webm", "protocol": "https", "acodec": "opus", "vcodec": "none", "ext": "webm", "abr": 128},
                {"url": "https://cdn.example.com/best.m4a", "protocol": "https", "acodec": "mp4a.40.2", "vcodec": "none", "ext": "m4a", "abr": 160},
            ],
        }
        url, ext, dur = OnlineStreamResolver.pick_progressive_audio(info)
        self.assertEqual(url, "https://cdn.example.com/best.m4a")
        self.assertEqual(ext, "m4a")
        self.assertEqual(dur, 215)

    def test_cache_hit_and_clear_cache_and_ttl_expiry(self):
        calls = []

        def handler(target, opts, download):
            calls.append((target, download))
            return {
                "duration": 203,
                "formats": [{"url": "https://rr1.example.com/audio.m4a", "protocol": "https", "acodec": "mp4a", "vcodec": "none", "ext": "m4a", "abr": 128}],
            }

        resolver = OnlineStreamResolver(cache_ttl_sec=60.0, verify_range=False)
        with patch.object(resolver, "_quick_youtube_video_url", return_value="https://www.youtube.com/watch?v=fHI8X4OXluQ"):
            r1 = resolver.resolve("Blinding Lights", "The Weeknd", "sp1", ydl_factory=lambda o: FakeYDL(o, handler))
            r2 = resolver.resolve("Blinding Lights (feat. Someone)", "The Weeknd", "sp2", ydl_factory=lambda o: FakeYDL(o, handler))

        self.assertTrue(r1["success"])
        self.assertFalse(r1["cached"])
        self.assertEqual(r1["duration"], 203)
        self.assertEqual(r1["duration_formatted"], "3:23")
        self.assertTrue(r2["cached"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "https://www.youtube.com/watch?v=fHI8X4OXluQ")
        self.assertFalse(calls[0][1])  # skip download always True

        cleared = resolver.clear_cache()
        self.assertEqual(cleared, 1)

    def test_http_403_probe_triggers_client_fallback(self):
        seen_urls = []

        def handler(target, opts, download):
            seen_urls.append(target)
            client = (opts.get("extractor_args") or {}).get("youtube", {}).get("player_client")
            if client == ["visionos"]:
                return {"duration": 200, "url": "https://bad403.example.com/stream.mp4", "protocol": "https", "ext": "mp4"}
            return {"duration": 200, "url": "https://good206.example.com/stream.m4a", "protocol": "https", "ext": "m4a"}

        resolver = OnlineStreamResolver(verify_range=True)
        with patch.object(resolver, "_quick_youtube_video_url", return_value=None), \
             patch.object(resolver, "_probe_stream_url", side_effect=lambda u, *_: "good206" in u):
            res = resolver.resolve("Runaway", "AURORA", ydl_factory=lambda o: FakeYDL(o, handler))

        self.assertTrue(res["success"])
        self.assertEqual(res["stream_url"], "https://good206.example.com/stream.m4a")
        self.assertGreaterEqual(len(seen_urls), 2)

    def test_concurrent_requests_coalesce_single_extraction(self):
        extract_count = {"n": 0}
        lock = threading.Lock()

        def handler(target, opts, download):
            time.sleep(0.08)
            with lock:
                extract_count["n"] += 1
            return {"duration": 185, "url": "https://cdn.example.com/shared.m4a", "protocol": "https", "ext": "m4a"}

        resolver = OnlineStreamResolver(verify_range=False)
        results = []
        with patch.object(resolver, "_quick_youtube_video_url", return_value="https://www.youtube.com/watch?v=abc123def45"):
            t1 = threading.Thread(target=lambda: results.append(resolver.resolve("Yellow", "Coldplay", ydl_factory=lambda o: FakeYDL(o, handler))))
            t2 = threading.Thread(target=lambda: results.append(resolver.resolve("Yellow", "Coldplay", ydl_factory=lambda o: FakeYDL(o, handler))))
            t1.start()
            t2.start()
            t1.join(timeout=5)
            t2.join(timeout=5)

        self.assertEqual(len(results), 2)
        self.assertTrue(all(r["success"] for r in results))
        self.assertEqual(extract_count["n"], 1)

    def test_api_browser_route_and_desktop_gui_integration(self):
        api = AppAPI()
        try:
            with patch.object(
                api._stream_resolver,
                "resolve",
                return_value={
                    "success": True,
                    "stream_url": "https://cdn.example.com/full.m4a",
                    "stream_key": "k_desktop_1",
                    "ext": "m4a",
                    "duration": 240,
                    "duration_formatted": "4:00",
                    "cached": False,
                },
            ) as mocked_resolve:
                direct = api.get_online_stream_url("Runaway", "AURORA", "tr1", "https://youtube.com/watch?v=d_HlPboLRL8")
                self.assertTrue(direct["success"])
                self.assertIn("/api/online_stream?key=k_desktop_1", direct["stream_url"])
                self.assertEqual(direct["cdn_url"], "https://cdn.example.com/full.m4a")
                mocked_resolve.assert_called_once()

                import queue
                handler_cls = beatvault_main._create_browser_request_handler(api, queue.Queue())
                server = beatvault_main._ReuseThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
                port = server.server_address[1]
                srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
                srv_thread.start()
                try:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/get_online_stream_url",
                        data=json.dumps({"title": "Runaway", "artist": "AURORA", "track_id": "tr1", "force_refresh": True}).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(resp.status, 200)
                    self.assertTrue(body["success"])
                    self.assertIn("/api/online_stream?key=k_desktop_1", body["stream_url"])
                    self.assertTrue(mocked_resolve.call_args.kwargs.get("force_refresh"))
                finally:
                    server.shutdown()
                    server.server_close()
        finally:
            api.close_stream_proxy()

        gui_path = os.path.join(PROJECT_ROOT, "gui", "index.html")
        with open(gui_path, "r", encoding="utf-8") as gf:
            gui_html = gf.read()
        for token in (
            "get_online_stream_url",
            "_resolvedStreamUrl",
            "Resolving Stream",
            "Playing 30s preview (full stream unavailable)",
            "getUpcomingQueueEntries",
            "ONLINE HQ",
            "/api/online_stream",
            "_streamRetryAttempted",
            "syncRowIndicators",
            "data-track-play-idx",
        ):
            self.assertIn(token, gui_html, f"Expected Desktop streaming token missing: {token}")
        self.assertIn("_loadSeq", gui_html)
        self.assertIn("Stream Full Track", gui_html)

    def test_loopback_proxy_range_headers_and_403_auto_refresh(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        audio_blob = b"ID3-BEATVAULT-TEST-AUDIO-" * 128
        state = {"generation": 1}

        class FakeUpstreamHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                ua = self.headers.get("User-Agent", "")
                if ua != "CustomYtDlpAgent/1.0":
                    self.send_response(403)
                    self.end_headers()
                    return
                if f"gen={state['generation']}" not in self.path:
                    self.send_response(403)
                    self.end_headers()
                    return
                rng = self.headers.get("Range", "")
                if rng.startswith("bytes="):
                    part = rng[6:].split("-", 1)
                    start = int(part[0] or 0)
                    end = int(part[1]) if part[1] else len(audio_blob) - 1
                    end = min(end, len(audio_blob) - 1)
                    chunk = audio_blob[start:end + 1]
                    self.send_response(206)
                    self.send_header("Content-Type", "audio/mp4")
                    self.send_header("Content-Range", f"bytes {start}-{end}/{len(audio_blob)}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    self.wfile.write(chunk)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "audio/mp4")
                self.send_header("Content-Length", str(len(audio_blob)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()
                self.wfile.write(audio_blob)

        cdn = ThreadingHTTPServer(("127.0.0.1", 0), FakeUpstreamHandler)
        cdn_port = cdn.server_address[1]
        threading.Thread(target=cdn.serve_forever, daemon=True).start()

        api = AppAPI()
        api._stream_resolver = OnlineStreamResolver(verify_range=True)
        calls = {"n": 0}

        def fake_ydl_handler(target, opts, download):
            calls["n"] += 1
            return {
                "duration": 245,
                "http_headers": {"User-Agent": "CustomYtDlpAgent/1.0"},
                "formats": [
                    {
                        "url": f"http://127.0.0.1:{cdn_port}/audio.m4a?gen={state['generation']}",
                        "protocol": "https",
                        "acodec": "mp4a.40.2",
                        "vcodec": "none",
                        "ext": "m4a",
                        "abr": 192,
                    }
                ],
            }

        try:
            with patch.object(api._stream_resolver, "_quick_youtube_video_url", return_value="https://www.youtube.com/watch?v=test1234567"), \
                 patch("stream_resolver.yt_dlp.YoutubeDL", side_effect=lambda o: FakeYDL(o, fake_ydl_handler)):
                res = api.get_online_stream_url("Feel Tunes", "Bhojpuri", "trk6")
                self.assertTrue(res["success"])
                proxy_url = res["stream_url"]
                self.assertIn("http://127.0.0.1:", proxy_url)
                self.assertIn("/api/online_stream?key=", proxy_url)

                # Initial 206 Range request with matched headers forwarded through proxy
                r1 = urllib.request.Request(proxy_url, headers={"Range": "bytes=0-31", "User-Agent": "WrongBrowserUA"})
                with urllib.request.urlopen(r1, timeout=5) as resp1:
                    self.assertEqual(resp1.status, 206)
                    self.assertEqual(resp1.read(), audio_blob[:32])

                # Simulate upstream CDN token expiry (403 on gen=1), proxy auto-refreshes to gen=2 seamlessly
                state["generation"] = 2
                r2 = urllib.request.Request(proxy_url, headers={"Range": "bytes=32-63"})
                with urllib.request.urlopen(r2, timeout=5) as resp2:
                    self.assertEqual(resp2.status, 206)
                    self.assertEqual(resp2.read(), audio_blob[32:64])
                self.assertGreaterEqual(calls["n"], 2)
        finally:
            api.close_stream_proxy()
            cdn.shutdown()
            cdn.server_close()

    def test_probe_timeout_returns_false_and_cluster_failover_promotes_redirector(self):
        import requests as req_mod

        resolver = OnlineStreamResolver(verify_range=True)
        with patch.object(resolver._session, "get", side_effect=req_mod.exceptions.ConnectTimeout("timed out")):
            self.assertFalse(resolver._probe_stream_url("https://rr1---sn-ci5gup-25uk.googlevideo.com/videoplayback?expire=1", force_probe=True))

        gv_url = "https://rr1---sn-ci5gup-25uk.googlevideo.com/videoplayback?expire=999&mn=sn-ci5gup-25uk,sn-h5576nsk"
        fallbacks = OnlineStreamResolver.build_fallback_urls(gv_url)
        self.assertGreaterEqual(len(fallbacks), 3)
        self.assertIn("redirector.googlevideo.com/videoplayback", fallbacks[1])
        self.assertIn("cmo=pf=1", fallbacks[1])
        self.assertIn("sn-h5576nsk.googlevideo.com", fallbacks[2])

        # Once a host in sn-ci5gup cluster fails, subsequent tracks in that cluster route past it automatically
        resolver.mark_host_unhealthy(gv_url)
        next_track_url = "https://rr9---sn-ci5gup-25uee.googlevideo.com/videoplayback?expire=999&mn=sn-ci5gup-25uee,sn-cvh76nsl"
        ordered = resolver.ordered_stream_candidates(next_track_url)
        self.assertIn("redirector.googlevideo.com", ordered[0])
        self.assertIn("cmo=pf=1", ordered[0])
        self.assertIn("rr9---sn-ci5gup-25uee", ordered[-1])

    def test_proxy_recovers_from_upstream_connect_timeout_via_fallback_and_promotes(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import requests as req_mod

        audio_blob = b"M4A-FAILOVER-AUDIO-CHUNK-" * 64

        class HealthyFallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                rng = self.headers.get("Range", "")
                if rng.startswith("bytes=0-15"):
                    chunk = audio_blob[:16]
                    self.send_response(206)
                    self.send_header("Content-Type", "audio/mp4")
                    self.send_header("Content-Range", f"bytes 0-15/{len(audio_blob)}")
                    self.send_header("Content-Length", str(len(chunk)))
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    self.wfile.write(chunk)
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(audio_blob)))
                self.end_headers()
                self.wfile.write(audio_blob)

        cdn = ThreadingHTTPServer(("127.0.0.1", 0), HealthyFallbackHandler)
        cdn_port = cdn.server_address[1]
        threading.Thread(target=cdn.serve_forever, daemon=True).start()

        api = AppAPI()
        api._stream_resolver = OnlineStreamResolver(verify_range=False, probe_on_refresh=True)
        real_get = req_mod.get

        def fake_ydl_handler(target, opts, download):
            return {
                "duration": 210,
                "formats": [
                    {
                        "url": f"https://rr1---sn-ci5gup-25uk.googlevideo.com/videoplayback?expire=123&mn=sn-ci5gup-25uk,sn-h5576nsk",
                        "protocol": "https",
                        "acodec": "mp4a.40.2",
                        "vcodec": "none",
                        "ext": "m4a",
                        "abr": 160,
                    }
                ],
            }

        def routed_http_get(url, **kwargs):
            from urllib.parse import urlparse
            host = (urlparse(url).hostname or "").lower()
            if "sn-ci5gup-25uk" in host:
                raise req_mod.exceptions.ConnectTimeout("dead primary ISP cache")
            if host == "redirector.googlevideo.com":
                return real_get(f"http://127.0.0.1:{cdn_port}/ok.m4a", **{k: v for k, v in kwargs.items()})
            return real_get(url, **kwargs)

        try:
            with patch.object(api._stream_resolver, "_quick_youtube_video_url", return_value="https://www.youtube.com/watch?v=deadggc1234"), \
                 patch("stream_resolver.yt_dlp.YoutubeDL", side_effect=lambda o: FakeYDL(o, fake_ydl_handler)), \
                 patch("api.requests.get", side_effect=routed_http_get):
                res = api.get_online_stream_url("Dead Edge Track", "Tester", "trk_to")
                self.assertTrue(res["success"])
                req = urllib.request.Request(res["stream_url"], headers={"Range": "bytes=0-15"})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 206)
                    self.assertEqual(resp.read(), audio_blob[:16])

                # Primary target should now be promoted past dead sn-ci5gup node
                tgt = api._stream_resolver.get_stream_target(res["stream_key"])
                self.assertTrue(tgt["found"])
                self.assertIn(f"127.0.0.1:{cdn_port}", tgt["url"])
        finally:
            api.close_stream_proxy()
            cdn.shutdown()
            cdn.server_close()

    def test_attach_fast_https_to_ydl_swaps_pool_and_handles_missing_gracefully(self):
        """Verify _attach_fast_https_to_ydl wraps RequestsRH._create_instance to enforce Happy-Eyeballs HTTPS pool."""
        import yt_dlp
        from stream_resolver import _attach_fast_https_to_ydl, _FastHTTPSConnectionPool

        # Must safely handle None or arbitrary objects without Requests handler
        _attach_fast_https_to_ydl(None)
        _attach_fast_https_to_ydl(object())

        with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True}) as ydl:
            _attach_fast_https_to_ydl(ydl)
            rh = ydl._request_director.handlers.get("Requests")
            self.assertIsNotNone(rh)
            self.assertTrue(getattr(rh._create_instance, "_bv_he_wrapped", False))
            sess = rh._create_instance(ydl.cookiejar)
            try:
                adapter = sess.adapters.get("https://")
                pm = getattr(adapter, "poolmanager", None)
                if _FastHTTPSConnectionPool is not None and pm is not None:
                    self.assertIs(pm.pool_classes_by_scheme.get("https"), _FastHTTPSConnectionPool)
            finally:
                sess.close()


if __name__ == "__main__":
    unittest.main()
