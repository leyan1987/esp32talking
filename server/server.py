"""esp32talking 服务器 (M2)

功能:
- 设备注册表:ESP32 按 MAC、安卓按 UUID 自动注册(也可 REST 手工新增),
  支持改名、禁用(在线即踢下线,重连被拒)、删除
- 群组:创建/改名/删除,设备可加入多个群组
- 语音路由:每台设备有一个"当前群组"(客户端可用 select_group 切换,
  管理员也可在网页上指定),音频帧只转发给"当前群组相同"的在线成员
- Web 管理台:浏览器打开 http://<服务器IP>:8000/

协议(WebSocket 文本帧为 JSON,二进制帧为 640 字节 PCM):
  C->S  {"type":"hello","id":"..","kind":"..","join_code":"123456"?}
                                                 首条消息,id=MAC或UUID;
                                                 join_code 可选,自动加入该群号
  C->S  {"type":"select_group","group_id":N}     切换当前群组(监听/通讯目标)
  C->S  {"type":"create_group","name":".."}      新建群组(创建者自动加入并切换)
  C->S  {"type":"join_group","code":"123456"}    凭 6 位群号加入群组
  C->S  {"type":"set_name","name":"老王"}         客户端自改昵称(设备显示名)
  C->S  {"type":"list_groups"}                   请求刷新自己的群组列表
  S->C  {"type":"welcome","device":{...},"groups":[..],"active_group_id":N}
  S->C  {"type":"groups","groups":[..],"active_group_id":N}  群组变更推送
  S->C  {"type":"created","group_id":N,"name":".."}
  S->C  {"type":"device_info","id":"..","name":".."}         昵称已更新
  S->C  {"type":"error","message":".."}
  S->C  {"type":"rejected","reason":".."}        随后断开(设备被禁用)
  S->C  {"type":"ack","echo":".."}               M1 兼容应答
  C->S  {"type":"chat","text":".."}              文字消息发到当前群组(<=200字)
  S->C  {"type":"chat","group_id":N,"from_name":"..","text":"..","ts":".."}
  S->C  {"type":"chat_history","group_id":N,"messages":[..]}
                                                 welcome/切群时补发离线消息(每群留50条)

自环开关:默认不再把音频回发给发送方(真实对讲行为)。
单机自测时启动:  ESP32TALKING_ECHO=1 python server.py (Linux/macOS)
或 PowerShell:    $env:ESP32TALKING_ECHO="1"; python server.py
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import random
import sqlite3
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("esp32talking")

DB_PATH = Path(__file__).parent / "esp32talking.db"
ADMIN_HTML = Path(__file__).parent / "static" / "admin.html"
ECHO_TO_SENDER = os.environ.get("ESP32TALKING_ECHO", "0") == "1"
FLOOR_TIMEOUT = float(os.environ.get("ESP32TALKING_FLOOR_TIMEOUT", "15"))  # 秒,无音频自动释放

app = FastAPI(title="esp32talking")

# ---------------- 数据库 ----------------

db = sqlite3.connect(DB_PATH, check_same_thread=False)
db.row_factory = sqlite3.Row
# WAL + synchronous=NORMAL:默认的 synchronous=FULL 会在每次 commit 时 fsync
# (Windows 上单次可达 10~50ms),而这里所有数据库操作都跑在事件循环里,
# 一 fsync 就卡住整个音频转发。WAL 下写入只追加日志、读不阻塞写,
# 是缓解"同步 IO 阻塞事件循环"最有效且零改动的一步。
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA synchronous=NORMAL")
db.execute("PRAGMA busy_timeout=5000")
db.executescript(
    """
    CREATE TABLE IF NOT EXISTS devices(
        id TEXT PRIMARY KEY,          -- ESP32 的 MAC 或安卓的 UUID
        name TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        priority INTEGER NOT NULL DEFAULT 0,  -- 话权优先级 0~9,高者可抢占
        active_group_id INTEGER,
        created_at TEXT DEFAULT (datetime('now','localtime')),
        last_seen TEXT
    );
    CREATE TABLE IF NOT EXISTS groups(
        id INTEGER PRIMARY KEY,       -- 群号:6 位数字(100000~999999),客户端凭此加入
        name TEXT NOT NULL,
        created_at TEXT DEFAULT (datetime('now','localtime'))
    );
    CREATE TABLE IF NOT EXISTS group_members(
        group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
        device_id TEXT NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
        PRIMARY KEY(group_id, device_id)
    );
    CREATE TABLE IF NOT EXISTS settings(
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS messages(
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        group_id INTEGER NOT NULL,
        from_id TEXT NOT NULL,
        from_name TEXT NOT NULL,
        text TEXT NOT NULL,
        ts TEXT NOT NULL
    );
    """
)
db.execute("PRAGMA foreign_keys=ON")

# 旧库升级:devices 补 priority 列
try:
    db.execute("ALTER TABLE devices ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
    db.commit()
except sqlite3.OperationalError:
    pass  # 列已存在
# 旧库升级:devices 补 recovery_code 列(恢复码)
try:
    db.execute("ALTER TABLE devices ADD COLUMN recovery_code TEXT")
    db.commit()
except sqlite3.OperationalError:
    pass  # 列已存在


def now() -> str:
    import datetime

    return datetime.datetime.now().isoformat(timespec="seconds")


# ---------------- 管理台鉴权 ----------------

TOKEN_TTL = 24 * 3600  # 登录令牌有效期(秒),过期需重新登录
auth_tokens: dict[str, float] = {}  # token -> 签发时间
ADMIN_DEFAULT_PASSWORD = os.environ.get("ESP32TALKING_ADMIN", "admin123")

# 登录防爆破:同一来源 IP 连续失败 LOGIN_MAX_FAILS 次后锁定 LOGIN_LOCKOUT 秒
LOGIN_MAX_FAILS = int(os.environ.get("ESP32TALKING_LOGIN_MAX_FAILS", "5"))
LOGIN_LOCKOUT = int(os.environ.get("ESP32TALKING_LOGIN_LOCKOUT", "600"))
login_fails: dict[str, list[float]] = {}  # ip -> 最近失败时间戳

# WS 设备侧防滥用阈值
JOIN_MAX_FAILS = 5   # 入群号连续失败次数上限(防 6 位群号爆破),超过即断开
CHAT_RATE = 10       # 文字消息限速:每连接 10 秒窗口内最多条数,超速丢弃


def admin_password_hash() -> str | None:
    """读取管理台密码的 PBKDF2 摘要;None 表示尚未设置(用默认密码)。"""
    return get_setting("admin_password_hash", "")


def is_default_password() -> bool:
    """当前密码是否仍为出厂默认(用于前端提醒改密码)。"""
    return verify_password(ADMIN_DEFAULT_PASSWORD)


def verify_password(plain: str) -> bool:
    """校验明文密码。

    只比对 PBKDF2 摘要,数据库里不再留明文——早期版本把密码直接存
    settings.admin_password,一旦 .db 文件泄漏(README 建议用户直接备份该文件),
    密码即等同公开。
    """
    stored = admin_password_hash()
    if not stored:
        # 还没设过密码:与出厂默认值比对(常量时间,防时序侧信道)
        return hmac.compare_digest(plain, ADMIN_DEFAULT_PASSWORD)
    try:
        algo, iters, salt_hex, hash_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", plain.encode(), bytes.fromhex(salt_hex), int(iters))
    except (ValueError, TypeError):
        log.error("管理台密码摘要格式损坏,拒绝所有登录;请删除 settings.admin_password_hash 重置")
        return False
    return hmac.compare_digest(dk.hex(), hash_hex)


def set_admin_password(plain: str) -> None:
    """把密码以 PBKDF2-SHA256(随机盐 + 20 万轮)摘要写入 settings。"""
    salt = os.urandom(16)
    iters = 200_000
    dk = hashlib.pbkdf2_hmac("sha256", plain.encode(), salt, iters)
    set_setting("admin_password_hash", f"pbkdf2_sha256${iters}${salt.hex()}${dk.hex()}")
    # 清掉早期版本的明文记录,避免泄漏且防止回退
    db.execute("DELETE FROM settings WHERE key='admin_password'")
    db.commit()


def migrate_plaintext_password() -> None:
    """旧库升级:把 settings.admin_password 的明文密码转成摘要后删除明文。"""
    row = db.execute("SELECT value FROM settings WHERE key='admin_password'").fetchone()
    if row is None:
        return
    plain = row["value"]
    # 已经是摘要格式(理论上不会,但别踩空)
    if plain.startswith("pbkdf2_sha256$"):
        db.execute("DELETE FROM settings WHERE key='admin_password'")
        db.commit()
        return
    salt = os.urandom(16)
    iters = 200_000
    dk = hashlib.pbkdf2_hmac("sha256", plain.encode(), salt, iters)
    set_setting("admin_password_hash", f"pbkdf2_sha256${iters}${salt.hex()}${dk.hex()}")
    db.execute("DELETE FROM settings WHERE key='admin_password'")
    db.commit()
    log.warning("已把数据库中的明文管理台密码升级为 PBKDF2 摘要(明文已删除)")


def get_setting(key: str, default: str) -> str:
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key: str, value: str) -> None:
    db.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    db.commit()


def allow_auto_register() -> bool:
    """设备白名单开关:关闭后,未在管理台预登记的设备将被拒绝接入。"""
    return get_setting("allow_auto_register", "1") == "1"


def login_locked(ip: str) -> int:
    """返回剩余锁定秒数;0 表示未锁定。"""
    fails = [t for t in login_fails.get(ip, []) if time.time() - t < LOGIN_LOCKOUT]
    login_fails[ip] = fails
    if len(fails) >= LOGIN_MAX_FAILS:
        return int(LOGIN_LOCKOUT - (time.time() - fails[0])) + 1
    return 0


def login_record_fail(ip: str) -> None:
    login_fails.setdefault(ip, []).append(time.time())


async def auth_guard(x_auth_token: str | None = Header(default=None)):
    ts = auth_tokens.get(x_auth_token or "")
    if ts is None or time.time() - ts > TOKEN_TTL:
        auth_tokens.pop(x_auth_token or "", None)
        raise HTTPException(401, "未登录或登录已过期")


# ---------------- 话权(同时只允许一人说话) ----------------

# group_id -> {"device_id","conn_id","granted_at","last_audio"}
floors: dict[int, dict] = {}


def device_name(device_id: str) -> str:
    r = db.execute("SELECT name FROM devices WHERE id = ?", (device_id,)).fetchone()
    return r["name"] if r else device_id


def device_priority(device_id: str) -> int:
    r = db.execute("SELECT priority FROM devices WHERE id = ?", (device_id,)).fetchone()
    return r["priority"] if r else 0


async def broadcast_floor(gid: int) -> None:
    f = floors.get(gid)
    msg = {
        "type": "ptt_status",
        "group_id": gid,
        "held": f is not None,
        "holder_id": f["device_id"] if f else None,
        "holder_name": device_name(f["device_id"]) if f else None,
    }
    for conn in list(conns.values()):
        if gid in conn.member_groups and conn.active_group_id == gid:
            await ws_send_json(conn, msg)


# ---------------- 文字消息 ----------------

CHAT_KEEP = 50          # 每群组保留条数
CHAT_HISTORY_SEND = 30  # 上线/切群时补发条数


async def send_chat_history(conn: "Conn", gid: int) -> None:
    rows = db.execute(
        "SELECT from_name, text, ts FROM messages WHERE group_id = ? "
        "ORDER BY id DESC LIMIT ?",
        (gid, CHAT_HISTORY_SEND),
    ).fetchall()
    await ws_send_json(conn, {
        "type": "chat_history", "group_id": gid,
        "messages": [
            {"from_name": r["from_name"], "text": r["text"], "ts": r["ts"]}
            for r in reversed(rows)
        ],
    })


def allocate_group_id() -> int:
    """分配一个未占用的 6 位群号。"""
    while True:
        gid = random.randint(100000, 999999)
        if not db.execute("SELECT 1 FROM groups WHERE id = ?", (gid,)).fetchone():
            return gid


def find_group_by_code(code: str):
    """按群号字符串查找群组,兼容前导零。"""
    if not code.isdigit():
        return None
    return db.execute("SELECT * FROM groups WHERE id = ?", (int(code),)).fetchone()


# ---------------- 在线连接 ----------------


@dataclass
class Conn:
    conn_id: str
    ws: WebSocket
    device_id: str
    active_group_id: int | None = None
    member_groups: set[int] = field(default_factory=set)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    audio_drops: int = 0          # 未持话权被丢弃的音频帧计数
    send_timeouts: int = 0        # 音频下行拥塞丢帧次数(链路跟不上帧率)
    join_fails: int = 0           # 入群号失败次数(防爆破)
    chat_times: deque = field(default_factory=deque)  # 聊天限速滑动窗口


conns: dict[str, Conn] = {}          # conn_id -> Conn
conn_by_device: dict[str, str] = {}  # device_id -> conn_id (保留最新)


async def ws_send_json(conn: Conn, obj: dict) -> None:
    try:
        async with conn.send_lock:
            await conn.ws.send_text(json.dumps(obj, ensure_ascii=False))
    except Exception:
        log.exception("发送给 %s 失败", conn.device_id)


async def kick(conn: Conn, reason: str) -> None:
    """通知并断开某连接(禁用/删除设备时调用)。"""
    try:
        async with conn.send_lock:
            await conn.ws.send_text(json.dumps({"type": "rejected", "reason": reason}))
            await conn.ws.close(code=1008, reason=reason)
    except Exception:
        pass


def group_rows(device_id: str) -> list[dict]:
    rows = db.execute(
        """SELECT g.id, g.name FROM groups g
           JOIN group_members m ON m.group_id = g.id
           WHERE m.device_id = ? ORDER BY g.id""",
        (device_id,),
    ).fetchall()
    return [{"id": r["id"], "name": r["name"]} for r in rows]


async def push_groups(conn: Conn) -> None:
    await ws_send_json(
        conn,
        {
            "type": "groups",
            "groups": group_rows(conn.device_id),
            "active_group_id": conn.active_group_id,
        },
    )


def first_group_of(device_id: str) -> int | None:
    r = db.execute(
        "SELECT MIN(group_id) AS g FROM group_members WHERE device_id = ?", (device_id,)
    ).fetchone()
    return r["g"]


# ---------------- WebSocket 端点 ----------------


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket) -> None:
    await ws.accept()
    conn_id = f"{ws.client.host}:{ws.client.port}"
    conn: Conn | None = None
    try:
        # ---- 第一条消息必须是 hello ----
        msg = await ws.receive()
        if msg.get("text") is None:
            await ws.close(code=1002)
            return
        try:
            hello = json.loads(msg["text"])
        except json.JSONDecodeError:
            await ws.close(code=1002)
            return
        device_id = str(hello.get("id") or hello.get("mac") or "").strip().upper()
        if not device_id:
            await ws.close(code=1002)
            return

        # ---- 设备恢复码(M2.4):重装 App 后凭 10 位恢复码找回原设备身份 ----
        rec = str(hello.get("recovery") or "").strip()
        if not (rec.isdigit() and len(rec) == 10):
            rec = ""

        def gen_recovery() -> str:
            while True:
                code = "".join(random.choice("0123456789") for _ in range(10))
                if db.execute(
                    "SELECT 1 FROM devices WHERE recovery_code = ?", (code,)
                ).fetchone() is None:
                    return code

        dev = db.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()
        if dev is None and rec:
            # 上报的 id 未注册,但恢复码能对上已有设备 -> 找回身份(历史群组随 welcome 下发)
            dev = db.execute(
                "SELECT * FROM devices WHERE recovery_code = ?", (rec,)
            ).fetchone()
            if dev is not None:
                log.info("设备凭恢复码找回身份: %s (上报 id %s)", dev["id"], device_id)
        if dev is None:
            # 白名单模式:管理员关闭自动注册后,未知设备一律拒绝
            if not allow_auto_register():
                await ws.send_text(
                    json.dumps(
                        {"type": "rejected", "reason": "设备未注册(服务器已开启白名单)"},
                        ensure_ascii=False,
                    )
                )
                log.info("拒绝未注册设备: %s (自动注册已关闭)", device_id)
                await ws.close(code=1008)
                return
            db.execute(
                "INSERT INTO devices(id, name, recovery_code, last_seen) VALUES(?, ?, ?, ?)",
                (device_id, f"设备-{device_id[-4:]}", rec or gen_recovery(), now()),
            )
            db.commit()
            dev = db.execute("SELECT * FROM devices WHERE id = ?", (device_id,)).fetchone()
            log.info("新设备自动注册: %s (%s)", device_id, hello.get("kind", "?"))
        else:
            if dev["recovery_code"] is None:
                code = gen_recovery()
                db.execute(
                    "UPDATE devices SET recovery_code = ? WHERE id = ?", (code, dev["id"])
                )
                db.commit()
                dev = db.execute("SELECT * FROM devices WHERE id = ?", (dev["id"],)).fetchone()
            elif rec and rec != dev["recovery_code"]:
                # 客户端上报了不同的恢复码:未被其他设备占用则采用(客户端为准)
                taken = db.execute(
                    "SELECT id FROM devices WHERE recovery_code = ? AND id != ?",
                    (rec, dev["id"]),
                ).fetchone()
                if taken is None:
                    db.execute(
                        "UPDATE devices SET recovery_code = ? WHERE id = ?", (rec, dev["id"])
                    )
                    db.commit()
                    dev = db.execute(
                        "SELECT * FROM devices WHERE id = ?", (dev["id"],)
                    ).fetchone()
                    log.info("设备 %s 更新恢复码", dev["id"])
        device_id = dev["id"]  # 恢复身份后以服务器记录为准
        if not dev["enabled"]:
            await ws.send_text(
                json.dumps({"type": "rejected", "reason": "设备已被禁用"}, ensure_ascii=False)
            )
            log.info("拒绝被禁用设备接入: %s", device_id)
            await ws.close(code=1008)
            return

        # ---- hello 携带 join_code 时自动加入该群组(ESP32 免输入加入方式) ----
        join_code = str(hello.get("join_code") or "").strip()
        if join_code:
            g = find_group_by_code(join_code)
            if g is not None:
                db.execute(
                    "INSERT OR IGNORE INTO group_members(group_id, device_id) VALUES(?, ?)",
                    (g["id"], device_id),
                )
                db.commit()
                log.info("设备 %s 凭群号 %s 加入群组", device_id, join_code)
            else:
                log.warning("设备 %s 的 join_code %s 无效,忽略", device_id, join_code)

        # ---- 同设备重复连接:踢掉旧连接 ----
        old = conn_by_device.get(device_id)
        if old and old in conns:
            log.info("设备 %s 重复连接,踢掉旧连接 %s", device_id, old)
            await kick(conns[old], "设备在其他地方连接")
            conns.pop(old, None)

        conn = Conn(conn_id=conn_id, ws=ws, device_id=device_id)
        conn.member_groups = {g["id"] for g in group_rows(device_id)}
        active = dev["active_group_id"]
        conn.active_group_id = active if active in conn.member_groups else (
            next(iter(sorted(conn.member_groups)), None)
        )
        conns[conn_id] = conn
        conn_by_device[device_id] = conn_id
        db.execute("UPDATE devices SET last_seen = ? WHERE id = ?", (now(), device_id))
        db.commit()

        await ws_send_json(
            conn,
            {
                "type": "welcome",
                "device": {
                    "id": device_id,
                    "name": dev["name"],
                    "recovery_code": dev["recovery_code"],
                },
                "groups": group_rows(device_id),
                "active_group_id": conn.active_group_id,
            },
        )
        # 上线补发当前群组的离线文字消息
        if conn.active_group_id is not None:
            await send_chat_history(conn, conn.active_group_id)
        log.info(
            "设备上线: %s (%s) 当前群组 %s, 在线 %d",
            device_id, dev["name"], conn.active_group_id, len(conns),
        )

        # ---- 消息循环 ----
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                break
            if "text" in msg and msg["text"] is not None:
                await handle_text(conn, msg["text"])
            elif "bytes" in msg and msg["bytes"] is not None:
                await relay_audio(conn, msg["bytes"])
    except WebSocketDisconnect:
        pass
    finally:
        if conn is not None:
            conns.pop(conn.conn_id, None)
            if conn_by_device.get(conn.device_id) == conn.conn_id:
                conn_by_device.pop(conn.device_id, None)
            # 释放该连接持有的话权
            for gid, f in list(floors.items()):
                if f["conn_id"] == conn.conn_id:
                    floors.pop(gid, None)
                    await broadcast_floor(gid)
            log.info("设备下线: %s (在线 %d)", conn.device_id, len(conns))


async def handle_text(conn: Conn, text: str) -> None:
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return
    t = obj.get("type")

    if t == "select_group":
        gid = obj.get("group_id")
        # 兼容固件/客户端凭 6 位群号切换当前群组(除 group_id 外新增 code 入参)
        if not isinstance(gid, int):
            code = str(obj.get("code", "")).strip()
            if code:
                g = find_group_by_code(code)
                if g is not None and g["id"] in conn.member_groups:
                    gid = g["id"]
        if isinstance(gid, int) and gid in conn.member_groups:
            conn.active_group_id = gid
            db.execute(
                "UPDATE devices SET active_group_id = ? WHERE id = ?", (gid, conn.device_id)
            )
            db.commit()
            await push_groups(conn)
            await send_chat_history(conn, gid)  # 切群后补发该群离线消息
            log.info("设备 %s 切换群组 -> %d", conn.device_id, gid)

    elif t == "chat_history":
        # 客户端按需拉取群历史(界面重新打开时)
        gid = obj.get("group_id")
        if isinstance(gid, int) and gid in conn.member_groups:
            await send_chat_history(conn, gid)

    elif t == "chat":
        # 文字消息:发到当前群组,持久化,在线成员实时收,离线成员上线补发。
        # 限速:每连接 10 秒窗口内最多 CHAT_RATE 条,超速静默丢弃(防刷屏 DoS)
        now_ts = time.time()
        times = conn.chat_times
        while times and now_ts - times[0] > 10:
            times.popleft()
        if len(times) >= CHAT_RATE:
            log.warning("设备 %s 聊天超速(>%d/10s),丢弃", conn.device_id, CHAT_RATE)
            return
        times.append(now_ts)
        text = str(obj.get("text", "")).strip()[:200]
        gid = conn.active_group_id
        if not text or gid is None or gid not in conn.member_groups:
            return
        from_name = device_name(conn.device_id)
        ts = now()
        db.execute(
            "INSERT INTO messages(group_id, from_id, from_name, text, ts) VALUES(?,?,?,?,?)",
            (gid, conn.device_id, from_name, text, ts),
        )
        db.execute(
            "DELETE FROM messages WHERE group_id = ? AND id NOT IN "
            "(SELECT id FROM messages WHERE group_id = ? ORDER BY id DESC LIMIT ?)",
            (gid, gid, CHAT_KEEP),
        )
        db.commit()
        msg = {
            "type": "chat", "group_id": gid, "from_id": conn.device_id,
            "from_name": from_name, "text": text, "ts": ts,
        }
        for c in list(conns.values()):
            if gid in c.member_groups and c.active_group_id == gid:
                await ws_send_json(c, msg)

    elif t == "create_group":
        # 安卓端"新建群组":创建后创建者自动加入并切换为当前群组
        name = str(obj.get("name", "")).strip()
        if not name:
            await ws_send_json(conn, {"type": "error", "message": "群组名不能为空"})
            return
        gid = allocate_group_id()
        db.execute("INSERT INTO groups(id, name) VALUES(?, ?)", (gid, name))
        db.execute(
            "INSERT INTO group_members(group_id, device_id) VALUES(?, ?)",
            (gid, conn.device_id),
        )
        conn.member_groups.add(gid)
        conn.active_group_id = gid
        db.execute(
            "UPDATE devices SET active_group_id = ? WHERE id = ?", (gid, conn.device_id)
        )
        db.commit()
        await ws_send_json(conn, {"type": "created", "group_id": gid, "name": name})
        await push_groups(conn)
        log.info("设备 %s 创建群组 %d (%s)", conn.device_id, gid, name)

    elif t == "join_group":
        # 凭 6 位群号加入群组(防爆破:连续失败 JOIN_MAX_FAILS 次直接断开)
        code = str(obj.get("code", "")).strip()
        g = find_group_by_code(code)
        if g is None:
            conn.join_fails += 1
            if conn.join_fails >= JOIN_MAX_FAILS:
                await ws_send_json(
                    conn, {"type": "rejected", "reason": "群号尝试次数过多,连接已断开"}
                )
                log.warning("设备 %s 疑似群号爆破(连续 %d 次失败),断开", conn.device_id, conn.join_fails)
                try:
                    await conn.ws.close(code=1008)
                except Exception:
                    pass
                return
            await ws_send_json(conn, {"type": "error", "message": f"群号 {code} 不存在"})
            return
        conn.join_fails = 0
        db.execute(
            "INSERT OR IGNORE INTO group_members(group_id, device_id) VALUES(?, ?)",
            (g["id"], conn.device_id),
        )
        db.commit()
        conn.member_groups.add(g["id"])
        if conn.active_group_id is None:
            conn.active_group_id = g["id"]
            db.execute(
                "UPDATE devices SET active_group_id = ? WHERE id = ?",
                (g["id"], conn.device_id),
            )
            db.commit()
        await push_groups(conn)
        log.info("设备 %s 凭群号 %s 加入群组 %d", conn.device_id, code, g["id"])

    elif t == "set_name":
        # 客户端自改昵称(管理台改名依然有效,后改的生效)
        name = str(obj.get("name", "")).strip()[:20]
        if not name:
            await ws_send_json(conn, {"type": "error", "message": "昵称不能为空"})
            return
        db.execute("UPDATE devices SET name = ? WHERE id = ?", (name, conn.device_id))
        db.commit()
        await ws_send_json(
            conn, {"type": "device_info", "id": conn.device_id, "name": name}
        )
        log.info("设备 %s 修改昵称 -> %s", conn.device_id, name)

    elif t == "ptt_request":
        # 申请话权:仅对"当前群组";无主则授予,有人则比较优先级(高者抢占)
        gid = conn.active_group_id
        if gid is None or gid not in conn.member_groups:
            await ws_send_json(conn, {"type": "error", "message": "未加入群组,无法申请话权"})
            return
        f = floors.get(gid)
        if f is not None and f["conn_id"] in conns and f["device_id"] != conn.device_id:
            if device_priority(conn.device_id) <= device_priority(f["device_id"]):
                await ws_send_json(conn, {
                    "type": "ptt_deny", "group_id": gid,
                    "holder_name": device_name(f["device_id"]),
                })
                return
            old = conns.get(f["conn_id"])
            if old is not None:
                await ws_send_json(old, {"type": "ptt_revoke", "group_id": gid})
            log.info("话权抢占: 群组 %d %s -> %s", gid, f["device_id"], conn.device_id)
        floors[gid] = {
            "device_id": conn.device_id, "conn_id": conn.conn_id,
            "granted_at": time.time(), "last_audio": time.time(),
        }
        await ws_send_json(conn, {"type": "ptt_grant", "group_id": gid})
        await broadcast_floor(gid)
        log.info("话权授予: 群组 %d -> %s", gid, conn.device_id)

    elif t == "ptt_release":
        gid = conn.active_group_id
        f = floors.get(gid) if gid is not None else None
        if f and f["device_id"] == conn.device_id:
            floors.pop(gid, None)
            await broadcast_floor(gid)

    elif t == "rename_group":
        # 客户端(安卓)改名自己所在的群组
        gid = obj.get("group_id")
        name = str(obj.get("name", "")).strip()[:20]
        if not name:
            await ws_send_json(conn, {"type": "error", "message": "群组名不能为空"})
            return
        if not isinstance(gid, int) or gid not in conn.member_groups:
            await ws_send_json(conn, {"type": "error", "message": "只能修改自己所在的群组"})
            return
        db.execute("UPDATE groups SET name = ? WHERE id = ?", (name, gid))
        db.commit()
        for c in list(conns.values()):
            if gid in c.member_groups:
                await push_groups(c)

    elif t == "list_members":
        gid = obj.get("group_id")
        if isinstance(gid, int) and gid in conn.member_groups:
            rows = db.execute(
                """SELECT d.id, d.name FROM devices d
                   JOIN group_members m ON m.device_id = d.id
                   WHERE m.group_id = ? ORDER BY d.id""",
                (gid,),
            ).fetchall()
            await ws_send_json(conn, {
                "type": "members", "group_id": gid,
                "members": [
                    {"id": r["id"], "name": r["name"], "online": r["id"] in conn_by_device}
                    for r in rows
                ],
            })

    elif t == "list_groups":
        await push_groups(conn)

    else:
        await ws_send_json(conn, {"type": "ack", "echo": text})


async def relay_audio(sender: Conn, data: bytes) -> None:
    gid = sender.active_group_id
    if gid is None:
        return
    # 话权门控:未持话权的音频一律丢弃(M3)
    f = floors.get(gid)
    if f is None or f["device_id"] != sender.device_id:
        sender.audio_drops += 1
        if sender.audio_drops == 1 or sender.audio_drops % 200 == 0:
            log.warning(
                "%s(%s) 未持有群组 %d 话权,丢弃音频帧(累计 %d)",
                sender.device_id, sender.conn_id, gid, sender.audio_drops,
            )
        return
    f["last_audio"] = time.time()
    if ECHO_TO_SENDER:
        try:
            async with sender.send_lock:
                await sender.ws.send_bytes(data)
        except Exception:
            pass

    # 并行扇出:原先对每个接收者串行 await,只要有一位链路慢(信号差、
    # 手机进省电),整组所有人的音频都会被它拖住并累积抖动,进而触发丢帧。
    # 这里改为并发下发,单个慢客户端的延迟不再传导给其他人。
    targets = [
        c for c in conns.values()
        if c.device_id != sender.device_id
        and c.active_group_id == gid
        and gid in c.member_groups
    ]
    if not targets:
        return
    results = await asyncio.gather(
        *(_send_bytes(c, data) for c in targets), return_exceptions=True
    )
    for conn, res in zip(targets, results):
        if isinstance(res, Exception):
            log.warning("转发给 %s 失败: %s", conn.device_id, res)


# 音频下行"丢帧式限流"。
#
# 为什么不是简单的超时取消:WebSocket 一帧是长度前缀 + 载荷,如果在
# send_bytes 半途 await 处 cancel,可能已写出半帧,后续所有帧都会错位,
# 必须重连才能恢复。所以这里不做取消,而是"上一帧还没发完就丢这一帧":
#   - 局域网正常时 send 是微秒级,锁几乎永远空闲,一帧不丢;
#   - 接收方链路差时,它本来也播不赢 50 帧/秒,丢帧只会让它更接近实时;
#   - 关键是内存:帧不会在锁后面排队,延迟不会无上限增长。
# 这比"排队等"和"取消写入"都安全。
async def _send_bytes(conn: Conn, data: bytes) -> None:
    if conn.send_lock.locked():
        # 上一帧仍在发送:该链路跟不上 20ms 的帧率,丢掉这一帧
        conn.send_timeouts += 1
        if conn.send_timeouts == 1 or conn.send_timeouts % 200 == 0:
            log.warning(
                "%s(%s) 音频下行拥塞,丢弃积压帧(累计 %d)",
                conn.device_id, conn.conn_id, conn.send_timeouts,
            )
        return
    async with conn.send_lock:
        await conn.ws.send_bytes(data)


# ---------------- REST 管理接口 ----------------


def device_payload(r: sqlite3.Row) -> dict:
    return {
        "id": r["id"],
        "name": r["name"],
        "enabled": bool(r["enabled"]),
        "priority": r["priority"],
        "recovery_code": r["recovery_code"],
        "online": r["id"] in conn_by_device,
        "active_group_id": r["active_group_id"],
        "last_seen": r["last_seen"],
        "groups": group_rows(r["id"]),
    }


@app.get("/")
async def admin_page():
    return FileResponse(ADMIN_HTML, media_type="text/html")


@app.post("/api/login")
async def login(body: dict, request: Request):
    ip = request.client.host if request.client else "?"
    remain = login_locked(ip)
    if remain > 0:
        log.warning("登录尝试被限流: %s (剩余 %ds)", ip, remain)
        raise HTTPException(429, f"尝试次数过多,请 {remain} 秒后重试")
    # PBKDF2 20 万轮在本机实测约 55ms。这是 CPU 密集的纯同步计算,
    # 若直接在事件循环里跑,每次登录都会把正在转发的音频卡住 55ms
    # (足够掉 2~3 个 20ms 帧)。丢进线程池,让事件循环继续收发音频。
    ok = await asyncio.to_thread(verify_password, str(body.get("password", "")))
    if not ok:
        login_record_fail(ip)
        log.warning("管理台登录失败: %s", ip)
        raise HTTPException(401, "密码错误")
    login_fails.pop(ip, None)
    token = uuid.uuid4().hex
    auth_tokens[token] = time.time()
    log.info("管理台登录成功")
    return {"token": token, "default_password": await asyncio.to_thread(is_default_password)}


@app.post("/api/logout")
async def logout(x_auth_token: str | None = Header(default=None)):
    auth_tokens.pop(x_auth_token or "", None)
    return {"ok": True}


@app.post("/api/password", dependencies=[Depends(auth_guard)])
async def change_password(body: dict):
    old, new = str(body.get("old", "")), str(body.get("new", ""))
    if not await asyncio.to_thread(verify_password, old):
        raise HTTPException(400, "旧密码错误")
    if len(new) < 6:
        raise HTTPException(400, "新密码至少 6 位")
    await asyncio.to_thread(set_admin_password, new)
    # 改密后清空所有已签发令牌,强制重新登录(避免旧令牌继续有效)
    auth_tokens.clear()
    log.info("管理台密码已修改,所有登录令牌已失效")
    return {"ok": True}


@app.get("/api/settings", dependencies=[Depends(auth_guard)])
async def get_settings():
    return {
        "allow_auto_register": allow_auto_register(),
        "default_password": await asyncio.to_thread(is_default_password),
    }


@app.patch("/api/settings", dependencies=[Depends(auth_guard)])
async def patch_settings(body: dict):
    if "allow_auto_register" in body:
        on = bool(body["allow_auto_register"])
        set_setting("allow_auto_register", "1" if on else "0")
        log.info("设备自动注册(白名单)开关: %s", "开启" if on else "关闭")
    return {"ok": True}


@app.get("/api/devices", dependencies=[Depends(auth_guard)])
async def list_devices():
    rows = db.execute("SELECT * FROM devices ORDER BY created_at").fetchall()
    return {"devices": [device_payload(r) for r in rows]}


@app.post("/api/devices", dependencies=[Depends(auth_guard)])
async def add_device(body: dict):
    dev_id = str(body.get("id", "")).strip().upper()
    if not dev_id:
        raise HTTPException(400, "缺少设备 id(MAC 或 UUID)")
    name = str(body.get("name") or f"设备-{dev_id[-4:]}").strip()[:20]
    if db.execute("SELECT 1 FROM devices WHERE id = ?", (dev_id,)).fetchone():
        raise HTTPException(409, "设备已存在")
    db.execute("INSERT INTO devices(id, name, last_seen) VALUES(?, ?, ?)", (dev_id, name, now()))
    db.commit()
    r = db.execute("SELECT * FROM devices WHERE id = ?", (dev_id,)).fetchone()
    return device_payload(r)


@app.patch("/api/devices/{device_id}", dependencies=[Depends(auth_guard)])
async def patch_device(device_id: str, body: dict):
    r = db.execute("SELECT * FROM devices WHERE id = ?", (device_id.upper(),)).fetchone()
    if r is None:
        raise HTTPException(404, "设备不存在")
    updates, args = [], []

    if "name" in body:
        updates.append("name = ?")
        args.append(str(body["name"]).strip()[:20])
    if "priority" in body:
        p = body["priority"]
        if not isinstance(p, int) or not (0 <= p <= 9):
            raise HTTPException(400, "优先级取值 0~9")
        updates.append("priority = ?")
        args.append(p)
    if "enabled" in body:
        updates.append("enabled = ?")
        args.append(1 if body["enabled"] else 0)
    if "active_group_id" in body:
        gid = body["active_group_id"]
        if gid is not None:
            member = db.execute(
                "SELECT 1 FROM group_members WHERE group_id = ? AND device_id = ?",
                (gid, device_id.upper()),
            ).fetchone()
            if not member:
                raise HTTPException(400, "设备不在该群组中")
        updates.append("active_group_id = ?")
        args.append(gid)

    if updates:
        db.execute(f"UPDATE devices SET {', '.join(updates)} WHERE id = ?", (*args, device_id.upper()))
        db.commit()

    r = db.execute("SELECT * FROM devices WHERE id = ?", (device_id.upper(),)).fetchone()
    payload = device_payload(r)

    # 同步在线设备
    cid = conn_by_device.get(device_id.upper())
    if cid and cid in conns:
        conn = conns[cid]
        if "active_group_id" in body:
            conn.active_group_id = body["active_group_id"]
        if body.get("enabled") is False:
            await kick(conn, "设备已被管理员禁用")
        elif body.get("enabled") is True:
            await push_groups(conn)
        else:
            await push_groups(conn)
    return payload


@app.delete("/api/devices/{device_id}", dependencies=[Depends(auth_guard)])
async def delete_device(device_id: str):
    dev_id = device_id.upper()
    if db.execute("SELECT 1 FROM devices WHERE id = ?", (dev_id,)).fetchone() is None:
        raise HTTPException(404, "设备不存在")
    cid = conn_by_device.get(dev_id)
    if cid and cid in conns:
        await kick(conns[cid], "设备已被管理员删除")
    db.execute("DELETE FROM devices WHERE id = ?", (dev_id,))
    db.commit()
    return {"ok": True}


@app.get("/api/groups", dependencies=[Depends(auth_guard)])
async def list_groups():
    rows = db.execute("SELECT * FROM groups ORDER BY id").fetchall()
    out = []
    for g in rows:
        members = db.execute(
            """SELECT d.id, d.name FROM devices d
               JOIN group_members m ON m.device_id = d.id
               WHERE m.group_id = ? ORDER BY d.id""",
            (g["id"],),
        ).fetchall()
        out.append(
            {
                "id": g["id"],
                "name": g["name"],
                "members": [
                    {"id": m["id"], "name": m["name"], "online": m["id"] in conn_by_device}
                    for m in members
                ],
            }
        )
    return {"groups": out}


@app.post("/api/groups", dependencies=[Depends(auth_guard)])
async def create_group(body: dict):
    name = str(body.get("name", "")).strip()[:20]
    if not name:
        raise HTTPException(400, "群组名不能为空")
    gid = allocate_group_id()
    db.execute("INSERT INTO groups(id, name) VALUES(?, ?)", (gid, name))
    db.commit()
    return {"id": gid, "name": name, "members": []}


@app.patch("/api/groups/{group_id}", dependencies=[Depends(auth_guard)])
async def rename_group(group_id: int, body: dict):
    name = str(body.get("name", "")).strip()[:20]
    if not name:
        raise HTTPException(400, "群组名不能为空")
    if db.execute("SELECT 1 FROM groups WHERE id = ?", (group_id,)).fetchone() is None:
        raise HTTPException(404, "群组不存在")
    db.execute("UPDATE groups SET name = ? WHERE id = ?", (name, group_id))
    db.commit()
    # 推送给所有在该群组里的在线成员
    for conn in list(conns.values()):
        if group_id in conn.member_groups:
            await push_groups(conn)
    return {"ok": True}


@app.delete("/api/groups/{group_id}", dependencies=[Depends(auth_guard)])
async def delete_group(group_id: int):
    if db.execute("SELECT 1 FROM groups WHERE id = ?", (group_id,)).fetchone() is None:
        raise HTTPException(404, "群组不存在")
    affected = [
        c for c in conns.values() if group_id in c.member_groups
    ]
    db.execute("DELETE FROM groups WHERE id = ?", (group_id,))
    db.commit()
    for conn in affected:
        conn.member_groups.discard(group_id)
        if conn.active_group_id == group_id:
            conn.active_group_id = first_group_of(conn.device_id)
            db.execute(
                "UPDATE devices SET active_group_id = ? WHERE id = ?",
                (conn.active_group_id, conn.device_id),
            )
            db.commit()
        await push_groups(conn)
    return {"ok": True}


@app.post("/api/groups/{group_id}/members", dependencies=[Depends(auth_guard)])
async def add_member(group_id: int, body: dict):
    dev_id = str(body.get("device_id", "")).strip().upper()
    if db.execute("SELECT 1 FROM groups WHERE id = ?", (group_id,)).fetchone() is None:
        raise HTTPException(404, "群组不存在")
    if db.execute("SELECT 1 FROM devices WHERE id = ?", (dev_id,)).fetchone() is None:
        raise HTTPException(404, "设备不存在")
    db.execute(
        "INSERT OR IGNORE INTO group_members(group_id, device_id) VALUES(?, ?)",
        (group_id, dev_id),
    )
    db.commit()
    # 若设备还没有活动群组,默认设为该群组
    cid = conn_by_device.get(dev_id)
    if cid and cid in conns:
        conn = conns[cid]
        conn.member_groups.add(group_id)
        if conn.active_group_id is None:
            conn.active_group_id = group_id
            db.execute("UPDATE devices SET active_group_id = ? WHERE id = ?", (group_id, dev_id))
            db.commit()
        await push_groups(conn)
    return {"ok": True}


@app.delete("/api/groups/{group_id}/members/{device_id}", dependencies=[Depends(auth_guard)])
async def remove_member(group_id: int, device_id: str):
    dev_id = device_id.upper()
    db.execute(
        "DELETE FROM group_members WHERE group_id = ? AND device_id = ?", (group_id, dev_id)
    )
    db.commit()
    cid = conn_by_device.get(dev_id)
    if cid and cid in conns:
        conn = conns[cid]
        conn.member_groups.discard(group_id)
        if conn.active_group_id == group_id:
            conn.active_group_id = first_group_of(dev_id)
            db.execute(
                "UPDATE devices SET active_group_id = ? WHERE id = ?",
                (conn.active_group_id, dev_id),
            )
            db.commit()
        await push_groups(conn)
    return {"ok": True}


@app.exception_handler(HTTPException)
async def http_exc_handler(request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.on_event("startup")
async def on_startup():
    """启动时的收尾:明文密码迁移 + 话权超时清理。"""
    migrate_plaintext_password()
    await start_floor_sweeper()


async def start_floor_sweeper():
    """定期清理话权超时(持有者 15 秒无音频自动释放)。"""

    async def _sweep():
        while True:
            await asyncio.sleep(3)
            now = time.time()
            for gid, f in list(floors.items()):
                if now - f["last_audio"] > FLOOR_TIMEOUT:
                    floors.pop(gid, None)
                    log.info("话权超时释放: 群组 %d (%s)", gid, f["device_id"])
                    await broadcast_floor(gid)

    asyncio.create_task(_sweep())


if __name__ == "__main__":
    import uvicorn

    # ws_max_size: 单条 WS 消息上限 1MB(正常音频帧 164B/640B, 控制消息 KB 级),
    # 超大帧直接断开, 防止恶意客户端用巨帧打满内存
    uvicorn.run(app, host="0.0.0.0", port=8000, ws_max_size=1 << 20)
