"""射雞遊戲伺服器控制台（桌面 UI）

雙擊執行即可：啟動／停止遊戲伺服器、顯示同 Wi-Fi 與本機網址、
一鍵建立公開網址（Cloudflare Tunnel）、即時查看房間與玩家人數與紀錄。
遊戲本身仍然在瀏覽器（電腦或手機）裡玩。
"""
import logging
import json
import os
import platform
import queue
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
import webbrowser
from pathlib import Path

# 視窗模式（PyInstaller --windowed）沒有 stdout/stderr，先補上避免套件寫入時出錯
if sys.stdout is None:
    sys.stdout = open(os.devnull, "w")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w")

APP_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent

# 用公開網址時所有人可能來自同一個 IP，所以放寬每 IP 限制
os.environ.setdefault("MAX_CONN_PER_IP", "40")
os.environ.setdefault("MAX_ROOMS_PER_IP", "10")

# Windows 高 DPI：避免視窗文字模糊
if os.name == "nt":
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

import tkinter as tk
import tkinter.font as tkfont
from tkinter import messagebox, ttk

import uvicorn

import server  # 遊戲伺服器（同資料夾的 server.py）

DEFAULT_PORT = 8000
URL_RE = re.compile(r"https://([a-z0-9-]+)\.trycloudflare\.com")


# ---------------------------------------------------------------- 工具函式
def lan_ips():
    """取得這台電腦在區域網路的 IPv4 位址（給同 Wi-Fi 的手機使用）。"""
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))          # 不會真的送出封包，只是讓系統選出對外網卡
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return [ip for ip in ips if not ip.startswith(("127.", "169.254."))]


def find_tunnel_url(line):
    """從 cloudflared 的輸出找公開網址（排除 api.trycloudflare.com 這種錯誤訊息裡的網址）。"""
    for m in URL_RE.finditer(line):
        if m.group(1) != "api":
            return m.group(0)
    return None


# ---------------------------------------------------------------- 短網址
# 多個服務同時嘗試，先成功並驗證的先用。免費縮網址服務有時會拒絕 trycloudflare.com 這類
# 臨時網址，所以不能只靠單一服務；全部失敗時會保留原始網址並顯示每一家的失敗原因。
SHORT_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
SHORTENERS = (
    ("TinyURL", "GET", "https://tinyurl.com/api-create.php?url={u}"),
    ("is.gd", "GET", "https://is.gd/create.php?format=simple&url={u}"),
    ("v.gd", "GET", "https://v.gd/create.php?format=simple&url={u}"),
    ("da.gd", "GET", "https://da.gd/s?url={u}"),
    ("ulvis", "GET", "https://ulvis.net/api.php?url={u}&private=1"),
    ("clck.ru", "GET", "https://clck.ru/--?url={u}"),
    ("CleanURI", "POST", "https://cleanuri.com/api/v1/shorten"),
)
SHORT_RE = re.compile(r"^https://[A-Za-z0-9.-]+/[A-Za-z0-9_~./-]{1,40}$")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def _short_request(name, method, tmpl, url):
    """向單一服務要短網址，回傳短網址字串（格式不對就回傳 None）。"""
    headers = {"User-Agent": SHORT_UA, "Accept": "*/*"}
    if method == "POST":
        data = urllib.parse.urlencode({"url": url}).encode("utf-8")
        req = urllib.request.Request(tmpl, data=data, headers=headers)
    else:
        req = urllib.request.Request(tmpl.format(u=urllib.parse.quote(url, safe="")), headers=headers)
    with urllib.request.urlopen(req, timeout=10) as r:
        body = r.read(4096).decode("utf-8", "replace").strip()
    if method == "POST":
        try:
            body = str(json.loads(body).get("result_url", "")).strip()
        except ValueError:
            return None
    return body if SHORT_RE.match(body) else None


def _redirect_target(short):
    """不跟隨轉址，只看短網址指向哪裡；拿不到就回傳空字串。"""
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(short, headers={"User-Agent": SHORT_UA})
    try:
        opener.open(req, timeout=8).close()
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308):
            return e.headers.get("Location", "") or ""
    except Exception:       # noqa: BLE001
        pass
    return ""


def shorten_url(url):
    """回傳 (短網址或None, 來源名稱, 是否已驗證會轉到原網址, 失敗原因清單)。"""
    errors = []

    def work(item):
        name, method, tmpl = item
        try:
            cand = _short_request(name, method, tmpl, url)
        except urllib.error.HTTPError as e:
            return name, None, False, f"{name}: HTTP {e.code}（被拒絕或服務異常）"
        except Exception as e:      # noqa: BLE001
            return name, None, False, f"{name}: {type(e).__name__} {e}"[:150]
        if not cand or cand.rstrip("/") == url.rstrip("/"):
            return name, None, False, f"{name}: 回應內容無效"
        loc = _redirect_target(cand)
        ok = bool(loc) and (loc.rstrip("/") == url.rstrip("/") or loc.startswith(url))
        return name, cand, ok, None

    ex = ThreadPoolExecutor(max_workers=len(SHORTENERS))
    futs = [ex.submit(work, it) for it in SHORTENERS]
    fallback = None
    try:
        for f in as_completed(futs, timeout=20):
            name, cand, ok, err = f.result()
            if err:
                errors.append(err)
            elif ok:
                return cand, name, True, errors
            elif fallback is None:
                fallback = (cand, name)
    except Exception:       # noqa: BLE001
        errors.append("部分服務逾時（20 秒）")
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    if fallback:
        return fallback[0], fallback[1], False, errors
    return None, "", False, errors


def player_rows(players):
    """在線玩家 -> [(iid, (房間, 名稱, 來源, IP, 加入時間)), ...]；iid 為「房間:玩家id」。"""
    rows = []
    for p in sorted(players, key=lambda p: (p["room"], p["joined"])):
        name = p["name"] + ("  ★管理員" if p["admin"] else "")
        joined = time.strftime("%H:%M", time.localtime(p["joined"]))
        rows.append((f'{p["room"]}:{p["pid"]}', (p["room"], name, p["src"], p["ip"], joined)))
    return rows


class QueueLogHandler(logging.Handler):
    def __init__(self, q):
        super().__init__(level=logging.INFO)
        self.q = q
        self.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))

    def emit(self, record):
        try:
            self.q.put(("log", self.format(record)))
        except Exception:
            pass


# ---------------------------------------------------------------- 遊戲伺服器
class GameServer:
    """在背景執行緒跑 uvicorn，可啟動／停止／重新啟動。"""

    def __init__(self):
        self.srv = None
        self.thread = None
        self.port = DEFAULT_PORT

    @property
    def running(self):
        return bool(self.thread and self.thread.is_alive() and self.srv and self.srv.started)

    def start(self, port):
        if self.running:
            return
        # 先確認埠號沒被占用，才能給使用者明確的錯誤訊息
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            probe.bind(("0.0.0.0", port))
        except OSError:
            raise RuntimeError(f"埠號 {port} 已被其他程式使用（可能已經開著一個伺服器），請換一個埠號。")
        finally:
            probe.close()

        config = uvicorn.Config(
            server.app, host="0.0.0.0", port=port,
            log_config=None, access_log=False, log_level="warning",   # log_config=None：視窗模式下不碰 stdout
            proxy_headers=True, forwarded_allow_ips="*")
        self.srv = uvicorn.Server(config)
        self.port = port
        log = logging.getLogger("shejiyouxi")

        def run():
            try:
                self.srv.run()
            except BaseException as e:      # noqa: BLE001  包含 SystemExit
                log.error("伺服器異常結束：%s", e)

        self.thread = threading.Thread(target=run, name="uvicorn", daemon=True)
        self.thread.start()
        for _ in range(60):                 # 最多等 6 秒
            if self.srv.started or not self.thread.is_alive():
                break
            time.sleep(0.1)
        if not self.srv.started:
            self.srv = None
            raise RuntimeError("伺服器啟動失敗，請查看下方紀錄。")
        log.info("伺服器已啟動，埠號 %s（每秒更新 %s 次）", port, server.TICK_RATE)

    def stop(self):
        if not self.thread:
            return
        self.srv.should_exit = True
        self.thread.join(timeout=4)
        if self.thread.is_alive():
            self.srv.force_exit = True
            self.thread.join(timeout=3)
        server.rooms.clear()
        server.conn_count.clear()
        self.srv = None
        self.thread = None
        logging.getLogger("shejiyouxi").info("伺服器已停止")

    def stats(self):
        try:
            rooms = list(server.rooms.values())
            return len(rooms), sum(len(r["players"]) for r in rooms)
        except RuntimeError:                # 讀取當下字典剛好被修改，下次再讀
            return None


# ---------------------------------------------------------------- 公開網址（Cloudflare Tunnel）
class Tunnel:
    def __init__(self, q):
        self.q = q
        self.proc = None
        self.thread = None
        self._stop = threading.Event()

    @property
    def running(self):
        return bool(self.thread and self.thread.is_alive())

    def start(self, port):
        if self.running:
            return
        self._stop.clear()
        self.thread = threading.Thread(target=self._run, args=(port,), name="tunnel", daemon=True)
        self.thread.start()

    def stop(self):
        self._stop.set()
        p = self.proc
        if p and p.poll() is None:
            try:
                p.terminate()
            except Exception:
                pass

    def _status(self, text):
        self.q.put(("tstatus", text))

    def shorten_async(self, url):
        def run():
            log = logging.getLogger("tunnel")
            self.q.put(("tstatus", "正在嘗試縮短網址…"))
            short, name, verified, errors = shorten_url(url)
            for e in errors:
                log.warning("短網址：%s", e)
            if short:
                log.info("短網址已建立（%s，%s）：%s", name, "已驗證" if verified else "未驗證", short)
            else:
                log.warning("短網址建立失敗，改用原始網址：%s", url)
            self.q.put(("tshort", (url, short, name, verified, errors)))
        threading.Thread(target=run, name="shorten", daemon=True).start()

    def _ensure_exe(self):
        local = APP_DIR / ("cloudflared.exe" if os.name == "nt" else "cloudflared")
        if local.exists() and local.stat().st_size > 10_000_000:
            return str(local)
        found = shutil.which("cloudflared")
        if found:
            return found
        if os.name != "nt":
            raise RuntimeError("找不到 cloudflared，請先安裝（見 DEPLOY.md）")
        arch = "386" if platform.machine().lower() in ("x86", "i386", "i686") else "amd64"
        url = f"https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-{arch}.exe"
        self._status("正在下載 cloudflared（約 30 MB）…")
        tmp = local.with_suffix(".tmp")
        req = urllib.request.Request(url, headers={"User-Agent": "SheJiYouXi"})
        with urllib.request.urlopen(req, timeout=30) as r, open(tmp, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            done, shown = 0, -1
            while True:
                chunk = r.read(65536)
                if not chunk:
                    break
                if self._stop.is_set():
                    raise RuntimeError("已取消")
                f.write(chunk)
                done += len(chunk)
                if total and done * 10 // total != shown:
                    shown = done * 10 // total
                    self._status(f"正在下載 cloudflared… {done * 100 // total}%")
        if tmp.stat().st_size < 10_000_000:
            tmp.unlink(missing_ok=True)
            raise RuntimeError("cloudflared 下載不完整，請檢查網路後再試")
        tmp.replace(local)
        return str(local)

    def _run(self, port):
        log = logging.getLogger("tunnel")
        found = [False]
        timer = None
        try:
            exe = self._ensure_exe()
            if self._stop.is_set():
                return
            self._status("正在建立公開網址…")
            self.proc = subprocess.Popen(
                [exe, "tunnel", "--url", f"http://127.0.0.1:{port}", "--no-autoupdate"],
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                encoding="utf-8", errors="replace",
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)

            def watchdog():
                if not found[0] and not self._stop.is_set():
                    self._status("45 秒內沒有取得網址，請查看紀錄或檢查網路")
            timer = threading.Timer(45, watchdog)
            timer.daemon = True
            timer.start()

            for line in self.proc.stdout:
                if self._stop.is_set():
                    break
                line = line.rstrip()
                url = None if found[0] else find_tunnel_url(line)
                if url:
                    found[0] = True
                    log.info("公開網址已建立：%s", url)
                    self.q.put(("turl", url))      # 先讓使用者拿到可用的原始網址
                    self.shorten_async(url)             # 再於背景嘗試縮短，不會卡住畫面
                elif " ERR " in line or " WRN " in line:
                    log.warning(line[:200])
        except Exception as e:      # noqa: BLE001
            log.error("公開網址失敗：%s", e)
            self._status(f"失敗：{e}")
        finally:
            if timer:
                timer.cancel()
            p, self.proc = self.proc, None
            if p and p.poll() is None:
                try:
                    p.terminate()
                except Exception:
                    pass
            self.q.put(("tstopped", None))


# ---------------------------------------------------------------- 視窗
class App:
    def __init__(self, root):
        self.root = root
        self.q = queue.Queue()
        self.gs = GameServer()
        self.tunnel = Tunnel(self.q)
        self.tstatus_last = ""
        self.rows = []

        root.title("射雞遊戲伺服器")
        root.geometry("720x860")
        root.minsize(640, 760)
        self.setup_fonts()
        self.build()

        handler = QueueLogHandler(self.q)
        logging.getLogger().addHandler(handler)
        logging.getLogger().setLevel(logging.INFO)
        logging.getLogger("websockets").setLevel(logging.WARNING)

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(150, self.poll)
        root.after(1000, self.tick)
        root.after(300, self.toggle_server)      # 打開程式就自動啟動伺服器

    # ---- 外觀
    def setup_fonts(self):
        families = set(tkfont.families())
        for name in ("Microsoft JhengHei UI", "Microsoft JhengHei", "PingFang TC", "Noto Sans CJK TC"):
            if name in families:
                for fn in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
                    tkfont.nametofont(fn).configure(family=name, size=10)
                break
        self.mono = "Consolas" if "Consolas" in families else "Courier"
        self.title_font = tkfont.nametofont("TkDefaultFont").copy()
        self.title_font.configure(size=16, weight="bold")

    def build(self):
        pad = {"padx": 12, "pady": 6}
        top = ttk.Frame(self.root)
        top.pack(fill="x", padx=12, pady=(12, 4))
        ttk.Label(top, text="🐔 射雞遊戲伺服器", font=self.title_font).pack(side="left")
        self.status_lbl = tk.Label(top, text="● 未啟動", fg="#c62828")
        self.status_lbl.pack(side="right")

        # --- 伺服器
        box = ttk.LabelFrame(self.root, text="伺服器")
        box.pack(fill="x", **pad)
        row = ttk.Frame(box)
        row.pack(fill="x", padx=10, pady=8)
        ttk.Label(row, text="埠號").pack(side="left")
        self.port_var = tk.StringVar(value=str(DEFAULT_PORT))
        self.port_entry = ttk.Entry(row, textvariable=self.port_var, width=7)
        self.port_entry.pack(side="left", padx=(6, 12))
        self.start_btn = ttk.Button(row, text="啟動伺服器", command=self.toggle_server, width=12)
        self.start_btn.pack(side="left")
        self.stats_lbl = ttk.Label(row, text="房間 0　玩家 0")
        self.stats_lbl.pack(side="right")

        # --- 連線網址
        self.url_box = ttk.LabelFrame(self.root, text="連線網址（複製給自己或朋友）")
        self.url_box.pack(fill="x", **pad)
        self.url_frame = ttk.Frame(self.url_box)
        self.url_frame.pack(fill="x", padx=10, pady=8)
        self.url_frame.columnconfigure(1, weight=1)

        # --- 公開網址
        pub = ttk.LabelFrame(self.root, text="公開網址（不同地點的朋友）")
        pub.pack(fill="x", **pad)
        prow = ttk.Frame(pub)
        prow.pack(fill="x", padx=10, pady=(8, 2))
        prow.columnconfigure(1, weight=1)
        self.tunnel_btn = ttk.Button(prow, text="建立公開網址", command=self.toggle_tunnel, width=12)
        self.tunnel_btn.grid(row=0, column=0)
        self.public_var = tk.StringVar()
        ttk.Entry(prow, textvariable=self.public_var, state="readonly").grid(row=0, column=1, sticky="ew", padx=8)
        self.pub_copy = ttk.Button(prow, text="複製", width=8, command=lambda: self.copy(self.public_var.get(), self.pub_copy))
        self.pub_copy.grid(row=0, column=2)
        self.pub_open = ttk.Button(prow, text="開啟", width=6, command=lambda: self.open_url(self.public_var.get()))
        self.pub_open.grid(row=0, column=3, padx=(4, 0))
        self.long_url = ""
        self.pub_short = ttk.Button(prow, text="重新縮短", width=9, command=self.retry_short)
        self.pub_short.grid(row=0, column=4, padx=(4, 0))
        self.tunnel_lbl = ttk.Label(pub, text="第一次使用會自動下載 cloudflared（約 30 MB）。關閉程式後網址就會失效。",
                                    foreground="#555")
        self.tunnel_lbl.pack(anchor="w", padx=10, pady=(0, 8))

        # --- 在線玩家
        pbox = ttk.LabelFrame(self.root, text="在線玩家")
        pbox.pack(fill="x", **pad)
        cols = ("room", "name", "src", "ip", "joined")
        self.tree = ttk.Treeview(pbox, columns=cols, show="headings", height=6, selectmode="extended")
        for c, title, w in (("room", "房間", 60), ("name", "名稱", 170), ("src", "來源", 80),
                            ("ip", "IP", 150), ("joined", "加入時間", 80)):
            self.tree.heading(c, text=title)
            self.tree.column(c, width=w, anchor="w")
        psb = ttk.Scrollbar(pbox, command=self.tree.yview)
        self.tree.configure(yscrollcommand=psb.set)
        psb.pack(side="right", fill="y", pady=8)
        self.tree.pack(fill="x", expand=True, padx=(10, 0), pady=8)
        brow = ttk.Frame(self.root)
        brow.pack(fill="x", padx=12)
        ttk.Button(brow, text="踢除選取", command=lambda: self.kick_selected(False)).pack(side="left")
        ttk.Button(brow, text="封鎖選取（踢除並封鎖 IP）", command=lambda: self.kick_selected(True)).pack(side="left", padx=6)
        self.unban_btn = ttk.Button(brow, text="清除封鎖（0）", command=self.clear_bans)
        self.unban_btn.pack(side="right")

        # --- 紀錄
        logbox = ttk.LabelFrame(self.root, text="紀錄")
        logbox.pack(fill="both", expand=True, **pad)
        self.text = tk.Text(logbox, height=10, state="disabled", wrap="word", font=(self.mono, 9),
                            background="#111", foreground="#cfe8d2", relief="flat")
        sb = ttk.Scrollbar(logbox, command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.text.pack(fill="both", expand=True, padx=(8, 0), pady=8)

        ttk.Label(self.root, foreground="#555",
                  text="第一次啟動若出現 Windows 防火牆視窗，請允許「私人網路」，手機才連得進來。"
                  ).pack(anchor="w", padx=14, pady=(0, 10))
        self.refresh_urls()

    # ---- 網址列
    def refresh_urls(self):
        for w in self.url_frame.winfo_children():
            w.destroy()
        if not self.gs.running:
            ttk.Label(self.url_frame, text="伺服器未啟動").grid(row=0, column=0, sticky="w")
            return
        port = self.gs.port
        self.add_url_row(0, "本機", f"http://localhost:{port}", True)
        for i, ip in enumerate(lan_ips(), 1):
            self.add_url_row(i, "同 Wi-Fi", f"http://{ip}:{port}", False)

    def add_url_row(self, r, label, url, openable):
        ttk.Label(self.url_frame, text=label, width=8).grid(row=r, column=0, sticky="w", pady=2)
        var = tk.StringVar(value=url)
        ttk.Entry(self.url_frame, textvariable=var, state="readonly").grid(row=r, column=1, sticky="ew", padx=8)
        cbtn = ttk.Button(self.url_frame, text="複製", width=8)
        cbtn.configure(command=lambda: self.copy(url, cbtn))
        cbtn.grid(row=r, column=2)
        if openable:
            ttk.Button(self.url_frame, text="開啟遊戲", width=9,
                       command=lambda: self.open_url(url)).grid(row=r, column=3, padx=(4, 0))

    def copy(self, text, btn):
        if not text:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        old = btn.cget("text")
        btn.configure(text="已複製 ✓")

        def restore():
            try:
                btn.configure(text=old)
            except tk.TclError:
                pass
        self.root.after(1200, restore)

    def open_url(self, url):
        if url:
            webbrowser.open(url)

    # ---- 動作
    def set_running_ui(self, running):
        self.status_lbl.configure(text="● 執行中" if running else "● 未啟動", fg="#2e7d32" if running else "#c62828")
        self.start_btn.configure(text="停止伺服器" if running else "啟動伺服器")
        self.port_entry.configure(state="disabled" if running else "normal")
        self.refresh_urls()

    def start_server(self):
        try:
            port = int(self.port_var.get())
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            messagebox.showerror("埠號錯誤", "請輸入 1～65535 之間的埠號（預設 8000）。")
            return False
        try:
            self.gs.start(port)
        except Exception as e:      # noqa: BLE001
            messagebox.showerror("啟動失敗", str(e))
            self.set_running_ui(False)
            return False
        self.set_running_ui(True)
        return True

    def stop_all(self):
        self.tunnel.stop()
        self.gs.stop()
        self.public_var.set("")
        self.set_running_ui(False)
        self.clear_players()
        self.stats_lbl.configure(text="房間 0　玩家 0")

    def toggle_server(self):
        if self.gs.running:
            self.stop_all()
        else:
            self.start_server()

    def retry_short(self):
        if not self.long_url or not self.tunnel.running:
            messagebox.showinfo("射雞遊戲", "請先建立公開網址。")
            return
        self.tunnel.shorten_async(self.long_url)

    def toggle_tunnel(self):
        if self.tunnel.running:
            self.tunnel.stop()
            self.tunnel_lbl.configure(text="正在關閉公開網址…")
            return
        if not self.gs.running and not self.start_server():
            return
        self.public_var.set("")
        self.tunnel_btn.configure(text="關閉公開網址")
        self.tunnel.start(self.gs.port)

    # ---- 在線玩家
    def refresh_players(self):
        players = server.online_players()
        if players is None:
            return
        rows = player_rows(players)
        if rows == self.rows:                       # 沒變化就不動畫面，避免選取狀態跳掉
            return
        keep = {i for i in self.tree.selection()}
        for item in self.tree.get_children():
            self.tree.delete(item)
        for iid, vals in rows:
            self.tree.insert("", "end", iid=iid, values=vals)
        self.tree.selection_set([iid for iid, _ in rows if iid in keep])
        self.rows = rows

    def clear_players(self):
        for item in self.tree.get_children():
            self.tree.delete(item)
        self.rows = []

    def kick_selected(self, ban):
        sel = list(self.tree.selection())
        if not sel:
            messagebox.showinfo("提示", "請先在清單中點選要處理的玩家（可按住 Ctrl 多選）。")
            return
        if ban:
            local = [i for i in sel if self.tree.set(i, "ip") in ("127.0.0.1", "::1")]
            sel = [i for i in sel if i not in local]
            if local:
                messagebox.showinfo("提示", "「本機」玩家是這台電腦自己，不會被封鎖。")
            if not sel:
                return
            if not messagebox.askyesno("封鎖 IP", f"要封鎖這 {len(sel)} 位玩家的 IP 嗎？\n"
                                       "同一個網路（同 IP）的其他人也會被擋，直到伺服器重新啟動或按「清除封鎖」。"):
                return
        for iid in sel:
            code, pid = iid.split(":", 1)
            server.kick(code, pid, ban)

    def clear_bans(self):
        server.banned_ips.clear()
        logging.getLogger("shejiyouxi").info("已清除封鎖名單")
        self.unban_btn.configure(text="清除封鎖（0）")

    # ---- 週期性工作
    def poll(self):
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == "log":
                    self.append_log(val)
                elif kind == "tstatus":
                    self.tstatus_last = val
                    self.tunnel_lbl.configure(text=val)
                elif kind == "turl":
                    self.long_url = val
                    self.public_var.set(val)
                    self.tunnel_lbl.configure(text="公開網址已建立，正在嘗試縮短…（現在也可以先用這個網址）")
                elif kind == "tshort":
                    long_url, short, name, verified, errors = val
                    if long_url != self.long_url:       # 公開網址已經換掉或關閉，忽略過期的結果
                        continue
                    if short:
                        self.public_var.set(short)
                        self.tunnel_lbl.configure(
                            text=f"短網址已建立（{name}{'，已驗證' if verified else '，未能驗證轉址'}）。原始網址：{long_url}")
                    else:
                        self.public_var.set(long_url)
                        why = "；".join(errors[:2]) if errors else "沒有服務回應"
                        self.tunnel_lbl.configure(
                            text=f"短網址服務都失敗，改用原始網址（可按「重新縮短」再試）。原因：{why}")
                elif kind == "tstopped":
                    self.long_url = ""
                    self.tunnel_btn.configure(text="建立公開網址")
                    if self.public_var.get():
                        self.public_var.set("")
                        self.tunnel_lbl.configure(text="公開網址已關閉。")
                    elif not self.tstatus_last.startswith(("失敗", "45")):     # 失敗原因要留在畫面上
                        self.tunnel_lbl.configure(text="公開網址未開啟。")
                    self.tstatus_last = ""
        except queue.Empty:
            pass
        self.root.after(150, self.poll)

    def tick(self):
        if self.gs.thread and not self.gs.thread.is_alive():      # 伺服器意外停止
            self.gs.srv = None
            self.gs.thread = None
            self.tunnel.stop()
            self.set_running_ui(False)
            self.clear_players()
        if self.gs.running:
            st = self.gs.stats()
            if st is not None:
                self.stats_lbl.configure(text=f"房間 {st[0]}　玩家 {st[1]}")
            self.refresh_players()
            self.unban_btn.configure(text=f"清除封鎖（{len(server.banned_ips)}）")
        self.root.after(1000, self.tick)

    def append_log(self, line):
        self.text.configure(state="normal")
        self.text.insert("end", line + "\n")
        if int(self.text.index("end-1c").split(".")[0]) > 500:      # 只保留最近 500 行
            self.text.delete("1.0", "100.0")
        self.text.see("end")
        self.text.configure(state="disabled")

    def on_close(self):
        st = self.gs.stats() if self.gs.running else None
        if st and st[1] > 0 and not messagebox.askyesno("關閉伺服器", f"目前還有 {st[1]} 位玩家在線，確定要關閉嗎？"):
            return
        self.tunnel.stop()
        self.gs.stop()
        self.root.destroy()


def main():
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
