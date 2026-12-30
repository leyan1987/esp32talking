/**
 * esp32talking 固件 - LCDWIKI 2.8寸 ESP32-S3 模块适配版 (ES3C28P / ES3N28P)
 *
 * 与经典 ESP32 固件协议完全一致:
 *   申请话权(ptt_request)-> 授权后采集上传;松开释放。
 *   收到的音频帧(ADPCM 164字节 / PCM 640字节,按帧长自动识别)入环形缓冲播放。
 *   接收文字消息时屏幕显示提示(ES8311 通道对文字消息无操作)。
 *
 * 与经典固件的差异:本板音频走 ES8311 编解码芯片(I2C 初始化 + 单条 I2S),
 * 采用半双工驱动切换:空闲时 I2S 为 TX(播放),拿到话权后切为 RX(采集)。
 *
 * v1.1 新增触摸界面:
 *   - 电容触摸 FT5x06,输入 6 位"对讲机组号"加入群组(数字键盘 + JOIN + DEL)
 *   - 大号 "HOLD TO TALK" 触摸按钮发送语音(与板载 BOOT 键等效,二者皆可触发话权)
 *   注: LovyanGFX 自带字体不含中文字形,故标签用 ASCII 以保证必然可显示;
 *       如需中文,把 LBL_* 常量换成中文并挂载 CJK 字体即可(见文末说明)。
 */

#include <Arduino.h>
#include <WiFi.h>
#include <esp_err.h>
#include <Wire.h>
#include <driver/i2s.h>
#include <WebSocketsClient.h>
#include <LovyanGFX.hpp>
#include <lgfx/v1/touch/Touch_FT5x06.hpp>

#include "config.h"
#include "config_store.h"
#include "provisioning.h"
#include "es8311.h"
#include "adpcm.h"

// 触摸引脚: 兼容两种命名约定,以便直接套用你手上的 config.h。
//   - 你实际用的 config.h:  TP_RST_PIN / TP_INT_PIN / TP_I2C_ADDR / TP_SDA / TP_SCL
//   - 早期示例 config.h.example: TP_RST / TP_INT(此处做向下兼容)
// 触摸屏与 ES8311 编解码共用同一条 I2C 总线(CODEC_I2C_SDA / CODEC_I2C_SCL)。
#ifndef TOUCH_ENABLED
#define TOUCH_ENABLED 1
#endif
#ifndef TP_RST
  #ifdef TP_RST_PIN
    #define TP_RST TP_RST_PIN
  #else
    #define TP_RST 18
  #endif
#endif
#ifndef TP_INT
  #ifdef TP_INT_PIN
    #define TP_INT TP_INT_PIN
  #else
    #define TP_INT 17
  #endif
#endif
#ifndef TP_SDA
  #define TP_SDA CODEC_I2C_SDA   // 复用 ES8311 的 I2C SDA
#endif
#ifndef TP_SCL
  #define TP_SCL CODEC_I2C_SCL   // 复用 ES8311 的 I2C SCL
#endif
#ifndef TP_ADDR
  #ifdef TP_I2C_ADDR
    #define TP_ADDR TP_I2C_ADDR
  #else
    #define TP_ADDR 0x38
  #endif
#endif

// LovyanGFX 颜色类型为 uint32_t (0xRRGGBB),与 TFT_* 常量一致;不要用 color565(返回 uint16_t)
#define UI_RGB(r, g, b) ((uint32_t)(((uint8_t)(r) << 16) | ((uint8_t)(g) << 8) | (uint8_t)(b)))

// ---------- 屏幕驱动(ILI9341V 240x320 SPI) + 触摸 ----------
class LGFX : public lgfx::LGFX_Device {
    lgfx::Panel_ILI9341 _panel;
    lgfx::Bus_SPI _bus;
#if TOUCH_ENABLED
    lgfx::Touch_FT5x06 _touch;
#endif

   public:
    LGFX() {
        {
            auto cfg = _bus.config();
            cfg.spi_host = SPI2_HOST;
            cfg.spi_mode = 0;
            cfg.freq_write = 40000000;
            cfg.freq_read = 16000000;
            cfg.spi_3wire = false;
            cfg.use_lock = true;
            cfg.dma_channel = SPI_DMA_CH_AUTO;
            cfg.pin_sclk = LCD_PIN_SCLK;
            cfg.pin_mosi = LCD_PIN_MOSI;
            cfg.pin_miso = LCD_PIN_MISO;
            cfg.pin_dc = LCD_PIN_DC;
            _bus.config(cfg);
            _panel.setBus(&_bus);
        }
        {
            auto cfg = _panel.config();
            cfg.pin_cs = LCD_PIN_CS;
            cfg.pin_rst = -1;    // 与芯片复位共用
            cfg.pin_busy = -1;
            cfg.panel_width = 240;
            cfg.panel_height = 320;
            cfg.invert = true;   // IPS 屏
            cfg.rgb_order = false;
            cfg.dlen_16bit = false;
            cfg.bus_shared = false;
            _panel.config(cfg);
        }
        setPanel(&_panel);
#if TOUCH_ENABLED
        {
            auto cfg = _touch.config();
            cfg.x_min = 0;
            cfg.x_max = 239;
            cfg.y_min = 0;
            cfg.y_max = 319;
            cfg.pin_sda = TP_SDA;
            cfg.pin_scl = TP_SCL;
            cfg.pin_rst = TP_RST;
            cfg.pin_int = TP_INT;
            cfg.bus_shared = true;  // 与 ES8311 共用 I2C(Wire),不重复初始化总线
            cfg.i2c_port = (int8_t)0;
            cfg.i2c_addr = TP_ADDR; // FT5x06 默认地址(0x38)
            cfg.offset_rotation = 0;
            _touch.config(cfg);
            _panel.setTouch(&_touch);
        }
#endif
    }
};

static LGFX lcd;

// ---------- 状态 ----------
static WebSocketsClient ws;
static bool wifiOk = false;
static bool wsOk = false;
static uint32_t lastWsTry = 0;

// 话权状态机
enum PttState : uint8_t { PTT_IDLE, PTT_REQUESTING, PTT_HOLDING };
static PttState pttState = PTT_IDLE;
static uint32_t pttRequestAt = 0;
#define PTT_REQUEST_TIMEOUT_MS 2500

// 屏幕显示缓存
static String dispWifi = "WiFi connecting...";
static String curGroupCode = "";   // 当前(优化显示的)组号
static String dispMsg = "";        // 临时提示(如"群号不存在")
static uint32_t msgUntil = 0;      // 提示有效截止时间

// 对端讲话状态(服务器广播 ptt_status 驱动)。
// 原先固件完全忽略这条消息:别人正在说话时屏幕上毫无提示,用户按 PTT
// 只会被服务器拒绝、然后一脸茫然。对讲机最基本的"谁在说"必须可见。
static String floorHolderName = "";   // 持话权者昵称,空 = 无人说话
static uint32_t micLevel = 0;         // 采集电平 0~100(仅讲话时更新)

// ---------- UI 布局(竖屏 240x320) ----------
#define STATUS_H   52
#define CELL_W     34
#define CELL_H     36
#define CELL_GAP    4
#define CELL_X0     8
#define CELL_Y     72
#define KP_X0      10
#define KP_W       68
#define KP_H       30
#define KP_GAP      6
#define KP_GAPY     6
#define KP_Y0     116
#define PTT_X      10
#define PTT_W     164
#define PTT_Y     262
#define PTT_H      52
#define SETUP_X   180
#define SETUP_W    50
#define SETUP_H    52

// 可编辑标签(ASCII 以保证 LovyanGFX 默认字体可显示)
static const char *LBL_TITLE   = "esp32talking";
static const char *LBL_CAPTION = "GROUP CODE (6 digits)";
static const char *LBL_JOIN    = "JOIN";
static const char *LBL_DEL     = "DEL";
static const char *LBL_SETUP   = "SETUP";
static const char *LBL_PTT_IDLE = "HOLD TO TALK (PTT)";
static const char *LBL_PTT_REQ  = "REQUESTING...";
static const char *LBL_PTT_TALK = "TALKING...";
static const char *LBL_PTT_BUSY = "OTHERS TALKING";

// 重置确认界面
static bool askSetup = false;

// 键盘布局(4 行 x 3 列)
static const char *KEYS[4][3] = {
    {"1", "2", "3"},
    {"4", "5", "6"},
    {"7", "8", "9"},
    {LBL_JOIN, "0", LBL_DEL},
};

// UI 运行时状态
static char codeBuf[7] = "";     // 已输入的组号(最多 6 位 + \0)
static int codeLen = 0;
static bool uiNeedRedraw = true;
static bool pttTouchHeld = false;  // 触摸 PTT 区域是否正被按住

// ---------- 播放环形缓冲(帧感知:2字节长度前缀 + 帧计数) ----------
// 水位上限 PLAY_MAX_QUEUE_FRAMES=25 帧:最坏裸 PCM 为 25*(2+640)=16050B,
// 32KB 足够;原先 96KB 属于过度配置,缩容后少占 64KB PSRAM,
// 且缓冲更贴合 CPU 缓存,减少 PSRAM 访问抖动。
// 容量取 2 的幂,用位掩码替代 % RING_SIZE,并分段 memcpy 替代逐字节拷贝
// (PSRAM 逐字节读写比内部 RAM 慢得多,这段原是下行热路径的主要开销)。
#define RING_SIZE (32 * 1024)
#define RING_MASK (RING_SIZE - 1)
#define PLAY_PRE_FILL_FRAMES  3    // 预填充 3 帧(60ms)再开播,消除网络抖动造成的断续
#define PLAY_MAX_QUEUE_FRAMES 25   // 缓冲 >25 帧(500ms)判为下游卡顿:丢最旧帧压住延迟
static uint8_t *ringBuf = nullptr;

static void ringAlloc() {
    ringBuf = (uint8_t *)heap_caps_malloc(RING_SIZE, MALLOC_CAP_SPIRAM);
    if (ringBuf == nullptr) {
        ringBuf = (uint8_t *)malloc(RING_SIZE);  // PSRAM 不可用时回退内部 RAM
        Serial.println("[audio] WARNING: PSRAM alloc failed, using internal RAM");
    }
}
static size_t ringHead = 0;
static size_t ringTail = 0;
static size_t ringFrames = 0;        // 缓冲内完整帧数(用于水位判断,不用字节数)
static bool   playStarted = false;   // 预填充完成后才置位,避免刚收到 1 帧就开始播
static uint32_t droppedFrames = 0;

static inline size_t ringUsed() {
    return (ringHead - ringTail) & RING_MASK;
}

static inline size_t ringFrameLenAt(size_t pos) {
    return ringBuf[pos] | ((size_t)ringBuf[(pos + 1) & RING_MASK] << 8);
}

static void ringWrite(size_t pos, const uint8_t *src, size_t len) {
    size_t first = RING_SIZE - pos;
    if (first > len) first = len;
    memcpy(ringBuf + pos, src, first);
    if (len > first) memcpy(ringBuf, src + first, len - first);
}

static void ringRead(size_t pos, uint8_t *dst, size_t len) {
    size_t first = RING_SIZE - pos;
    if (first > len) first = len;
    memcpy(dst, ringBuf + pos, first);
    if (len > first) memcpy(dst + first, ringBuf, len - first);
}

// 丢弃最旧一帧(用于水位过高时压延迟)
static void ringDropOldest() {
    size_t used = ringUsed();
    if (used < 2 || ringFrames == 0) return;
    size_t len = ringFrameLenAt(ringTail);
    if (2 + len > used) {  // 头残缺,直接清空避免死循环
        ringTail = ringHead;
        ringFrames = 0;
        return;
    }
    ringTail = (ringTail + 2 + len) & RING_MASK;
    ringFrames--;
    droppedFrames++;
}

static void ringPush(const uint8_t *data, size_t len) {
    if (len == 0 || len > 1023) return;
    if (len + 2 > RING_SIZE - ringUsed()) {
        droppedFrames++;
        return;
    }
    uint8_t hdr[2] = { (uint8_t)(len & 0xFF), (uint8_t)((len >> 8) & 0xFF) };
    ringWrite(ringHead, hdr, 2);
    ringHead = (ringHead + 2) & RING_MASK;
    ringWrite(ringHead, data, len);
    ringHead = (ringHead + len) & RING_MASK;
    ringFrames++;
    // 水位过高:说明播放跟不上(下游卡顿/CPU 被占),丢最旧帧把延迟压回去。
    // 不这么做会出现"越说越延迟",最后累积到十几秒。
    while (ringFrames > PLAY_MAX_QUEUE_FRAMES) {
        ringDropOldest();
    }
}

static size_t ringPop(uint8_t *out, size_t cap) {
    if (ringFrames == 0) {
        playStarted = false;  // 欠载:下次重新做预填充,避免持续"播一下停一下"
        return 0;
    }
    size_t used = ringUsed();
    if (used < 2) return 0;
    size_t len = ringFrameLenAt(ringTail);
    if (len > cap || 2 + len > used) return 0;
    // 预填充:缓冲里攒够 PLAY_PRE_FILL_FRAMES 帧再开播,吸收网络抖动
    if (!playStarted) {
        if (ringFrames < PLAY_PRE_FILL_FRAMES) return 0;
        playStarted = true;
    }
    ringTail = (ringTail + 2) & RING_MASK;
    ringRead(ringTail, out, len);
    ringTail = (ringTail + len) & RING_MASK;
    ringFrames--;
    return len;
}

static void ringClear() {
    ringTail = ringHead;
    ringFrames = 0;
    playStarted = false;
    if (droppedFrames > 0) {
        Serial.printf("[audio] buffer reset, dropped %u frames\n", droppedFrames);
        droppedFrames = 0;
    }
}

// ---------- I2S(全双工常驻,不再来回切换方向) ----------
// 板上 DO(8) 与 DI(6) 是两根独立数据线,ES8311 本身支持同时收发。
// 老实现"空闲 TX / 拿话权 RX"来回复用同一个 I2S,每次切换都要
// i2s_driver_uninstall + i2s_driver_install,耗时几十到几百毫秒,
// 正好吃掉用户按下 PTT 后的开头几个字,并伴随切换爆音。
// 现在开机装一次全双工驱动,收发并行:说话时照样能收到对端音频(不再屏蔽),
// 按 PTT 即刻出声,没有驱动装卸延迟。
static int16_t playStereo[adpcm::SAMPLES_PER_FRAME * 2];
static uint8_t playBuf[adpcm::PCM_FRAME_BYTES];
// ES8311 采集槽位:0=左 1=右,-1=尚未探测。
// 关键:探测结果只做一次并长期缓存(复位只在开机/配网重启后)。
// 老实现每次进入采集都重置为 -1,导致每按一次 PTT 都先丢 16 帧重新探测,
// 用户体感就是"按下 PTT 后前两个字被吃掉"(约 320ms)。
static int micSlot = -1;
static int16_t pcmFrame[adpcm::SAMPLES_PER_FRAME];
// 直流阻断:ES8311/INMP441 输出带直流偏置,会占掉 ADPCM 预测器的动态范围,
// 表现为"语音一大就糊"。一阶高通,对 300Hz 以上语音几乎无损。
static int32_t dcPrevIn = 0;
static int32_t dcPrevOut = 0;
#define DC_BLOCK_SHIFT 9   // alpha = 1 - 1/512,fc ≈ 5Hz
#if USE_ADPCM
static uint8_t adpcmFrame[adpcm::ADPCM_FRAME_BYTES];
static adpcm::Encoder enc;
#endif
static bool i2sUp = false;

// 全双工安装:一次装好,收发都在 I2S_NUM_0 上并行
static void i2sInstallDuplex() {
    if (i2sUp) return;
    i2s_config_t cfg = {
        .mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_TX | I2S_MODE_RX),
        .sample_rate = SAMPLE_RATE,
        .bits_per_sample = I2S_BITS_PER_SAMPLE_16BIT,
        .channel_format = I2S_CHANNEL_FMT_RIGHT_LEFT,
        .communication_format = I2S_COMM_FORMAT_STAND_I2S,
        .intr_alloc_flags = ESP_INTR_FLAG_LEVEL1,
        .dma_buf_count = 8,
        .dma_buf_len = 256,
        .use_apll = false,
        // 播放缓冲欠载时补零,避免重复最后一帧产生"哒哒"声
        .tx_desc_auto_clear = true,
        .fixed_mclk = SAMPLE_RATE * 256,
        .mclk_multiple = I2S_MCLK_MULTIPLE_256,
        .bits_per_chan = I2S_BITS_PER_CHAN_16BIT,
    };
    i2s_pin_config_t pins = {
        .mck_io_num = I2S_MCLK_PIN,
        .bck_io_num = I2S_BCLK_PIN,
        .ws_io_num = I2S_WS_PIN,
        .data_out_num = I2S_DO_PIN,   // 播放
        .data_in_num = I2S_DI_PIN,    // 采集
    };
    ESP_ERROR_CHECK(i2s_driver_install(I2S_NUM_0, &cfg, 0, NULL));
    ESP_ERROR_CHECK(i2s_set_pin(I2S_NUM_0, &pins));
    i2sUp = true;
    Serial.println("[audio] i2s duplex installed (tx+rx)");
}

static void i2sStop() {
    if (!i2sUp) return;
    i2s_driver_uninstall(I2S_NUM_0);
    i2sUp = false;
}

// 兼容旧调用点:方向切换已不需要,保留空实现避免误改
static void i2sInstallTx() { i2sInstallDuplex(); }
static void i2sInstallRx() {
    dcPrevIn = 0;
    dcPrevOut = 0;
}


// ES8311 DAC 输入在 RX 期间无数据,静音 DAC 避免噪声;TX 恢复后解除
static void codecDacMute(bool m) {
    int regv = es8311::readReg(es8311::REG_DAC31);
    if (regv < 0) return;
    if (m) {
        es8311::writeReg(es8311::REG_DAC32, 0x00);
        es8311::writeReg(es8311::REG_SYS12, 0x02);
    } else {
        es8311::writeReg(es8311::REG_DAC31, regv & 0x9F);
        es8311::writeReg(es8311::REG_SYS12, 0x00);
        es8311::setVolume(CODEC_DAC_VOLUME);
    }
}

static void speakerFeed() {
    size_t n = ringPop(playBuf, sizeof(playBuf));
    if (n == 0) return;
    size_t frames = adpcm::SAMPLES_PER_FRAME;
    if (n == adpcm::ADPCM_FRAME_BYTES) {
        // ADPCM 直接解码进立体声交错缓冲:省掉 playPcm 中转数组与 320 次双槽复制
        adpcm::decodeStereo(playBuf, playStereo);
    } else if (n == adpcm::PCM_FRAME_BYTES) {
        // 裸 PCM(兼容旧客户端):单声道样本复制到左右两槽,规避声道映射不确定性
        for (size_t i = 0; i < frames; i++) {
            int16_t v = (int16_t)(playBuf[2 * i] | ((uint16_t)playBuf[2 * i + 1] << 8));
            playStereo[2 * i] = v;
            playStereo[2 * i + 1] = v;
        }
    } else {
        return;  // 未知帧长,丢弃
    }
    size_t written = 0;
    i2s_write(I2S_NUM_0, playStereo, frames * 2 * sizeof(int16_t), &written, portMAX_DELAY);
}

// 安全前缀比较:要比的字符个数固定,但不指望 p 后面有 '\0' 之外的保证,
// 所以逐字符比、遇 '\0' 就停(不依赖 SDK 是否提供 strncmp)。
static bool strHasPrefix(const char *p, const char *lit) {
    if (p == nullptr) return false;
    for (int i = 0; lit[i]; i++) {
        if (p[i] != lit[i]) return false;
    }
    return true;
}

// 丢弃 RX DMA 里堆积的陈旧样本。
//
// 全双工常驻后 RX DMA 一直在跑,而空闲时主循环只喂播放、不读麦克风,
// 那 8x256 的 RX 环(约 128ms)会被空闲期的旧数据填满并持续覆盖。
// 若不在按下 PTT 的瞬间清空,开头读到的就是空闲期的陈旧内容,
// 听感是"按下去先冒出一点之前的杂音/停顿",正是本轮要消灭的开口丢字。
// 这里用超时 0 读到底,把环抽干;调用点只在状态切换到 HOLDING 时(约 1~2ms)。
static void micFlushRx() {
    static int16_t junk[adpcm::SAMPLES_PER_FRAME * 2];
    size_t bytesRead = 0;
    int guard = 0;
    do {
        bytesRead = 0;
        i2s_read(I2S_NUM_0, junk, sizeof(junk), &bytesRead, 0);
    } while (bytesRead > 0 && ++guard < 8);
    // 重置直流阻断状态,避免把空闲期的偏置带进第一帧
    dcPrevIn = 0;
    dcPrevOut = 0;
}

// 采集一帧(20ms,阻塞立体声帧) -> pcmFrame(单声道 PCM),返回 PCM 字节数。
// ES8311 ADC 数据可能在左或右槽位:整个开机周期只探测一次(见 micProbeOnce)。
static size_t micReadFrame() {
    static int16_t stereo[adpcm::SAMPLES_PER_FRAME * 2];
    size_t bytesRead = 0;
    i2s_read(I2S_NUM_0, stereo, sizeof(stereo), &bytesRead, portMAX_DELAY);
    size_t n = bytesRead / (sizeof(int16_t) * 2);
    if (micSlot < 0) {
        // 尚未探测(仅开机首帧可能发生):本次返回静音,由 micProbeOnce 完成探测
        memset(pcmFrame, 0, sizeof(pcmFrame));
        return n * sizeof(int16_t);
    }
    // 取有效声道 + 直流阻断(一阶高通)。顺序很重要:先去直流再编码,
    // 否则偏置会挤占 ADPCM 量化台阶,小声没人声、大声就破音。
    for (size_t i = 0; i < n; i++) {
        int32_t x = stereo[i * 2 + micSlot];
        int32_t y = x - dcPrevIn + dcPrevOut - (dcPrevOut >> DC_BLOCK_SHIFT);
        dcPrevIn = x;
        dcPrevOut = y;
        if (y > 32767) y = 32767;
        if (y < -32768) y = -32768;
        pcmFrame[i] = (int16_t)y;
    }
    return n * sizeof(int16_t);
}

// 开机时探测一次 ES8311 采集槽位:在全双工模式下读若干帧比能量。
// 全双工后无需来回装卸驱动,这段开销只在开机出现(约 150ms,用户无感)。
static void micProbeOnce() {
    if (micSlot >= 0) return;
    i2sInstallDuplex();
    static int16_t stereo[adpcm::SAMPLES_PER_FRAME * 2];
    double sumL = 0, sumR = 0;
    int goodFrames = 0;
    for (int f = 0; f < 12 && goodFrames < 8; f++) {
        size_t bytesRead = 0;
        i2s_read(I2S_NUM_0, stereo, sizeof(stereo), &bytesRead, pdMS_TO_TICKS(100));
        size_t n = bytesRead / (sizeof(int16_t) * 2);
        if (n == 0) continue;
        for (size_t i = 0; i < n; i++) {
            double l = stereo[i * 2], r = stereo[i * 2 + 1];
            sumL += l * l;
            sumR += r * r;
        }
        goodFrames++;
    }
    micSlot = (sumR > sumL) ? 1 : 0;
    Serial.printf("[audio] mic slot probed = %s (L=%.0f R=%.0f)\n",
                  micSlot == 0 ? "LEFT" : "RIGHT", sumL, sumR);
    if (goodFrames == 0) Serial.println("[audio] WARNING: mic probe read no data, using LEFT");
    dcPrevIn = 0;
    dcPrevOut = 0;
}

// ---------- UI 辅助 ----------
static bool pointInRect(int x, int y, int w, int h, int px, int py) {
    return px >= x && px < x + w && py >= y && py < y + h;
}

static void uiDrawBtn(int x, int y, int w, int h, const char *label, uint32_t bg, uint32_t fg) {
    lcd.fillRoundRect(x, y, w, h, 6, bg);
    lcd.setTextDatum(lgfx::textdatum_t::middle_center);
    lcd.setFont(&fonts::Font2);
    lcd.setTextColor(fg, bg);
    lcd.drawString(label, x + w / 2, y + h / 2);
    lcd.setTextDatum(lgfx::textdatum_t::top_left);
}

static void setMsg(const String &m) {
    dispMsg = m;
    msgUntil = millis() + 3000;
    uiNeedRedraw = true;
}

// 只重绘状态栏底部的 4px 电平条与"对端讲话"指示。
//
// 为什么不复用 uiRender():整屏重绘 240x320 @SPI40MHz 要 15~25ms,
// 而音频帧周期只有 20ms —— 电平如果每 100ms 触发一次整屏刷新,
// 说话时会周期性打乱采集/播放节拍(听感是"卡一下")。
// 这里只碰状态栏那几行像素,代价在 1ms 以内;空闲期电平恒为 0 时直接跳过 SPI 传输。
static int lastLevelBarW = -1;

static void uiRenderLevel() {
    // 4px 电平条(自己说话时显示采集电平)
    int barW = (int)(micLevel * 240 / 100);
    if (barW < 0) barW = 0;
    if (barW > 240) barW = 240;
    if (barW == lastLevelBarW) return;
    lastLevelBarW = barW;
    lcd.fillRect(0, STATUS_H - 4, 240, 4, UI_RGB(12, 24, 40));
    if (barW > 0) {
        // 电平越高越偏黄/红,方便一眼看出"是不是快爆了"
        uint32_t c = (micLevel > 85) ? TFT_RED
                      : (micLevel > 60) ? TFT_ORANGE
                                        : TFT_GREEN;
        lcd.fillRect(0, STATUS_H - 4, barW, 4, c);
    }
}

// 状态栏右侧的"对端讲话"标记(只重绘那一小块)
static void uiRenderFloorTag() {
    const int tagW = 118, tagH = 18, tagX = 240 - tagW - 2, tagY = 4;
    uint32_t bg = UI_RGB(12, 24, 40);
    lcd.fillRect(tagX, tagY, tagW, tagH, bg);
    bool otherTalking = (floorHolderName.length() > 0) && (pttState != PTT_HOLDING);
    if (otherTalking) {
        lcd.fillRoundRect(tagX, tagY, tagW, tagH, 4, UI_RGB(150, 40, 40));
        lcd.setTextDatum(lgfx::textdatum_t::middle_center);
        lcd.setFont(&fonts::Font2);
        lcd.setTextColor(TFT_WHITE, UI_RGB(150, 40, 40));
        // 默认字体 Font2 只含 ASCII:中文昵称直接画会变方块。
        // 只挑出 ASCII 字母数字做标注,没有就显示 TALK;再截断防止溢出徽标。
        String ascii;
        for (int i = 0; i < (int)floorHolderName.length() && ascii.length() < 9; i++) {
            char ch = floorHolderName[i];
            if (ch >= 32 && ch <= 126) ascii += ch;
        }
        while (ascii.length() > 0 && ascii.charAt(ascii.length() - 1) == ' ') {
            ascii = ascii.substring(0, ascii.length() - 1);
        }
        if (ascii.length() == 0) ascii = "TALK";
        lcd.drawString("RX " + ascii, tagX + tagW / 2, tagY + tagH / 2);
        lcd.setTextDatum(lgfx::textdatum_t::top_left);
    }
}

// 完整重绘界面
static void uiRender() {
    lcd.fillScreen(TFT_BLACK);

    // 重置确认页
    if (askSetup) {
        lcd.setTextColor(TFT_ORANGE, TFT_BLACK);
        lcd.setTextDatum(lgfx::textdatum_t::middle_center);
        lcd.setFont(&fonts::Font4);
        lcd.drawString("RESET CONFIG?", 120, 80);
        lcd.setFont(&fonts::Font2);
        lcd.setTextColor(TFT_WHITE, TFT_BLACK);
        lcd.drawString("Clear WiFi / Server / Group", 120, 120);
        lcd.drawString("and enter SETUP MODE?", 120, 140);
        uiDrawBtn(14, 200, 100, 60, "YES", UI_RGB(180, 40, 40), TFT_WHITE);
        uiDrawBtn(126, 200, 100, 60, "NO", UI_RGB(34, 51, 102), TFT_WHITE);
        lcd.setTextDatum(lgfx::textdatum_t::top_left);
        return;
    }

    // 顶部状态栏
    lcd.fillRect(0, 0, 240, STATUS_H, UI_RGB(12, 24, 40));
    lcd.setTextColor(TFT_GREENYELLOW, UI_RGB(12, 24, 40));
    lcd.setFont(&fonts::Font2);
    lcd.setTextDatum(lgfx::textdatum_t::top_left);
    lcd.setCursor(4, 4);
    lcd.print(LBL_TITLE);
    lcd.setTextColor(TFT_WHITE, UI_RGB(12, 24, 40));
    lcd.setCursor(4, 24);
    lcd.print(dispWifi);

    // 状态行: 连接状态 + 当前组号, 临时提示优先
    String statusLine;
    if (millis() < msgUntil) {
        statusLine = dispMsg;
    } else if (!wifiOk) {
        statusLine = "WiFi connecting...";
    } else if (!wsOk) {
        statusLine = "Server connecting...";
    } else {
        statusLine = "Server: connected";
        if (curGroupCode.length()) statusLine += "  Grp:" + curGroupCode;
    }
    lcd.setCursor(4, 42);
    lcd.print(statusLine);

    // 状态栏底部 4px 电平条:讲话时显示采集电平。
    // 单独做成一个只画这 4px 的轻量函数(uiRenderLevel),因为电平每秒变 5~10 次,
    // 走整屏重绘(15~25ms)会把 20ms 的音频节拍直接打乱。
    // 整屏重绘会把电平条擦成背景色,同步失效缓存,避免下一次 uiRenderLevel 误跳过。
    lcd.fillRect(0, STATUS_H - 4, 240, 4, UI_RGB(12, 24, 40));
    lastLevelBarW = 0;
    // 右上角"对端讲话"标记
    uiRenderFloorTag();

    // 组号标题
    lcd.setTextColor(TFT_CYAN, TFT_BLACK);
    lcd.setCursor(8, 56);
    lcd.print(LBL_CAPTION);

    // 6 个组号输入框
    for (int i = 0; i < 6; i++) {
        int x = CELL_X0 + i * (CELL_W + CELL_GAP);
        lcd.fillRoundRect(x, CELL_Y, CELL_W, CELL_H, 4, UI_RGB(34, 51, 68));
        lcd.drawRect(x, CELL_Y, CELL_W, CELL_H, TFT_CYAN);
        char c = (i < codeLen) ? codeBuf[i] : 0;
        if (c) {
            lcd.setTextDatum(lgfx::textdatum_t::middle_center);
            lcd.setTextColor(TFT_WHITE, UI_RGB(34, 51, 68));
            lcd.setFont(&fonts::Font4);
            char d[2] = {c, 0};
            lcd.drawString(d, x + CELL_W / 2, CELL_Y + CELL_H / 2);
            lcd.setTextDatum(lgfx::textdatum_t::top_left);
        }
    }

    // 数字键盘
    for (int r = 0; r < 4; r++) {
        for (int c = 0; c < 3; c++) {
            int bx = KP_X0 + c * (KP_W + KP_GAP);
            int by = KP_Y0 + r * (KP_H + KP_GAPY);
            const char *k = KEYS[r][c];
            uint32_t bg = UI_RGB(34, 51, 102);
            if (strcmp(k, LBL_JOIN) == 0) bg = UI_RGB(30, 122, 30);
            else if (strcmp(k, LBL_DEL) == 0) bg = UI_RGB(122, 30, 30);
            uiDrawBtn(bx, by, KP_W, KP_H, k, bg, TFT_WHITE);
        }
    }

    // PTT 发送语音按钮(文案与配色随话权状态变化)
    // 第四种状态:对端正在讲话。以前这种情况下按钮仍是"HOLD TO TALK"的蓝色,
    // 用户按下去只会被服务器拒绝,完全不知道"现在没轮到我说"。
    bool otherTalking = (floorHolderName.length() > 0) && (pttState != PTT_HOLDING);
    const char *pttLabel = (pttState == PTT_HOLDING)     ? LBL_PTT_TALK
                           : (pttState == PTT_REQUESTING) ? LBL_PTT_REQ
                           : otherTalking                 ? LBL_PTT_BUSY
                                                          : LBL_PTT_IDLE;
    uint32_t pttBg = (pttState == PTT_HOLDING)     ? UI_RGB(20, 180, 20)
                     : (pttState == PTT_REQUESTING) ? UI_RGB(180, 180, 30)
                     : otherTalking                 ? UI_RGB(90, 90, 90)
                                                    : UI_RGB(40, 40, 140);
    uiDrawBtn(PTT_X, PTT_Y, PTT_W, PTT_H, pttLabel, pttBg, TFT_WHITE);

    // SETUP 按钮(重置配置进配网)
    uiDrawBtn(SETUP_X, PTT_Y, SETUP_W, SETUP_H, LBL_SETUP, UI_RGB(120, 60, 10), TFT_WHITE);
}

// 点击(按下沿)处理: 输入数字 / 删除 / 加入组
static void tryJoinGroup();  // 前置声明(onTap 中调用)

static void onTap(int x, int y) {
    // 重置确认页
    if (askSetup) {
        if (pointInRect(14, 200, 100, 60, x, y)) {
            Serial.println("[UI] config reset requested");
            configClear();
            lcd.fillScreen(TFT_BLACK);
            lcd.setTextColor(TFT_WHITE, TFT_BLACK);
            lcd.setTextDatum(lgfx::textdatum_t::middle_center);
            lcd.setFont(&fonts::Font4);
            lcd.drawString("Rebooting...", 120, 160);
            delay(800);
            ESP.restart();
        }
        if (pointInRect(126, 200, 100, 60, x, y)) {
            askSetup = false;
            uiNeedRedraw = true;
        }
        return;
    }
    // SETUP 按钮(仅空闲时可用,避免打断讲话)
    if (pointInRect(SETUP_X, PTT_Y, SETUP_W, SETUP_H, x, y)) {
        if (pttState == PTT_IDLE) {
            askSetup = true;
            uiNeedRedraw = true;
        }
        return;
    }
    for (int r = 0; r < 4; r++) {
        for (int c = 0; c < 3; c++) {
            int bx = KP_X0 + c * (KP_W + KP_GAP);
            int by = KP_Y0 + r * (KP_H + KP_GAPY);
            if (pointInRect(bx, by, KP_W, KP_H, x, y)) {
                const char *k = KEYS[r][c];
                if (k[0] >= '0' && k[0] <= '9') {
                    if (codeLen < 6) {
                        codeBuf[codeLen++] = k[0];
                        codeBuf[codeLen] = 0;
                        uiNeedRedraw = true;
                    }
                } else if (strcmp(k, LBL_DEL) == 0) {
                    if (codeLen > 0) {
                        codeLen--;
                        codeBuf[codeLen] = 0;
                        uiNeedRedraw = true;
                    }
                } else if (strcmp(k, LBL_JOIN) == 0) {
                    tryJoinGroup();
                }
                return;
            }
        }
    }
}

// 发送加入群组: join_group(凭 6 位群号) + select_group(切为当前群组)
static void tryJoinGroup() {
    if (codeLen < 6) {
        setMsg("Need 6 digits");
        return;
    }
    String code = String(codeBuf);
    configSetGroupCode(code);  // 持久化:重启后 hello 自动 join_code,无需重输
    ws.sendTXT("{\"type\":\"join_group\",\"code\":\"" + code + "\"}");
    ws.sendTXT("{\"type\":\"select_group\",\"code\":\"" + code + "\"}");
    curGroupCode = code;  // 乐观显示
    setMsg("Joining " + code + " ...");
    Serial.println("[UI] join group " + code);
}

#if TOUCH_ENABLED
// 触摸轮询: PTT 区域按住=持续; 其余区域按下沿触发 onTap(确认页由 onTap 内部分支处理)
static void handleTouch() {
    static bool touchPrev = false;
    int16_t tx = 0, ty = 0;
    bool touching = lcd.getTouch(&tx, &ty);
    if (touching) {
        bool onPtt = !askSetup && pointInRect(PTT_X, PTT_Y, PTT_W, PTT_H, tx, ty);
        // 按下沿立即给视觉反馈:轻点一下时服务器可能还没授权(要等 ptt_grant),
        // 若完全靠状态机驱动,用户会觉得"按了没反应"而反复猛按。
        // 这里只在按下/松开的那一瞬间补一次局部绘制,代价极小。
        if (onPtt && !touchPrev) {
            lcd.drawRoundRect(PTT_X, PTT_Y, PTT_W, PTT_H, 6, TFT_WHITE);
        }
        if (onPtt) pttTouchHeld = true;
        if (!touchPrev) onTap(tx, ty);
    } else {
        if (pttTouchHeld) {
            // 松开时擦掉按下高亮(重绘整颗按钮,恢复状态机配色)
            uiNeedRedraw = true;
        }
        pttTouchHeld = false;
    }
    touchPrev = touching;
}
#endif

// ---------- WebSocket ----------
static void onWsEvent(WStype_t type, uint8_t *payload, size_t len) {
    switch (type) {
        case WStype_CONNECTED: {
            wsOk = true;
            uiNeedRedraw = true;
            Serial.printf("[WS] connected: %s\n", (char *)payload);
            // hello:服务器按 MAC 识别;join_code 自动入群;proto 协议版本
            String hello = String("{\"type\":\"hello\",\"mac\":\"") +
                           WiFi.macAddress() + "\",\"proto\":1";
            if (cfg.groupCode.length() == 6) {
                hello += String(",\"join_code\":\"") + cfg.groupCode + "\"";
            }
            hello += "}";
            ws.sendTXT(hello);
            break;
        }
        case WStype_DISCONNECTED:
            if (wsOk) Serial.println("[WS] disconnected");
            wsOk = false;
            uiNeedRedraw = true;
            pttState = PTT_IDLE;
            break;
        case WStype_TEXT:
            Serial.printf("[WS] text: %.*s\n", (int)len, (const char *)payload);
            if (strstr((const char *)payload, "\"ptt_grant\"") != nullptr) {
                if (pttState == PTT_REQUESTING) {
                    ringClear();
                    pttState = PTT_HOLDING;
                    uiNeedRedraw = true;
                    Serial.println("[PTT] floor granted, talking");
                } else {
                    ws.sendTXT("{\"type\":\"ptt_release\"}");
                }
            } else if (strstr((const char *)payload, "\"ptt_deny\"") != nullptr) {
                if (pttState == PTT_REQUESTING) {
                    pttState = PTT_IDLE;
                    uiNeedRedraw = true;
                    Serial.println("[PTT] floor denied, someone is talking");
                }
            } else if (strstr((const char *)payload, "\"ptt_revoke\"") != nullptr) {
                if (pttState == PTT_HOLDING) {
                    pttState = PTT_IDLE;
                    uiNeedRedraw = true;
                    Serial.println("[PTT] floor preempted");
                }
            } else if (strstr((const char *)payload, "\"ptt_status\"") != nullptr) {
                // 群内话权广播:记录"谁在说话",用于界面显示。
                // 注意不能直接 strstr("\"held\":true") —— 服务器的 json.dumps 会在
                // 冒号后带空格("held": true),精确串匹配会永远不命中。
                // 这里找 "held" 后跳过空白再看是不是 true,对两种写法都成立。
                bool held = false;
                String who = "";
                const char *hp = strstr((const char *)payload, "\"held\"");
                if (hp) {
                    const char *p = hp + 6;
                    while (*p == ':' || *p == ' ' || *p == '\t') p++;
                    held = strHasPrefix(p, "true");
                }
                if (held) {
                    const char *m = strstr((const char *)payload, "\"holder_name\"");
                    if (m) {
                        const char *q = strchr(m, ':');
                        if (q) {
                            const char *s = strchr(q, '"');
                            if (s) {
                                s++;
                                const char *e = strchr(s, '"');
                                if (e) who = String(s).substring(0, (int)(e - s));
                            }
                        }
                    }
                    // 广播也包含自己持话权的情况:用 holder_id 与本机 MAC 比对,
                    // 自己也当成"对端在说"会让按钮一直显示 OTHERS TALKING。
                    // 只在"确实不是自己"时才留作对端指示。
                    const char *im = strstr((const char *)payload, "\"holder_id\"");
                    if (im) {
                        const char *iq = strchr(im, ':');
                        if (iq) {
                            const char *is = strchr(iq, '"');
                            if (is) {
                                is++;
                                const char *ie = strchr(is, '"');
                                if (ie) {
                                    String hid = String(is).substring(0, (int)(ie - is));
                                    if (hid == WiFi.macAddress()) who = "";
                                }
                            }
                        }
                    }
                }
                if (who != floorHolderName) {
                    floorHolderName = who;
                    uiNeedRedraw = true;
                }
            } else if (strstr((const char *)payload, "\"error\"") != nullptr) {
                // 提取 message 字段给用户提示(如"群号不存在")
                const char *m = strstr((const char *)payload, "\"message\"");
                String msg = "error";
                if (m) {
                    const char *q = strchr(m, ':');
                    if (q) {
                        const char *s = strchr(q, '"');
                        if (s) {
                            s++;
                            const char *e = strchr(s, '"');
                            if (e) msg = String(s).substring(0, (int)(e - s));
                        }
                    }
                }
                setMsg(msg);
            }
            break;
        case WStype_BIN:
            ringPush(payload, len);
            break;
        default:
            break;
    }
}

// ---------- 主流程 ----------
void setup() {
    Serial.begin(115200);
    pinMode(BOOT_KEY_PIN, INPUT_PULLUP);
    pinMode(PA_EN_PIN, OUTPUT);
    digitalWrite(PA_EN_PIN, HIGH);  // 先关闭功放(低电平使能),连接就绪后再打开

    // 先初始化 I2C(ES8311 与触摸 FT5x06 共用 Wire),再初始化屏幕/触摸
    Wire.begin(CODEC_I2C_SDA, CODEC_I2C_SCL);
    Wire.setClock(100000);

    // 初始化屏幕(含触摸)
    lcd.init();
    lcd.setRotation(0);
    pinMode(LCD_PIN_BL, OUTPUT);
    digitalWrite(LCD_PIN_BL, HIGH);
    ringAlloc();
    uiRender();

    // 加载配置(NVS 优先,回退编译期默认)
    configLoad();
    Serial.printf("[boot] MAC: %s\n", WiFi.macAddress().c_str());
    Serial.printf("[配置] SSID=%s 服务器=%s:%u 群号=%s (来源: %s)\n",
                  cfg.ssid.c_str(), cfg.host.c_str(), cfg.port,
                  cfg.groupCode.length() ? cfg.groupCode.c_str() : "(无)",
                  cfg.provisioned() ? "配网页面" : "编译默认");

    WiFi.persistent(false);
    WiFi.mode(WIFI_STA);
    WiFi.setSleep(false);
    WiFi.begin(cfg.ssid.c_str(), cfg.pass.c_str());

    Serial.println("[WiFi] connecting (max 15s)...");
    dispWifi = "WiFi connecting...";
    uiNeedRedraw = true;
    uint32_t t0 = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - t0 < 15000) {
        delay(50);
    }
    if (WiFi.status() != WL_CONNECTED) {
        Serial.println("[WiFi] connect failed, entering provisioning");
        dispWifi = "WiFi FAILED -> setup";
        uiNeedRedraw = true;
        uiRender();
        provisioningStart();
        return;  // loop() 将只运行配网
    }

    wifiOk = true;
    dispWifi = "WiFi: " + WiFi.localIP().toString();
    uiNeedRedraw = true;

    // 初始化 ES8311(I2C 地址 0x18;18dB 采集增益对应寄存器值 0x04)
    if (es8311::init(SAMPLE_RATE, CODEC_MIC_GAIN_REG, CODEC_DAC_VOLUME)) {
        Serial.println("[codec] ES8311 ready");
    } else {
        Serial.println("[codec] ES8311 init FAILED (check I2C wiring)");
    }

    i2sInstallTx();
    digitalWrite(PA_EN_PIN, LOW);  // 使能功放

    // 开机探测一次麦克风槽位:把 320ms 的探测开销从"用户按 PTT 那一刻"挪到开机,
    // 这样第一次说话也不会丢字。
    micProbeOnce();

    ws.begin(cfg.host.c_str(), cfg.port, SERVER_PATH);
    ws.onEvent(onWsEvent);
    ws.enableHeartbeat(15000, 3000, 2);  // 心跳:空闲时 ping/pong 探测死连接

    Serial.printf("[服务器] %s:%u%s\n", cfg.host.c_str(), cfg.port, SERVER_PATH);
    Serial.printf("[boot] firmware: S3-ES3 v1.2 (portal + touch UI)\n");
}

// 配网模式下的屏幕呈现(由 provisioning.h 每秒调用一次)
void provisioningUiTick() {
    static uint32_t last = 0;
    if (millis() - last < 1000) return;
    last = millis();
    lcd.fillScreen(TFT_BLACK);
    lcd.setTextColor(UI_RGB(255, 160, 30), TFT_BLACK);
    lcd.setTextDatum(lgfx::textdatum_t::middle_center);
    lcd.setFont(&fonts::Font4);
    lcd.drawString("SETUP MODE", 120, 48);
    lcd.setFont(&fonts::Font2);
    lcd.setTextDatum(lgfx::textdatum_t::top_left);
    lcd.setTextColor(TFT_WHITE, TFT_BLACK);
    lcd.setCursor(8, 100);
    lcd.print("1. Connect phone WiFi:");
    lcd.setCursor(8, 122);
    lcd.setTextColor(TFT_CYAN, TFT_BLACK);
    lcd.print(provisioningApSsid());
    lcd.setTextColor(TFT_WHITE, TFT_BLACK);
    lcd.setCursor(8, 150);
    lcd.print("2. Open in browser:");
    lcd.setCursor(8, 172);
    lcd.setTextColor(TFT_CYAN, TFT_BLACK);
    lcd.print("http://" + WiFi.softAPIP().toString());
    lcd.setTextColor(TFT_WHITE, TFT_BLACK);
    lcd.setCursor(8, 200);
    lcd.print("3. Set WiFi/Server/Group");
    lcd.print("  phones:");
    lcd.print(provisioningStations());
}

void loop() {
    if (provisioningActive()) {
        provisioningLoop();
        return;
    }
    ws.loop();

    // WiFi 看门狗(指数退避 + 抖动,避免多机同步冲击 AP)
    static uint32_t lastWifiTry = 0;
    static uint8_t wifiBackoff = 0;
    if (WiFi.status() == WL_CONNECTED) {
        if (!wifiOk) {
            wifiOk = true;
            wifiBackoff = 0;
            dispWifi = "WiFi: " + WiFi.localIP().toString();
            uiNeedRedraw = true;
            lastWsTry = 0;
        }
    } else {
        wifiOk = false;
        uint32_t wait = 5000UL << (wifiBackoff > 2 ? 2 : wifiBackoff);
        wait += random(0, wait / 4 + 1);
        if (millis() - lastWifiTry > wait) {
            lastWifiTry = millis();
            if (wifiBackoff < 3) wifiBackoff++;
            WiFi.reconnect();
        }
    }

    // WebSocket 看门狗(指数退避 + 抖动)
    static uint8_t wsBackoff = 0;
    if (wifiOk && !wsOk) {
        uint32_t wait = 2000UL << (wsBackoff > 3 ? 3 : wsBackoff);
        if (wait > 30000UL) wait = 30000UL;
        wait += random(0, wait / 4 + 1);
        if (millis() - lastWsTry > wait) {
            lastWsTry = millis();
            if (wsBackoff < 4) wsBackoff++;
            ws.disconnect();
            ws.begin(cfg.host.c_str(), cfg.port, SERVER_PATH);
        }
    } else if (wsOk) {
        wsBackoff = 0;
    }

#if TOUCH_ENABLED
    handleTouch();
#endif

    // 临时提示到期清除
    if (msgUntil && millis() > msgUntil) {
        msgUntil = 0;
        uiNeedRedraw = true;
    }

    // PTT 触发源: 板载 BOOT 键 或 触摸 PTT 按钮(二者等效)
    static bool lastPressed = false;
    static uint32_t lastChange = 0;
    bool bootLow = digitalRead(BOOT_KEY_PIN) == LOW;
    bool pressed = bootLow || pttTouchHeld;
    if (pressed != lastPressed && millis() - lastChange > 30) {
        lastPressed = pressed;
        lastChange = millis();
        if (pressed) {
            if (!wsOk) {
                Serial.println("[PTT] server not connected");
            } else if (pttState == PTT_IDLE) {
                pttState = PTT_REQUESTING;
                pttRequestAt = millis();
                ws.sendTXT("{\"type\":\"ptt_request\"}");
                uiNeedRedraw = true;
                Serial.println("[PTT] requesting floor...");
            }
        } else {
            if (pttState != PTT_IDLE) {
                ws.sendTXT("{\"type\":\"ptt_release\"}");
                Serial.println("[PTT] floor released");
            }
            pttState = PTT_IDLE;
            uiNeedRedraw = true;
        }
    }

    // 申请超时
    if (pttState == PTT_REQUESTING && millis() - pttRequestAt > PTT_REQUEST_TIMEOUT_MS) {
        pttState = PTT_IDLE;
        uiNeedRedraw = true;
        Serial.println("[PTT] floor request timeout");
    }

    // 话权状态变化:只做轻量处理(屏幕刷新 + DAC 静音),不再装卸 I2S 驱动。
    // 静音 DAC 是为了防空口拾音形成声学回环:按住说话时若喇叭仍在播缓冲里的
    // 对端语音,会被自己的麦克风收进去再传回去。这一步只有两次 I2C 写(~1ms),
    // 相比原来的驱动重装(几十~几百 ms)几乎无感。
    static PttState lastPttShown = PTT_IDLE;
    if (lastPttShown != pttState) {
        lastPttShown = pttState;
        uiNeedRedraw = true;
        if (pttState == PTT_HOLDING) {
            ringClear();          // 丢掉开口前残留的对端音频
            codecDacMute(true);
            enc.reset();          // 编码器从干净状态起算,首帧不会有拖尾
            micFlushRx();         // 抽干 RX 环里空闲期堆积的陈旧样本
        } else {
            codecDacMute(false);
            uiNeedRedraw = true;   // 松开后立即补刷,让按钮马上退出 TALKING 状态
        }
    }

    if (pttState == PTT_HOLDING) {
        size_t n = micReadFrame();
        // 采集电平(0~100):让用户看见自己的声音确实被录进去了。
        // 半双工最容易出的问题就是按住说了但麦克风没声(静音键/增益过低),
        // 以前屏上毫无反馈,只能等对端说"听不到"。
        // 用峰值而非 RMS:峰值对"开没开麦"更敏感,数值也更稳定不抖。
        int32_t peak = 0;
        for (size_t i = 0; i < n / sizeof(int16_t); i++) {
            int32_t v = pcmFrame[i];
            if (v < 0) v = -v;   // 用 int32 取绝对值,-32768 不会溢出回绕
            if (v > peak) peak = v;
        }
        uint32_t lv = (uint32_t)peak * 100 / 32768;
        if (lv > 100) lv = 100;
        // 轻度平滑:下降时慢一点(避免数字跳动),上升立即跟随
        micLevel = (lv > micLevel) ? lv : (micLevel * 3 + lv) / 4;
        if (wsOk && n > 0) {
#if USE_ADPCM
            size_t m = enc.encode(pcmFrame, adpcmFrame);
            ws.sendBIN(adpcmFrame, m);
#else
            ws.sendBIN((uint8_t *)pcmFrame, n);
#endif
        }
    } else {
        // 空闲时给播放留时间片(读一帧约 20ms,天然限速)
        micLevel = 0;
        speakerFeed();
        delay(2);
    }

    // 电平条:只重绘状态栏那 4px,不触发整屏刷新。
    // 每 100ms 一次(与安卓侧的节流一致),代价 <1ms,不影响 20ms 音频节拍。
    static uint32_t lastLevelDraw = 0;
    if (millis() - lastLevelDraw > 100) {
        lastLevelDraw = millis();
        uiRenderLevel();
    }

    // 整屏重绘代价大(240x320 @ SPI 40MHz 约 15~25ms),而音频帧周期只有 20ms。
    // 说话期间整屏刷新会直接把音频节拍打乱(听感是"卡一下")。
    // 所以持话权时只推迟重绘,等松开后再补刷;非说话时立即刷新。
    if (uiNeedRedraw) {
        static uint32_t lastDraw = 0;
        bool talking = (pttState == PTT_HOLDING);
        // 说话时最多 1 秒刷一次(仅状态文字变化,做局部刷新代价仍低于整屏);
        // 空闲时立刻刷
        if (!talking || millis() - lastDraw > 1000) {
            uiRender();
            uiNeedRedraw = false;
            lastDraw = millis();
        }
    }
}

/*
 * 本地化说明(中文标签):
 *   LovyanGFX 自带字体(Font0~Font8 / efont)不含中文字形,直接 drawString 中文会显示空白或乱码。
 *   若要显示中文:
 *     1) 准备一个包含所需汉字的字体(如 u8g2 / LVGL 导出的 .bin,或 Arduino GFX 字体 .h);
 *     2) 用 lgfx::Font 加载(例如 lcd.loadFont("/fonts/zh.bin") 或 lcd.setFont(&myCjkFont));
 *     3) 把上方 LBL_* 常量换成中文串即可(如 "加入组"、"删除"、"按住说话")。
 *   触摸坐标若发现 X/Y 反了或镜像,调整 LGFX 构造函数中 _touch.config() 的 cfg.offset_rotation(0/1/2/3)。
 */
