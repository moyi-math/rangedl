"""Self-contained unit tests for engine.py using a local stdlib HTTP server."""

from __future__ import annotations

import hashlib
import json
import random
import re
import shutil
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from engine import (
    STATUS_DONE,
    STATUS_DOWNLOADING,
    STATUS_ERROR,
    STATUS_PAUSED,
    DownloadManager,
    Segment,
    TaskInfo,
)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def wait_until(predicate, timeout: float = 30.0, interval: float = 0.005, message: str = "condition"):
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            value = predicate()
        except Exception as exc:  # pragma: no cover - diagnostic aid
            last_error = exc
            value = None
        if value:
            return value
        time.sleep(interval)
    if last_error is not None:
        raise AssertionError(f"timeout waiting for {message}: {last_error}") from last_error
    raise AssertionError(f"timeout waiting for {message}")


class QuietThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):  # noqa: D401 - suppress test noise
        pass


class TestServer:
    """Local HTTP server with Range, throttling, Content-Disposition and 404 support."""

    def __init__(
        self,
        data: bytes,
        *,
        supports_range: bool = True,
        delay: float = 0.0,
        chunk_size: int = 32768,
        content_disposition: str | None = None,
        fail_worker_requests: int = 0,
    ) -> None:
        self.data = data
        self.supports_range = supports_range
        self.delay = delay
        self.chunk_size = chunk_size
        self.content_disposition = content_disposition
        self.fail_next_worker_requests = fail_worker_requests
        self.lock = threading.Lock()
        self.requests: list[dict] = []
        self.bytes_sent = 0
        self.failures_served = 0
        srv = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, fmt, *args):  # noqa: A003 - silence access logs
                pass

            def do_GET(self):
                path = urlsplit(self.path).path
                range_header = self.headers.get("Range")
                with srv.lock:
                    srv.requests.append({"path": path, "range": range_header})
                try:
                    if path.startswith("/missing"):
                        self.send_response(404)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    if self._maybe_fail_worker(range_header):
                        return
                    body_data = srv.data
                    if range_header and srv.supports_range:
                        m = re.match(r"bytes=(\d+)-(\d*)", range_header)
                        if not m:
                            self.send_response(400)
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        start = int(m.group(1))
                        end = int(m.group(2)) if m.group(2) else len(body_data) - 1
                        if start >= len(body_data):
                            self.send_response(416)
                            self.send_header("Content-Range", f"bytes */{len(body_data)}")
                            self.send_header("Content-Length", "0")
                            self.end_headers()
                            return
                        end = min(end, len(body_data) - 1)
                        body = body_data[start : end + 1]
                        self.send_response(206)
                        self.send_header("Content-Type", "application/octet-stream")
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {start}-{end}/{len(body_data)}")
                        self.send_header("Content-Length", str(len(body)))
                        if srv.content_disposition:
                            self.send_header("Content-Disposition", srv.content_disposition)
                        self.end_headers()
                        self._send_body(body)
                    else:
                        self.send_response(200)
                        self.send_header("Content-Type", "application/octet-stream")
                        if srv.supports_range:
                            self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Length", str(len(body_data)))
                        if srv.content_disposition:
                            self.send_header("Content-Disposition", srv.content_disposition)
                        self.end_headers()
                        self._send_body(body_data)
                except OSError:
                    pass

            def _maybe_fail_worker(self, range_header: str | None) -> bool:
                if srv.fail_next_worker_requests <= 0:
                    return False
                if not range_header or range_header == "bytes=0-0":
                    return False
                with srv.lock:
                    if srv.fail_next_worker_requests <= 0:
                        return False
                    srv.fail_next_worker_requests -= 1
                    srv.failures_served += 1
                self.send_response(503)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return True

            def _send_body(self, body: bytes) -> None:
                chunk_size = max(1, srv.chunk_size)
                for offset in range(0, len(body), chunk_size):
                    chunk = body[offset : offset + chunk_size]
                    try:
                        self.wfile.write(chunk)
                        self.wfile.flush()
                    except OSError:
                        return
                    with srv.lock:
                        srv.bytes_sent += len(chunk)
                    if srv.delay:
                        time.sleep(srv.delay)

        self.httpd = QuietThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def url(self, path: str = "/file.bin") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(timeout=2.0)


class EngineTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="pixeldl_test_")
        self.addCleanup(self._cleanup_tmp)

    def _cleanup_tmp(self) -> None:
        for _ in range(40):
            try:
                shutil.rmtree(self.tmp)
                return
            except FileNotFoundError:
                return
            except OSError:
                time.sleep(0.05)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def start_server(self, **kwargs) -> TestServer:
        srv = TestServer(**kwargs)
        self.addCleanup(srv.stop)
        return srv

    def make_manager(self, connections: int = 8) -> DownloadManager:
        mgr = DownloadManager(connections)
        self.addCleanup(mgr.shutdown)
        return mgr

    def assert_segments_cover(self, segments: list[Segment], total: int) -> None:
        ordered = sorted(segments, key=lambda s: s.start)
        expected = 0
        for seg in ordered:
            self.assertEqual(seg.start, expected)
            self.assertLessEqual(seg.start, seg.end)
            expected = seg.end + 1
        self.assertEqual(expected, total)

    def wait_done(self, mgr: DownloadManager, task_id: str, timeout: float = 30.0) -> TaskInfo:
        def predicate():
            task = mgr.get_task(task_id)
            return task is not None and task.status in (STATUS_DONE, STATUS_ERROR)

        wait_until(predicate, timeout=timeout, message=f"task {task_id} completion")
        task = mgr.get_task(task_id)
        self.assertIsNotNone(task)
        return task

    # ------------------------------------------------------------------ tests

    def test_1_multiconnection_dynamic_segments_and_sha256(self) -> None:
        data = random.Random(1234).randbytes(5 * 1024 * 1024)
        srv = self.start_server(
            data=data, supports_range=True, delay=0.003, chunk_size=32768
        )
        mgr = self.make_manager(8)
        task_id = mgr.add(srv.url("/files/payload.bin"), self.tmp)

        max_segments = 0

        def poll():
            nonlocal max_segments
            task = mgr.get_task(task_id)
            if task is None:
                return False
            max_segments = max(max_segments, len(task.segments))
            return task.status in (STATUS_DONE, STATUS_ERROR)

        wait_until(poll, timeout=40.0, message="5MB download completion")
        task = mgr.get_task(task_id)
        self.assertEqual(task.status, STATUS_DONE, task.error)
        self.assertEqual(task.total, len(data))
        self.assertEqual(task.downloaded, len(data))
        self.assertEqual(task.error, "")

        target = Path(self.tmp) / "payload.bin"
        self.assertEqual(sha256_file(target), sha256_bytes(data))
        self.assertGreaterEqual(max_segments, 2)
        self.assertGreaterEqual(len(task.segments), 2)
        self.assert_segments_cover(task.segments, len(data))
        for seg in task.segments:
            self.assertEqual(seg.pos, seg.end + 1)

        worker_ranges = [
            req["range"]
            for req in srv.requests
            if req["range"] and req["range"] != "bytes=0-0"
        ]
        self.assertGreaterEqual(len(worker_ranges), 2)
        self.assertFalse((Path(self.tmp) / ".pixeldl" / "payload.bin.json").exists())

    def test_2_no_range_support_single_connection(self) -> None:
        data = random.Random(222).randbytes(1024 * 1024)
        srv = self.start_server(
            data=data, supports_range=False, delay=0.0005, chunk_size=32768
        )
        mgr = self.make_manager(8)
        task_id = mgr.add(srv.url("/files/no-range.bin"), self.tmp)
        task = self.wait_done(mgr, task_id)
        self.assertEqual(task.status, STATUS_DONE, task.error)
        self.assertEqual(task.total, len(data))
        self.assertEqual(task.downloaded, len(data))
        target = Path(self.tmp) / "no-range.bin"
        self.assertEqual(sha256_file(target), sha256_bytes(data))
        self.assert_segments_cover(task.segments, len(data))
        worker_requests = [req for req in srv.requests if req["range"] is None]
        self.assertEqual(len(worker_requests), 1)
        self.assertFalse((Path(self.tmp) / ".pixeldl" / "no-range.bin.json").exists())

    def test_3_pause_checkpoint_resume_and_sha256(self) -> None:
        data = random.Random(333).randbytes(2 * 1024 * 1024)
        srv = self.start_server(
            data=data, supports_range=True, delay=0.02, chunk_size=16384
        )
        mgr = self.make_manager(4)
        url = srv.url("/files/resume.bin")
        task_id = mgr.add(url, self.tmp)

        wait_until(
            lambda: (task := mgr.get_task(task_id)) is not None
            and task.status == STATUS_DOWNLOADING
            and task.downloaded >= 350 * 1024,
            timeout=25.0,
            message="progress before pause",
        )
        mgr.pause(task_id)
        paused = mgr.get_task(task_id)
        self.assertEqual(paused.status, STATUS_PAUSED)
        self.assertEqual(paused.speed, 0.0)
        self.assertIsNone(paused.eta)
        self.assertGreater(paused.downloaded, 0)
        self.assertLess(paused.downloaded, len(data))

        meta_path = Path(self.tmp) / ".pixeldl" / "resume.bin.json"
        self.assertTrue(meta_path.exists())
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["url"], url)
        self.assertEqual(meta["filename"], "resume.bin")
        self.assertEqual(meta["total"], len(data))
        self.assertTrue(meta["segments"])
        computed = 0
        for item in meta["segments"]:
            self.assertLessEqual(item["start"], item["pos"])
            self.assertLessEqual(item["pos"], item["end"] + 1)
            computed += item["pos"] - item["start"]
        self.assertEqual(computed, paused.downloaded)

        srv.delay = 0.001
        mgr.resume(task_id)
        task = self.wait_done(mgr, task_id)
        self.assertEqual(task.status, STATUS_DONE, task.error)
        self.assertEqual(task.downloaded, len(data))
        self.assertEqual(
            sha256_file(Path(self.tmp) / "resume.bin"), sha256_bytes(data)
        )
        self.assert_segments_cover(task.segments, len(data))
        self.assertFalse(meta_path.exists())

    def test_4_new_manager_resumes_from_checkpoint(self) -> None:
        data = random.Random(444).randbytes(2 * 1024 * 1024)
        srv = self.start_server(
            data=data, supports_range=True, delay=0.02, chunk_size=16384
        )
        url = srv.url("/files/restart.bin")
        mgr1 = self.make_manager(4)
        task_id1 = mgr1.add(url, self.tmp)
        threshold = int(len(data) * 0.45)
        wait_until(
            lambda: (task := mgr1.get_task(task_id1)) is not None
            and task.status == STATUS_DOWNLOADING
            and task.downloaded >= threshold,
            timeout=25.0,
            message="progress before simulated restart",
        )
        mgr1.pause(task_id1)
        paused = mgr1.get_task(task_id1)
        self.assertEqual(paused.status, STATUS_PAUSED)
        self.assertLess(paused.downloaded, len(data))
        meta_path = Path(self.tmp) / ".pixeldl" / "restart.bin.json"
        self.assertTrue(meta_path.exists())
        mgr1.shutdown()
        self.assertTrue((Path(self.tmp) / "restart.bin").exists())

        time.sleep(0.05)
        mark = len(srv.requests)
        bytes_before = srv.bytes_sent
        srv.delay = 0.0005

        mgr2 = self.make_manager(4)
        task_id2 = mgr2.add(url, self.tmp)
        task2 = self.wait_done(mgr2, task_id2)
        self.assertEqual(task2.status, STATUS_DONE, task2.error)
        self.assertEqual(task2.filename, "restart.bin")
        self.assertFalse((Path(self.tmp) / "restart (1).bin").exists())
        self.assertEqual(
            sha256_file(Path(self.tmp) / "restart.bin"), sha256_bytes(data)
        )
        self.assertFalse(meta_path.exists())

        starts: list[int] = []
        for req in srv.requests[mark:]:
            header = req["range"]
            if not header:
                continue
            m = re.match(r"bytes=(\d+)-(\d+)", header)
            if m:
                starts.append(int(m.group(1)))
        self.assertTrue(
            any(start > 0 for start in starts),
            f"expected a resumed Range request starting > 0, got {starts}",
        )
        served = srv.bytes_sent - bytes_before
        self.assertGreater(served, 0)
        self.assertLess(served, len(data))

    def test_5_404_sets_error_without_crashing(self) -> None:
        data = random.Random(555).randbytes(64 * 1024)
        srv = self.start_server(data=data, supports_range=True, delay=0.0)
        mgr = self.make_manager(4)
        task_id = mgr.add(srv.url("/missing.bin"), self.tmp)
        wait_until(
            lambda: (task := mgr.get_task(task_id)) is not None
            and task.status in (STATUS_DONE, STATUS_ERROR),
            timeout=10.0,
            message="404 task error state",
        )
        task = mgr.get_task(task_id)
        self.assertEqual(task.status, STATUS_ERROR)
        self.assertTrue(task.error.strip())
        self.assertEqual(task.total, 0)
        self.assertEqual(task.downloaded, 0)
        self.assertFalse((Path(self.tmp) / ".pixeldl" / "missing.bin.json").exists())

        # Manager must still work after a failed task.
        ok_id = mgr.add(srv.url("/files/ok.bin"), self.tmp)
        ok_task = self.wait_done(mgr, ok_id)
        self.assertEqual(ok_task.status, STATUS_DONE, ok_task.error)
        self.assertEqual(
            sha256_file(Path(self.tmp) / "ok.bin"), sha256_bytes(data)
        )

    def test_6_duplicate_filename_dedup(self) -> None:
        existing = Path(self.tmp) / "report.txt"
        existing.write_bytes(b"old content")
        data = random.Random(666).randbytes(60 * 1024)
        srv = self.start_server(
            data=data, supports_range=True, delay=0.0, chunk_size=16384
        )
        mgr = self.make_manager(2)
        task_id = mgr.add(srv.url("/report.txt"), self.tmp)
        task = self.wait_done(mgr, task_id)
        self.assertEqual(task.status, STATUS_DONE, task.error)
        self.assertEqual(task.filename, "report (1).txt")
        self.assertEqual(existing.read_bytes(), b"old content")
        new_path = Path(self.tmp) / "report (1).txt"
        self.assertTrue(new_path.exists())
        self.assertEqual(sha256_file(new_path), sha256_bytes(data))
        self.assertFalse(
            (Path(self.tmp) / ".pixeldl" / "report (1).txt.json").exists()
        )

    def test_7_get_tasks_snapshot_independence(self) -> None:
        data = random.Random(777).randbytes(1024 * 1024)
        srv = self.start_server(
            data=data, supports_range=True, delay=0.01, chunk_size=16384
        )
        mgr = self.make_manager(3)
        task_id = mgr.add(srv.url("/files/snapshot.bin"), self.tmp)
        wait_until(
            lambda: (task := mgr.get_task(task_id)) is not None
            and len(task.segments) > 0
            and task.downloaded >= 64 * 1024,
            timeout=15.0,
            message="task running with segments",
        )
        snapshot = mgr.get_tasks()
        self.assertEqual(len(snapshot), 1)
        info = snapshot[0]
        original_filename = info.filename
        original_segment_count = len(info.segments)

        info.status = "hacked"
        info.filename = "hacked.bin"
        info.total = -1
        info.downloaded = -1
        info.speed = -1.0
        info.eta = -1.0
        info.error = "hacked"
        for seg in info.segments:
            seg.start = -5
            seg.end = -1
            seg.pos = 987654321
        info.segments.clear()
        snapshot.clear()

        fresh = mgr.get_task(task_id)
        self.assertIsNotNone(fresh)
        self.assertNotEqual(fresh.status, "hacked")
        self.assertEqual(fresh.filename, original_filename)
        self.assertEqual(fresh.total, len(data))
        self.assertGreaterEqual(len(fresh.segments), original_segment_count)
        for seg in fresh.segments:
            self.assertGreaterEqual(seg.start, 0)
            self.assertLessEqual(seg.start, seg.end)
            self.assertLessEqual(seg.pos, seg.end + 1)
            self.assertNotEqual(seg.pos, 987654321)
        self.assertEqual(len(mgr.get_tasks()), 1)

        fresh.status = "mutated-again"
        again = mgr.get_task(task_id)
        self.assertIsNotNone(again)
        self.assertNotEqual(again.status, "mutated-again")

        task = self.wait_done(mgr, task_id)
        self.assertEqual(task.status, STATUS_DONE, task.error)
        self.assertEqual(
            sha256_file(Path(self.tmp) / "snapshot.bin"), sha256_bytes(data)
        )

    def test_8_content_disposition_filename_star(self) -> None:
        data = random.Random(888).randbytes(32 * 1024)
        cd = (
            'attachment; filename="fallback.txt"; '
            "filename*=UTF-8''%E4%B8%AD%E6%96%87%E6%B5%8B%E8%AF%95.txt"
        )
        srv = self.start_server(
            data=data, supports_range=True, delay=0.0, content_disposition=cd
        )
        mgr = self.make_manager(2)
        task_id = mgr.add(srv.url("/download"), self.tmp)
        task = self.wait_done(mgr, task_id)
        self.assertEqual(task.status, STATUS_DONE, task.error)
        self.assertEqual(task.filename, "中文测试.txt")
        target = Path(self.tmp) / "中文测试.txt"
        self.assertTrue(target.exists())
        self.assertEqual(sha256_file(target), sha256_bytes(data))
        self.assertFalse((Path(self.tmp) / "fallback.txt").exists())

    def test_9_retry_transient_503_then_succeed(self) -> None:
        data = random.Random(999).randbytes(512 * 1024)
        srv = self.start_server(
            data=data,
            supports_range=True,
            delay=0.001,
            chunk_size=16384,
            fail_worker_requests=1,
        )
        mgr = self.make_manager(4)
        task_id = mgr.add(srv.url("/files/retry.bin"), self.tmp)
        task = self.wait_done(mgr, task_id, timeout=15.0)
        self.assertEqual(task.status, STATUS_DONE, task.error)
        self.assertEqual(task.downloaded, len(data))
        self.assertEqual(srv.failures_served, 1)
        self.assertEqual(
            sha256_file(Path(self.tmp) / "retry.bin"), sha256_bytes(data)
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
