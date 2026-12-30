"""框架级优化后的功能等价性验证(纯标准库)

验证两件事:
  1. 三端新的「成对半字节」ADPCM 编解码循环与 tools/adpcm_reference.py 逐位一致;
  2. 两端固件新的「2 的幂 + memcpy 分段」环形缓冲在绕回/水位裁剪下与理想 FIFO 一致,
     且能正确容纳 25 帧最坏裸 PCM。

运行: python tools/check_framework.py
"""

from __future__ import annotations

import random
import sys

from adpcm_reference import (
    INDEX_TAB,
    STEP_TAB,
    EncoderState,
    decode_frame,
    encode_frame,
    synth_speech,
)

failures: list[str] = []
checks: list[str] = []


def check(cond: bool, ok: str, bad: str) -> None:
    (checks if cond else failures).append(ok if cond else bad)


def clamp16(v: int) -> int:
    return 32767 if v > 32767 else (-32768 if v < -32768 else v)


# ---------------------------------------------------------------- 1. 成对半字节 ADPCM
def encode_paired(pcm: list[int], pred: int, idx: int) -> tuple[bytes, int, int]:
    """逐位复刻新版 C/Kotlin 的 encode() 成对循环。"""
    out = bytearray(164)
    out[0] = pred & 0xFF
    out[1] = (pred >> 8) & 0xFF
    out[2] = idx
    out[3] = 0
    for p in range(160):
        hi = 0
        for half in range(2):
            diff = pcm[p * 2 + half] - pred
            sign = 8 if diff < 0 else 0
            mag = -diff if diff < 0 else diff
            step = STEP_TAB[idx]
            delta = 0
            if mag >= step:
                delta |= 4
                mag -= step
            if mag >= (step >> 1):
                delta |= 2
                mag -= step >> 1
            if mag >= (step >> 2):
                delta |= 1
            nib = sign | delta
            diffq = step >> 3
            if delta & 4:
                diffq += step
            if delta & 2:
                diffq += step >> 1
            if delta & 1:
                diffq += step >> 2
            pred += -diffq if sign else diffq
            pred = clamp16(pred)
            idx += INDEX_TAB[nib]
            idx = min(88, max(0, idx))
            if half == 0:
                hi = nib << 4
            else:
                out[4 + p] = hi | nib
    return bytes(out), pred, idx


def decode_paired(data: bytes, stride: int = 1) -> list[int]:
    """逐位复刻新版固件 adpcm::decodeStride<STRIDE>()。"""
    pred = (data[0] | (data[1] << 8)) & 0xFFFF
    if pred >= 32768:
        pred -= 65536
    idx = min(88, data[2])
    out = [0] * (320 * stride)
    o = 0
    for p in range(160):
        b = data[4 + p]
        for half in range(2):
            nib = (b >> 4) if half == 0 else (b & 0x0F)
            step = STEP_TAB[idx]
            diffq = step >> 3
            if nib & 4:
                diffq += step
            if nib & 2:
                diffq += step >> 1
            if nib & 1:
                diffq += step >> 2
            pred += -diffq if (nib & 8) else diffq
            pred = clamp16(pred)
            idx += INDEX_TAB[nib]
            idx = min(88, max(0, idx))
            v = pred
            out[o] = v
            if stride > 1:
                out[o + 1] = v
            o += stride
    return out


rng = random.Random(20261230)
speech = synth_speech()
test_frames = [speech[i : i + 320] for i in range(0, len(speech) - 319, 320)]
# 加几帧极端幅度/静音/单样本尖峰,覆盖 clamp 与 idx 边界
test_frames.append([0] * 320)
test_frames.append([32767] * 320)
test_frames.append([-32768] * 320)
test_frames.append([rng.randint(-32768, 32767) for _ in range(320)])

st_ref = EncoderState()
pred, idx = 0, 0
enc_ok = dec_ok = stereo_ok = 0
for frame in test_frames:
    want = encode_frame(frame, st_ref, True)
    got, pred, idx = encode_paired(frame, pred, idx)
    if got != want:
        failures.append("成对编码与参考实现逐位不一致")
        break
    enc_ok += 1
    want_pcm = decode_frame(want)
    if decode_paired(got, 1) != want_pcm:
        failures.append("成对解码(单声道)与参考实现逐位不一致")
        break
    stereo = decode_paired(got, 2)
    if stereo[0::2] != want_pcm or stereo[1::2] != want_pcm:
        failures.append("decodeStride<2> 立体声展开与单声道解码不一致")
        break
    stereo_ok += 1
    dec_ok += 1

check(enc_ok == len(test_frames), f"成对编码逐位一致({enc_ok} 帧)", "成对编码不一致")
check(dec_ok == len(test_frames), f"成对单声道解码逐位一致({dec_ok} 帧)", "成对解码不一致")
check(stereo_ok == len(test_frames), f"decodeStride<2> 立体声一致({stereo_ok} 帧)", "立体声解码不一致")


# ---------------------------------------------------------------- 2. 环形缓冲
class Ring:
    """逐位复刻新版固件 ringPush/ringPop/ringDropOldest。"""

    SIZE = 32 * 1024
    MASK = SIZE - 1
    PRE_FILL = 3
    MAX_FRAMES = 25

    def __init__(self) -> None:
        self.buf = bytearray(self.SIZE)
        self.head = 0
        self.tail = 0
        self.frames = 0
        self.play_started = False
        self.dropped = 0
        self.ideal: list[bytes] = []

    def used(self) -> int:
        return (self.head - self.tail) & self.MASK

    def frame_len_at(self, pos: int) -> int:
        return self.buf[pos] | (self.buf[(pos + 1) & self.MASK] << 8)

    def write(self, pos: int, src: bytes) -> None:
        first = min(self.SIZE - pos, len(src))
        self.buf[pos : pos + first] = src[:first]
        if len(src) > first:
            self.buf[0 : len(src) - first] = src[first:]

    def read(self, pos: int, n: int) -> bytes:
        first = min(self.SIZE - pos, n)
        out = bytearray(self.buf[pos : pos + first])
        if n > first:
            out += self.buf[0 : n - first]
        return bytes(out)

    def drop_oldest(self) -> None:
        used = self.used()
        if used < 2 or self.frames == 0:
            return
        length = self.frame_len_at(self.tail)
        if 2 + length > used:
            self.tail = self.head
            self.frames = 0
            return
        self.tail = (self.tail + 2 + length) & self.MASK
        self.frames -= 1
        self.dropped += 1
        if self.ideal:
            self.ideal.pop(0)

    def push(self, data: bytes) -> None:
        if not data or len(data) > 1023:
            return
        if len(data) + 2 > self.SIZE - self.used():
            self.dropped += 1
            return
        hdr = bytes([len(data) & 0xFF, (len(data) >> 8) & 0xFF])
        self.write(self.head, hdr)
        self.head = (self.head + 2) & self.MASK
        self.write(self.head, data)
        self.head = (self.head + len(data)) & self.MASK
        self.frames += 1
        self.ideal.append(data)
        while self.frames > self.MAX_FRAMES:
            self.drop_oldest()

    def pop(self, cap: int) -> bytes | None:
        if self.frames == 0:
            self.play_started = False
            return None
        used = self.used()
        if used < 2:
            return None
        length = self.frame_len_at(self.tail)
        if length > cap or 2 + length > used:
            return None
        if not self.play_started:
            if self.frames < self.PRE_FILL:
                return None
            self.play_started = True
        self.tail = (self.tail + 2) & self.MASK
        data = self.read(self.tail, length)
        self.tail = (self.tail + length) & self.MASK
        self.frames -= 1
        return data


r = Ring()
seq = random.Random(77)
mismatch = 0
for step in range(3000):
    if seq.random() < 0.6:
        # 混存 ADPCM(164B) 与最坏裸 PCM(640B),以及边界长度
        size = seq.choice([164, 640, 1, 1023, 166])
        r.push(bytes(seq.getrandbits(8) for _ in range(size)))
    else:
        got = r.pop(700)
        if got is None:
            continue
        if not r.ideal or r.ideal[0] != got:
            mismatch += 1
        else:
            r.ideal.pop(0)

check(mismatch == 0, f"环形缓冲 3000 次随机 push/pop 顺序一致(drop={r.dropped})",
      f"环形缓冲出现 {mismatch} 次顺序/内容不一致")
check(r.used() <= 25 * (2 + 640), "25 帧水位上限 < 32KB 容量", "水位可能溢出 32KB")

# 专门验证长度前缀恰好跨尾端(pos = SIZE-1)与数据跨尾端
r2 = Ring()
r2.head = r2.tail = Ring.SIZE - 1
r2.push(b"A" * 10)
r2.push(b"B" * 640)
r2.push(b"C" * 5)
check(
    r2.pop(700) == b"A" * 10
    and r2.pop(700) == b"B" * 640
    and r2.pop(700) == b"C" * 5,
    "长度前缀跨缓冲尾端绕回正确",
    "长度前缀跨尾端绕回失败",
)

print("=" * 66)
for c in checks:
    print(f"  [OK] {c}")
print("=" * 66)
if failures:
    print(f"\n发现 {len(failures)} 处问题:")
    for f in failures:
        print(f"  [FAIL] {f}")
    sys.exit(1)
print(f"\n全部 {len(checks)} 项通过:优化后编解码逐位一致、环形缓冲行为等价。")
