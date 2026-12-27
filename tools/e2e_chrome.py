"""真实 Chrome 接管联调：RANGEDL(bridge) + 临时 profile 的 Chrome(已加载扩展) -> 触发下载 -> 验证 RANGEDL 收到任务并完成。

依赖：已安装 Chrome；本机 53996 端口空闲（无其他 RANGEDL 实例）。
运行：python tools/e2e_chrome.py
"""
import hashlib
import http.server
import glob
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import json

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import tkinter as tk
import app as A

DATA = os.urandom(6 * 1024 * 1024)
SHA = hashlib.sha256(DATA).hexdigest()
CHUNK = 64 * 1024
DELAY = 0.02
CHROME_SEEN = []


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path != "/file.bin":
            self.send_response(404)
            self.end_headers()
            return
        rng = self.headers.get("Range")
        CHROME_SEEN.append(rng or "FULL")
        if rng and rng.startswith("bytes="):
            aa, bb = rng[6:].split("-")
            a = int(aa)
            b = int(bb) if bb else len(DATA) - 1
            b = min(b, len(DATA) - 1)
            body = DATA[a:b + 1]
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {a}-{b}/{len(DATA)}")
        else:
            body = DATA
            self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Disposition", 'attachment; filename="file.bin"')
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

SAVE_DIR = tempfile.mkdtemp(prefix="pixeldl_chrome_")
A.set_dpi_aware()
root = tk.Tk()
root.withdraw()
A.init_fonts(root)
app = A.App(root, demo=False)
app.dir_var.set(SAVE_DIR)
app._save_dir = SAVE_DIR
print("bridge running:", bool(app.bridge and app.bridge.running))

def pick_chrome() -> str:
    """优先 Playwright Chromium（正式版 Chrome 137+ 会忽略 --load-extension）。"""
    cands = sorted(glob.glob(os.path.expandvars(
        r"%LOCALAPPDATA%\ms-playwright\chromium-*\chrome-win64\chrome.exe")), reverse=True)
    cands.append(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    for c in cands:
        if os.path.exists(c):
            return c
    return ""


CHROME = pick_chrome()
if not CHROME:
    print("no chrome/chromium found")
    sys.exit(0)
print("using browser:", CHROME)
PROFILE = tempfile.mkdtemp(prefix="rangedl_chrome_profile_")
EXT = os.path.join(ROOT, "extensions", "chrome")

# 让临时 profile 的下载目录指向测试临时目录（避免污染用户的 Downloads）
os.makedirs(os.path.join(PROFILE, "Default"), exist_ok=True)
with open(os.path.join(PROFILE, "Default", "Preferences"), "w", encoding="utf-8") as _prefs:
    json.dump({"download": {"default_directory": SAVE_DIR, "prompt_for_download": False}}, _prefs)
cmd = [
    CHROME,
    f"--user-data-dir={PROFILE}",
    f"--load-extension={EXT}",
    f"--disable-extensions-except={EXT}",
    "--no-first-run", "--no-default-browser-check", "--disable-sync",
    "--no-proxy-server",
    "--disable-features=DownloadBubble",
    "about:blank",
]
proc = subprocess.Popen(cmd)
time.sleep(4)  # 等扩展加载完成（首次启动时 service worker 需要一点时间）
subprocess.Popen([CHROME, f"--user-data-dir={PROFILE}", "--no-proxy-server",
                  f"http://127.0.0.1:{port}/file.bin"])
t0 = time.time()


def finish(ok):
    print("CHROME_E2E_RESULT", "PASS" if ok else "FAIL")
    try:
        proc.kill()
    except Exception:
        pass
    try:
        app.on_close()
    except Exception:
        pass
    try:
        srv.shutdown()
    except Exception:
        pass
    for p in (PROFILE, SAVE_DIR):
        shutil.rmtree(p, ignore_errors=True)


def poll():
    ts = app.tasks
    if ts:
        t = ts[0]
        print(f"[{time.time() - t0:.1f}s] task={t.filename} status={t.status} "
              f"{t.downloaded}/{t.total} segs={len(t.segments)} err={t.error!r}")
        if t.status == "done":
            path = os.path.join(SAVE_DIR, t.filename)
            ok = os.path.exists(path) and hashlib.sha256(open(path, "rb").read()).hexdigest() == SHA
            print("sha256 match:", ok, "| requests seen:", CHROME_SEEN[:4])
            finish(ok)
            return
        if t.status == "error":
            print("error:", t.error)
            finish(False)
            return
    if time.time() - t0 > 25:
        print("TIMEOUT - Chrome download was not intercepted. requests seen:", CHROME_SEEN[:4])
        finish(False)
        return
    root.after(200, poll)


root.after(500, poll)
root.mainloop()
