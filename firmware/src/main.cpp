/**
 * esp32talking 固件 (M1 音频链路验证)
 *
 * 行为:按住 PTT 按键 -> 麦克风采集 PCM 并通过 WebSocket 上传;
 *      服务器回环把帧原样发回,松开按键后回放收到的音频。
 *      (同时播放会引起啸叫,所以只在松开后播放)
 *
 * LED 指示:常亮=就绪(服务器已连);慢闪=WiFi 已连但服务器未连;
 *           快闪=WiFi 未连;讲话时急闪。
 */

#include <Arduino.h>
#include <WiFi.h>
#include <esp_err.h>
#include <driver/i2s.h>
#include <WebSocketsClient.h>

#include "config.h"
#include "config_store.h"
#include "adpcm.h"
#include "provisioning.h"

static WebSocketsClient ws;
static bool wifiOk = false;
static bool wsOk = false;
static uint32_t lastWsTry = 0;

// ---------- PTT 话权状态机 ----------
// M3:按键先向服务器申请话权,拿到授权后才能发音频(服务器会丢弃无权音频)
enum PttState : uint8_t { PTT_IDLE, PTT_REQUESTING, PTT_HOLDING };
static PttState pttState = PTT_IDLE;
static uint32_t pttRequestAt = 0;
#define PTT_REQUEST_TIMEOUT_MS 2500

// ---------- 播放环形缓冲 ----------
// 帧感知:每帧前 2 字节小端长度前缀 + 帧计数,支持 PCM(640)/ADPCM(164) 混存。
// 水位上限 25 帧:最坏情况裸 PCM 为 25*(2+640)=16050B,32KB 足够;
// 相比原先 64KB 直接省出 32KB 经典 ESP32 紧张的内部 DRAM。
// 容量取 2 的幂,索引用 & RING_MASK 替代 % RING_SIZE
// (Xtensa 无硬件除法,原先每字节一次取模在 50 帧/秒下是纯浪费)。
#define RING_SIZE (32 * 1024)
#define RING_MASK (RING_SIZE - 1)
#define PLAY_PRE_FILL_FRAMES  3    // 攒够 3 帧(60ms)再开播,吸收网络抖动
#define PLAY_MAX_QUEUE_FRAMES 25   // 超过 25 帧(500ms)丢最旧帧,防止延迟越积越大

static uint8_t ringBuf[RING_SIZE];
static size_t ringHead = 0;  // 写入位置
static size_t ringTail = 0;  // 读出位置
static size_t ringFrames = 0;      // 完整帧数
static bool   playStarted = false; // 预填充完成标志
static uint32_t droppedFrames = 0;

static inline size_t ringUsed() {
    return (ringHead - ringTail) & RING_MASK;
}

// 长度前缀可能恰好跨越环形尾端,单独按字节读
static inline size_t ringFrameLenAt(size_t pos) {
    return ringBuf[pos] | ((size_t)ringBuf[(pos + 1) & RING_MASK] << 8);
}

// 环形缓冲分段拷贝:最多两段连续区间,用 memcpy 替代逐字节取模循环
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

// 丢弃最旧一帧(压延迟用)
static void ringDropOldest() {
    size_t used = ringUsed();
    if (used < 2 || ringFrames == 0) return;
    size_t len = ringFrameLenAt(ringTail);
    if (2 + len > used) {  // 头残缺,清空避免死循环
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
    while (ringFrames > PLAY_MAX_QUEUE_FRAMES) ringDropOldest();
}

// 取出一帧到 out(容量 cap),返回帧长;帧未收全或未达预填充水位返回 0
static size_t ringPop(uint8_t *out, size_t cap) {
    if (ringFrames == 0) {
        playStarted = false;  // 欠载,下次重新预填充
        return 0;
    }
    size_t used = ringUsed();
    if (used < 2) return 0;
    size_t len = ringFrameLenAt(ringTail);
    if (len > cap || 2 + len > used) return 0;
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
        Serial.printf("[音频] 缓冲重置,丢弃 %u 帧\n", droppedFrames);
        droppedFrames = 0;
    }
}

// ---------- I2S 初始化 ----------
static void micInit() {
    i2s_config_t cfg = {
        .mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_RX),
        .sample_rate = SAMPLE_RATE,
        .bits_per_sample = I2S_BITS_PER_SAMPLE_32BIT,
        .channel_format = I2S_CHANNEL_FMT_ONLY_LEFT,
        .communication_format = I2S_COMM_FORMAT_STAND_I2S,
        .intr_alloc_flags = ESP_INTR_FLAG_LEVEL1,
        .dma_buf_count = 8,
        .dma_buf_len = 256,
        .use_apll = false,
        .tx_desc_auto_clear = false,
        .fixed_mclk = 0,
        .mclk_multiple = I2S_MCLK_MULTIPLE_DEFAULT,
        .bits_per_chan = I2S_BITS_PER_CHAN_DEFAULT,
    };
    i2s_pin_config_t pins = {
        .mck_io_num = I2S_PIN_NO_CHANGE,
        .bck_io_num = MIC_BCLK_PIN,
        .ws_io_num = MIC_WS_PIN,
        .data_out_num = I2S_PIN_NO_CHANGE,
        .data_in_num = MIC_DATA_PIN,
    };
    ESP_ERROR_CHECK(i2s_driver_install(I2S_NUM_0, &cfg, 0, NULL));
    ESP_ERROR_CHECK(i2s_set_pin(I2S_NUM_0, &pins));
}

static void spkInit() {
    i2s_config_t cfg = {
        .mode = (i2s_mode_t)(I2S_MODE_MASTER | I2S_MODE_TX),
        .sample_rate = SAMPLE_RATE,
        .bits_per_sample = I2S_BITS_PER_SAMPLE_16BIT,
        .channel_format = I2S_CHANNEL_FMT_ONLY_LEFT,
        .communication_format = I2S_COMM_FORMAT_STAND_I2S,
        .intr_alloc_flags = ESP_INTR_FLAG_LEVEL1,
        .dma_buf_count = 8,
        .dma_buf_len = 256,
        .use_apll = false,
        // 缓冲欠载时自动补零,避免重复播放最后一帧产生杂音
        .tx_desc_auto_clear = true,
        .fixed_mclk = 0,
        .mclk_multiple = I2S_MCLK_MULTIPLE_DEFAULT,
        .bits_per_chan = I2S_BITS_PER_CHAN_DEFAULT,
    };
    i2s_pin_config_t pins = {
        .mck_io_num = I2S_PIN_NO_CHANGE,
        .bck_io_num = SPK_BCLK_PIN,
        .ws_io_num = SPK_WS_PIN,
        .data_out_num = SPK_DATA_PIN,
        .data_in_num = I2S_PIN_NO_CHANGE,
    };
    ESP_ERROR_CHECK(i2s_driver_install(I2S_NUM_1, &cfg, 0, NULL));
    ESP_ERROR_CHECK(i2s_set_pin(I2S_NUM_1, &pins));
}

// ---------- 采集 / 播放 ----------
#if USE_ADPCM
static uint8_t adpcmFrame[adpcm::ENCODED_BYTES];
static adpcm::Encoder enc;
#endif
static int32_t micRaw[FRAME_SAMPLES];
static int16_t pcmFrame[FRAME_SAMPLES];
static int16_t playPcm[FRAME_SAMPLES];
static uint8_t playBuf[FRAME_BYTES];
// 直流阻断:INMP441 输出 24 位数据常带直流偏置(MEMS 常见几百~几千 LSB)。
// 偏置会占掉 ADPCM 预测器的动态范围,表现为"人声一小就闷、一大就破"。
// 一阶高通(约 5Hz),对语音频段几乎无损。
static int32_t dcPrevIn = 0;
static int32_t dcPrevOut = 0;
#define DC_BLOCK_SHIFT 9

static inline int16_t sat16(int32_t v) {
    if (v > 32767) return 32767;
    if (v < -32768) return -32768;
    return (int16_t)v;
}

// 阻塞读取一帧(20ms),返回 PCM 字节数
static size_t micReadFrame() {
    size_t bytesRead = 0;
    i2s_read(I2S_NUM_0, micRaw, sizeof(micRaw), &bytesRead, portMAX_DELAY);
    size_t n = bytesRead / sizeof(int32_t);
    for (size_t i = 0; i < n; i++) {
        // INMP441 输出 24 位数据左对齐在 32 位槽中,右移取高 16 位并施加增益。
        // MIC_GAIN_SHIFT 默认已改为 16(0dB):原来的 12(+24dB)会让正常说话
        // 直接打到 sat16 上限,产生持续性削波爆音,这也是"音质差"的主要来源之一。
        int32_t x = sat16((int32_t)micRaw[i] >> MIC_GAIN_SHIFT);
        int32_t y = x - dcPrevIn + dcPrevOut - (dcPrevOut >> DC_BLOCK_SHIFT);
        dcPrevIn = x;
        dcPrevOut = y;
        pcmFrame[i] = sat16(y);
    }
    return n * sizeof(int16_t);
}

static void speakerFeed() {
    size_t n = ringPop(playBuf, sizeof(playBuf));
    if (n == 0) return;
    size_t written = 0;
    if (n == adpcm::ENCODED_BYTES) {
        // ADPCM 帧 -> 直接解码到 playPcm 送 I2S,省掉一次 640B memcpy
        adpcm::decode(playBuf, playPcm);
        i2s_write(I2S_NUM_1, playPcm, FRAME_BYTES, &written, portMAX_DELAY);
    } else if (n == FRAME_BYTES) {
        // 裸 PCM(兼容旧客户端)
        i2s_write(I2S_NUM_1, playBuf, FRAME_BYTES, &written, portMAX_DELAY);
    }
}

// ---------- WebSocket ----------
static void onWsEvent(WStype_t type, uint8_t *payload, size_t len) {
    switch (type) {
        case WStype_CONNECTED: {
            wsOk = true;
            Serial.printf("[WS] 已连接: %s\n", (char *)payload);
            // hello:服务器按 MAC 识别设备;join_code 让服务器自动把本机拉进群组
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
            if (wsOk) Serial.println("[WS] 连接断开");
            wsOk = false;
            pttState = PTT_IDLE;
            break;
        case WStype_TEXT:
            Serial.printf("[WS] 收到文本: %.*s\n", (int)len, (const char *)payload);
            // 话权消息(轻量匹配,避免引入 JSON 库)
            if (strstr((const char *)payload, "\"ptt_grant\"") != nullptr) {
                if (pttState == PTT_REQUESTING) {
                    ringClear();
                    pttState = PTT_HOLDING;
                    Serial.println("[PTT] 获得话权,开始讲话");
                } else {
                    // 迟到的授权:退还话权
                    ws.sendTXT("{\"type\":\"ptt_release\"}");
                }
            } else if (strstr((const char *)payload, "\"ptt_deny\"") != nullptr) {
                if (pttState == PTT_REQUESTING) {
                    pttState = PTT_IDLE;
                    Serial.println("[PTT] 他人正在讲话,未获话权");
                }
            } else if (strstr((const char *)payload, "\"ptt_revoke\"") != nullptr) {
                if (pttState == PTT_HOLDING) {
                    pttState = PTT_IDLE;
                    Serial.println("[PTT] 话权被更高优先级抢占");
                }
            }
            break;
        case WStype_BIN:
            ringPush(payload, len);
            break;
        default:
            break;
    }
}

// ---------- LED ----------
static void ledUpdate() {
    if (pttState == PTT_HOLDING) {
        digitalWrite(STATUS_LED_PIN, (millis() / 60) % 2);
        return;
    }
    if (wsOk) {
        digitalWrite(STATUS_LED_PIN, HIGH);
        return;
    }
    uint32_t period = wifiOk ? 500 : 120;
    digitalWrite(STATUS_LED_PIN, (millis() % period) < period / 2);
}

// 配网模式下的 LED 呈现(由 provisioning.h 每秒调用一次)
static uint32_t portalBlinkMs = 0;
static bool portalBlinkState = false;

void provisioningUiTick() {
    if (millis() - portalBlinkMs >= 60) {
        portalBlinkMs = millis();
        portalBlinkState = !portalBlinkState;
        digitalWrite(STATUS_LED_PIN, portalBlinkState);
    }
    static uint32_t lastLog = 0;
    if (millis() - lastLog >= 10000) {
        lastLog = millis();
        Serial.printf("[配网] AP: %s  已连接设备: %d  配置页: http://%s/\n",
                      provisioningApSsid().c_str(), provisioningStations(),
                      WiFi.softAPIP().toString().c_str());
    }
}

// ---------- 主流程 ----------
void setup() {
    Serial.begin(115200);
    pinMode(PTT_BTN_PIN, INPUT_PULLUP);
    pinMode(STATUS_LED_PIN, OUTPUT);
    digitalWrite(STATUS_LED_PIN, LOW);

    // 长按 PTT 上电 3 秒:清除已保存配置(重启后进入配网模式)
    if (digitalRead(PTT_BTN_PIN) == LOW) {
        uint32_t t0 = millis();
        while (digitalRead(PTT_BTN_PIN) == LOW && millis() - t0 < 3000) delay(20);
        if (digitalRead(PTT_BTN_PIN) == LOW) {
            Serial.println("[配网] 检测到开机长按键,清除已保存配置");
            configClear();
        }
    }

    configLoad();
    Serial.printf("[启动] MAC: %s\n", WiFi.macAddress().c_str());
    Serial.printf("[配置] SSID=%s 服务器=%s:%u 群号=%s (来源: %s)\n",
                  cfg.ssid.c_str(), cfg.host.c_str(), cfg.port,
                  cfg.groupCode.length() ? cfg.groupCode.c_str() : "(无)",
                  cfg.provisioned() ? "配网页面" : "编译默认");

    WiFi.persistent(false);
    WiFi.mode(WIFI_STA);
    WiFi.setSleep(false);  // 关闭省电模式,降低音频延迟抖动
    WiFi.begin(cfg.ssid.c_str(), cfg.pass.c_str());

    Serial.println("[WiFi] 连接中(最多 15 秒)…");
    uint32_t t0 = millis();
    while (WiFi.status() != WL_CONNECTED && millis() - t0 < 15000) {
        digitalWrite(STATUS_LED_PIN, (millis() / 120) % 2);
        delay(40);
    }
    if (WiFi.status() != WL_CONNECTED) {
        Serial.println("[WiFi] 连接失败,进入配网模式");
        provisioningStart();
        return;  // loop() 将只运行配网
    }

    Serial.printf("[WiFi] 已连接, IP: %s\n", WiFi.localIP().toString().c_str());
    wifiOk = true;

    micInit();
    spkInit();

    ws.begin(cfg.host.c_str(), cfg.port, SERVER_PATH);
    ws.onEvent(onWsEvent);
    ws.enableHeartbeat(15000, 3000, 2);  // 心跳:空闲时 ping/pong 探测死连接
    Serial.printf("[服务器] %s:%u%s\n", cfg.host.c_str(), cfg.port, SERVER_PATH);
}

void loop() {
    if (provisioningActive()) {
        provisioningLoop();
        return;
    }
    ws.loop();
    ledUpdate();

    // WiFi 看门狗:断开后按退避重连(5s→10s→20s,封顶 30s + 抖动)
    static uint32_t lastWifiTry = 0;
    static uint8_t wifiBackoff = 0;
    if (WiFi.status() == WL_CONNECTED) {
        if (!wifiOk) {
            wifiOk = true;
            wifiBackoff = 0;
            Serial.printf("[WiFi] 已连接, IP: %s\n", WiFi.localIP().toString().c_str());
            lastWsTry = 0;  // 立即尝试连接服务器
        }
    } else {
        wifiOk = false;
        uint32_t wait = 5000UL << (wifiBackoff > 2 ? 2 : wifiBackoff);  // 5/10/20s
        wait += random(0, wait / 4 + 1);                                // 抖动,错开多机
        if (millis() - lastWifiTry > wait) {
            lastWifiTry = millis();
            if (wifiBackoff < 3) wifiBackoff++;
            WiFi.reconnect();
        }
    }

    // WebSocket 看门狗:断开后按退避重连。
    // 固定 5 秒会在服务器重启时让所有设备同步冲击(重连风暴),故加指数退避+抖动。
    static uint8_t wsBackoff = 0;
    if (wifiOk && !wsOk) {
        uint32_t wait = 2000UL << (wsBackoff > 3 ? 3 : wsBackoff);  // 2/4/8/16s
        if (wait > 30000UL) wait = 30000UL;
        wait += random(0, wait / 4 + 1);
        if (millis() - lastWsTry > wait) {
            lastWsTry = millis();
            if (wsBackoff < 4) wsBackoff++;
            ws.disconnect();
            ws.begin(cfg.host.c_str(), cfg.port, SERVER_PATH);
        }
    } else if (wsOk) {
        wsBackoff = 0;  // 连上后清零退避
    }

    // PTT 按键(30ms 消抖)+ 话权状态机
    static bool lastPressed = false;
    static uint32_t lastChange = 0;
    bool pressed = digitalRead(PTT_BTN_PIN) == LOW;
    if (pressed != lastPressed && millis() - lastChange > 30) {
        lastPressed = pressed;
        lastChange = millis();
        if (pressed) {
            if (!wsOk) {
                Serial.println("[PTT] 服务器未连接");
            } else if (pttState == PTT_IDLE) {
                pttState = PTT_REQUESTING;
                pttRequestAt = millis();
                ws.sendTXT("{\"type\":\"ptt_request\"}");
                Serial.println("[PTT] 申请话权…");
            }
        } else {
            if (pttState != PTT_IDLE) {
                ws.sendTXT("{\"type\":\"ptt_release\"}");
                Serial.println("[PTT] 释放话权");
            }
            pttState = PTT_IDLE;
        }
    }

    // 申请超时:松开重按即可重试
    if (pttState == PTT_REQUESTING && millis() - pttRequestAt > PTT_REQUEST_TIMEOUT_MS) {
        pttState = PTT_IDLE;
        Serial.println("[PTT] 话权申请超时");
    }

    if (pttState == PTT_HOLDING) {
        size_t n = micReadFrame();  // -> pcmFrame,n = FRAME_BYTES
        if (wsOk && n > 0) {
#if USE_ADPCM
            size_t m = enc.encode(pcmFrame, adpcmFrame);
            ws.sendBIN(adpcmFrame, m);
#else
            ws.sendBIN((uint8_t *)pcmFrame, n);
#endif
        }
    } else {
        speakerFeed();
        delay(2);
    }
}
