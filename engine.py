"""PixelDL download engine.

Standard-library-only HTTP downloader using IDM-style dynamic segmentation,
connection/worker reuse, resume checkpoints, speed/ETA estimation and retries.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import socket
import ssl
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

STATUS_QUEUED = "queued"
STATUS_DOWNLOADING = "downloading"
STATUS_PAUSED = "paused"
STATUS_DONE = "done"
STATUS_ERROR = "error"

MIN_SEGMENT_SIZE = 256 * 1024
READ_BLOCK = 64 * 1024
NETWORK_TIMEOUT = 15.0
MAX_RETRIES = 3
RETRY_DELAYS = (0.5, 1.0, 2.0)
USER_AGENT = "PixelDL/1.0"
META_DIR_NAME = ".pixeldl"

_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)
_FILENAME_STAR_RE = re.compile(r"filename\*\s*=\s*([^;]+)", re.IGNORECASE)
_FILENAME_RE = re.compile(r'filename\s*=\s*(?:"([^"]*)"|([^;]*))', re.IGNORECASE)
_INVALID_WIN_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_WIN_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    "COM1", "COM2", "COM3", "COM4", "COM5", "COM6", "COM7", "COM8", "COM9",
    "LPT1", "LPT2", "LPT3", "LPT4", "LPT5", "LPT6", "LPT7", "LPT8", "LPT9",
}


@dataclass
class Segment:
    start: int  # 段起始字节偏移（含）
    end: int    # 段结束字节偏移（含）
    pos: int    # 尚未下载的下一字节；已下载 start..pos-1

    @property
    def size(self) -> int:
        return self.end - self.start + 1

    @property
    def remaining(self) -> int:
        return self.end - self.pos + 1


@dataclass
class TaskInfo:
    id: str
    url: str
    save_dir: str
    filename: str
    total: int
    downloaded: int
    status: str
    speed: float
    eta: float | None
    error: str
    segments: list[Segment]


class _Stopped(Exception):
    """Worker was asked to stop (pause/remove/shutdown/over connection limit)."""


class _RetryableError(Exception):
    pass


class _NonRetryableError(Exception):
    pass


class _ProbeError(Exception):
    pass


@dataclass
class _ProbeResult:
    total: int | None
    range_supported: bool
    content_disposition: str | None
    final_url: str


class _Run:
    """Lifecycle context for one initialization/worker generation."""

    def __init__(self) -> None:
        self.stop = threading.Event()
        self.conns: set[http.client.HTTPConnection] = set()
        self.conns_lock = threading.Lock()
        self.workers: dict[int, threading.Thread] = {}
        self.threads: list[threading.Thread] = []
        self.init_thread: threading.Thread | None = None
        self.limit = 1


_ACQUIRE_DONE = object()
_ACQUIRE_STOP = object()


def _sanitize_filename(name: str | None) -> str:
    if not name:
        return "download"
    # Keep only the final path component for both Windows and POSIX separators.
    name = str(name).replace("\\", "/").split("/")[-1]
    name = _INVALID_WIN_CHARS_RE.sub("_", name)
    name = name.strip().rstrip(" .")
    if not name or name in (".", ".."):
        return "download"
    base = name.split(".")[0].upper()
    if base in _RESERVED_WIN_NAMES:
        name = "_" + name
    if len(name) > 200:
        stem, ext = os.path.splitext(name)
        if len(ext) > 20:
            ext = ""
        name = (stem[: max(1, 200 - len(ext))] + ext).rstrip(" .")
        if not name:
            name = "download"
    return name


def _filename_from_url(url: str) -> str | None:
    try:
        path = urlsplit(str(url)).path
    except Exception:
        return None
    if not path or path.endswith("/"):
        return None
    last = unquote(path.rsplit("/", 1)[-1])
    if not last.strip():
        return None
    return _sanitize_filename(last)


def _filename_from_content_disposition(header: str | None) -> str | None:
    if not header:
        return None
    m = _FILENAME_STAR_RE.search(header)
    if m:
        raw = m.group(1).strip().strip('"')
        parts = raw.split("'", 2)
        if len(parts) == 3:
            charset = parts[0].strip() or "utf-8"
            encoded = parts[2]
        else:
            charset = "utf-8"
            encoded = raw
        try:
            value = unquote(encoded, encoding=charset or "utf-8", errors="replace")
        except LookupError:
            value = unquote(encoded, encoding="utf-8", errors="replace")
        if value.strip():
            return _sanitize_filename(value)
    m = _FILENAME_RE.search(header)
    if m:
        value = m.group(1) if m.group(1) is not None else (m.group(2) or "")
        value = value.strip().strip('"')
        if value.strip():
            return _sanitize_filename(value)
    return None


def _make_connection(url: str, timeout: float,
                     proxy: tuple[str, int] | None = None) -> tuple[http.client.HTTPConnection, str]:
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    host = parts.hostname
    if not host or scheme not in ("http", "https"):
        raise _NonRetryableError("无效的 URL")
    try:
        port = parts.port
    except ValueError as exc:
        raise _NonRetryableError("无效的 URL 端口") from exc
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    use_proxy = (
        proxy is not None
        and scheme == "https"
        and host not in ("localhost", "127.0.0.1", "::1")
    )
    if scheme == "https":
        if use_proxy:
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(
                proxy[0], proxy[1], timeout=timeout, context=ssl.create_default_context()
            )
            conn.set_tunnel(host, port or 443)
        else:
            conn = http.client.HTTPSConnection(
                host, port or 443, timeout=timeout, context=ssl.create_default_context()
            )
    else:
        conn = http.client.HTTPConnection(host, port or 80, timeout=timeout)
    return conn, path


def _system_proxy() -> tuple[str, int] | None:
    """读取 Windows 系统代理（Clash 等开启“系统代理”时写入注册表）。
    未开启、解析失败或代理端口不可达时返回 None（调用方回退直连）。"""
    try:
        import winreg
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        )
        try:
            enabled = winreg.QueryValueEx(key, "ProxyEnable")[0]
        except FileNotFoundError:
            enabled = 0
        if not enabled:
            return None
        try:
            server = str(winreg.QueryValueEx(key, "ProxyServer")[0]).strip()
        except FileNotFoundError:
            return None
    except Exception:
        return None
    if not server:
        return None
    # ProxyServer 形如 "127.0.0.1:7897" 或 "http=127.0.0.1:7897;https=..."
    candidate = None
    if "=" in server:
        for part in server.split(";"):
            if "=" not in part:
                continue
            name, value = part.split("=", 1)
            name = name.strip().lower()
            if name in ("https", "http") and value.strip():
                candidate = value.strip()
                if name == "https":
                    break
    else:
        candidate = server
    if not candidate:
        return None
    for prefix in ("http://", "https://"):
        if candidate.lower().startswith(prefix):
            candidate = candidate[len(prefix):]
    candidate = candidate.strip("/")
    host, sep, port_s = candidate.rpartition(":")
    try:
        port = int(port_s) if sep else 80
    except ValueError:
        return None
    host = host.strip("[]")
    if not host:
        return None
    try:
        with socket.create_connection((host, port), timeout=0.8):
            pass
    except OSError:
        return None  # 代理未运行：回退直连
    return host, port

def _meta_dir(save_dir: str) -> Path:
    return Path(save_dir) / META_DIR_NAME


def _meta_path(save_dir: str, filename: str) -> Path:
    return _meta_dir(save_dir) / (filename + ".json")


def _read_meta(save_dir: str, filename: str) -> dict | None:
    path = _meta_path(save_dir, filename)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except (OSError, ValueError):
        pass
    return None


def _segments_from_meta(meta: dict, total: int) -> list[Segment] | None:
    """Validate and rebuild segments from checkpoint metadata."""
    raw = meta.get("segments")
    if not isinstance(raw, list) or not raw or total <= 0:
        return None
    segments: list[Segment] = []
    try:
        for item in raw:
            if not isinstance(item, dict):
                return None
            start = int(item["start"])
            end = int(item["end"])
            pos = int(item["pos"])
            if not (0 <= start <= end < total):
                return None
            if not (start <= pos <= end + 1):
                return None
            segments.append(Segment(start=start, end=end, pos=pos))
    except (KeyError, TypeError, ValueError):
        return None
    ordered = sorted(segments, key=lambda s: s.start)
    expected = 0
    for seg in ordered:
        if seg.start != expected:
            return None
        expected = seg.end + 1
    if expected != total:
        return None
    return segments


class DownloadManager:
    def __init__(self, connections: int = 8, proxy: str | tuple | None = "auto") -> None:
        try:
            value = int(connections)
        except (TypeError, ValueError):
            value = 8
        self._connections = max(1, min(32, value))
        self._proxy_setting = proxy
        self._lock = threading.RLock()
        self._tasks: dict[str, _Task] = {}
        self._shutdown = False
        self._timer_stop = threading.Event()
        self._timer_thread = threading.Thread(
            target=self._timer_loop, name="pixeldl-timer", daemon=True
        )
        self._timer_thread.start()

    def _get_connections(self) -> int:
        return self._connections

    def get_proxy(self) -> tuple[str, int] | None:
        """返回 https 连接使用的代理 (host, port)。"auto" 跟随 Windows 系统代理；不可用/未开启返回 None。"""
        setting = self._proxy_setting
        if setting is None or setting is False or setting == "":
            return None
        if setting == "auto":
            return _system_proxy()
        if isinstance(setting, (tuple, list)) and len(setting) == 2:
            try:
                return str(setting[0]), int(setting[1])
            except (TypeError, ValueError):
                return None
        if isinstance(setting, str):
            text = setting.strip()
            if not text:
                return None
            for prefix in ("http://", "https://"):
                if text.lower().startswith(prefix):
                    text = text[len(prefix):]
            text = text.strip("/")
            host, sep, port_s = text.rpartition(":")
            try:
                return host.strip("[]"), int(port_s) if sep else 80
            except ValueError:
                return None
        return None

    def set_connections(self, n: int) -> None:
        try:
            value = int(n)
        except (TypeError, ValueError):
            return
        value = max(1, min(32, value))
        with self._lock:
            self._connections = value
            tasks = list(self._tasks.values())
        for task in tasks:
            task.on_connections_changed()

    def add(self, url: str, save_dir: str, filename: str | None = None) -> str:
        task_id = uuid.uuid4().hex
        url = str(url)
        save_dir_str = str(save_dir)
        explicit = _sanitize_filename(filename) if filename is not None and str(filename).strip() else None

        valid = False
        try:
            parts = urlsplit(url)
            valid = parts.scheme.lower() in ("http", "https") and bool(parts.netloc)
        except Exception:
            valid = False

        if not valid:
            fallback = explicit or _filename_from_url(url) or "download"
            task = _Task(self, task_id, url, save_dir_str, fallback)
            task._explicit_filename = explicit
            task.status = STATUS_ERROR
            task.error = "不支持的 URL：仅支持 http/https"
            with self._lock:
                self._tasks[task_id] = task
            return task_id

        provisional = explicit or _filename_from_url(url) or "download"
        task = _Task(self, task_id, url, save_dir_str, provisional)
        task._explicit_filename = explicit
        with self._lock:
            self._tasks[task_id] = task
        task.start_initial()
        return task_id

    def pause(self, task_id: str) -> None:
        task = self._find(task_id)
        if task is not None:
            task.pause_task()

    def resume(self, task_id: str) -> None:
        task = self._find(task_id)
        if task is not None:
            task.resume_task()

    def remove(self, task_id: str, delete_file: bool = False) -> None:
        with self._lock:
            task = self._tasks.pop(task_id, None)
        if task is not None:
            task.stop_for_remove(delete_file)

    def get_tasks(self) -> list[TaskInfo]:
        with self._lock:
            tasks = list(self._tasks.values())
        now = time.monotonic()
        result: list[TaskInfo] = []
        for task in tasks:
            info = task.snapshot(now)
            if info is not None:
                result.append(info)
        return result

    def get_task(self, task_id: str) -> TaskInfo | None:
        task = self._find(task_id)
        if task is None:
            return None
        return task.snapshot(time.monotonic())

    def shutdown(self) -> None:
        with self._lock:
            if self._shutdown:
                return
            self._shutdown = True
            tasks = list(self._tasks.values())
        self._timer_stop.set()
        timer = self._timer_thread
        if timer is not None and timer is not threading.current_thread():
            timer.join(timeout=2.0)
        for task in tasks:
            try:
                task.stop_for_shutdown()
            except Exception:
                pass

    def _find(self, task_id: str) -> _Task | None:
        with self._lock:
            return self._tasks.get(task_id)

    def _timer_loop(self) -> None:
        while not self._timer_stop.wait(0.1):
            with self._lock:
                tasks = list(self._tasks.values())
            now = time.monotonic()
            for task in tasks:
                try:
                    task.tick(now)
                    task.periodic_save_if_due(now)
                except Exception:
                    pass


class _Task:
    def __init__(self, manager: DownloadManager, task_id: str, url: str, save_dir: str, filename: str) -> None:
        self._manager = manager
        self.id = task_id
        self.url = url
        self.save_dir = save_dir
        self.filename = filename
        self.total = 0
        self.downloaded = 0
        self.status = STATUS_QUEUED
        self.speed = 0.0
        self.eta: float | None = None
        self.error = ""

        self._segments: list[Segment] = []
        self._cond = threading.Condition(threading.RLock())
        self._control = threading.RLock()
        self._save_lock = threading.Lock()
        self._claimed: dict[int, tuple[_Run, int]] = {}
        self._run: _Run | None = None
        self._prepared = False
        self._unknown_total = False
        self._range_supported = False
        self._min_seg = MIN_SEGMENT_SIZE
        self._explicit_filename: str | None = None
        self._final_url = url
        self._removed = False
        self._samples: deque[tuple[float, int]] = deque()
        self._last_save = 0.0
        self._proxy: tuple[str, int] | None = None

    # ---------- public-ish task operations ----------

    def start_initial(self) -> None:
        with self._control:
            with self._cond:
                run = _Run()
                self._run = run
                self._claimed.clear()
                self.status = STATUS_QUEUED
                t = threading.Thread(
                    target=self._initialize,
                    args=(run,),
                    name=f"pixeldl-init-{self.id[:6]}",
                    daemon=True,
                )
                run.init_thread = t
            try:
                t.start()
            except RuntimeError:
                self._fail_task(run, "无法启动初始化线程")

    def pause_task(self) -> None:
        with self._control:
            with self._cond:
                if self.status not in (STATUS_QUEUED, STATUS_DOWNLOADING):
                    return
                run = self._run
                if run is not None:
                    run.stop.set()
                self.status = STATUS_PAUSED
                self.speed = 0.0
                self.eta = None
                self._samples.clear()
                self._run = None
                self._claimed.clear()
                self._cond.notify_all()
            self._close_run_conns(run)
            self._join_run(run, 3.0)
            self._save_checkpoint(force=True)

    def resume_task(self) -> None:
        with self._control:
            with self._cond:
                if self.status not in (STATUS_PAUSED, STATUS_ERROR):
                    return
                prev_run = self._run
                prepared = self._prepared
                self.error = ""
                self.speed = 0.0
                self.eta = None
                self._samples.clear()
                if prev_run is not None:
                    prev_run.stop.set()
                self._cond.notify_all()
            self._close_run_conns(prev_run)
            self._join_run(prev_run, 2.0)

            start_thread: threading.Thread | None = None
            run: _Run
            with self._cond:
                if self.status not in (STATUS_PAUSED, STATUS_ERROR):
                    return
                run = _Run()
                self._run = run
                self._claimed.clear()
                if not prepared:
                    self.status = STATUS_QUEUED
                    t = threading.Thread(
                        target=self._initialize,
                        args=(run,),
                        name=f"pixeldl-init-{self.id[:6]}",
                        daemon=True,
                    )
                    run.init_thread = t
                    start_thread = t
                else:
                    self.status = STATUS_DOWNLOADING
                    self._reset_speed_locked()
                    self._cond.notify_all()

            if start_thread is not None:
                try:
                    start_thread.start()
                except RuntimeError:
                    self._fail_task(run, "无法启动初始化线程")
                return

            finished = False
            with self._cond:
                if (
                    self._run is run
                    and self.status == STATUS_DOWNLOADING
                    and not self._unknown_total
                    and self.total > 0
                    and self._all_done_locked()
                ):
                    finished = self._mark_done_locked()
            if finished:
                self._delete_meta()
            else:
                self._spawn_workers(run)

    def stop_for_remove(self, delete_file: bool) -> None:
        with self._control:
            with self._cond:
                run = self._run
                self._removed = True
                if run is not None:
                    run.stop.set()
                self._run = None
                self._claimed.clear()
                self._cond.notify_all()
            self._close_run_conns(run)
            self._join_run(run, 3.0)
            self._delete_meta()
            if delete_file:
                path = Path(self.save_dir) / self.filename
                for _ in range(20):
                    try:
                        if path.exists():
                            path.unlink()
                        break
                    except OSError:
                        time.sleep(0.05)

    def stop_for_shutdown(self) -> None:
        with self._control:
            with self._cond:
                run = self._run
                if run is not None:
                    run.stop.set()
                self._run = None
                self._claimed.clear()
                self._cond.notify_all()
            self._close_run_conns(run)
            self._join_run(run, 3.0)
            with self._cond:
                if self.status in (STATUS_QUEUED, STATUS_DOWNLOADING):
                    self.status = STATUS_PAUSED
                    self.speed = 0.0
                    self.eta = None
                    self._samples.clear()
                    self._cond.notify_all()
            self._save_checkpoint(force=True)

    def on_connections_changed(self) -> None:
        with self._cond:
            run = self._run
            if run is None or run.stop.is_set() or self.status != STATUS_DOWNLOADING:
                return
        self._spawn_workers(run)

    def snapshot(self, now: float) -> TaskInfo:
        with self._cond:
            speed = self.speed if self.status == STATUS_DOWNLOADING else 0.0
            eta: float | None = None
            if self.status == STATUS_DOWNLOADING and self.total > 0 and speed > 0:
                eta = max(0.0, (self.total - self.downloaded) / speed)
            return TaskInfo(
                id=self.id,
                url=self.url,
                save_dir=self.save_dir,
                filename=self.filename,
                total=self.total,
                downloaded=self.downloaded,
                status=self.status,
                speed=speed,
                eta=eta,
                error=self.error,
                segments=[Segment(s.start, s.end, s.pos) for s in self._segments],
            )

    def tick(self, now: float) -> None:
        with self._cond:
            if self.status != STATUS_DOWNLOADING:
                return
            self._samples.append((now, self.downloaded))
            while len(self._samples) > 1 and now - self._samples[0][0] > 2.5:
                self._samples.popleft()
            if len(self._samples) > 64:
                self._samples.popleft()
            t0, b0 = self._samples[0]
            t1, b1 = self._samples[-1]
            dt = t1 - t0
            if dt > 0.05:
                rate = max(0.0, (b1 - b0) / dt)
                if self.speed <= 0.0:
                    self.speed = rate
                else:
                    self.speed = 0.5 * self.speed + 0.5 * rate
                if self.speed < 1e-6:
                    self.speed = 0.0
                if self.total > 0 and self.speed > 0:
                    self.eta = max(0.0, (self.total - self.downloaded) / self.speed)
                else:
                    self.eta = None

    def periodic_save_if_due(self, now: float) -> None:
        with self._cond:
            if (
                self.status != STATUS_DOWNLOADING
                or not self._prepared
                or self._unknown_total
                or self.total <= 0
                or not self._segments
            ):
                return
            if now - self._last_save < 0.5:
                return
            self._last_save = now
        self._save_checkpoint(force=False)

    # ---------- initialization / probe ----------

    def _initialize(self, run: _Run) -> None:
        try:
            probe = self._probe(run)
        except _Stopped:
            return
        except _ProbeError as exc:
            with self._cond:
                if self._run is run and self.status == STATUS_QUEUED:
                    self.status = STATUS_ERROR
                    self.error = str(exc) or "探测失败"
                    self.speed = 0.0
                    self.eta = None
                    self._cond.notify_all()
            return

        with self._control:
            with self._cond:
                if self._run is not run or run.stop.is_set() or self.status != STATUS_QUEUED:
                    return
            try:
                self._prepare_from_probe(run, probe)
            except _Stopped:
                return
            except Exception as exc:
                self._fail_task(run, f"准备下载失败: {exc}")

    def _probe(self, run: _Run) -> _ProbeResult:
        setting = self._manager._proxy_setting
        self._proxy = None if setting == "auto" else self._manager.get_proxy()
        url = self.url
        proxy_tried = False
        for _ in range(6):
            conn: http.client.HTTPConnection | None = None
            resp: http.client.HTTPResponse | None = None
            try:
                conn, path = _make_connection(url, NETWORK_TIMEOUT, self._proxy)
                self._register_conn(run, conn)
                conn.request(
                    "GET",
                    path,
                    headers={
                        "User-Agent": USER_AGENT,
                        "Range": "bytes=0-0",
                        "Accept": "*/*",
                        "Connection": "close",
                    },
                )
                resp = conn.getresponse()
                status = resp.status
                if status in (301, 302, 303, 307, 308):
                    loc = resp.getheader("Location")
                    if not loc:
                        raise _ProbeError(f"HTTP {status} 重定向缺少 Location")
                    url = urljoin(url, loc)
                    continue
                cd = resp.getheader("Content-Disposition")
                if status == 206:
                    cr = resp.getheader("Content-Range")
                    m = _CONTENT_RANGE_RE.match(cr or "")
                    if m and m.group(3) != "*":
                        total = int(m.group(3))
                        final_url = url
                        return _ProbeResult(
                            total=total,
                            range_supported=True,
                            content_disposition=cd,
                            final_url=final_url,
                        )
                    return _ProbeResult(
                        total=None,
                        range_supported=False,
                        content_disposition=cd,
                        final_url=url,
                    )
                if status == 200:
                    cl = (resp.getheader("Content-Length") or "").strip()
                    total = int(cl) if cl.isdigit() else None
                    return _ProbeResult(
                        total=total,
                        range_supported=False,
                        content_disposition=cd,
                        final_url=url,
                    )
                if status == 416:
                    cr = (resp.getheader("Content-Range") or "").strip()
                    if cr == "*/0":
                        return _ProbeResult(
                            total=0,
                            range_supported=True,
                            content_disposition=cd,
                            final_url=url,
                        )
                    raise _ProbeError("HTTP 416")
                if 400 <= status < 500:
                    raise _ProbeError(f"HTTP {status} {resp.reason}".strip())
                raise _ProbeError(f"HTTP {status} {resp.reason}".strip())
            except (_ProbeError, _Stopped, _NonRetryableError):
                raise
            except (OSError, http.client.HTTPException, TimeoutError) as exc:
                if run.stop.is_set():
                    raise _Stopped() from exc
                if (self._proxy is None and not proxy_tried
                        and self._manager._proxy_setting == "auto"):
                    proxy_tried = True
                    fallback = _system_proxy()
                    if fallback is not None:
                        self._proxy = fallback
                        continue
                raise _ProbeError(f"网络错误: {exc}") from exc
            finally:
                if resp is not None:
                    try:
                        resp.close()
                    except Exception:
                        pass
                if conn is not None:
                    self._unregister_conn(run, conn)
                    try:
                        conn.close()
                    except Exception:
                        pass
        raise _ProbeError("重定向次数过多")

    def _prepare_from_probe(self, run: _Run, probe: _ProbeResult) -> None:
        save_dir = Path(self.save_dir)
        save_dir.mkdir(parents=True, exist_ok=True)

        base_name: str | None = None
        if self._explicit_filename:
            base_name = self._explicit_filename
        else:
            base_name = _filename_from_content_disposition(probe.content_disposition)
            if not base_name:
                base_name = _filename_from_url(probe.final_url) or _filename_from_url(self.url)
            base_name = _sanitize_filename(base_name or "download")

        unknown = probe.total is None
        if unknown:
            total = 0
            range_supported = False
        else:
            total = int(probe.total)
            range_supported = bool(probe.range_supported and total > 0)

        filename, resumed = self._resolve_target(save_dir, base_name, total)
        path = save_dir / filename

        if resumed is not None:
            segments = resumed
            downloaded = sum(seg.pos - seg.start for seg in segments)
            fresh = False
        else:
            segments = [Segment(0, total - 1, 0)] if (not unknown and total > 0) else []
            downloaded = 0
            fresh = True

        if unknown:
            if fresh or not path.exists():
                with open(path, "wb"):
                    pass
        elif total > 0:
            with open(path, "wb" if fresh else "r+b") as fh:
                fh.truncate(total)
        else:
            if fresh or not path.exists():
                with open(path, "wb"):
                    pass

        conns = max(1, self._manager._get_connections())
        if unknown:
            min_seg = MIN_SEGMENT_SIZE
        else:
            min_seg = max(MIN_SEGMENT_SIZE, total // (conns * 4)) if total > 0 else MIN_SEGMENT_SIZE

        done_now = False
        with self._cond:
            if self._run is not run or run.stop.is_set() or self.status != STATUS_QUEUED:
                return
            self.filename = filename
            self._final_url = probe.final_url
            self.total = total
            self.downloaded = downloaded
            self._segments = segments
            self._unknown_total = unknown
            self._range_supported = range_supported
            self._min_seg = min_seg
            self._prepared = True
            self.error = ""
            self._last_save = time.monotonic()
            self._reset_speed_locked()
            if not unknown and (total == 0 or self._all_done_locked()):
                self.status = STATUS_DONE
                self.speed = 0.0
                self.eta = None
                self._samples.clear()
                done_now = True
            else:
                self.status = STATUS_DOWNLOADING
            self._cond.notify_all()

        if done_now:
            self._delete_meta()
            return

        self._save_checkpoint(force=True)
        self._spawn_workers(run)

    def _resolve_target(
        self, save_dir: Path, base_name: str, total: int
    ) -> tuple[str, list[Segment] | None]:
        stem, ext = os.path.splitext(base_name)
        for i in range(10000):
            name = base_name if i == 0 else f"{stem} ({i}){ext}"
            path = save_dir / name
            meta = _read_meta(self.save_dir, name)
            meta_match = bool(
                meta is not None
                and str(meta.get("url", "")) == self.url
                and meta.get("total") == total
            )
            if meta_match and total > 0 and path.exists():
                segments = _segments_from_meta(meta, total)
                if segments is not None:
                    return name, segments
                continue
            if path.exists():
                continue
            if meta is not None and not meta_match:
                continue
            return name, None
        return base_name, None

    # ---------- scheduling / workers ----------

    def _desired_workers_locked(self) -> int:
        conns = max(1, self._manager._get_connections())
        if self._unknown_total or not self._range_supported or self.total <= 0:
            return 1
        pieces = max(1, self.total // max(1, self._min_seg))
        return max(1, min(conns, pieces))

    def _spawn_workers(self, run: _Run) -> None:
        with self._cond:
            if self._run is not run or run.stop.is_set() or self.status != STATUS_DOWNLOADING:
                return
            desired = self._desired_workers_locked()
            run.limit = desired
            for ord_, thread in list(run.workers.items()):
                if not thread.is_alive():
                    del run.workers[ord_]
            for ord_ in range(desired):
                if ord_ in run.workers:
                    continue
                thread = threading.Thread(
                    target=self._worker_entry,
                    args=(run, ord_),
                    name=f"pixeldl-{self.id[:6]}-{ord_}",
                    daemon=True,
                )
                run.workers[ord_] = thread
                run.threads.append(thread)
                try:
                    thread.start()
                except RuntimeError:
                    del run.workers[ord_]
            self._cond.notify_all()

    def _worker_entry(self, run: _Run, ordinal: int) -> None:
        file = None
        try:
            if not self._unknown_total:
                path = Path(self.save_dir) / self.filename
                file = open(path, "r+b", buffering=0)
                self._segment_worker_loop(run, ordinal, file)
            else:
                path = Path(self.save_dir) / self.filename
                file = open(path, "r+b", buffering=0)
                self._stream_worker_loop(run, ordinal, file)
        except Exception as exc:
            self._fail_task(run, f"下载线程异常: {exc}")
        finally:
            if file is not None:
                try:
                    file.close()
                except OSError:
                    pass
            with self._cond:
                current = threading.current_thread()
                if run.workers.get(ordinal) is current:
                    del run.workers[ordinal]
                self._cond.notify_all()

    def _segment_worker_loop(self, run: _Run, ordinal: int, file) -> None:
        while True:
            job = self._acquire_job(run, ordinal)
            if job is _ACQUIRE_DONE or job is _ACQUIRE_STOP:
                return
            outcome = "error"
            try:
                outcome = self._process_segment_job(run, int(job), file, ordinal)
            finally:
                self._release_job(int(job), run, ordinal)
            if outcome in ("stopped", "error"):
                return

    def _acquire_job(self, run: _Run, ordinal: int):
        with self._cond:
            while True:
                if run.stop.is_set() or self._run is not run:
                    return _ACQUIRE_STOP
                if ordinal >= run.limit:
                    return _ACQUIRE_STOP
                if self.status != STATUS_DOWNLOADING:
                    return _ACQUIRE_STOP
                if not self._segments or self._all_done_locked():
                    return _ACQUIRE_DONE
                candidates: list[int] = []
                any_remaining = False
                for i, seg in enumerate(self._segments):
                    if seg.remaining <= 0:
                        continue
                    any_remaining = True
                    if i in self._claimed:
                        if self._range_supported and seg.remaining >= 2 * self._min_seg:
                            candidates.append(i)
                    else:
                        candidates.append(i)
                if not candidates:
                    if not any_remaining:
                        return _ACQUIRE_DONE
                    self._cond.wait(0.1)
                    continue
                best = max(
                    candidates,
                    key=lambda i: (
                        self._segments[i].remaining,
                        0 if i not in self._claimed else -1,
                    ),
                )
                seg = self._segments[best]
                if self._range_supported and seg.remaining >= 2 * self._min_seg:
                    mid = seg.pos + seg.remaining // 2 - 1
                    new_seg = Segment(start=mid + 1, end=seg.end, pos=mid + 1)
                    seg.end = mid
                    self._segments.append(new_seg)
                    new_idx = len(self._segments) - 1
                    self._claimed[new_idx] = (run, ordinal)
                    self._cond.notify_all()
                    return new_idx
                self._claimed[best] = (run, ordinal)
                self._cond.notify_all()
                return best

    def _release_job(self, idx: int, run: _Run, ordinal: int) -> None:
        finished_now = False
        with self._cond:
            if self._claimed.get(idx) == (run, ordinal):
                del self._claimed[idx]
            if (
                self._run is run
                and self.status == STATUS_DOWNLOADING
                and self.total > 0
                and self._all_done_locked()
            ):
                finished_now = self._mark_done_locked()
            self._cond.notify_all()
        if finished_now:
            self._delete_meta()

    def _process_segment_job(self, run: _Run, idx: int, file, ordinal: int) -> str:
        failures = 0
        while True:
            with self._cond:
                if run.stop.is_set() or self._run is not run or ordinal >= run.limit:
                    return "stopped"
                seg = self._segments[idx]
                if seg.remaining <= 0:
                    return "completed"
                before = seg.pos
            try:
                self._fetch_range_once(run, seg, file, ordinal)
            except _Stopped:
                return "stopped"
            except _NonRetryableError as exc:
                self._fail_task(run, str(exc))
                return "error"
            except _RetryableError as exc:
                failures += 1
                if failures > MAX_RETRIES:
                    self._fail_task(run, f"{exc}（重试 {MAX_RETRIES} 次后失败）")
                    return "error"
                if run.stop.wait(RETRY_DELAYS[failures - 1]):
                    return "stopped"
                continue

            with self._cond:
                if run.stop.is_set() or self._run is not run:
                    return "stopped"
                if seg.remaining <= 0:
                    return "completed"
                no_progress = seg.pos == before
                if not no_progress:
                    failures = 0
            if no_progress:
                failures += 1
                if failures > MAX_RETRIES:
                    self._fail_task(run, f"服务器未返回数据（重试 {MAX_RETRIES} 次后失败）")
                    return "error"
                if run.stop.wait(RETRY_DELAYS[failures - 1]):
                    return "stopped"
            # Otherwise loop to request the remainder (server may truncate ranges).

    def _fetch_range_once(self, run: _Run, seg: Segment, file, ordinal: int) -> None:
        with self._cond:
            if run.stop.is_set() or self._run is not run or ordinal >= run.limit:
                raise _Stopped()
            if seg.remaining <= 0:
                return
            start = seg.pos
            end = seg.end

        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Connection": "close",
        }
        if self._range_supported:
            headers["Range"] = f"bytes={start}-{end}"
        conn: http.client.HTTPConnection | None = None
        resp: http.client.HTTPResponse | None = None
        try:
            conn, path = _make_connection(self._final_url, NETWORK_TIMEOUT, self._proxy)
            self._register_conn(run, conn)
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            status = resp.status

            if status == 206:
                cr = resp.getheader("Content-Range")
                m = _CONTENT_RANGE_RE.match(cr or "")
                if not m:
                    raise _RetryableError("206 响应缺少 Content-Range")
                r_start = int(m.group(1))
                r_end = int(m.group(2))
                r_total = m.group(3)
                if r_total != "*" and self.total > 0 and int(r_total) != self.total:
                    raise _NonRetryableError("服务器文件大小已变化")
                if r_end < r_start or r_start > start or r_end < start:
                    raise _RetryableError("Content-Range 与请求范围不匹配")
                skip = start - r_start
                required_end = min(r_end, end)
                required_body = required_end - r_start + 1
            elif status == 200:
                cl = (resp.getheader("Content-Length") or "").strip()
                if cl.isdigit() and self.total > 0 and int(cl) != self.total:
                    raise _NonRetryableError("服务器文件大小已变化")
                skip = start
                required_body = end + 1
            elif 400 <= status < 500:
                raise _NonRetryableError(f"HTTP {status} {resp.reason}".strip())
            else:
                raise _RetryableError(f"HTTP {status} {resp.reason}".strip())

            read1 = getattr(resp, "read1", None)
            consumed = 0
            skip_left = skip
            completed = False
            while consumed < required_body:
                if run.stop.is_set():
                    raise _Stopped()
                if read1 is not None:
                    chunk = read1(READ_BLOCK)
                else:
                    chunk = resp.read(READ_BLOCK)
                if not chunk:
                    break
                take = min(len(chunk), required_body - consumed)
                chunk = chunk[:take]
                consumed += take
                if skip_left > 0:
                    drop = min(skip_left, len(chunk))
                    skip_left -= drop
                    chunk = chunk[drop:]
                if chunk:
                    if self._write_segment_chunk(run, seg, file, chunk, ordinal):
                        completed = True
                        break
            if not completed:
                with self._cond:
                    if seg.remaining <= 0:
                        completed = True
            if not completed and consumed < required_body:
                if run.stop.is_set():
                    raise _Stopped()
                raise _RetryableError("连接中断或响应不完整")
        except (_Stopped, _RetryableError, _NonRetryableError):
            raise
        except (OSError, http.client.HTTPException, TimeoutError) as exc:
            if run.stop.is_set():
                raise _Stopped() from exc
            raise _RetryableError(f"网络错误: {exc}") from exc
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
            if conn is not None:
                self._unregister_conn(run, conn)
                try:
                    conn.close()
                except Exception:
                    pass

    def _write_segment_chunk(self, run: _Run, seg: Segment, file, data: bytes, ordinal: int) -> bool:
        with self._cond:
            if run.stop.is_set() or self._run is not run or ordinal >= run.limit:
                raise _Stopped()
            if seg.remaining <= 0:
                return True
            allow = seg.end - seg.pos + 1
            part = data[:allow]
            try:
                file.seek(seg.pos)
                view = memoryview(part)
                while view:
                    written = file.write(view)
                    if not written:
                        raise OSError("写入返回 0")
                    view = view[written:]
            except OSError as exc:
                raise _NonRetryableError(f"写入文件失败: {exc}") from exc
            seg.pos += len(part)
            self.downloaded += len(part)
            return seg.pos > seg.end

    def _stream_worker_loop(self, run: _Run, ordinal: int, file) -> None:
        failures = 0
        while True:
            with self._cond:
                if run.stop.is_set() or self._run is not run or ordinal >= run.limit:
                    return
            try:
                self._fetch_stream_once(run, file, ordinal)
            except _Stopped:
                return
            except _NonRetryableError as exc:
                self._fail_task(run, str(exc))
                return
            except _RetryableError as exc:
                failures += 1
                if failures > MAX_RETRIES:
                    self._fail_task(run, f"{exc}（重试 {MAX_RETRIES} 次后失败）")
                    return
                if run.stop.wait(RETRY_DELAYS[failures - 1]):
                    return
                continue
            self._finish_unknown(run)
            return

    def _fetch_stream_once(self, run: _Run, file, ordinal: int) -> None:
        with self._cond:
            if run.stop.is_set() or self._run is not run or ordinal >= run.limit:
                raise _Stopped()
            skip = self.downloaded
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Connection": "close",
        }
        conn: http.client.HTTPConnection | None = None
        resp: http.client.HTTPResponse | None = None
        try:
            conn, path = _make_connection(self._final_url, NETWORK_TIMEOUT, self._proxy)
            self._register_conn(run, conn)
            conn.request("GET", path, headers=headers)
            resp = conn.getresponse()
            status = resp.status
            if status == 200:
                pass
            elif 400 <= status < 500:
                raise _NonRetryableError(f"HTTP {status} {resp.reason}".strip())
            else:
                raise _RetryableError(f"HTTP {status} {resp.reason}".strip())
            read1 = getattr(resp, "read1", None)
            skip_left = skip
            while True:
                if run.stop.is_set():
                    raise _Stopped()
                if read1 is not None:
                    chunk = read1(READ_BLOCK)
                else:
                    chunk = resp.read(READ_BLOCK)
                if not chunk:
                    break
                if skip_left > 0:
                    drop = min(skip_left, len(chunk))
                    skip_left -= drop
                    chunk = chunk[drop:]
                if chunk:
                    self._write_stream_chunk(run, file, chunk, ordinal)
            if run.stop.is_set():
                raise _Stopped()
            if skip_left > 0:
                raise _RetryableError("响应长度小于已下载进度")
        except (_Stopped, _RetryableError, _NonRetryableError):
            raise
        except (OSError, http.client.HTTPException, TimeoutError) as exc:
            if run.stop.is_set():
                raise _Stopped() from exc
            raise _RetryableError(f"网络错误: {exc}") from exc
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass
            if conn is not None:
                self._unregister_conn(run, conn)
                try:
                    conn.close()
                except Exception:
                    pass

    def _write_stream_chunk(self, run: _Run, file, data: bytes, ordinal: int) -> None:
        with self._cond:
            if run.stop.is_set() or self._run is not run or ordinal >= run.limit:
                raise _Stopped()
            offset = self.downloaded
            try:
                file.seek(offset)
                view = memoryview(data)
                while view:
                    written = file.write(view)
                    if not written:
                        raise OSError("写入返回 0")
                    view = view[written:]
            except OSError as exc:
                raise _NonRetryableError(f"写入文件失败: {exc}") from exc
            self.downloaded += len(data)

    def _finish_unknown(self, run: _Run) -> None:
        finished = False
        with self._cond:
            if self._run is not run or self.status != STATUS_DOWNLOADING:
                return
            self.total = self.downloaded
            if self.downloaded > 0:
                self._segments = [Segment(0, self.downloaded - 1, self.downloaded)]
            else:
                self._segments = []
            self._unknown_total = False
            finished = self._mark_done_locked()
        if finished:
            self._delete_meta()

    # ---------- state helpers ----------

    def _all_done_locked(self) -> bool:
        return bool(self._segments) and all(seg.remaining <= 0 for seg in self._segments)

    def _mark_done_locked(self) -> bool:
        if self.status == STATUS_DONE:
            return False
        self.status = STATUS_DONE
        self.speed = 0.0
        self.eta = None
        self.error = ""
        self._samples.clear()
        self._cond.notify_all()
        return True

    def _reset_speed_locked(self) -> None:
        self.speed = 0.0
        self.eta = None
        self._samples.clear()
        self._samples.append((time.monotonic(), self.downloaded))

    def _fail_task(self, run: _Run, message: str) -> None:
        with self._cond:
            if self._run is not run or self.status not in (STATUS_QUEUED, STATUS_DOWNLOADING):
                return
            run.stop.set()
            self.status = STATUS_ERROR
            self.error = (message or "下载失败").strip()[:500]
            self.speed = 0.0
            self.eta = None
            self._samples.clear()
            self._cond.notify_all()
        self._close_run_conns(run)
        self._save_checkpoint(force=True)

    # ---------- connection helpers ----------

    def _register_conn(self, run: _Run, conn: http.client.HTTPConnection) -> None:
        with run.conns_lock:
            if run.stop.is_set():
                try:
                    conn.close()
                except Exception:
                    pass
                raise _Stopped()
            run.conns.add(conn)

    def _unregister_conn(self, run: _Run, conn: http.client.HTTPConnection) -> None:
        with run.conns_lock:
            run.conns.discard(conn)

    def _close_run_conns(self, run: _Run | None) -> None:
        if run is None:
            return
        run.stop.set()
        with run.conns_lock:
            conns = list(run.conns)
            run.conns.clear()
        for conn in conns:
            try:
                conn.close()
            except Exception:
                pass

    def _join_run(self, run: _Run | None, timeout: float) -> None:
        if run is None:
            return
        run.stop.set()
        self._close_run_conns(run)
        with self._cond:
            threads = list(run.threads)
            if run.init_thread is not None:
                threads.append(run.init_thread)
        deadline = time.monotonic() + timeout
        current = threading.current_thread()
        for thread in threads:
            if thread is current:
                continue
            remaining = max(0.0, deadline - time.monotonic())
            try:
                thread.join(remaining)
            except RuntimeError:
                pass

    # ---------- checkpoint persistence ----------

    def _save_checkpoint(self, force: bool = False) -> None:
        with self._save_lock:
            with self._cond:
                if self._removed or self.status == STATUS_DONE:
                    return
                if not force and self.status != STATUS_DOWNLOADING:
                    return
                if not self._prepared or self._unknown_total or self.total <= 0 or not self._segments:
                    return
                data = {
                    "id": self.id,
                    "url": self.url,
                    "filename": self.filename,
                    "total": self.total,
                    "segments": [
                        {"start": seg.start, "end": seg.end, "pos": seg.pos}
                        for seg in self._segments
                    ],
                    "saved_at": time.time(),
                }
                self._last_save = time.monotonic()
            meta_dir = _meta_dir(self.save_dir)
            meta_path = _meta_path(self.save_dir, self.filename)
            tmp_path = meta_path.with_name(meta_path.name + ".tmp")
            try:
                meta_dir.mkdir(parents=True, exist_ok=True)
                with open(tmp_path, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, ensure_ascii=False, indent=2)
                    fh.flush()
                os.replace(tmp_path, meta_path)
            except OSError:
                try:
                    if tmp_path.exists():
                        tmp_path.unlink()
                except OSError:
                    pass

    def _delete_meta(self) -> None:
        with self._save_lock:
            filename = self.filename
            meta_path = _meta_path(self.save_dir, filename)
            tmp_path = meta_path.with_name(meta_path.name + ".tmp")
            for path in (meta_path, tmp_path):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
