import asyncio
import base64
import json
import logging
import math
import os
import random
import re
import secrets
import struct
import sys
import time
from collections import defaultdict, deque
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

log = logging.getLogger("shejiyouxi")


def enable_hires_timer():
    """Windows 預設計時器精度約 15.6ms，會讓遊戲迴圈抖動；提高到 1ms。"""
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.winmm.timeBeginPeriod(1)
        except Exception:
            pass


enable_hires_timer()
BASE = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))  # 打包成 exe 後資源在 _MEIPASS
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")

# ---------- 設定 ----------
WIDTH, HEIGHT = 1000, 650
TICK_RATE = max(10, min(60, int(os.getenv("TICK_RATE", "30"))))   # 伺服器每秒更新次數（原本 20，提高到 30 更跟手）
TICK = 1 / TICK_RATE


def ticks(sec):
    return max(1, round(sec * TICK_RATE))


SPEED_PPS = 100                  # 玩家移動速度：每秒 100 像素（與原本相同）
BULLET_PPS = 200                 # 子彈速度：每秒 200 像素（與原本相同）
SPEED = SPEED_PPS / TICK_RATE
BULLET_SPEED = BULLET_PPS / TICK_RATE
MAX_PLAYERS = 10
# 管理員：名字等於 ADMIN_NAME 的玩家可以調整該房間的血量／傷害／射速（可用環境變數改名字）
ADMIN_NAME = os.getenv("ADMIN_NAME", "郭子豪")
DEFAULT_CFG = {"hp": 100, "dmg": 1.0, "rate": 1.0}       # 血量上限、傷害倍率、射速倍率
HP_RANGE, DMG_RANGE, RATE_RANGE = (10, 1000), (0.1, 10), (0.25, 5)
MAX_ROOMS = int(os.getenv("MAX_ROOMS", "50"))
MAX_ROOMS_PER_IP = int(os.getenv("MAX_ROOMS_PER_IP", "5"))
MAX_CONN_PER_IP = int(os.getenv("MAX_CONN_PER_IP", "12"))
IDLE_TIMEOUT = 30                # 秒；沒收到任何訊息就踢掉
EMPTY_ROOM_TTL = 120
MAX_MSG_LEN = 512
# 頭像：客戶端裁成 64x64 的 PNG 再用 data URL 傳來；伺服器驗證後轉發給房間內所有人
MAX_AVATAR_B64 = 32000           # base64 字元數上限（約 24 KB 的 PNG）
MAX_AVATAR_MSG = 34000           # 含 JSON 外框的整則訊息上限
AVATAR_COOLDOWN = 1.0            # 每位玩家換頭像的最短間隔（秒）
AVATAR_PREFIX = "data:image/png;base64,"
MAX_BULLETS = 400
SPAWN_PROTECT = ticks(2)          # 重生無敵 2 秒
WEAPON_TICKS = ticks(12)          # 武器道具持續 12 秒
ITEM_EVERY = ticks(5)            # 每 5 秒嘗試生成道具
ITEM_TTL = ticks(30)             # 道具停留 30 秒後消失
SEND_TIMEOUT = 5                 # 單一玩家 5 秒送不出去就踢掉（不會再拖累整個房間）
MAX_ITEMS = 5
ITEM_KINDS = ("heal", "shotgun", "rapid")
# ALLOWED_ORIGINS=https://你的網址,https://另一個網址（未設定時只允許同網域）
ALLOWED_ORIGINS = {o.strip().rstrip("/")
                   for o in os.getenv("ALLOWED_ORIGINS", "").split(",") if o.strip()}

CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # 去掉易混淆的 0/O/1/I
COLORS = ["#ff5252", "#42a5f5", "#ffee58", "#3d5afe", "#ab47bc",
          "#ff9800", "#26c6da", "#ec407a", "#8d6e63", "#ffffff"]
WEAPONS = {
    "pistol":  {"cd": ticks(0.3), "angles": (0,), "dmg": 20, "life": ticks(3.5)},
    "shotgun": {"cd": ticks(0.7), "angles": (-0.22, -0.11, 0, 0.11, 0.22), "dmg": 12, "life": ticks(2.0)},
    "rapid":   {"cd": ticks(0.1), "angles": (0,), "dmg": 9,  "life": ticks(3.5)},
}

rooms = {}
banned_ips = set()               # 被封鎖的 IP（重啟伺服器後清空）
_loop = None                     # 伺服器的 event loop，讓控制台（別的執行緒）可以安全地踢人
conn_count = defaultdict(int)
_hits = defaultdict(deque)


# ---------- 工具 ----------
def rate_ok(key, limit, window):
    now = time.monotonic()
    if len(_hits) > 5000:
        for k in [k for k, q in _hits.items() if not q or now - q[-1] > window]:
            _hits.pop(k, None)
    q = _hits[key]
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        return False
    q.append(now)
    return True


def ip_of(conn):
    return conn.client.host if conn.client else "?"


def origin_ok(headers):
    origin = headers.get("origin")
    if not origin:
        return True
    origin = origin.rstrip("/")
    if ALLOWED_ORIGINS:
        return origin in ALLOWED_ORIGINS
    return urlparse(origin).netloc == headers.get("host", "")


def source_of(conn):
    """玩家是從哪裡連進來的（只供顯示）：公開網址（經 Cloudflare／代理）、本機、區網。"""
    h = conn.headers
    if h.get("cf-connecting-ip") or h.get("x-forwarded-for"):
        return "公開網址"
    if ip_of(conn) in ("127.0.0.1", "::1"):
        return "本機"
    return "區網"


def valid_avatar(s):
    """只接受尺寸 ≤128x128 的 PNG data URL；不合格回傳 None。
    只收 PNG 是因為可以直接讀檔頭確認寬高，避免有人傳「很小的檔案、超大畫面」讓其他人的瀏覽器當機。"""
    if not isinstance(s, str) or not s.startswith(AVATAR_PREFIX):
        return None
    b64 = s[len(AVATAR_PREFIX):]
    if not b64 or len(b64) > MAX_AVATAR_B64:
        return None
    try:
        raw = base64.b64decode(b64, validate=True)
    except Exception:
        return None
    if len(raw) < 33 or raw[:8] != b"\x89PNG\r\n\x1a\n" or raw[12:16] != b"IHDR":
        return None
    w, h = struct.unpack(">II", raw[16:24])
    if not (1 <= w <= 128 and 1 <= h <= 128):
        return None
    return s


def push_all(room, obj):
    """把一則額外訊息（頭像等）排進房間內每位玩家的送出佇列。"""
    msg = json.dumps(obj, separators=(",", ":"), ensure_ascii=False)
    for q in room["players"].values():
        q["xq"].append(msg)
        q["wake"].set()


def clean_name(s):
    s = re.sub(r"[\x00-\x1f\x7f\u200b-\u200f\u202a-\u202e\u2066-\u2069]", "", str(s)).strip()
    return s[:12] or "玩家"


def num(v, lo, hi):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError("not a number")
    v = float(v)
    if not math.isfinite(v):
        raise ValueError("not finite")
    return max(lo, min(hi, v))


def _bad_const(name):
    raise ValueError("NaN/Infinity not allowed")


def pick_color(room):
    used = {p["color"] for p in room["players"].values()}
    free = [c for c in COLORS if c not in used]
    return random.choice(free or COLORS)


def rand_pos():
    return random.randint(60, WIDTH - 60), random.randint(60, HEIGHT - 60)


# ---------- HTTP ----------
@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self' 'unsafe-inline'; "
        "style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self' ws: wss:")
    return resp


@app.get("/")
async def home():
    return FileResponse(BASE / "static" / "index.html")


@app.get("/healthz")
async def healthz():
    return {"ok": True, "rooms": len(rooms)}


def make_room(ip):
    while True:
        code = "".join(secrets.choice(CODE_CHARS) for _ in range(4))
        if code not in rooms:
            break
    global _loop
    _loop = asyncio.get_running_loop()
    room = {"players": {}, "bullets": [], "items": [], "events": [],
            "tick": 0, "bid": 0, "creator": ip, "task": None, "cfg": dict(DEFAULT_CFG)}
    rooms[code] = room
    room["task"] = asyncio.create_task(game_loop(code))
    return code


@app.post("/api/rooms")
async def create_room(request: Request):
    ip = ip_of(request)
    if not origin_ok(request.headers):
        raise HTTPException(403, "來源不被允許")
    if ip in banned_ips:
        raise HTTPException(403, "你已被移出伺服器")
    if not rate_ok(("create", ip), 10, 60):
        raise HTTPException(429, "操作太頻繁，請稍後再試")
    if len(rooms) >= MAX_ROOMS:
        raise HTTPException(503, "伺服器房間數已達上限")
    if sum(1 for r in rooms.values() if r["creator"] == ip) >= MAX_ROOMS_PER_IP:
        raise HTTPException(429, "你建立的房間太多了")
    return {"code": make_room(ip)}


class JoinReq(BaseModel):
    code: str = Field(max_length=16)


@app.post("/api/join")
async def check_room(data: JoinReq, request: Request):
    if not origin_ok(request.headers):
        raise HTTPException(403, "來源不被允許")
    if ip_of(request) in banned_ips:
        raise HTTPException(403, "你已被移出伺服器")
    if not rate_ok(("join", ip_of(request)), 30, 60):
        raise HTTPException(429, "操作太頻繁，請稍後再試")
    room = rooms.get(data.code.strip().upper())
    if not room:
        return {"ok": False, "message": "房間不存在"}
    if len(room["players"]) >= MAX_PLAYERS:
        return {"ok": False, "message": "房間已滿"}
    return {"ok": True}


# ---------- 遊戲邏輯 ----------
def fire(room, pid, p, t):
    i = p["inp"]
    if (i["ax"], i["ay"]) == (p["x"], p["y"]):
        return
    w = WEAPONS[p["weapon"]]
    cfg = room["cfg"]
    base = math.atan2(i["ay"] - p["y"], i["ax"] - p["x"])
    for a in w["angles"]:
        room["bid"] += 1
        room["bullets"].append({
            "id": room["bid"], "x": p["x"], "y": p["y"],
            "vx": math.cos(base + a) * BULLET_SPEED, "vy": math.sin(base + a) * BULLET_SPEED,
            "owner": pid, "oname": p["name"], "dmg": w["dmg"] * cfg["dmg"], "life": w["life"]})
    p["next_shot"] = t + max(1, round(w["cd"] / cfg["rate"]))


def kill(room, p, b):
    killer = room["players"].get(b["owner"])
    if killer:
        killer["score"] += 1
    room["events"].append({"t": "kill", "x": round(p["x"]), "y": round(p["y"]),
                           "c": p["color"], "killer": b["oname"], "victim": p["name"]})
    p["hp"] = room["cfg"]["hp"]
    p["x"], p["y"] = rand_pos()
    p["inv"] = SPAWN_PROTECT
    p["weapon"] = "pistol"


def step(room):
    room["tick"] += 1
    t = room["tick"]
    players, items, events = room["players"], room["items"], room["events"]

    for pid, p in players.items():
        i = p["inp"]
        p["x"] = max(20, min(WIDTH - 20, p["x"] + i["dx"] * SPEED))
        p["y"] = max(20, min(HEIGHT - 20, p["y"] + i["dy"] * SPEED))
        if p["inv"]:
            p["inv"] -= 1
        if p["weapon"] != "pistol" and t >= p["weapon_until"]:
            p["weapon"] = "pistol"
        if i["shoot"] and t >= p["next_shot"] and len(room["bullets"]) < MAX_BULLETS:
            fire(room, pid, p, t)

    alive = []
    for b in room["bullets"]:
        b["x"] += b["vx"]
        b["y"] += b["vy"]
        b["life"] -= 1
        if b["life"] <= 0 or not (0 <= b["x"] <= WIDTH and 0 <= b["y"] <= HEIGHT):
            continue
        hit = False
        for pid, p in players.items():
            if pid == b["owner"] or math.hypot(p["x"] - b["x"], p["y"] - b["y"]) >= 23:
                continue
            hit = True
            if not p["inv"]:
                p["hp"] -= b["dmg"]
                if p["hp"] <= 0:
                    kill(room, p, b)
            break
        if not hit:
            alive.append(b)
    room["bullets"] = alive

    for it in list(items):
        if t >= it["exp"]:
            items.remove(it)
            continue
        for p in players.values():
            if math.hypot(p["x"] - it["x"], p["y"] - it["y"]) >= 26:
                continue
            if it["k"] == "heal":
                max_hp = room["cfg"]["hp"]
                if p["hp"] >= max_hp:
                    continue
                p["hp"] = min(max_hp, p["hp"] + max(1, round(max_hp * 0.4)))
            else:
                p["weapon"] = it["k"]
                p["weapon_until"] = t + WEAPON_TICKS
            events.append({"t": "pick", "x": it["x"], "y": it["y"]})
            items.remove(it)
            break

    if (t - 1) % ITEM_EVERY == 0 and len(items) < MAX_ITEMS:
        # 優先生成場上數量最少的種類，避免回血包塞滿場地
        counts = {k: 0 for k in ITEM_KINDS}
        for it in items:
            counts[it["k"]] += 1
        fewest = min(counts.values())
        kind = random.choice([k for k in ITEM_KINDS if counts[k] == fewest])
        x, y = rand_pos()
        items.append({"k": kind, "x": x, "y": y, "exp": t + ITEM_TTL})


def apply_admin(room, admin, data):
    """管理員調整房間設定。數值一律在伺服器端檢查範圍；結果以事件通知房間內所有人。"""
    cfg = room["cfg"]
    new = dict(DEFAULT_CFG) if data.get("reset") is True else dict(cfg)
    if data.get("reset") is not True:
        if "hp" in data:
            new["hp"] = int(round(num(data["hp"], *HP_RANGE)))
        if "dmg" in data:
            new["dmg"] = round(num(data["dmg"], *DMG_RANGE), 2)
        if "rate" in data:
            new["rate"] = round(num(data["rate"], *RATE_RANGE), 2)
    if new == cfg:
        return
    hp_changed = new["hp"] != cfg["hp"]
    cfg.update(new)
    if hp_changed:                                  # 改血量上限時，所有人補滿到新的上限
        for q in room["players"].values():
            q["hp"] = cfg["hp"]
    room["events"].append({"t": "cfg", "by": admin["name"], **cfg})
    log.info("管理員 %s 調整設定：血量 %s、傷害 ×%s、射速 ×%s", admin["name"], cfg["hp"], cfg["dmg"], cfg["rate"])


def online_players():
    """給控制台用：目前在線玩家清單。"""
    out = []
    try:
        for code, room in list(rooms.items()):
            for pid, p in list(room["players"].items()):
                out.append({"room": code, "pid": pid, "name": p["name"], "src": p["src"], "ip": p["ip"],
                            "admin": p["admin"], "joined": p["joined"]})
    except RuntimeError:                            # 讀取當下資料剛好被修改，下次再讀
        return None
    return out


async def _kick(code, pid, ban):
    room = rooms.get(code)
    p = room["players"].pop(pid, None) if room else None
    if not p:
        return
    if ban:
        banned_ips.add(p["ip"])
    log.info("已%s %s（%s，房間 %s）", "封鎖" if ban else "踢除", p["name"], p["ip"], code)
    try:
        await p["ws"].close(code=4009)
    except Exception:
        pass


def kick(code, pid, ban=False):
    """可從其他執行緒呼叫（桌面控制台）。ban=True 同時封鎖該 IP 直到伺服器重啟。"""
    loop = _loop
    if loop is None or loop.is_closed():
        return False
    loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_kick(code, pid, ban)))
    return True


def broadcast(room):
    """只組一次封包並放進每位玩家的「最新狀態」欄位，不等待網路。
    慢的玩家只會跳過舊畫面，不會拖慢其他人（原本 gather 會讓整個房間被最慢的人卡住）。"""
    events, room["events"] = room["events"], []
    state = json.dumps({
        "type": "state",
        "players": [{"id": pid, "name": p["name"], "x": round(p["x"]), "y": round(p["y"]),
                     "hp": max(1, math.ceil(p["hp"])), "score": p["score"], "color": p["color"],
                     "weapon": p["weapon"], "inv": p["inv"] > 0}
                    for pid, p in room["players"].items()],
        # 子彈壓縮成 [id, x, y, id, x, y, ...]，客戶端用 id 追蹤並自行推算平滑位置
        "bullets": [v for b in room["bullets"] for v in (b["id"], round(b["x"]), round(b["y"]))],
        "items": [{"k": it["k"], "x": it["x"], "y": it["y"],
                   "s": max(0, (it["exp"] - room["tick"]) // TICK_RATE)} for it in room["items"]],
    }, separators=(",", ":"), ensure_ascii=False)
    for p in room["players"].values():
        if events:
            p["evq"].extend(events)
            del p["evq"][:-30]
        p["latest"] = state
        p["wake"].set()


async def sender(room, pid, p):
    """每位玩家一個送出任務：永遠只送最新的畫面，事件（擊殺、撿道具）不會被丟掉。"""
    ws = p["ws"]
    try:
        while True:
            await p["wake"].wait()
            p["wake"].clear()
            evs, p["evq"] = p["evq"], []
            xs, p["xq"] = p["xq"], []
            msg, p["latest"] = p["latest"], None
            for m in xs:
                await asyncio.wait_for(ws.send_text(m), SEND_TIMEOUT)
            if evs:
                await asyncio.wait_for(ws.send_text(json.dumps(
                    {"type": "ev", "events": evs}, separators=(",", ":"), ensure_ascii=False)), SEND_TIMEOUT)
            if msg:
                await asyncio.wait_for(ws.send_text(msg), SEND_TIMEOUT)
    except asyncio.CancelledError:
        raise
    except Exception:
        room["players"].pop(pid, None)
        try:
            await ws.close()
        except Exception:
            pass


async def game_loop(code):
    room = rooms[code]
    empty_since = None
    nxt = time.monotonic()
    try:
        while rooms.get(code) is room:
            nxt += TICK
            if not room["players"]:
                now = time.monotonic()
                empty_since = empty_since or now
                if now - empty_since > EMPTY_ROOM_TTL:
                    break
            else:
                empty_since = None
                try:
                    step(room)
                except Exception:
                    log.exception("step failed in room %s", code)
                    room["bullets"] = []
                broadcast(room)
            delay = nxt - time.monotonic()
            if delay < -TICK * 2:          # 落後超過 2 個 tick 就重新對時，避免連續補跑造成抖動
                nxt = time.monotonic()
                delay = 0
            await asyncio.sleep(max(0, delay))
    finally:
        if rooms.get(code) is room:
            del rooms[code]


@app.websocket("/ws/{code}/{name}")
async def websocket_game(ws: WebSocket, code: str, name: str):
    await ws.accept()
    ip = ip_of(ws)
    room = rooms.get(code.upper()[:8])

    if not origin_ok(ws.headers):
        return await ws.close(code=4003)
    if ip in banned_ips:
        return await ws.close(code=4009)
    if not rate_ok(("ws", ip), 30, 60) or conn_count[ip] >= MAX_CONN_PER_IP:
        return await ws.close(code=4008)
    if not room:
        return await ws.close(code=4004)
    if len(room["players"]) >= MAX_PLAYERS:
        return await ws.close(code=4005)

    conn_count[ip] += 1
    pid = secrets.token_urlsafe(9)
    x, y = rand_pos()
    room["players"][pid] = {
        "ws": ws, "name": clean_name(name), "x": x, "y": y, "hp": room["cfg"]["hp"], "score": 0,
        "color": pick_color(room), "weapon": "pistol", "weapon_until": 0,
        "next_shot": 0, "inv": SPAWN_PROTECT,
        "inp": {"dx": 0.0, "dy": 0.0, "ax": x + 1.0, "ay": y, "shoot": False},
        "wake": asyncio.Event(), "latest": None, "evq": [], "xq": [],
        "avatar": None, "av_next": 0.0,
        "ip": ip, "src": source_of(ws), "joined": time.time(),
    }
    me = room["players"][pid]
    me["admin"] = me["name"] == ADMIN_NAME
    log.info("%s 加入房間 %s（%s%s）", me["name"], code.upper()[:8], me["src"], "，管理員" if me["admin"] else "")
    send_task = None

    tokens, last, strikes = 60.0, time.monotonic(), 0
    try:
        await ws.send_text(json.dumps({"type": "hello", "id": pid,
                                       "rate": TICK_RATE, "spd": SPEED_PPS,
                                       "admin": me["admin"], "cfg": room["cfg"]}))
        send_task = asyncio.create_task(sender(room, pid, me))
        existing = {k: q["avatar"] for k, q in room["players"].items() if q["avatar"] and k != pid}
        if existing:
            me["xq"].append(json.dumps({"type": "avatars", "a": existing},
                                       separators=(",", ":"), ensure_ascii=False))
            me["wake"].set()
        while True:
            raw = await asyncio.wait_for(ws.receive_text(), IDLE_TIMEOUT)
            p = room["players"].get(pid)
            if not p:
                break
            if len(raw) > MAX_MSG_LEN and not (
                    raw.startswith('{"type":"avatar"') and len(raw) <= MAX_AVATAR_MSG):
                await ws.close(code=1009)
                break

            now = time.monotonic()
            tokens = min(60.0, tokens + (now - last) * 60)
            last = now
            if tokens < 1:
                strikes += 1
                if strikes > 100:
                    await ws.close(code=4008)
                    break
                continue
            tokens -= 1

            try:
                data = json.loads(raw, parse_constant=_bad_const)
                if not isinstance(data, dict):
                    continue
                if data.get("type") == "avatar":
                    t_now = time.monotonic()
                    if t_now < p["av_next"]:
                        continue
                    img = data.get("img")
                    if img in ("", None):
                        p["avatar"] = None
                    else:
                        img = valid_avatar(img)
                        if img is None:
                            continue
                        p["avatar"] = img
                    p["av_next"] = t_now + AVATAR_COOLDOWN
                    push_all(room, {"type": "avatars", "a": {pid: p["avatar"]}})
                    continue
                if data.get("type") == "admin":
                    if p["admin"]:                  # 只有管理員的訊息會被接受
                        apply_admin(room, p, data)
                    continue
                if data.get("type") != "input":
                    continue
                dx = num(data.get("dx", 0), -1, 1)
                dy = num(data.get("dy", 0), -1, 1)
                ax = num(data.get("aimX", p["x"]), -10000, 10000)
                ay = num(data.get("aimY", p["y"]), -10000, 10000)
            except (ValueError, TypeError, OverflowError):
                continue

            n = math.hypot(dx, dy)
            if n > 1:
                dx, dy = dx / n, dy / n
            p["inp"] = {"dx": dx, "dy": dy, "ax": ax, "ay": ay,
                        "shoot": data.get("shoot") is True}
    except asyncio.TimeoutError:
        try:
            await ws.close(code=4001)
        except Exception:
            pass
    except Exception:
        pass
    finally:
        if send_task:
            send_task.cancel()
        if room["players"].pop(pid, None) is not None:
            log.info("%s 離開房間 %s", me["name"], code.upper()[:8])
        conn_count[ip] = max(0, conn_count[ip] - 1)
        try:
            await ws.close()
        except Exception:
            pass


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")),
                proxy_headers=True, forwarded_allow_ips="*")
