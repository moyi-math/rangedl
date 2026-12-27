import os, sys
os.environ["RANGEDL_DEMO"] = "1"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)
import tkinter as tk
import app as A
from PIL import ImageGrab

A.set_dpi_aware()
A.set_app_user_model_id()
root = tk.Tk()
root.withdraw()
A.init_fonts(root)
a = A.App(root, demo=True)
root.protocol("WM_DELETE_WINDOW", a.on_close)
root.geometry("1180x760+40+20")
root.deiconify()
A.apply_window_icon(root)
root.lift()
root.attributes("-topmost", True)


def shot():
    root.update_idletasks()
    root.update()
    x, y = root.winfo_rootx(), root.winfo_rooty()
    w, h = root.winfo_width(), root.winfo_height()
    img = ImageGrab.grab(bbox=(x - 8, y - 36, x + w + 8, y + h + 8))
    out = os.path.join(ROOT, "assets", "ui_preview.png")
    img.save(out)
    print("saved", out, img.size, "win", x, y, w, h)
    a.on_close()


root.after(1600, shot)
root.mainloop()
