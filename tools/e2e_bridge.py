"""本地桥接测试：模拟 Chrome 扩展调用 http://127.0.0.1:53996，验证下载任务被接管。

流程：起本地 Range 服务器 -> 启动 App(真实引擎) -> GET /ping -> POST /add
      -> 等待界面任务列表出现并完成 -> 校验 SHA256。
"""
import hashlib
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import tkinter as tk
import app as A

DATA = os.urandom(8 * 1024 * 1024)
SHA = hashlib.sha256(DATA).hexdigest()
CHUNK = 32 * 1024
DELAY = 0.01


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
            aa, bb = rng[6:].split("-")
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
SAVE_DIR = tempfile.mkdtemp(prefix="pixeldl_bridge_")
URL = f"http://127.0.0.1:{port}/file.bin"

A.set_dpi_aware()
root = tk.Tk()
root.withdraw()
A.init_fonts(root)
app = A.App(root, demo=False)
app.dir_var.set(SAVE_DIR)
app._save_dir = SAVE_DIR

API = f"http://127.0.0.1:{A.BRIDGE_PORT}"
results = []
started = [0.0]


def call(method, path, payload=None):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(API + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8") or "{}")


def phase1():
    results.append(("bridge_running", bool(app.bridge and app.bridge.running)))
    code, body = call("GET", "/ping")
    results.append(("ping_200", code == 200 and body.get("app") == "rangedl"))
    code, body = call("POST", "/add", {"url": "ftp://example.com/x"})
    results.append(("reject_non_http", code == 400))
    code, body = call("POST", "/add", {"url": URL})
    results.append(("add_accepted", code == 200 and body.get("ok") is True))
    started[0] = time.time()
    root.after(300, phase2)


def phase2():
    ts = app.tasks
    if not ts:
        if time.time() - started[0] > 20:
            results.append(("task_appeared", False))
            finish()
        else:
            root.after(150, phase2)
        return
    t = ts[0]
    if t.status == "done":
        results.append(("task_appeared", True))
        path = os.path.join(SAVE_DIR, t.filename)
        ok = os.path.exists(path) and hashlib.sha256(open(path, "rb").read()).hexdigest() == SHA
        results.append(("sha256_match", ok))
        results.append(("multi_segment", len(t.segments) > 1))
        # 错误路径：POST 非法 JSON
        code, _ = call("POST", "/add", {"foo": 1})
        results.append(("reject_missing_url", code == 400))
        finish()
    elif t.status == "error" or time.time() - started[0] > 30:
        results.append(("task_done", False))
        print("status:", t.status, "error:", t.error)
        finish()
    else:
        root.after(150, phase2)


def finish():
    print("RESULTS:")
    for k, v in results:
        print(f"  {k}: {'OK' if v else 'FAIL'}")
    allok = len(results) >= 7 and all(v for _, v in results)
    try:
        app.on_close()
    except Exception as exc:
        print("close error:", exc)
    srv.shutdown()
    shutil.rmtree(SAVE_DIR, ignore_errors=True)
    print("E2E_BRIDGE_RESULT", "PASS" if allok else "FAIL")


root.after(700, phase1)
root.mainloop()
