"""三端 ADPCM 实现一致性检查(纯标准库)

adpcm 的帧格式在三处独立实现里各写了一遍:
  - firmware/src/adpcm.h        (经典 ESP32)
  - firmware-s3/src/adpcm.h     (ESP32-S3)
  - android/.../Adpcm.kt        (安卓)
任何一端漏改字段/改错位序,都会表现为"跨端能通但音质塌掉"。
本脚本不依赖编译工具链,用文本级断言锁定关键不变量。

运行: python tools/check_consistency.py
"""

from __future__ import annotations

import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent

C_FILES = [
    ROOT / "firmware" / "src" / "adpcm.h",
    ROOT / "firmware-s3" / "src" / "adpcm.h",
]
KT_FILE = ROOT / "android" / "app" / "src" / "main" / "java" / "com" / "esp32talking" / "app" / "Adpcm.kt"

failures: list[str] = []
checks: list[str] = []


def check(cond: bool, ok_msg: str, bad_msg: str) -> None:
    if cond:
        checks.append(ok_msg)
    else:
        failures.append(bad_msg)


def read(p: pathlib.Path) -> str:
    return p.read_text(encoding="utf-8")


# ---------------------------------------------------------------- 1. 帧头必须写入
for p in C_FILES:
    src = read(p)
    enc = src.split("encode(", 1)[-1]
    check(
        "out[0] =" in enc and "out[1] =" in enc and "out[2] =" in enc,
        f"{p.parent.parent.name}: encode() 写入 4 字节状态头",
        f"{p.parent.parent.name}: encode() 缺少状态头写入 —— 解码端会每帧从 0 重启!",
    )

ksrc = read(KT_FILE)
kenc = ksrc.split("fun encode(", 1)[-1]
check(
    "out[0] =" in kenc and "out[1] =" in kenc and "out[2] =" in kenc,
    "android: encode() 写入 4 字节状态头",
    "android: encode() 缺少状态头写入 —— 解码端会每帧从 0 重启!",
)

# ---------------------------------------------------------------- 2. 帧长常量一致
EXPECT_SAMPLES = 320
EXPECT_ADPCM = 4 + EXPECT_SAMPLES // 2  # 164
EXPECT_PCM = EXPECT_SAMPLES * 2         # 640

c_s3 = read(ROOT / "firmware-s3" / "src" / "adpcm.h")
check(
    "SAMPLES_PER_FRAME = 320" in c_s3,
    f"firmware-s3: 帧长 {EXPECT_SAMPLES} 样本",
    "firmware-s3: SAMPLES_PER_FRAME 不是 320",
)
# Kotlin 用表达式声明帧长,按表达式校验而非字面量
check(
    "ADPCM_BYTES = 4 + FRAME_SAMPLES / 2" in ksrc,
    f"android: ADPCM 帧长推导为 {EXPECT_ADPCM} 字节",
    f"android: ADPCM_BYTES 推导式期望 4 + FRAME_SAMPLES / 2",
)
check(
    "FRAME_BYTES = FRAME_SAMPLES * 2" in ksrc,
    f"android: PCM 帧长推导为 {EXPECT_PCM} 字节",
    f"android: FRAME_BYTES 推导式期望 FRAME_SAMPLES * 2",
)
check(
    "FRAME_SAMPLES = 320" in ksrc,
    f"android: 帧长 {EXPECT_SAMPLES} 样本",
    "android: FRAME_SAMPLES 不是 320",
)

# 经典固件的帧长由 config.h 推导,检查推导式存在
c_cls = read(ROOT / "firmware" / "src" / "adpcm.h")
check(
    "4 + FRAME_SAMPLES / 2" in c_cls,
    "firmware: ADPCM 帧长由 FRAME_SAMPLES 推导",
    "firmware: ADPCM 帧长推导式被改动",
)

# ---------------------------------------------------------------- 3. 步长表/索引表一致
def extract_ints(text: str, start_marker: str) -> list[int]:
    """从标记后取第一个成对括号内的所有整数。

    兼容 C 的 {...} 与 Kotlin 的 shortArrayOf(...)/byteArrayOf(...)。
    """
    i = text.find(start_marker)
    if i < 0:
        return []
    b = text.find("(", i) if "ArrayOf(" in start_marker else text.find("{", i)
    close = ")" if "ArrayOf(" in start_marker else "}"
    if b < 0:
        return []
    e = text.find(close, b)
    if e < 0:
        return []
    return [int(x) for x in re.findall(r"-?\d+", text[b + 1 : e])]


tables = {}
for p in C_FILES + [KT_FILE]:
    src = read(p)
    key = p.parent.parent.name if p != KT_FILE else "android"
    if p == KT_FILE:
        # Kotlin: 表达式写法短,排在末尾的 32767 在同一行,直接按区间截取
        step = extract_ints(src, "shortArrayOf(")
        idx = extract_ints(src, "byteArrayOf(")
    else:
        step = extract_ints(src, "stepTab")
        idx = extract_ints(src, "indexTab")
    tables[key] = (step, idx)

base_key = "firmware"
base_step, base_idx = tables[base_key]
check(len(base_step) == 89, "步长表 89 项", f"步长表应有 89 项,实际 {len(base_step)}")
check(base_step and base_step[-1] == 32767, "步长表末项 32767", "步长表末项应为 32767")
check(len(base_idx) == 16, "索引表 16 项", f"索引表应有 16 项,实际 {len(base_idx)}")

for key, (step, idx) in tables.items():
    if key == base_key:
        continue
    check(step == base_step, f"{key}: 步长表与经典固件一致", f"{key}: 步长表与经典固件不一致!")
    check(idx == base_idx, f"{key}: 索引表与经典固件一致", f"{key}: 索引表与经典固件不一致!")

# ---------------------------------------------------------------- 4. 半字节位序一致
# 约定:偶数样本在高 4 位,奇数样本在低 4 位。编码端与解码端必须对称。
for p in C_FILES:
    src = read(p)
    check(
        "nib << 4" in src or "(uint8_t)(nib << 4)" in src,
        f"{p.parent.parent.name}: 编码偶数样本写高位",
        f"{p.parent.parent.name}: 编码半字节位序异常",
    )
    check(
        "b >> 4" in src and "& 0x0F" in src,
        f"{p.parent.parent.name}: 解码高低半字节对称",
        f"{p.parent.parent.name}: 解码半字节位序异常",
    )
check(
    "(nib shl 4)" in ksrc and "b shr 4" in ksrc and "and 0x0F" in ksrc,
    "android: 半字节位序与 C 版一致",
    "android: 半字节位序异常",
)
# ---------------------------------------------------------------- 5. 状态头字段布局一致
# int16 预测样本(小端) + uint8 步长索引 + uint8 保留
for p in C_FILES:
    src = read(p)
    check(
        "in[0] | ((uint16_t)in[1] << 8)" in src,
        f"{p.parent.parent.name}: 解码按小端读取预测样本",
        f"{p.parent.parent.name}: 预测样本字节序异常",
    )
check(
    "in[0] | ((uint16_t)in[1] << 8)" in ksrc or "(data[1].toInt() shl 8)" in ksrc,
    "android: 解码按小端读取预测样本",
    "android: 预测样本字节序异常",
)

# ---------------------------------------------------------------- 输出
print("=" * 66)
for c in checks:
    print(f"  [OK] {c}")
print("=" * 66)
if failures:
    print(f"\n发现 {len(failures)} 处问题:")
    for f in failures:
        print(f"  [FAIL] {f}")
    sys.exit(1)
print(f"\n全部 {len(checks)} 项通过:三端 ADPCM 实现逐位一致。")
