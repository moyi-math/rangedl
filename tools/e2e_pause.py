"""UI 层面的暂停/继续/删除 + 断点元数据验证。"""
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

DATA = os.urandom(16 * 1024 * 1024)
SHA = hashlib.sha256(DATA).hexdigest()
CHUNK = 32 * 1024
DELAY = 0.04


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path != "/file.bin":
            self.send_response(404)
            self.end_headers()
            return
        rng = self.headers.get("Range")
        if rng and rng.startswith("bytes="):
            spec = rng[6:]
            aa, bb = spec.split("-")
            a = int(aa)
            b = int(bb) if bb else len(DATA) - 1
            b = min(b, len(DATA) - 1)
            body = DATA[a:b + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {a}-{b}/{len(DATA)}")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
        else:
            body = DATA
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
        for i in range(0, len(body), CHUNK):
            try:
                self.wfile.write(body[i:i + CHUNK])
                self.wfile.flush()
            except Exception:
                return
            time.sleep(DELAY)


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
srv.daemon_threads = True
port = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()
SAVE_DIR = tempfile.mkdtemp(prefix="pixeldl_e2e2_")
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

results = []
meta_path = os.path.join(SAVE_DIR, ".pixeldl", "file.bin.json")
target = os.path.join(SAVE_DIR, "file.bin")


def grab(name):
    root.update_idletasks()
    root.update()
    x, y = root.winfo_rootx(), root.winfo_rooty()
    w, h = root.winfo_width(), root.winfo_height()
    ImageGrab.grab(bbox=(x - 8, y - 36, x + w + 8, y + h + 8)).save(
        os.path.join(ROOT, "assets", name))


def tasks():
    return app.tasks


def phase1():
    app.url_var.set(URL)
    app.dir_var.set(SAVE_DIR)
    app._on_add()
    root.after(1200, phase2)


def phase2():
    ts = tasks()
    if not ts:
        results.append(("add", False))
        finish()
        return
    tid = ts[0].id
    results.append(("downloading_before_pause", ts[0].status == "downloading"))
    app._task_action("pause", tid)
    root.after(500, phase3)


def phase3():
    ts = tasks()
    t = ts[0]
    ok = t.status == "paused" and os.path.exists(meta_path) and t.speed == 0.0
    results.append(("paused_with_meta", ok))
    grab("e2e_paused.png")
    app._task_action("resume", t.id)
    root.after(400, phase4)


def phase4(start=0):
    ts = tasks()
    t = ts[0]
    if t.status == "done":
        h = hashlib.sha256(open(target, "rb").read()).hexdigest()
        results.append(("resume_to_done_sha", h == SHA))
        results.append(("meta_removed_after_done", not os.path.exists(meta_path)))
        root.after(300, phase5)
    elif t.status == "error" or (time.time() - start > 30 and start):
        results.append(("resume_to_done_sha", False))
        finish()
    else:
        root.after(120, lambda: phase4(start or time.time()))


def phase5():
    # 再添加一个同 URL 任务 -> 会生成 file (1).bin；下载中删除它
    app.url_var.set(URL)
    app.dir_var.set(SAVE_DIR)
    app._on_add()
    root.after(900, phase6)


def phase6():
    ts = tasks()
    if len(ts) < 2:
        results.append(("second_task_added", False))
        finish()
        return
    new = ts[-1]
    name = new.filename
    app._task_action("delete", new.id)
    root.after(500, lambda: phase7(name))


def phase7(name):
    ts = tasks()
    ok = (len(ts) == 1 and ts[0].filename == "file.bin")
    results.append(("deleted_task_removed", ok))
    p = os.path.join(SAVE_DIR, name)
    results.append(("deleted_file_removed", not os.path.exists(p)))
    results.append(("deleted_meta_removed", not os.path.exists(os.path.join(SAVE_DIR, ".pixeldl", name + ".json"))))
    finish()


def finish():
    print("RESULTS:")
    for k, v in results:
        print(f"  {k}: {'OK' if v else 'FAIL'}")
    allok = all(v for _, v in results) and len(results) >= 7
    try:
        app.on_close()
    except Exception as exc:
        print("close error:", exc)
    srv.shutdown()
    shutil.rmtree(SAVE_DIR, ignore_errors=True)
    print("E2E_PAUSE_RESULT", "PASS" if allok else "FAIL")


root.after(800, phase1)
root.mainloop()
