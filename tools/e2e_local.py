"""真实引擎 + 界面端到端验证：本地 Range 服务器 -> App -> 截图 -> 校验 SHA256。"""
import hashlib
import http.server
import os
import shutil
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import tkinter as tk
import app as A
from PIL import ImageGrab

DATA = os.urandom(24 * 1024 * 1024)
SHA = hashlib.sha256(DATA).hexdigest()
CHUNK = 32 * 1024
DELAY = 0.04
RANGES = []


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path != "/file.bin":
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"nope")
            return
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            RANGES.append(rng)
            spec = rng[6:]
            a, b = spec.split("-")
            a = int(a)
            b = int(b) if b else len(DATA) - 1
            b = min(b, len(DATA) - 1)
            if a > b:
                self.send_response(416)
                self.end_headers()
                return
            body = DATA[a:b + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {a}-{b}/{len(DATA)}")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Type", "application/octet-stream")
            self.end_headers()
            for i in range(0, len(body), CHUNK):
                try:
                    self.wfile.write(body[i:i + CHUNK])
                    self.wfile.flush()
                except Exception:
                    return
                time.sleep(DELAY)
        else:
            RANGES.append("FULL")
            self.send_response(200)
            self.send_header("Content-Length", str(len(DATA)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            self.wfile.write(DATA)


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
srv.daemon_threads = True
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
print("test server on", port)

SAVE_DIR = tempfile.mkdtemp(prefix="pixeldl_e2e_")
URL = f"http://127.0.0.1:{port}/file.bin"

A.set_dpi_aware()
root = tk.Tk()
root.withdraw()
A.init_fonts(root)
app = A.App(root, demo=False)
root.geometry("1180x760+20+10")
root.deiconify()
root.lift()
root.attributes("-topmost", True)

state = {"shot_running": False, "shot_done": False, "done_at": None, "t0": time.time()}


def grab(name):
    root.update_idletasks()
    root.update()
    x, y = root.winfo_rootx(), root.winfo_rooty()
    w, h = root.winfo_width(), root.winfo_height()
    ImageGrab.grab(bbox=(x - 8, y - 36, x + w + 8, y + h + 8)).save(
        os.path.join(ROOT, "assets", name))


def start():
    app.url_var.set(URL)
    app.dir_var.set(SAVE_DIR)
    app._on_add()
    state["t0"] = time.time()
    print("added task")


def poll():
    tasks = app.tasks
    now = time.time() - state["t0"]
    if not state["shot_running"] and tasks and now > 1.6:
        # 打印一下当前快照
        t = tasks[0]
        print(f"[t={now:.1f}s] status={t.status} downloaded={t.downloaded} "
              f"total={t.total} segs={len(t.segments)} speed={t.speed:.0f}")
        grab("e2e_downloading.png")
        state["shot_running"] = True
    if tasks and tasks[0].status in ("done", "error"):
        t = tasks[0]
        print(f"[t={now:.1f}s] FINAL status={t.status} err={t.error!r} segs={len(t.segments)}")
        grab("e2e_done.png")
        state["shot_done"] = True
        finish()
        return
    if now > 45:
        print("TIMEOUT", [(t.status, t.downloaded, t.total, t.error) for t in tasks])
        finish()
        return
    root.after(120, poll)


def finish():
    path = os.path.join(SAVE_DIR, "file.bin")
    ok = False
    if os.path.exists(path):
        h = hashlib.sha256(open(path, "rb").read()).hexdigest()
        size = os.path.getsize(path)
        ok = (h == SHA and size == len(DATA))
        print(f"file size={size} sha_match={h == SHA} ok={ok}")
    print("ranges received:", len(RANGES), "first:", RANGES[:3])
    print("meta exists:", os.path.exists(os.path.join(SAVE_DIR, ".pixeldl", "file.bin.json")))
    try:
        app.on_close()
    except Exception as exc:
        print("close error:", exc)
    srv.shutdown()
    shutil.rmtree(SAVE_DIR, ignore_errors=True)
    print("E2E_RESULT", "PASS" if ok else "FAIL")


root.after(900, start)
root.after(1200, poll)
root.mainloop()
