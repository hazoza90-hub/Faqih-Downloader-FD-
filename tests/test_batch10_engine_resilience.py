"""
Batch 10 Phase 1 Tests: Engine Resilience
1. HTTP 429 & 503 + Retry-After (numeric & HTTP-date) + Per-Host AIMD Cooldown (http.client & urllib paths)
2. Long Internet Outage > 30s Simulation + .sd_parts Resume + Dead Server Separation + HTTP 404/410 Fail-Fast + Cancel
3. HTML / Cloudflare Challenge Rejection in Prober & ChunkWorker (with explicit .html allowed)
"""
import datetime
import email.utils
import hashlib
import http.server
import io
import os
import socketserver
import tempfile
import threading
import time
import unittest
import urllib.error
from unittest.mock import patch

from faqih_downloader.core.chunk import DownloadChunk
from faqih_downloader.core.engine import TurboDownloadEngine
from faqih_downloader.core.engine_parts import (
    GLOBAL_HOST_THROTTLE,
    HostThrottleRegistry,
    HtmlProtectionError,
    PermanentHttpError,
    PrematureEOFError,
    is_transient_network_error,
    parse_retry_after,
    validate_response_not_html,
)


class _QuietThreadingHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class _FakeUrllibResp:
    def __init__(self, data: bytes, code: int = 206, headers=None):
        self._buf = io.BytesIO(data)
        self._code = code
        self.headers = headers or {"Content-Type": "application/octet-stream"}

    def getcode(self):
        return self._code

    def read(self, amt=-1):
        return self._buf.read(amt)

    def close(self):
        pass


class TestBatch10HostThrottleAnd429_503(unittest.TestCase):
    """Test 1: Retry-After parsing, per-host AIMD cooldown, recovery ramp-up, and 429/503 resilience."""

    def tearDown(self):
        GLOBAL_HOST_THROTTLE.clear()

    def test_parse_retry_after_numeric_and_http_date(self):
        self.assertEqual(parse_retry_after("30"), 30.0)
        self.assertEqual(parse_retry_after("1"), 5.0)
        self.assertEqual(parse_retry_after("500"), 120.0)
        self.assertEqual(parse_retry_after(None, default_sec=25.0), 25.0)
        self.assertEqual(parse_retry_after("not-a-date", default_sec=25.0), 25.0)

        future_dt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=20)
        http_date = email.utils.format_datetime(future_dt, usegmt=True)
        parsed = parse_retry_after(http_date, default_sec=25.0, min_sec=5.0, max_sec=120.0)
        self.assertGreaterEqual(parsed, 15.0)
        self.assertLessEqual(parsed, 22.0)

    def test_aimd_step_down_and_clean_recovery_ramp_up(self):
        reg = HostThrottleRegistry()
        cd, eff = reg.record_rate_limit("archive.org", requested_max=8, retry_after_header="0.02", default_cooldown=0.02)
        self.assertAlmostEqual(cd, 0.02, places=2)
        self.assertEqual(eff, 4)  # multiplicative decrease: 8 -> 4

        time.sleep(0.03)
        _, eff2 = reg.record_rate_limit("https://archive.org/download/x.zip", requested_max=8, retry_after_header="0.02", default_cooldown=0.02)
        self.assertEqual(eff2, 2)  # 4 -> 2 (floored at min(2, 8) = 2)

        # Verify 6 -> 3 -> 2 sequence after cooldown expiries
        _, eff6 = reg.record_rate_limit("six.org", requested_max=6, retry_after_header="0.02", default_cooldown=0.02)
        self.assertEqual(eff6, 3)
        time.sleep(0.03)
        _, eff6_2 = reg.record_rate_limit("six.org", requested_max=6, retry_after_header="0.02", default_cooldown=0.02)
        self.assertEqual(eff6_2, 2)

        _, single_eff = reg.record_rate_limit("single.org", requested_max=1, retry_after_header="0.02", default_cooldown=0.02)
        self.assertEqual(single_eff, 1)

        time.sleep(0.05)
        # Insufficient bytes -> no step-up yet
        self.assertEqual(reg.record_clean_progress("archive.org", 1024, 8, recovery_window_sec=0.03, recovery_bytes=100_000), 2)
        # Sustained clean window + bytes -> +1 step-up
        self.assertEqual(reg.record_clean_progress("archive.org", 100_000, 8, recovery_window_sec=0.03, recovery_bytes=100_000), 3)

    def test_concurrent_429_wave_coalesces_single_step_down_and_multiplicative_decrease(self):
        reg = HostThrottleRegistry()
        barrier = threading.Barrier(8)
        results = []
        r_lock = threading.Lock()

        def _hit():
            barrier.wait(timeout=2.0)
            _, lim = reg.record_rate_limit("archive.org", requested_max=32, retry_after_header="0.08", default_cooldown=0.08)
            with r_lock:
                results.append(lim)

        threads = [threading.Thread(target=_hit) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=3.0)

        # Concurrent 429 wave inside one active cooldown window must step down only once: 32 -> 16
        self.assertEqual(results, [16] * 8)
        self.assertEqual(reg.effective_limit("archive.org", 32), 16)

        # After cooldown expires, subsequent rate limits step down 16 -> 8 -> 4 -> 2
        for expected in (8, 4, 2):
            time.sleep(0.1)
            _, lim = reg.record_rate_limit("archive.org", requested_max=32, retry_after_header="0.03", default_cooldown=0.03)
            self.assertEqual(lim, expected)

    def test_resume_honors_effective_max_connections(self):
        reg = HostThrottleRegistry()
        reg.record_rate_limit("archive.org", requested_max=6, retry_after_header="0.01", default_cooldown=0.01)
        self.assertEqual(reg.effective_limit("archive.org", 6), 3)

        with tempfile.TemporaryDirectory() as td:
            eng = TurboDownloadEngine(
                url="https://archive.org/download/res.bin",
                destination_path=os.path.join(td, "res.bin"),
                max_connections=6,
                throttle_registry=reg,
            )
            eng.is_running = True
            eng.is_paused = True
            eng._pause_event.set()
            eng.chunks = [
                DownloadChunk(i, i * 100, (i + 1) * 100 - 1, status="pending", part_filepath=os.path.join(td, f"p{i}"))
                for i in range(6)
            ]
            spawned = []
            with patch.object(eng, "_spawn_worker", side_effect=lambda c: spawned.append(c.chunk_id)):
                eng.resume()

            self.assertEqual(len(spawned), 3)
            self.assertEqual(sum(1 for c in eng.chunks if c.status == "active"), 3)
            self.assertEqual(sum(1 for c in eng.chunks if c.status == "pending"), 3)

    def test_429_503_cooldown_shared_across_engines_and_recovers(self):
        payload = os.urandom(512 * 1024)
        expected_sha = hashlib.sha256(payload).hexdigest()
        state = {"probe_hits": 0, "get_hits": 0, "lock": threading.Lock()}

        class RateLimitHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                with state["lock"]:
                    state["probe_hits"] += 1
                    hit = state["probe_hits"]
                if hit == 1:
                    self.send_response(429)
                    self.send_header("Retry-After", "0.1")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

            def do_GET(self):
                with state["lock"]:
                    state["get_hits"] += 1
                    ghit = state["get_hits"]
                if ghit == 1:
                    future_dt = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=1)
                    self.send_response(503)
                    self.send_header("Retry-After", email.utils.format_datetime(future_dt, usegmt=True))
                    self.end_headers()
                    return
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    s_s, e_s = rng[6:].split("-")
                    s, e = int(s_s or 0), int(e_s or (len(payload) - 1))
                    e = min(e, len(payload) - 1)
                    part = payload[s:e + 1]
                    self.send_response(206)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Range", f"bytes {s}-{e}/{len(payload)}")
                    self.send_header("Content-Length", str(len(part)))
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    self.wfile.write(part)
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(payload)))
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    self.wfile.write(payload)

        srv = _QuietThreadingHTTPServer(("127.0.0.1", 0), RateLimitHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        reg = HostThrottleRegistry()
        try:
            with tempfile.TemporaryDirectory() as td:
                dest1 = os.path.join(td, "archive_item.bin")
                dest2 = os.path.join(td, "archive_peer.bin")
                done1 = threading.Event()
                errs1 = []

                eng1 = TurboDownloadEngine(
                    url=f"http://127.0.0.1:{srv.server_address[1]}/archive_item.bin",
                    destination_path=dest1,
                    max_connections=6,
                    min_split_threshold=64 * 1024,
                    throttle_registry=reg,
                    rate_limit_cooldown_sec=0.1,
                    on_complete=lambda *a: done1.set(),
                    on_error=lambda e: (errs1.append(e), done1.set()),
                )
                eng2 = TurboDownloadEngine(
                    url=f"http://127.0.0.1:{srv.server_address[1]}/archive_peer.bin",
                    destination_path=dest2,
                    max_connections=6,
                    throttle_registry=reg,
                    rate_limit_cooldown_sec=0.1,
                )

                eng1.start()
                self.assertTrue(done1.wait(timeout=15.0), f"Timed out waiting for 429/503 recovery; errors={errs1}")
                self.assertEqual(errs1, [])
                with open(dest1, "rb") as f:
                    self.assertEqual(hashlib.sha256(f.read()).hexdigest(), expected_sha)

                # Shared host registry lowered effective connections across both engines
                self.assertLess(eng1.effective_max_connections, 6)
                self.assertEqual(eng2.effective_max_connections, eng1.effective_max_connections)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_urllib_mocked_path_handles_429_retry_after(self):
        payload = b"ABCD" * 4096
        reg = HostThrottleRegistry()
        with tempfile.TemporaryDirectory() as td:
            dest = os.path.join(td, "mocked_429.bin")
            eng = TurboDownloadEngine(
                url="https://archive.org/download/mocked_429.bin",
                destination_path=dest,
                max_connections=4,
                throttle_registry=reg,
                rate_limit_cooldown_sec=0.05,
            )
            eng.total_size = len(payload)
            eng.supports_ranges = True
            eng.is_running = True
            chunk = DownloadChunk(0, 0, len(payload) - 1, part_filepath=os.path.join(td, "p0"))
            calls = {"n": 0}

            def fake_urlopen(req, timeout=15, context=None):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise urllib.error.HTTPError(
                        req.full_url, 429, "Too Many Requests", {"Retry-After": "0.05"}, io.BytesIO(b"slow down")
                    )
                return _FakeUrllibResp(payload, code=206)

            with patch("urllib.request.urlopen", side_effect=fake_urlopen):
                eng._chunk_worker(chunk)

            self.assertEqual(chunk.status, "completed")
            self.assertEqual(calls["n"], 2)
            self.assertEqual(eng.effective_max_connections, 2)
            with open(chunk.part_filepath, "rb") as f:
                self.assertEqual(f.read(), payload)


class TestBatch10NetworkOutageAndPermanentErrors(unittest.TestCase):
    """Test 2: Long internet outage (>30s logical), .sd_parts resume, 404/410 fail-fast, cancel, dead-server separation."""

    def tearDown(self):
        GLOBAL_HOST_THROTTLE.clear()

    def test_long_outage_waits_for_network_and_resumes_from_sd_parts(self):
        payload = os.urandom(384 * 1024)
        expected_sha = hashlib.sha256(payload).hexdigest()
        net = {"online": True, "probe_calls": 0, "saw_waiting": False, "lock": threading.Lock()}
        req_count = {"n": 0}

        class OutageHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

            def do_GET(self):
                with net["lock"]:
                    req_count["n"] += 1
                    online = net["online"]
                if not online:
                    # Simulate abrupt socket reset during internet outage
                    self.connection.close()
                    return
                rng = self.headers.get("Range")
                s, e = (0, len(payload) - 1)
                if rng and rng.startswith("bytes="):
                    s_s, e_s = rng[6:].split("-")
                    s, e = int(s_s or 0), min(int(e_s or (len(payload) - 1)), len(payload) - 1)
                data = payload[s:e + 1]
                self.send_response(206 if rng else 200)
                self.send_header("Content-Type", "application/octet-stream")
                if rng:
                    self.send_header("Content-Range", f"bytes {s}-{e}/{len(payload)}")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

                # Trigger an outage mid-transfer on the very first chunk segment after writing 64KB
                if req_count["n"] == 1 and len(data) > 65536:
                    self.wfile.write(data[:65536])
                    self.wfile.flush()
                    with net["lock"]:
                        net["online"] = False
                    self.close_connection = True
                    return
                self.wfile.write(data)

        srv = _QuietThreadingHTTPServer(("127.0.0.1", 0), OutageHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def fake_probe():
            with net["lock"]:
                net["probe_calls"] += 1
                if net["probe_calls"] >= 6:
                    # Simulate > 30s outage (6 x 5s/12s polls) ending cleanly
                    net["online"] = True
                    return True
                return net["online"]

        try:
            with tempfile.TemporaryDirectory() as td:
                dest = os.path.join(td, "outage_resume.bin")
                done = threading.Event()
                errs = []
                logs = []
                progress_events = []

                eng = TurboDownloadEngine(
                    url=f"http://127.0.0.1:{srv.server_address[1]}/outage_resume.bin",
                    destination_path=dest,
                    max_connections=2,
                    min_split_threshold=128 * 1024,
                    throttle_registry=HostThrottleRegistry(),
                    network_probe=fake_probe,
                    network_poll_interval=0.05,
                    on_progress=lambda dl, tot, spd, eta, act: progress_events.append((dl, tot, spd, eta, act)),
                    on_log=lambda m: logs.append(m),
                    on_complete=lambda *a: done.set(),
                    on_error=lambda e: (errs.append(e), done.set()),
                )

                def _watch():
                    while not done.is_set():
                        if eng.is_waiting_for_network:
                            net["saw_waiting"] = True
                            break
                        time.sleep(0.01)

                threading.Thread(target=_watch, daemon=True).start()
                eng.start()
                self.assertTrue(done.wait(timeout=15.0), f"Outage recovery timed out; errors={errs}, logs={logs}")
                self.assertEqual(errs, [])
                self.assertGreaterEqual(net["probe_calls"], 6)
                self.assertTrue(net["saw_waiting"] or any("Waiting for network" in l for l in logs))
                self.assertTrue(any("Network restored" in l for l in logs))
                self.assertTrue(
                    any(spd == 0.0 and eta == "Waiting for network..." and act == 0 for _, _, spd, eta, act in progress_events),
                    f"Expected Waiting for network progress event, got: {progress_events}",
                )
                self.assertFalse(eng.is_waiting_for_network)
                with open(dest, "rb") as f:
                    self.assertEqual(hashlib.sha256(f.read()).hexdigest(), expected_sha)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_http_404_and_410_fail_immediately_without_retries(self):
        counts = {"404": 0, "410": 0}

        class PermHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", "65536")
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

            def do_GET(self):
                if "404" in self.path:
                    counts["404"] += 1
                    self.send_error(404, "Not Found")
                else:
                    counts["410"] += 1
                    self.send_error(410, "Gone")

        srv = _QuietThreadingHTTPServer(("127.0.0.1", 0), PermHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as td:
                for code, name in ((404, "missing_404.bin"), (410, "gone_410.bin")):
                    done = threading.Event()
                    errs = []
                    eng = TurboDownloadEngine(
                        url=f"http://127.0.0.1:{srv.server_address[1]}/{name}",
                        destination_path=os.path.join(td, name),
                        max_connections=1,
                        throttle_registry=HostThrottleRegistry(),
                        on_complete=lambda *a: done.set(),
                        on_error=lambda e: (errs.append(e), done.set()),
                    )
                    eng.start()
                    self.assertTrue(done.wait(timeout=5.0))
                    self.assertEqual(len(errs), 1)
                    self.assertEqual(eng.last_http_status, code)
                    self.assertEqual(counts[str(code)], 1, f"HTTP {code} must not retry 15 times")
                    if code == 410:
                        self.assertTrue(eng.has_expired_link)

                # Probe directly also raises PermanentHttpError on 404/410
                class ProbePermHandler(http.server.BaseHTTPRequestHandler):
                    def log_message(self, *args):
                        pass

                    def do_HEAD(self):
                        self.send_error(404, "Not Found")

                p_srv = _QuietThreadingHTTPServer(("127.0.0.1", 0), ProbePermHandler)
                threading.Thread(target=p_srv.serve_forever, daemon=True).start()
                try:
                    p_eng = TurboDownloadEngine(
                        url=f"http://127.0.0.1:{p_srv.server_address[1]}/missing.bin",
                        destination_path=os.path.join(td, "missing.bin"),
                    )
                    with self.assertRaises(PermanentHttpError) as ctx:
                        p_eng.probe()
                    self.assertEqual(ctx.exception.status_code, 404)
                finally:
                    p_srv.shutdown()
                    p_srv.server_close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_cancel_during_waiting_for_network_exits_quickly(self):
        class DropHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", "65536")
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

            def do_GET(self):
                self.connection.close()

        srv = _QuietThreadingHTTPServer(("127.0.0.1", 0), DropHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as td:
                dest = os.path.join(td, "cancel_outage.bin")
                eng = TurboDownloadEngine(
                    url=f"http://127.0.0.1:{srv.server_address[1]}/dead_outage.bin",
                    destination_path=dest,
                    max_connections=1,
                    throttle_registry=HostThrottleRegistry(),
                    network_probe=lambda: False,
                    network_poll_interval=5.0,
                )
                eng.start()

                deadline = time.monotonic() + 5.0
                while not eng.is_waiting_for_network and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(eng.is_waiting_for_network)

                t0 = time.monotonic()
                eng.cancel()
                while eng.is_running and (time.monotonic() - t0) < 2.0:
                    time.sleep(0.02)
                self.assertFalse(eng.is_running)
                self.assertLess(time.monotonic() - t0, 1.0)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_dead_server_while_internet_online_fails_bounded(self):
        with tempfile.TemporaryDirectory() as td:
            dest = os.path.join(td, "dead_server.bin")
            eng = TurboDownloadEngine(
                url="https://dead-target.invalid/file.bin",
                destination_path=dest,
                max_connections=1,
                throttle_registry=HostThrottleRegistry(),
                network_probe=lambda: True,
                network_poll_interval=0.05,
            )
            eng.total_size = 65536
            eng.supports_ranges = True
            eng.is_running = True
            chunk = DownloadChunk(0, 0, 65535, part_filepath=os.path.join(td, "p0"))

            with patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")), \
                 patch("time.sleep", return_value=None):
                eng._chunk_worker(chunk)

            self.assertEqual(chunk.status, "failed")
            self.assertFalse(eng.is_waiting_for_network)

    def test_premature_eof_error_is_transient_and_triggers_outage(self):
        err = PrematureEOFError("Premature EOF from server: received 0 of 100 bytes")
        self.assertIsInstance(err, ConnectionResetError)
        self.assertTrue(is_transient_network_error(err))

    def test_prober_and_worker_sync_redirect_host_cooldown(self):
        payload = b"REDIRECT_OK_DATA" * 1024
        b_hits = {"total": 0, "head": 0, "get": 0}
        b_lock = threading.Lock()

        class RedirectorA(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.send_response(307)
                self.send_header("Location", f"http://localhost:{srv_b.server_address[1]}/target.bin")
                self.end_headers()

            def do_GET(self):
                self.send_response(307)
                self.send_header("Location", f"http://localhost:{srv_b.server_address[1]}/target.bin")
                self.end_headers()

        class TargetB(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                with b_lock:
                    b_hits["total"] += 1
                    b_hits["head"] += 1
                    is_first = (b_hits["total"] == 1)
                if is_first:
                    self.send_response(429)
                    self.send_header("Retry-After", "0.06")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

            def do_GET(self):
                with b_lock:
                    b_hits["total"] += 1
                    b_hits["get"] += 1
                    is_first = (b_hits["total"] == 1)
                if is_first:
                    self.send_response(429)
                    self.send_header("Retry-After", "0.06")
                    self.end_headers()
                    return
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    s, e = [int(x) for x in rng[6:].split("-")]
                    part = payload[s:e + 1]
                    self.send_response(206)
                    self.send_header("Content-Range", f"bytes {s}-{e}/{len(payload)}")
                    self.send_header("Content-Length", str(len(part)))
                    self.end_headers()
                    self.wfile.write(part)
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

        srv_b = _QuietThreadingHTTPServer(("127.0.0.1", 0), TargetB)
        srv_a = _QuietThreadingHTTPServer(("127.0.0.1", 0), RedirectorA)
        threading.Thread(target=srv_b.serve_forever, daemon=True).start()
        threading.Thread(target=srv_a.serve_forever, daemon=True).start()
        reg = HostThrottleRegistry()
        try:
            with tempfile.TemporaryDirectory() as td:
                dest = os.path.join(td, "redir.bin")
                eng = TurboDownloadEngine(
                    url=f"http://127.0.0.1:{srv_a.server_address[1]}/start.bin",
                    destination_path=dest,
                    max_connections=4,
                    throttle_registry=reg,
                    rate_limit_cooldown_sec=0.06,
                )
                eng.probe()
                self.assertEqual(eng._host, "localhost")
                self.assertEqual(eng.total_size, len(payload))
                self.assertEqual(reg.effective_limit("127.0.0.1", 4), 4)
                self.assertEqual(reg.effective_limit("localhost", 4), 2)

                # Reset host to A and test chunk_worker following 302 redirect from A -> B
                eng2 = TurboDownloadEngine(
                    url=f"http://127.0.0.1:{srv_a.server_address[1]}/start.bin",
                    destination_path=os.path.join(td, "redir_worker.bin"),
                    max_connections=4,
                    throttle_registry=HostThrottleRegistry(),
                )
                eng2.total_size = len(payload)
                eng2.supports_ranges = True
                eng2.is_running = True
                chunk = DownloadChunk(0, 0, len(payload) - 1, part_filepath=os.path.join(td, "wp0"))
                eng2._chunk_worker(chunk)
                self.assertEqual(chunk.status, "completed")
                self.assertEqual(eng2._host, "localhost")
        finally:
            srv_a.shutdown()
            srv_a.server_close()
            srv_b.shutdown()
            srv_b.server_close()

    def test_probe_survives_network_outage_and_fails_bounded_when_online(self):
        payload = b"PROBE_OUTAGE_OK" * 512
        state = {"online": False, "polls": 0}

        class ProbeSrv(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                if not state["online"]:
                    self.connection.close()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

            def do_GET(self):
                self.connection.close()

        srv = _QuietThreadingHTTPServer(("127.0.0.1", 0), ProbeSrv)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def probe_fn():
            state["polls"] += 1
            if state["polls"] >= 3:
                state["online"] = True
                return True
            return False

        try:
            with tempfile.TemporaryDirectory() as td:
                progress_events = []
                eng = TurboDownloadEngine(
                    url=f"http://127.0.0.1:{srv.server_address[1]}/probe_outage.bin",
                    destination_path=os.path.join(td, "probe_outage.bin"),
                    throttle_registry=HostThrottleRegistry(),
                    network_probe=probe_fn,
                    network_poll_interval=0.04,
                    on_progress=lambda dl, tot, spd, eta, act: progress_events.append((dl, tot, spd, eta, act)),
                )
                eng.probe()
                self.assertEqual(eng.total_size, len(payload))
                self.assertTrue(eng.supports_ranges)
                self.assertGreaterEqual(state["polls"], 3)
                self.assertTrue(any(eta == "Waiting for network..." and spd == 0.0 for _, _, spd, eta, _ in progress_events))

                # When internet IS online (probe returns True) and target server is dead -> fail cleanly
                state["online"] = False
                dead_eng = TurboDownloadEngine(
                    url=f"http://127.0.0.1:{srv.server_address[1]}/dead.bin",
                    destination_path=os.path.join(td, "dead.bin"),
                    throttle_registry=HostThrottleRegistry(),
                    network_probe=lambda: True,
                    network_poll_interval=0.04,
                )
                with self.assertRaises(RuntimeError) as ctx:
                    dead_eng.probe()
                self.assertIn("Connection failed", str(ctx.exception))
        finally:
            srv.shutdown()
            srv.server_close()


class TestBatch10HtmlProtectionGuard(unittest.TestCase):
    """Test 3: HTML / Cloudflare page rejection in prober & chunk_worker, and .html allowlist."""

    def test_prober_and_chunk_worker_reject_html_and_cloudflare_without_writing_file(self):
        html_body = b"<!DOCTYPE html><html><head><title>Just a moment...</title></head><body>cf-browser-verification</body></html>"
        plain_html = b"<html><body><h1>Welcome</h1></body></html>"
        get_counts = {"html_ct": 0, "cf_oct": 0}

        class HtmlTrapHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                if self.path == "/prober_html.mp3":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html_body)))
                    self.end_headers()
                    return
                if self.path == "/page.html":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(plain_html)))
                    self.send_header("Accept-Ranges", "bytes")
                    self.end_headers()
                    return
                body = html_body if self.path == "/archive.zip" else b"<html><body>Verification</body></html>"
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

            def do_GET(self):
                if self.path == "/prober_html.mp3":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html_body)))
                    self.end_headers()
                    self.wfile.write(html_body)
                    return
                if self.path == "/lecture.mp3":
                    get_counts["html_ct"] += 1
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html_body)))
                    self.end_headers()
                    self.wfile.write(html_body)
                    return
                if self.path == "/archive.zip":
                    get_counts["cf_oct"] += 1
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(html_body)))
                    self.end_headers()
                    self.wfile.write(html_body)
                    return
                if self.path == "/page.html":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(plain_html)))
                    self.end_headers()
                    self.wfile.write(plain_html)

        srv = _QuietThreadingHTTPServer(("127.0.0.1", 0), HtmlTrapHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as td:
                # 1. Prober rejects text/html targeting lecture.mp3
                mp3_probe_dest = os.path.join(td, "prober_lecture.mp3")
                p_eng = TurboDownloadEngine(
                    url=f"http://127.0.0.1:{srv.server_address[1]}/prober_html.mp3",
                    destination_path=mp3_probe_dest,
                )
                with self.assertRaises(HtmlProtectionError):
                    p_eng.probe()
                self.assertFalse(os.path.exists(mp3_probe_dest))

                # 2. ChunkWorker rejects text/html targeting lecture.mp3 (zero retries, no file written)
                mp3_dest = os.path.join(td, "lecture.mp3")
                done_mp3 = threading.Event()
                errs_mp3 = []
                eng_mp3 = TurboDownloadEngine(
                    url=f"http://127.0.0.1:{srv.server_address[1]}/lecture.mp3",
                    destination_path=mp3_dest,
                    max_connections=1,
                    throttle_registry=HostThrottleRegistry(),
                    on_complete=lambda *a: done_mp3.set(),
                    on_error=lambda e: (errs_mp3.append(e), done_mp3.set()),
                )
                eng_mp3.start()
                self.assertTrue(done_mp3.wait(timeout=5.0))
                self.assertEqual(get_counts["html_ct"], 1)
                self.assertTrue(any("Cloudflare" in e or "HTML" in e for e in errs_mp3))
                self.assertFalse(os.path.exists(mp3_dest))

                # 3. ChunkWorker rejects Cloudflare HTML bytes masquerading as application/octet-stream for archive.zip
                zip_dest = os.path.join(td, "archive.zip")
                done_zip = threading.Event()
                errs_zip = []
                eng_zip = TurboDownloadEngine(
                    url=f"http://127.0.0.1:{srv.server_address[1]}/archive.zip",
                    destination_path=zip_dest,
                    max_connections=1,
                    throttle_registry=HostThrottleRegistry(),
                    on_complete=lambda *a: done_zip.set(),
                    on_error=lambda e: (errs_zip.append(e), done_zip.set()),
                )
                eng_zip.start()
                self.assertTrue(done_zip.wait(timeout=5.0))
                self.assertEqual(get_counts["cf_oct"], 1)
                self.assertTrue(any("Cloudflare" in e or "HTML" in e for e in errs_zip))
                self.assertFalse(os.path.exists(zip_dest))

                # 4. Urllib mocked path also rejects Cloudflare HTML bytes without writing part file
                mock_zip = os.path.join(td, "mock_archive.zip")
                eng_mock = TurboDownloadEngine(
                    url="https://cdn.example.com/archive.zip",
                    destination_path=mock_zip,
                    max_connections=1,
                )
                eng_mock.total_size = len(html_body)
                eng_mock.supports_ranges = True
                eng_mock.is_running = True
                c_mock = DownloadChunk(0, 0, len(html_body) - 1, part_filepath=os.path.join(td, "mock_p0"))
                with patch("urllib.request.urlopen", return_value=_FakeUrllibResp(html_body, code=206)):
                    eng_mock._chunk_worker(c_mock)
                self.assertEqual(c_mock.status, "failed")
                self.assertFalse(os.path.exists(c_mock.part_filepath))

                # 5. Explicit .html target IS allowed to download normally
                html_dest = os.path.join(td, "page.html")
                done_html = threading.Event()
                errs_html = []
                eng_html = TurboDownloadEngine(
                    url=f"http://127.0.0.1:{srv.server_address[1]}/page.html",
                    destination_path=html_dest,
                    max_connections=1,
                    throttle_registry=HostThrottleRegistry(),
                    on_complete=lambda *a: done_html.set(),
                    on_error=lambda e: (errs_html.append(e), done_html.set()),
                )
                eng_html.start()
                self.assertTrue(done_html.wait(timeout=5.0))
                self.assertEqual(errs_html, [])
                with open(html_dest, "rb") as f:
                    self.assertEqual(f.read(), plain_html)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_validate_response_not_html_utf8_bom_and_allowlist(self):
        bom_cf = b"\xef\xbb\xbf  <!DOCTYPE html><html><title>Just a moment...</title>"
        with self.assertRaises(HtmlProtectionError):
            validate_response_not_html("out/movie.mp4", "movie.mp4", "application/octet-stream", bom_cf, True, 200)
        # Allowed explicit text/xml/html target extensions
        validate_response_not_html("out/index.html", "index.html", "text/html", bom_cf)
        validate_response_not_html("out/feed.xml", "feed.xml", "text/html", b"<xml/>")


if __name__ == "__main__":
    unittest.main()
