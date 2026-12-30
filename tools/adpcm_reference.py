"""IMA ADPCM 参考实现与音质量化验证(Python 标准库)

本脚本的目的不是"再造一个实现",而是把 firmware/src/adpcm.h、
firmware-s3/src/adpcm.h、android/.../Adpcm.kt 三份 C/Kotlin 实现的
汇编语义(整数截断、clamp、半字节排列)逐位映射成 Python,
以便:

  1. 用「缺陷版」与「修复版」两次编码同一段语音,量化前者带来的失真;
  2. 作为三端实现一致性的 ground truth,防止改一端忘另一端。

缺陷版(buggy): encode() 不写 4 字节状态头,解码头恒读 0 起始状态。
修复版(fixed): encode() 在帧首写入本帧起始的 (pred, idx)。

运行: python tools/adpcm_reference.py
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass

SAMPLE_RATE = 16000
FRAME_MS = 20
FRAME_SAMPLES = SAMPLE_RATE * FRAME_MS // 1000   # 320
FRAME_BYTES = FRAME_SAMPLES * 2                  # 640  PCM16

STEP_TAB = [
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
    50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230,
    253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963,
    1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327,
    3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442,
    11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794,
    32767,
]
INDEX_TAB = [-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8]


def _clamp16(v: int) -> int:
    if v > 32767:
        return 32767
    if v < -32768:
        return -32768
    return v


@dataclass
class EncoderState:
    pred: int = 0
    idx: int = 0


def encode_frame(pcm: list[int], st: EncoderState, write_header: bool) -> bytes:
    """编码一帧 320 样本。

    write_header=False 复刻当前仓库实现(帧头留空,即全 0);
    write_header=True  为修复版(写入帧首状态,解码可自洽)。
    """
    out = bytearray(4 + FRAME_SAMPLES // 2)
    if write_header:
        # 帧首状态:解码端读它作为本帧起点,从而与编码端完全同步
        out[0] = st.pred & 0xFF
        out[1] = (st.pred >> 8) & 0xFF
        out[2] = st.idx & 0xFF
        out[3] = 0

    nil = 0
    for i in range(FRAME_SAMPLES):
        diff = pcm[i] - st.pred
        sign = 8 if diff < 0 else 0
        mag = -diff if diff < 0 else diff
        step = STEP_TAB[st.idx]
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
        st.pred = _clamp16(st.pred + (-diffq if sign else diffq))
        st.idx += INDEX_TAB[nib]
        st.idx = 0 if st.idx < 0 else (88 if st.idx > 88 else st.idx)
        if i % 2 == 0:
            out[4 + i // 2] = (nib << 4) & 0xFF
        else:
            out[4 + i // 2] |= nib
        nil += 1
    return bytes(out)


def decode_frame(data: bytes) -> list[int]:
    """解码一帧(状态取自帧头),与 C 版 decode() 逐位一致。"""
    pred = struct.unpack_from("<h", data, 0)[0]
    idx = data[2]
    if idx > 88:
        idx = 88
    pcm = [0] * FRAME_SAMPLES
    for i in range(FRAME_SAMPLES):
        b = data[4 + i // 2]
        nib = (b >> 4) if (i % 2 == 0) else (b & 0x0F)
        step = STEP_TAB[idx]
        diffq = step >> 3
        if nib & 4:
            diffq += step
        if nib & 2:
            diffq += step >> 1
        if nib & 1:
            diffq += step >> 2
        pred = _clamp16(pred + (-diffq if nib & 8 else diffq))
        idx += INDEX_TAB[nib]
        idx = 0 if idx < 0 else (88 if idx > 88 else idx)
        pcm[i] = pred
    return pcm


# ---------------------------------------------------------------- 信号与度量


def synth_speech(seconds: float = 2.0) -> list[int]:
    """合成一段带语音特征的测试信号。

    语音的能量集中在 300~3400Hz,且基频与共振峰随时间变化;
    这里用 F0 滑动(120→180Hz)+ 两个共振峰 + 音节包络,
    比纯正弦更能暴露预测编码器的状态错位问题。
    """
    n = int(SAMPLE_RATE * seconds)
    out: list[int] = []
    phase = 0.0
    for i in range(n):
        t = i / SAMPLE_RATE
        # 音节包络:每 0.25s 一个音节,含起振与衰减
        syllable = (t * 4.0) % 1.0
        env = math.sin(math.pi * syllable) ** 1.5
        f0 = 120.0 + 60.0 * math.sin(2 * math.pi * 0.7 * t)
        phase += 2 * math.pi * f0 / SAMPLE_RATE
        # 基频 + 2/3/4 次谐波近似共振峰结构
        v = (
            math.sin(phase)
            + 0.55 * math.sin(2 * phase)
            + 0.30 * math.sin(3 * phase)
            + 0.15 * math.sin(4 * phase)
        )
        v /= 2.0
        # 轻微宽带噪声,模拟气声
        noise = (math.sin(2 * math.pi * 2731.7 * t) * math.sin(2 * math.pi * 1117.3 * t)) * 0.02
        s = (v + noise) * env * 12000.0
        out.append(_clamp16(int(s)))
    return out


def snr_db(ref: list[int], test: list[int]) -> float:
    """信号噪声比(dB)。以参考信号功率比误差功率。"""
    sig = 0.0
    err = 0.0
    for a, b in zip(ref, test):
        sig += a * a
        d = a - b
        err += d * d
    if err <= 0:
        return float("inf")
    if sig <= 0:
        return float("-inf")
    return 10.0 * math.log10(sig / err)


def run_codec(pcm: list[int], write_header: bool) -> list[int]:
    """整段过一遍 帧编码->帧解码,返回重建波形。"""
    st = EncoderState()
    out: list[int] = []
    for off in range(0, len(pcm) - FRAME_SAMPLES + 1, FRAME_SAMPLES):
        frame = pcm[off : off + FRAME_SAMPLES]
        data = encode_frame(frame, st, write_header=write_header)
        out.extend(decode_frame(data))
    return out


def per_frame_snr(ref: list[int], test: list[int]) -> list[float]:
    """逐帧 SNR,用于观察误差是否呈现 50Hz(每 20ms 一帧)周期性。"""
    res = []
    for off in range(0, len(ref) - FRAME_SAMPLES + 1, FRAME_SAMPLES):
        res.append(snr_db(ref[off : off + FRAME_SAMPLES], test[off : off + FRAME_SAMPLES]))
    return res


def main() -> None:
    pcm = synth_speech(2.0)
    print(f"测试信号: {len(pcm)} 样本 / {len(pcm)/SAMPLE_RATE:.2f}s / {SAMPLE_RATE}Hz")
    print(f"帧长: {FRAME_MS}ms = {FRAME_SAMPLES} 样本,{FRAME_BYTES} 字节 PCM -> 164 字节 ADPCM\n")

    buggy = run_codec(pcm, write_header=False)
    fixed = run_codec(pcm, write_header=True)

    s_buggy = snr_db(pcm, buggy)
    s_fixed = snr_db(pcm, fixed)
    print("=" * 62)
    print(f"{'实现':<28}{'全段 SNR':>14}{'最差帧 SNR':>16}")
    print("-" * 62)
    pf_b = per_frame_snr(pcm, buggy)
    pf_f = per_frame_snr(pcm, fixed)
    print(f"{'缺陷版(帧头未写入)':<24}{s_buggy:>14.2f}dB{min(pf_b):>14.2f}dB")
    print(f"{'修复版(帧头已写入)':<24}{s_fixed:>14.2f}dB{min(pf_f):>14.2f}dB")
    print("=" * 62)
    print(f"SNR 提升: {s_fixed - s_buggy:+.2f}dB")

    # 误差分布:缺陷版应呈现明显的逐帧重置特征
    def frame_err_energy(sig: list[int]) -> list[float]:
        out = []
        for off in range(0, len(pcm) - FRAME_SAMPLES + 1, FRAME_SAMPLES):
            e = 0.0
            for i in range(off, off + FRAME_SAMPLES):
                d = pcm[i] - sig[i]
                e += d * d
            out.append(math.sqrt(e / FRAME_SAMPLES))
        return out

    eb = frame_err_energy(buggy)
    ef = frame_err_energy(fixed)
    print(f"\n逐帧误差 RMS(前 8 帧):")
    print(f"  缺陷版: {[round(v,1) for v in eb[:8]]}")
    print(f"  修复版: {[round(v,1) for v in ef[:8]]}")
    print(f"\n缺陷版最差 3 帧误差 RMS: {[round(v,1) for v in sorted(eb, reverse=True)[:3]]}")
    print(f"修复版最差 3 帧误差 RMS: {[round(v,1) for v in sorted(ef, reverse=True)[:3]]}")

    # 逐帧误差是否与"帧边界"相关:比较帧内前 20 样本 vs 后 20 样本误差
    head_err = 0.0
    tail_err = 0.0
    for off in range(0, len(pcm) - FRAME_SAMPLES + 1, FRAME_SAMPLES):
        for i in range(20):
            head_err += (pcm[off + i] - buggy[off + i]) ** 2
            tail_err += (pcm[off + 300 + i] - buggy[off + 300 + i]) ** 2
    print(
        f"\n缺陷版帧内误差分布: 帧首20样本 RMS={math.sqrt(head_err/(len(pcm)/FRAME_SAMPLES*20)):.1f}"
        f"  帧尾20样本 RMS={math.sqrt(tail_err/(len(pcm)/FRAME_SAMPLES*20)):.1f}"
    )
    print("(帧首误差显著大于帧尾 = 每帧从错误状态重启的典型特征)")


if __name__ == "__main__":
    main()
