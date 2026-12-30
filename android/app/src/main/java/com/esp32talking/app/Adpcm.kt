package com.esp32talking.app

/**
 * IMA ADPCM 编解码 (M3)
 *
 * 320 样本(20ms @16kHz)PCM16 <-> 164 字节 ADPCM。
 * 帧头 4 字节:int16 预测样本 + uint8 步长索引 + uint8 保留,
 * 解码不依赖历史帧,丢一帧不影响后续音频。
 * 与 ESP32 固件使用同一套标准 IMA 表,跨端互通。
 *
 * 性能:编解码按字节成对处理两个半字节,消除逐样本的 i%2 / i/2 除法;
 * 帧内状态是基本类型局部变量,整个循环无对象分配、无闭包、零 GC。
 */
object Adpcm {
    const val FRAME_SAMPLES = 320
    const val FRAME_BYTES = FRAME_SAMPLES * 2        // 640
    const val ADPCM_BYTES = 4 + FRAME_SAMPLES / 2    // 164

    private val STEP = shortArrayOf(
        7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
        50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230,
        253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963,
        1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327,
        3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442,
        11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794,
        32767
    )
    private val INDEX = byteArrayOf(
        -1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8
    )

    /**
     * 编码 320 个 PCM 样本 -> 164 字节。
     * state[0]=跨帧预测样本, state[1]=跨帧步长索引(调用方保存)。
     */
    fun encode(pcm: ShortArray, state: IntArray, out: ByteArray) {
        var pred = state[0]
        var idx = state[1]
        // 帧头必须写入"本帧起始状态":解码端以它为起点,才能与编码端保持同步。
        // (此处遗漏会导致解码端每帧从 pred=0/idx=0 重启,实测 SNR 仅 0.5dB)
        out[0] = (pred and 0xFF).toByte()
        out[1] = ((pred shr 8) and 0xFF).toByte()
        out[2] = idx.toByte()
        out[3] = 0
        var p = 4
        var s = 0
        val pairs = FRAME_SAMPLES / 2
        for (k in 0 until pairs) {
            // ---- 偶数样本 -> 高 4 位 ----
            var diff = pcm[s++] - pred
            val sign0 = if (diff < 0) 8 else 0
            if (diff < 0) diff = -diff
            val step0 = STEP[idx].toInt()
            var delta = 0
            if (diff >= step0) { delta = delta or 4; diff -= step0 }
            if (diff >= (step0 shr 1)) { delta = delta or 2; diff -= step0 shr 1 }
            if (diff >= (step0 shr 2)) delta = delta or 1
            val nib = sign0 or delta
            var diffq = step0 shr 3
            if (delta and 4 != 0) diffq += step0
            if (delta and 2 != 0) diffq += step0 shr 1
            if (delta and 1 != 0) diffq += step0 shr 2
            pred += if (sign0 != 0) -diffq else diffq
            pred = pred.coerceIn(-32768, 32767)
            idx = (idx + INDEX[nib].toInt()).coerceIn(0, 88)
            val hi = (nib shl 4)

            // ---- 奇数样本 -> 低 4 位 ----
            diff = pcm[s++] - pred
            val sign1 = if (diff < 0) 8 else 0
            if (diff < 0) diff = -diff
            val step1 = STEP[idx].toInt()
            delta = 0
            if (diff >= step1) { delta = delta or 4; diff -= step1 }
            if (diff >= (step1 shr 1)) { delta = delta or 2; diff -= step1 shr 1 }
            if (diff >= (step1 shr 2)) delta = delta or 1
            val nib1 = sign1 or delta
            diffq = step1 shr 3
            if (delta and 4 != 0) diffq += step1
            if (delta and 2 != 0) diffq += step1 shr 1
            if (delta and 1 != 0) diffq += step1 shr 2
            pred += if (sign1 != 0) -diffq else diffq
            pred = pred.coerceIn(-32768, 32767)
            idx = (idx + INDEX[nib1].toInt()).coerceIn(0, 88)

            out[p++] = (hi or nib1).toByte()
        }
        state[0] = pred
        state[1] = idx
    }

    /** 解码 164 字节 -> 320 个 PCM 样本(状态取自帧头) */
    fun decode(data: ByteArray, out: ShortArray) {
        var pred = (data[0].toInt() and 0xFF) or (data[1].toInt() shl 8)
        if (pred >= 32768) pred -= 65536
        var idx = data[2].toInt() and 0xFF
        if (idx > 88) idx = 88
        var p = 4
        var o = 0
        val pairs = FRAME_SAMPLES / 2
        for (k in 0 until pairs) {
            val b = data[p++].toInt() and 0xFF
            // ---- 高 4 位 = 偶数样本 ----
            val nib = b shr 4
            val step0 = STEP[idx].toInt()
            var diffq = step0 shr 3
            if (nib and 4 != 0) diffq += step0
            if (nib and 2 != 0) diffq += step0 shr 1
            if (nib and 1 != 0) diffq += step0 shr 2
            pred += if (nib and 8 != 0) -diffq else diffq
            pred = pred.coerceIn(-32768, 32767)
            idx = (idx + INDEX[nib].toInt()).coerceIn(0, 88)
            out[o++] = pred.toShort()

            // ---- 低 4 位 = 奇数样本 ----
            val nib1 = b and 0x0F
            val step1 = STEP[idx].toInt()
            diffq = step1 shr 3
            if (nib1 and 4 != 0) diffq += step1
            if (nib1 and 2 != 0) diffq += step1 shr 1
            if (nib1 and 1 != 0) diffq += step1 shr 2
            pred += if (nib1 and 8 != 0) -diffq else diffq
            pred = pred.coerceIn(-32768, 32767)
            idx = (idx + INDEX[nib1].toInt()).coerceIn(0, 88)
            out[o++] = pred.toShort()
        }
    }
}
