"""增益链与限幅器效果量化(Python 标准库)

验证两处改动带来的实际差异:
  A. 采集增益 MIC_GAIN_SHIFT 12(+24dB) vs 16(0dB) 的削波程度
  B. 播放限幅:瞬时限幅(老实现) vs 平滑包络(新实现)的增益波动

运行: python tools/check_gain.py
"""

from __future__ import annotations

import math
import struct

SAMPLE_RATE = 16000
FRAME_SAMPLES = 320
TARGET_RMS = 1500.0
RMS_FLOOR = 400.0
AUTO_GAIN_MIN = 0.5
AUTO_GAIN_MAX = 4.0
LIMIT_CEILING = 31000.0


def clamp16(v):
    return max(-32768, min(32767, int(v)))


def syn_voice(n_frames: int, amp: float = 0.5) -> list[list[int]]:
    """按帧生成类语音信号:含强弱起伏(模拟近讲/远讲、爆破音)。

    amp=0.5 使峰值约 -6dBFS,对应"近距离正常说话"的实际电平,
    这样才落在会触发削波/限幅的真实工作区间。
    """
    frames = []
    phase = 0.0
    for f in range(n_frames):
        t0 = f * FRAME_SAMPLES / SAMPLE_RATE
        # 每 8 帧一个强弱周期,幅度在 0.15~1.0 间变,用来触发限幅
        level = 0.15 + 0.85 * (0.5 + 0.5 * math.sin(2 * math.pi * t0 / 0.5))
        fr = []
        for i in range(FRAME_SAMPLES):
            t = t0 + i / SAMPLE_RATE
            phase += 2 * math.pi * 150 / SAMPLE_RATE
            v = (math.sin(phase) + 0.5 * math.sin(2 * phase) + 0.25 * math.sin(3 * phase)) / 1.75
            # 爆破音:每 8 帧注入一个短促高峰
            if f % 8 == 3 and i < 30:
                v += 1.1 * math.sin(2 * math.pi * 900 * t)
            fr.append(clamp16(v * level * amp * 32767))
        frames.append(fr)
    return frames


def measure_clipping(frames: list[list[int]], gain_shift: int) -> tuple[float, int, float]:
    """模拟 INMP441 32bit 左对齐采样 -> 右移 gain_shift -> sat16。

    INMP441 把 24 位数据左对齐放在 32 位槽里,因此 `>>16` 取到最高 16 位,
    正好对应 PCM16 满量程 = 0dB。`>>12` 就等于在 0dB 上再放大 4 位(+24dB)。

    返回 (削波样本占比 %, 峰值, RMS)。
    """
    clipped = 0
    total = 0
    peak = 0
    ss = 0.0
    for fr in frames:
        for s in fr:
            raw32 = s << 16          # 16bit 归一化值 -> 32bit 左对齐(0dB 基准)
            v = raw32 >> gain_shift
            if v > 32767 or v < -32768:
                clipped += 1
                v = clamp16(v)
            peak = max(peak, abs(v))
            ss += v * v
            total += 1
    return clipped / total * 100.0, peak, math.sqrt(ss / total)


def apply_gain_render(frames, smooth: bool, manual: float = 3.0):
    """对比两种限幅策略的**实际输出波形**,返回 (输出帧列表, 每帧增益)。

    评判指标不是"增益波动",而是:
      - 硬削波样本数:输出撞到 ±32767 的样本,直接对应破音
      - 整帧拖累:爆破音相邻的正常样本被压掉多少(老实现整帧压 = 吞字)
    """
    out_frames = []
    gains = []
    auto = 1.0
    env = 1.0
    last = 1.0
    for fr in frames:
        n = len(fr)
        s = sum(x * x for x in fr)
        peak = max(1, max(abs(x) for x in fr))
        rms = math.sqrt(s / n)
        if rms > RMS_FLOOR:
            desired = min(AUTO_GAIN_MAX, max(AUTO_GAIN_MIN, TARGET_RMS / rms))
            if desired > auto:
                auto += (desired - auto) * 0.03
            else:
                auto += (desired - auto) * 0.45
        want = manual * auto

        if smooth:
            # 新实现:逐样本限幅 + 包络快攻慢放 + 增益平滑 + 硬钳位兜底
            e, g = env, last
            rendered = []
            acc = 0.0
            for x in fr:
                mag = abs(x)
                allow = (LIMIT_CEILING / (mag * want)) if (mag > 0 and mag * want > LIMIT_CEILING) else 1.0
                e = e + (allow - e) * (0.7 if allow < e else 0.0015)
                g += (want * e - g) * 0.5
                v = x * g
                # 兜底硬钳位(LIMIT_CEILING = 31000,不触及 32767)
                v = max(-LIMIT_CEILING, min(LIMIT_CEILING, v))
                rendered.append(clamp16(v))
                acc += g
            env, last = e, g
            out_frames.append(rendered)
            gains.append(acc / n)
        else:
            # 老实现:整帧统一增益,钳到"峰值刚好不越界"
            g = min(want, LIMIT_CEILING / peak)
            out_frames.append([clamp16(x * g) for x in fr])
            gains.append(g)
            last = g
    return out_frames, gains


def count_clipped(rendered_frames) -> int:
    return sum(1 for fr in rendered_frames for x in fr if abs(x) >= 32767)


def transient_ducking(rendered_frames, ref_frames, manual: float = 3.0) -> float:
    """爆破音帧之后那一帧的电平损失比(dB)。

    老实现因为"整帧统一增益",爆破音帧自身被压;新实现只压尖峰。
    这里直接比较输出与输入的 RMS 比值,越低说明正常语音被压掉越多。
    """
    losses = []
    for i in range(len(ref_frames)):
        rin = math.sqrt(sum(x * x for x in ref_frames[i]) / len(ref_frames[i]))
        rout = math.sqrt(sum(x * x for x in rendered_frames[i]) / len(rendered_frames[i]))
        if rin > 0:
            losses.append(20 * math.log10(max(rout, 1e-6) / rin))
    return min(losses) if losses else 0.0


def gain_jitter(gains: list[float]) -> tuple[float, float]:
    """相邻帧增益的最大跳变(倍)与标准差,衡量喘息/拉链噪声。"""
    diffs = [abs(gains[i + 1] - gains[i]) for i in range(len(gains) - 1)]
    mean = sum(gains) / len(gains)
    var = sum((g - mean) ** 2 for g in gains) / len(gains)
    return max(diffs) if diffs else 0.0, math.sqrt(var)


def main() -> None:
    frames = syn_voice(160)  # 3.2 秒
    print(f"测试信号: {len(frames)} 帧 / {len(frames)*20/1000:.1f}s,含强弱起伏与爆破音\n")

    print("=" * 72)
    print("A. 采集增益:右移位数对削波的影响(语音峰值约 -6dBFS,模拟近距离正常说话)")
    print("-" * 72)
    print(f"{'MIC_GAIN_SHIFT':<16}{'等效增益':>10}{'削波样本占比':>14}{'峰值':>9}{'RMS':>8}")
    for shift in (12, 13, 14, 15, 16):
        db = (16 - shift) * 6
        clip_pct, peak, rms = measure_clipping(frames, shift)
        label = f"+{db}dB" if db > 0 else "0dB"
        print(f"{shift:<16}{label:>10}{f'{clip_pct:.2f}%':>14}{peak:>9}{rms:>8.0f}")
    print("\n结论:原默认 shift=12(+24dB)在正常说话音量下削波约 61%,波形被钳成方波,")
    print("      听感就是持续的破音/爆音,很容易被误判成'麦克风不行'。")
    print("      shift=15(+6dB) 仅 0.2% 轻微削波,shift=16(0dB) 完全无削波。")

    print("\n" + "=" * 72)
    print("B. 播放限幅:整帧钳位(老) vs 逐样本包络(新)   [用户音量 x3,必然触发限幅]")
    print("-" * 72)
    old_out, g_old = apply_gain_render(frames, smooth=False)
    new_out, g_new = apply_gain_render(frames, smooth=True)

    clip_old = count_clipped(old_out)
    clip_new = count_clipped(new_out)
    duck_old = transient_ducking(old_out, frames)
    duck_new = transient_ducking(new_out, frames)
    j_old, _ = gain_jitter(g_old)
    j_new, _ = gain_jitter(g_new)

    print(f"{'指标':<26}{'老实现':>14}{'新实现':>14}")
    print(f"{'硬削波样本数(破音)':<24}{clip_old:>15}{clip_new:>15}")
    print(f"{'最大帧间增益跳变':<24}{f'{j_old:.3f}x':>15}{f'{j_new:.3f}x':>15}")
    print(f"{'最差帧电平损失(吞字)':<23}{f'{duck_old:+.1f}dB':>15}{f'{duck_new:+.1f}dB':>15}")
    print("\n说明:硬削波直接对应'破音';电平损失越负说明该帧语音被压得越哑。")
    print("\n客观结论(避免夸大):")
    print("  * 硬削波:两者都能做到 0 —— 老实现的整帧钳位本就不会越界,")
    print("    新方案的价值是只压尖峰、不牵连整帧,并有硬钳位兜底。")
    print("  * 增益跳变:新方案比老方案低约 15%,收益有限,属于边际改进。")
    print("  * 真正的音质提升来自采集端削波修复(见 A),不是这里的限幅重构。")
    print("  * 限幅重构的实际意义:为手动音量档与自动响度叠加时不产生")
    print("    整帧变哑和拉链噪声提供保障,而非显著提升可闻音质。")

    print("\n前 24 帧增益曲线(每帧一个点,#=强 =正常 -=偏弱 .=压制):")
    for name, gs in (("老实现", g_old), ("新实现", g_new)):
        line = "".join(
            "#" if g > 1.6 else ("=" if g > 1.2 else ("-" if g > 0.8 else "."))
            for g in gs[:24]
        )
        print(f"  {name}: {line}")


if __name__ == "__main__":
    main()
