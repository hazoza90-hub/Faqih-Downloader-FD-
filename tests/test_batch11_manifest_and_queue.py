"""
Batch 11 Tests: Manifest Import (JSON / CSV / TXT), Windows Sanitization & Deduplication,
SQLite Persistent Virtual Queue Store (5,000+ items), Virtualized UI Pagination, and E2E Runner.
"""
import hashlib
import http.server
import json
import os
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock

from faqih_downloader.core.batch_manifest import (
    BatchManifestItem,
    is_path_within_base,
    parse_manifest_content,
    parse_manifest_file,
    sanitize_filename_component,
    sanitize_relative_folder,
)
from faqih_downloader.core.batch_queue_store import BatchQueueStore
from faqih_downloader.core.batch_runner import BatchQueueRunner
from faqih_downloader.core.engine_parts import GLOBAL_HOST_THROTTLE, HostThrottleRegistry
from faqih_downloader.ui.controllers.batch_download_controller import BatchDownloadControllerMixin
from faqih_downloader.ui.panels.batch_queue_panel import (
    BATCH_PAGE_SIZE,
    BatchQueuePanelMixin,
    VirtualizedBatchQueueView,
)


class _QuietThreadingHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class TestBatch11ManifestParsing(unittest.TestCase):
    """Tests JSON/CSV/TXT parsing, Windows sanitization, traversal blocking, and deduplication."""

    def test_json_csv_txt_parsing_and_subfolder_preservation(self):
        with tempfile.TemporaryDirectory() as td:
            base_dir = os.path.join(td, "Downloads")
            os.makedirs(base_dir, exist_ok=True)
            explicit_dir = os.path.join(td, "CustomOut")

            # 1. JSON (object with items + headers + expected_size + explicit destination_path)
            json_data = {
                "items": [
                    {
                        "url": "https://example.com/a.mp3",
                        "relative_folder": "Course/Module 1",
                        "filename": "lesson.mp3",
                        "headers": {"Authorization": "Bearer tok"},
                        "expected_size": 12345,
                        "title": "Lesson 1",
                    },
                    {
                        "url": "https://example.com/b.pdf",
                        "destination_path": os.path.join(explicit_dir, "CON.pdf"),
                    },
                ]
            }
            j_items = parse_manifest_content(json.dumps(json_data), "json", base_dir=base_dir)
            self.assertEqual(len(j_items), 2)
            # Subfolder preserved directly under base_dir (NOT routed to Audio/Documents)
            self.assertEqual(j_items[0].destination_path, os.path.abspath(os.path.join(base_dir, "Course", "Module 1", "lesson.mp3")))
            self.assertEqual(j_items[0].headers, {"Authorization": "Bearer tok"})
            self.assertEqual(j_items[0].expected_size, 12345)
            # Explicit destination_path has filename sanitized (CON.pdf -> _CON.pdf)
            self.assertEqual(j_items[1].destination_path, os.path.abspath(os.path.join(explicit_dir, "_CON.pdf")))
            # Lazy folder creation: Course/Module 1 must NOT exist on disk yet!
            self.assertFalse(os.path.exists(os.path.join(base_dir, "Course")))

            # 2. JSON list and downloads wrapper
            list_items = parse_manifest_content(json.dumps([{"url": "https://example.com/1.bin", "folder": "Sub"}]), "json", base_dir)
            self.assertEqual(list_items[0].relative_folder, "Sub")
            dl_items = parse_manifest_content(json.dumps({"downloads": ["https://example.com/raw.zip"]}), "json", base_dir)
            self.assertEqual(dl_items[0].filename, "raw.zip")

            # 3. CSV with UTF-8 BOM
            csv_path = os.path.join(td, "manifest.csv")
            with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
                f.write("url,folder,filename\n")
                f.write("https://example.com/v1.mp4,Week 01/Videos,intro.mp4\n")
                f.write("https://example.com/v2.mp4,Week 01\\Videos,clip:one?.mp4\n")
            c_items = parse_manifest_file(csv_path, base_dir=base_dir)
            self.assertEqual(len(c_items), 2)
            self.assertEqual(c_items[0].destination_path, os.path.abspath(os.path.join(base_dir, "Week 01", "Videos", "intro.mp4")))
            self.assertEqual(c_items[1].filename, "clip_one_.mp4")

            # 4. TXT (comments, blank lines, plain URLs, and tab-separated url\tfolder\tfilename)
            txt_path = os.path.join(td, "urls.txt")
            with open(txt_path, "w", encoding="utf-8") as f:
                f.write("# comment line\n\nhttps://example.com/plain.zip\nhttps://example.com/x.bin\tMySub\tcustom.bin\n")
            t_items = parse_manifest_file(txt_path, base_dir=base_dir)
            self.assertEqual(len(t_items), 2)
            self.assertEqual(t_items[0].filename, "plain.zip")
            self.assertEqual(t_items[1].destination_path, os.path.abspath(os.path.join(base_dir, "MySub", "custom.bin")))

    def test_windows_sanitization_traversal_blocking_and_deduplication(self):
        with tempfile.TemporaryDirectory() as td:
            base_dir = os.path.join(td, "Base")
            os.makedirs(os.path.join(base_dir, "folder"), exist_ok=True)
            # Pre-existing file on disk triggers (2)
            existing = os.path.join(base_dir, "folder", "lesson.mp3")
            with open(existing, "wb") as f:
                f.write(b"existing")

            # Reserved names, invalid chars, trailing dots/spaces, and long filenames
            self.assertEqual(sanitize_filename_component("CON.mp3"), "_CON.mp3")
            self.assertEqual(sanitize_filename_component("NUL"), "_NUL")
            self.assertEqual(sanitize_filename_component("AUX.txt"), "_AUX.txt")
            self.assertEqual(sanitize_filename_component("COM1.zip"), "_COM1.zip")
            self.assertEqual(sanitize_filename_component('bad<name>:"|?* .  '), "bad_name______")
            long_fn = sanitize_filename_component(("a" * 240) + ".mp4")
            self.assertLessEqual(len(long_fn), 160)
            self.assertTrue(long_fn.endswith(".mp4"))

            # Path traversal stripping
            self.assertEqual(sanitize_relative_folder("../../evil"), "evil")
            self.assertEqual(sanitize_relative_folder(r"C:\Windows\System32"), os.path.join("Windows", "System32"))

            payload = [
                {"url": "https://example.com/1", "relative_folder": "../../evil", "filename": "../../evil.exe"},
                {"url": "https://example.com/2", "relative_folder": r"..\..\outside", "filename": "CON.mp3"},
                {"url": "https://example.com/3", "relative_folder": "folder", "filename": "lesson.mp3"},
                {"url": "https://example.com/4", "relative_folder": "folder", "filename": "LESSON.MP3"},
                {"url": "https://example.com/5", "relative_folder": "folder", "filename": "lesson.mp3"},
                {"url": "https://example.com/6", "relative_folder": "deep/" + ("x" * 100), "filename": ("y" * 160) + ".bin"},
            ]
            items = parse_manifest_content(json.dumps(payload), "json", base_dir=base_dir)
            self.assertEqual(len(items), 6)
            for it in items:
                self.assertTrue(is_path_within_base(base_dir, it.destination_path))
                self.assertLessEqual(len(it.destination_path), 240)

            self.assertEqual(items[1].filename, "_CON.mp3")
            # Disk collision + case-insensitive intra-manifest duplicates -> (2), (3), (4)
            self.assertEqual(items[2].filename, "lesson (2).mp3")
            self.assertEqual(items[3].filename, "LESSON (3).MP3")
            self.assertEqual(items[4].filename, "lesson (4).mp3")


class TestBatch11QueueStore5000Items(unittest.TestCase):
    """Tests SQLite BatchQueueStore performance, pagination, stats, and crash recovery at 5,000 items."""

    def test_5000_items_enqueue_pagination_stats_and_crash_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "batch_queue.db")
            store = BatchQueueStore(db_path=db_path)
            try:
                items = [
                    BatchManifestItem(
                        url=f"https://example.com/file_{i}.bin",
                        destination_path=os.path.join(td, f"sub_{i % 10}", f"file_{i}.bin"),
                        filename=f"file_{i}.bin",
                        relative_folder=f"sub_{i % 10}",
                        expected_size=1024,
                    )
                    for i in range(5000)
                ]

                t0 = time.perf_counter()
                inserted = store.enqueue_many(items, batch_id="b5000")
                elapsed = time.perf_counter() - t0
                self.assertEqual(inserted, 5000)
                self.assertLess(elapsed, 0.3, f"Enqueueing 5,000 items took {elapsed:.3f}s (expected < 0.3s)")

                stats = store.get_stats()
                self.assertEqual(stats["total"], 5000)
                self.assertEqual(stats["pending"], 5000)
                self.assertEqual(stats["total_bytes"], 5000 * 1024)

                page0 = store.get_page(offset=0, limit=25)
                page1 = store.get_page(offset=25, limit=25)
                self.assertEqual(len(page0), 25)
                self.assertEqual(len(page1), 25)
                self.assertEqual(page0[0]["filename"], "file_0.bin")
                self.assertEqual(page1[0]["filename"], "file_25.bin")

                claimed = store.claim_next_pending(limit=5)
                self.assertEqual(len(claimed), 5)
                self.assertEqual(store.get_stats()["active"], 5)

                # Fail 2 items and complete 1 item
                store.update_status(claimed[0]["id"], "completed", bytes_downloaded=1024, total_bytes=1024)
                store.update_status(claimed[1]["id"], "failed", error_msg="HTTP 404")
                store.update_status(claimed[2]["id"], "failed", error_msg="HTTP 500")
            finally:
                store.close()

            # Reopen DB simulating restart after crash (2 active items remain)
            store2 = BatchQueueStore(db_path=db_path)
            try:
                requeued = store2.requeue_interrupted_active()
                self.assertEqual(requeued, 2)
                st2 = store2.get_stats()
                self.assertEqual(st2["active"], 0)
                self.assertEqual(st2["completed"], 1)
                self.assertEqual(st2["failed"], 2)
                self.assertEqual(st2["pending"], 4997)

                self.assertEqual(len(store2.get_page(0, 25, status_filter="failed")), 2)
                self.assertEqual(store2.retry_failed(), 2)
                self.assertEqual(store2.get_stats()["pending"], 4999)
                self.assertEqual(store2.clear_completed(), 1)
                self.assertEqual(store2.get_stats()["total"], 4999)
                self.assertEqual(store2.cancel_pending(), 4999)
                self.assertEqual(store2.get_stats()["cancelled"], 4999)
            finally:
                store2.close()


class TestBatch11VirtualizationAndE2E(unittest.TestCase):
    """Tests headless UI pagination bounding (3,000 items) and end-to-end multi-folder download."""

    def tearDown(self):
        GLOBAL_HOST_THROTTLE.clear()

    def test_3000_items_virtualized_ui_bounds_and_candidate_routing(self):
        class DummyController(BatchDownloadControllerMixin):
            def __init__(self, db_path, base_dir):
                self._base_dir = base_dir
                self._download_queue = []
                self.auto_categorize_folders = True
                self.conn_var = MagicMock()
                self.conn_var.get.return_value = "4"
                self.entry_custom_speed = MagicMock()
                self.entry_custom_speed.get.return_value = "0"
                self.logs = []
                self.queued_legacy = []
                self._ensure_batch_queue_services(db_path=db_path)

            def _get_base_downloads_dir(self):
                return self._base_dir

            def log(self, msg):
                self.logs.append(msg)

            def queue_download(self, url, dest, max_conn=8, bytes_limit=0.0):
                self.queued_legacy.append((url, dest, max_conn, bytes_limit))

        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "ui_virt.db")
            ctrl = DummyController(db_path, td)
            try:
                # 1. Enqueue 3,000 manifest items without starting downloads
                manifest_items = [
                    BatchManifestItem(
                        url=f"https://example.com/track_{i}.mp3",
                        destination_path=os.path.join(td, f"Album_{i % 5}", f"track_{i}.mp3"),
                        filename=f"track_{i}.mp3",
                        relative_folder=f"Album_{i % 5}",
                    )
                    for i in range(3000)
                ]
                ctrl.enqueue_batch_items(manifest_items, auto_start=False)

                snap0 = ctrl.batch_queue_view.get_snapshot()
                self.assertEqual(snap0["stats"]["total"], 3000)
                self.assertEqual(snap0["total_pages"], 3000 // BATCH_PAGE_SIZE)
                self.assertLessEqual(snap0["visible_count"], BATCH_PAGE_SIZE)
                self.assertEqual(len(snap0["items"]), BATCH_PAGE_SIZE)

                ctrl.batch_queue_view.next_page()
                snap1 = ctrl.batch_queue_view.get_snapshot()
                self.assertEqual(snap1["page"], 1)
                self.assertEqual(snap1["items"][0]["filename"], "track_25.mp3")
                self.assertLessEqual(len(snap1["items"]), BATCH_PAGE_SIZE)

                # 2. Candidate routing: <= 20 uses legacy queue_download, > 20 uses virtualized store
                small_cands = [{"url": f"https://example.com/s{i}.zip", "filename": f"s{i}.zip"} for i in range(3)]
                ctrl._queue_multiple_candidate_downloads(small_cands)
                self.assertEqual(len(ctrl.queued_legacy), 3)

                large_cands = [{"url": f"https://example.com/l{i}.zip", "filename": f"l{i}.zip"} for i in range(25)]
                # Prevent auto-starting real downloads by stubbing runner.start
                ctrl.batch_queue_runner.start = lambda: None
                ctrl._queue_multiple_candidate_downloads(large_cands)
                self.assertEqual(len(ctrl.queued_legacy), 3)
                self.assertEqual(ctrl.batch_queue_store.get_stats()["total"], 3025)
            finally:
                ctrl.batch_queue_store.close()

    def test_end_to_end_multi_folder_manifest_with_dedup_and_html_rejection(self):
        files = {
            "/a1": os.urandom(32 * 1024),
            "/a2": os.urandom(24 * 1024),
            "/a3": os.urandom(16 * 1024),
            "/notes": os.urandom(20 * 1024),
        }
        html_trap = b"<!DOCTYPE html><html><title>Just a moment...</title><body>Cloudflare</body></html>"

        class ManifestServer(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                if self.path == "/blocked":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html_trap)))
                    self.end_headers()
                    return
                data = files.get(self.path)
                if data is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

            def do_GET(self):
                if self.path == "/blocked":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html_trap)))
                    self.end_headers()
                    self.wfile.write(html_trap)
                    return
                data = files.get(self.path)
                if data is None:
                    self.send_error(404)
                    return
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    s, e = [int(x) for x in rng[6:].split("-")]
                    part = data[s:e + 1]
                    self.send_response(206)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Range", f"bytes {s}-{e}/{len(data)}")
                    self.send_header("Content-Length", str(len(part)))
                    self.end_headers()
                    self.wfile.write(part)
                else:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

        srv = _QuietThreadingHTTPServer(("127.0.0.1", 0), ManifestServer)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base_url = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            with tempfile.TemporaryDirectory() as td:
                base_dir = os.path.join(td, "Output")
                manifest = [
                    {"url": f"{base_url}/a1", "relative_folder": "Course/Module 1", "filename": "lesson.mp3"},
                    {"url": f"{base_url}/a2", "relative_folder": "Course/Module 1", "filename": "lesson.mp3"},
                    {"url": f"{base_url}/a3", "relative_folder": "Course/Module 1", "filename": "lesson.mp3"},
                    {"url": f"{base_url}/notes", "relative_folder": "Course/Module 2", "filename": "notes.pdf"},
                    {"url": f"{base_url}/blocked", "relative_folder": "Course/Module 2", "filename": "blocked.mp3"},
                ]
                manifest_path = os.path.join(td, "course.json")
                with open(manifest_path, "w", encoding="utf-8") as f:
                    json.dump(manifest, f)

                parsed = parse_manifest_file(manifest_path, base_dir=base_dir)
                self.assertFalse(os.path.exists(base_dir))  # No upfront folder explosion

                store = BatchQueueStore(db_path=os.path.join(td, "e2e.db"))
                runner = BatchQueueRunner(store=store, max_concurrent=1, throttle_registry=HostThrottleRegistry())
                try:
                    store.enqueue_many(parsed, max_conn=2)
                    runner.start()
                    self.assertTrue(runner.wait_until_idle(timeout=20.0))

                    stats = store.get_stats()
                    self.assertEqual(stats["completed"], 4)
                    self.assertEqual(stats["failed"], 1)

                    expected_paths = {
                        os.path.join(base_dir, "Course", "Module 1", "lesson.mp3"): files["/a1"],
                        os.path.join(base_dir, "Course", "Module 1", "lesson (2).mp3"): files["/a2"],
                        os.path.join(base_dir, "Course", "Module 1", "lesson (3).mp3"): files["/a3"],
                        os.path.join(base_dir, "Course", "Module 2", "notes.pdf"): files["/notes"],
                    }
                    for path, expected_bytes in expected_paths.items():
                        self.assertTrue(os.path.isfile(path), f"Missing output file: {path}")
                        with open(path, "rb") as f:
                            self.assertEqual(hashlib.sha256(f.read()).hexdigest(), hashlib.sha256(expected_bytes).hexdigest())

                    blocked_path = os.path.join(base_dir, "Course", "Module 2", "blocked.mp3")
                    self.assertFalse(os.path.exists(blocked_path))
                finally:
                    runner.stop()
                    store.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_shutdown_preserve_state_keeps_sd_parts_and_requeues_active(self):
        payload = os.urandom(256 * 1024)
        first_chunk_sent = threading.Event()

        class SlowStreamHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(payload)))
                self.send_header("Accept-Ranges", "bytes")
                self.end_headers()

            def do_GET(self):
                self.send_response(206)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Range", f"bytes 0-{len(payload) - 1}/{len(payload)}")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                pos = 0
                while pos < len(payload):
                    step = min(4096, len(payload) - pos)
                    try:
                        self.wfile.write(payload[pos:pos + step])
                        self.wfile.flush()
                    except Exception:
                        break
                    if pos >= 8192:
                        first_chunk_sent.set()
                    pos += step
                    time.sleep(0.025)

        srv = _QuietThreadingHTTPServer(("127.0.0.1", 0), SlowStreamHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory() as td:
                dest = os.path.join(td, "Sub", "slow.bin")
                store = BatchQueueStore(db_path=os.path.join(td, "shutdown.db"))
                runner = BatchQueueRunner(store=store, max_concurrent=1, throttle_registry=HostThrottleRegistry())
                try:
                    store.enqueue_many([
                        BatchManifestItem(
                            url=f"http://127.0.0.1:{srv.server_address[1]}/slow.bin",
                            destination_path=dest,
                            filename="slow.bin",
                            relative_folder="Sub",
                        )
                    ], max_conn=1)
                    runner.start()
                    self.assertTrue(first_chunk_sent.wait(timeout=8.0), "Server did not stream initial bytes in time")
                    time.sleep(0.1)
                    runner.shutdown_preserve_state()

                    parts_dir = dest + ".sd_parts"
                    self.assertTrue(os.path.isdir(parts_dir), ".sd_parts must be preserved on graceful shutdown")
                    self.assertTrue(os.path.isfile(os.path.join(parts_dir, "state.json")))
                    stats = store.get_stats()
                    self.assertEqual(stats["pending"], 1)
                    self.assertEqual(stats["active"], 0)
                finally:
                    store.close()
        finally:
            srv.shutdown()
            srv.server_close()

    def test_candidate_batch_over_threshold_deduplicates_collisions(self):
        class DummyCandCtrl(BatchDownloadControllerMixin):
            def __init__(self, db_path, base_dir):
                self._base_dir = base_dir
                self.auto_categorize_folders = True
                self.conn_var = MagicMock()
                self.conn_var.get.return_value = "4"
                self.entry_custom_speed = MagicMock()
                self.entry_custom_speed.get.return_value = "0"
                self._ensure_batch_queue_services(db_path=db_path)
                self.batch_queue_runner.start = lambda: None

            def _get_base_downloads_dir(self):
                return self._base_dir

        with tempfile.TemporaryDirectory() as td:
            ctrl = DummyCandCtrl(os.path.join(td, "cand_dedup.db"), td)
            try:
                cands = [
                    {"url": "https://example.com/1", "filename": "file.zip"},
                    {"url": "https://example.com/2", "filename": "FILE.ZIP"},
                    {"url": "https://example.com/3", "filename": "file.zip"},
                    *[{"url": f"https://example.com/u{i}", "filename": f"unique_{i}.zip"} for i in range(19)],
                ]
                ctrl._queue_multiple_candidate_downloads(cands)
                rows = ctrl.batch_queue_store.get_page(0, 50)
                self.assertEqual(len(rows), 22)
                dests_lower = [r["destination_path"].lower() for r in rows]
                self.assertEqual(len(set(dests_lower)), 22)
                names = [r["filename"] for r in rows[:3]]
                self.assertEqual(names[0], "file.zip")
                self.assertTrue("(2)" in names[1])
                self.assertTrue("(3)" in names[2])
            finally:
                ctrl.batch_queue_store.close()

    def test_pause_before_run_item_and_live_progress_updates(self):
        with tempfile.TemporaryDirectory() as td:
            store = BatchQueueStore(db_path=os.path.join(td, "pause_live.db"))
            started_evt = threading.Event()
            state_snapshots = []

            class FakeEngine:
                def __init__(self, **kwargs):
                    self.on_progress = kwargs.get("on_progress")
                    self.on_complete = kwargs.get("on_complete")
                    self.dest = kwargs["destination_path"]
                    self.is_paused = False

                def start(self):
                    started_evt.set()
                    if self.on_progress:
                        self.on_progress(4096, 8192, 1024.0, "00:00:04", 1)
                    time.sleep(0.55)
                    if self.on_progress:
                        self.on_progress(6144, 8192, 1024.0, "00:00:02", 1)
                    with open(self.dest, "wb") as f:
                        f.write(b"x" * 8192)
                    if self.on_complete:
                        self.on_complete(self.dest, 8192, 0.6)

                def pause(self):
                    self.is_paused = True

                def resume(self):
                    self.is_paused = False

                def cancel(self):
                    pass

            store.enqueue_many([
                BatchManifestItem(
                    url="https://example.com/item.bin",
                    destination_path=os.path.join(td, "item.bin"),
                    filename="item.bin",
                )
            ])
            runner = BatchQueueRunner(
                store=store,
                max_concurrent=1,
                engine_factory=lambda **kw: FakeEngine(**kw),
                on_state_change=lambda: state_snapshots.append(store.get_page(0, 5)[0]),
            )
            try:
                claimed = store.claim_next_pending(limit=1)
                runner.is_running = True
                runner.is_paused = True
                t = threading.Thread(target=runner._run_item, args=(claimed[0],), daemon=True)
                t.start()

                time.sleep(0.15)
                self.assertFalse(started_evt.is_set(), "Engine must NOT start while runner is paused")

                runner.resume()
                self.assertTrue(started_evt.wait(timeout=3.0))
                t.join(timeout=3.0)

                self.assertTrue(
                    any(s["status"] == "active" and s["bytes_downloaded"] >= 4096 for s in state_snapshots),
                    f"Expected live active progress snapshot in DB, got: {state_snapshots}",
                )
                self.assertEqual(store.get_stats()["completed"], 1)
            finally:
                runner.stop()
                store.close()

    def test_batch_pause_button_labels_reflect_idle_running_and_paused(self):
        class DummyPanel(BatchQueuePanelMixin):
            def __init__(self, store, runner):
                self.batch_queue_view = VirtualizedBatchQueueView(store, page_size=25)
                self.batch_queue_runner = runner
                self.batch_queue_host = None
                self.btn_batch_pause = MagicMock()
                self.btn_batch_pause.winfo_exists.return_value = True
                self.lbl_batch_stats = MagicMock()
                self.lbl_batch_stats.winfo_exists.return_value = True
                self.lbl_batch_page = MagicMock()
                self.lbl_batch_page.winfo_exists.return_value = True
                self.tree_batch_queue = None

        with tempfile.TemporaryDirectory() as td:
            store = BatchQueueStore(db_path=os.path.join(td, "btn.db"))
            try:
                store.enqueue_many([
                    BatchManifestItem(url="https://example.com/a.bin", destination_path=os.path.join(td, "a.bin"), filename="a.bin")
                ])
                runner = MagicMock(is_running=False, is_paused=False)
                panel = DummyPanel(store, runner)

                panel.refresh_batch_queue_panel()
                panel.btn_batch_pause.configure.assert_called_with(text="▶ Start Batch")

                runner.is_running = True
                runner.is_paused = False
                panel.refresh_batch_queue_panel()
                panel.btn_batch_pause.configure.assert_called_with(text="⏸ Pause Batch")

                runner.is_paused = True
                panel.refresh_batch_queue_panel()
                panel.btn_batch_pause.configure.assert_called_with(text="▶ Resume Batch")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
