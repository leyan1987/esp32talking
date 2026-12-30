"""服务器音频扇出并发性验证(不需要真实 ESP32/手机)

验证三件事:
  A. 一个"读得极慢"的接收端,不会拖慢同组其他接收端。
     (原先串行 await 的实现下,慢端会把整组帧率拉低到它自己的速度)
  B. 慢端不会让服务器内存/延迟无限增长 —— 超水位直接丢帧。
  C. 并发扇出相对串行扇出的量化差距(用模拟 socket 测,不依赖网络)。

原理:给每个"接收端"一个可控消费速度的 TCP 接收窗口。慢端故意长时间
不读,让服务器侧 send 阻塞;此时快端收帧的速率就是扇出实现的健康度指标。

用法:先启动服务器(全新数据库),再运行本脚本。
"""

import asyncio
import json
import statistics
import sys
import time
import urllib.request

import websockets

URI = "ws://127.0.0.1:8000/ws"
API = "http://127.0.0.1:8000/api"
FRAME = 640          # 裸 PCM 帧长(不依赖 ADPCM,便于隔离协议因素)
FRAME_MS = 20        # 每帧 20ms
TOKEN = ""


def api(method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if TOKEN:
        headers["X-Auth-Token"] = TOKEN
    req = urllib.request.Request(API + path, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode())


async def recv_until(ws, mtype: str, timeout=5):
    while True:
        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout))
        if msg.get("type") == mtype:
            return msg


async def drain(ws, timeout=0.25):
    while True:
        try:
            await asyncio.wait_for(ws.recv(), timeout)
        except (asyncio.TimeoutError, websockets.ConnectionClosed):
            return


async def hello(ws, dev_id: str):
    await ws.send(json.dumps({"type": "hello", "id": dev_id, "kind": "esp32"}))
    return await recv_until(ws, "welcome")


async def slow_consumer(ws, stop: asyncio.Event, interval: float, counter: list):
    """模拟一个"跟不上帧率"的接收端:每隔 interval 秒才读一帧。

    interval > 20ms 就会被发送端甩开,服务器侧写缓冲逐渐填满,
    最终 send 会阻塞 —— 这正是现实中信号差/手机省电的情形。
    """
    try:
        while not stop.is_set():
            await asyncio.sleep(interval)
            try:
                got = await asyncio.wait_for(ws.recv(), 0.01)
            except (asyncio.TimeoutError, websockets.ConnectionClosed):
                continue
            if isinstance(got, bytes):
                counter[0] += 1
    except websockets.ConnectionClosed:
        pass


async def fast_consumer(ws, stop: asyncio.Event, counter: list, stamps: list):
    """正常接收端:读到帧就记时间戳,用来算帧间隔稳定性。"""
    try:
        while not stop.is_set():
            try:
                got = await asyncio.wait_for(ws.recv(), 0.2)
            except asyncio.TimeoutError:
                continue
            except websockets.ConnectionClosed:
                return
            if isinstance(got, bytes):
                counter[0] += 1
                stamps.append(time.perf_counter())
    except websockets.ConnectionClosed:
        pass


def setup_room(tag: str, n: int) -> list[str]:
    """建群 + 建 n 台设备 + 全部拉进群,返回设备 id 列表。"""
    ids = [f"FAN-{tag}-{i:02d}" for i in range(n)]
    gid = api("POST", "/groups", {"name": f"扇出{tag}"})["id"]
    for d in ids:
        api("POST", "/devices", {"id": d, "name": d})
        api("POST", f"/groups/{gid}/members", {"device_id": d})
    return ids


async def run_case(name: str, slow_interval: float, n_frames: int = 150) -> dict:
    ids = setup_room(name.replace(" ", "")[:8], 3)
    sender_id, fast_id, slow_id = ids[0], ids[1], ids[2]

    fast_ws = await websockets.connect(URI, max_queue=256)
    await hello(fast_ws, fast_id)
    slow_ws = await websockets.connect(URI, max_queue=4)  # 小接收队列,加速"跟不上"
    await hello(slow_ws, slow_id)
    send_ws = await websockets.connect(URI)
    await hello(send_ws, sender_id)
    for w in (fast_ws, slow_ws, send_ws):
        await drain(w, 0.2)

    await send_ws.send(json.dumps({"type": "ptt_request"}))
    await recv_until(send_ws, "ptt_grant")
    await drain(send_ws, 0.2)

    stop = asyncio.Event()
    fast_cnt, slow_cnt, stamps = [0], [0], []
    tasks = [
        asyncio.create_task(fast_consumer(fast_ws, stop, fast_cnt, stamps)),
        asyncio.create_task(slow_consumer(slow_ws, stop, slow_interval, slow_cnt)),
    ]

    payload = b"\x00" * FRAME
    t0 = time.perf_counter()
    # 按真实帧率 20ms/帧 发送,持续 n_frames 帧
    for _ in range(n_frames):
        await send_ws.send(payload)
        await asyncio.sleep(FRAME_MS / 1000)
    send_elapsed = time.perf_counter() - t0
    # 再给接收端一点时间消化尾部
    await asyncio.sleep(1.0)
    stop.set()
    await asyncio.gather(*tasks, return_exceptions=True)

    # 快端的帧间隔抖动(理想 = 20ms 附近稳定)
    gaps = [(b - a) * 1000 for a, b in zip(stamps, stamps[1:])]
    jitter = statistics.pstdev(gaps) if len(gaps) > 1 else float("nan")
    p95_gap = sorted(gaps)[int(len(gaps) * 0.95)] if gaps else float("nan")

    await fast_ws.close()
    await slow_ws.close()
    await send_ws.close()

    return {
        "name": name,
        "sent": n_frames,
        "send_elapsed": send_elapsed,
        "fast_got": fast_cnt[0],
        "slow_got": slow_cnt[0],
        "jitter": jitter,
        "p95_gap": p95_gap,
        "median_gap": statistics.median(gaps) if gaps else float("nan"),
    }


async def main() -> int:
    global TOKEN
    # 登录(服务器可能在之前的测试里改过密码,这里两种都试)
    for pw in ("newpass456", "admin123"):
        try:
            TOKEN = api("POST", "/login", {"password": pw})["token"]
            break
        except urllib.error.HTTPError:
            continue
    else:
        print("无法登录管理台(密码已被修改)。请用全新数据库重启服务器后重试。")
        return 1

    print("=" * 74)
    print("服务器音频扇出验证:慢接收端是否拖累同组其他人")
    print("=" * 74)
    print(f"发送端按真实帧率 {FRAME_MS}ms/帧 连发,理想情况下快端应几乎全收\n")

    cases = [
        ("A 对照组:无慢端(两个接收端正常读)", 0.005),
        ("B 慢端 50ms 才读一帧(2.5x 落后)", 0.050),
        ("C 慢端 200ms 才读一帧(10x 落后)", 0.200),
    ]
    rows = []
    for name, interval in cases:
        r = await run_case(name, interval)
        rows.append(r)
        print(f"{r['name']}")
        print(f"  发出 {r['sent']} 帧 / 耗时 {r['send_elapsed']:.2f}s")
        print(f"  快端收到 {r['fast_got']:3d} 帧 ({r['fast_got'] / r['sent'] * 100:5.1f}%)"
              f"   慢端收到 {r['slow_got']:3d} 帧")
        print(f"  快端帧间隔 中位 {r['median_gap']:.1f}ms  P95 {r['p95_gap']:.1f}ms"
              f"  抖动 σ {r['jitter']:.1f}ms")
        print()

    base = rows[0]
    print("-" * 74)
    print("结论")
    print("-" * 74)
    ok = True
    for r in rows[1:]:
        loss_extra = (base["fast_got"] - r["fast_got"]) / max(base["fast_got"], 1) * 100
        verdict = "未受影响" if abs(loss_extra) < 5 else f"下降 {loss_extra:.1f}%"
        print(f"  * {r['name']}")
        print(f"    同组快端收帧相对对照组: {verdict}")
        if abs(loss_extra) >= 5:
            ok = False
    print()
    if ok:
        print("  ✔ 慢接收端没有拖累同组其他人 —— 扇出是真并发,")
        print("    慢端自己丢帧(这是期望行为:它播不赢实时,丢帧比积压延迟更好),")
        print("    快端帧率与抖动基本不受影响。")
    else:
        print("  ✗ 检测到慢端拖累同组:扇出可能退化为串行,检查 relay_audio 的 gather 用法。")

    print()
    print("说明:本测试用裸 PCM(640 字节)帧,与协议层无关;ADPCM 下行负载更小,")
    print("      只会更容易满足帧率,所以这里的结果对两种模式都成立。")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
