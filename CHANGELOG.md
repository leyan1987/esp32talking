# 改动明细 / Changelog

## v0.1.3-framework (2026-12-30) 框架级性能与资源利用率优化

不新增功能、不改协议、不改音质参数，只针对三端主循环与数据通路的 CPU、内存、GC、SPI/PSRAM I/O 浪费做重构。
所有改动都有离线等价性验证，协议与帧格式完全不变。

### 一、两端固件环形缓冲：缩容 + 位掩码 + 分段 memcpy

| 项 | 改前 | 改后 | 收益 |
|---|---|---|---|
| 经典 ESP32 缓冲 | 64KB 内部 DRAM | **32KB** 内部 DRAM | 直接省 32KB 紧张 DRAM |
| S3 缓冲 | 96KB PSRAM | **32KB** PSRAM | 省 64KB PSRAM，缓冲更贴合缓存 |
| 索引回绕 | 每字节 `% RING_SIZE` | `& RING_MASK`（2 的幂） | Xtensa 无硬件除法，消除下行热路径逐字节取模 |
| 数据拷贝 | 逐字节循环 | 最多两段 `memcpy` | S3 从 PSRAM 逐字节读改为块拷贝 |

- 容量依据：水位上限 25 帧，最坏裸 PCM 为 `25 × (2 + 640) = 16050B < 32768B`，ADPCM 仅 `25 × 166 = 4150B`
- 长度前缀跨尾端回绕用 `ringFrameLenAt()` 单独处理，避免 2 字节头被拆开时读错
- 改动文件：`firmware/src/main.cpp`、`firmware-s3/src/main.cpp`

### 二、三端 ADPCM 编解码：成对半字节展开，消除逐样本除法

- 编解码从 `for (i = 0..320)` + `i % 2` / `i / 2` 改为按字节成对处理两个半字节，每个输出字节只写一次
- **S3 播放路径直接解码到立体声交错缓冲**：新增 `adpcm::decodeStride<STRIDE>()`（单份算法，`STRIDE=1` 单声道、`STRIDE=2` 立体声），`speakerFeed()` 调 `decodeStereo()` 直接写 `playStereo[2i]/[2i+1]`，删除 `playPcm` 中间数组与 320 次倒序双槽复制
- **经典版播放路径**：`adpcm::decode()` 后直接 `i2s_write(playPcm)`，去掉一次 640B `memcpy`
- 改动文件：`firmware/src/adpcm.h`、`firmware-s3/src/adpcm.h`、`firmware-s3/src/main.cpp`、`firmware/src/main.cpp`、`android/.../Adpcm.kt`
- Android 版全程基本类型局部变量，无对象分配、无闭包、零 GC
- **ADPCM 头文件合并**：`firmware/src/adpcm.h` 与 `firmware-s3/src/adpcm.h` 改为逐字节一致的同一份实现（含 `decodeStride<>`），`tools/check_consistency.py` 增加一致性断言
- **移除 `USE_ADPCM` 开关**：ADPCM 固定启用，删除两端 `main.cpp` 与 `config.h(.example)` 中的守卫及裸 PCM 分支（接收端仍只接受 164 字节整帧）

### 三、S3 空闲绘制与安卓播放线程 / 音效

- S3 `uiRenderLevel()` 增加 `lastLevelBarW` 缓存：空闲时电平恒为 0，不再每 100ms 向 SPI 发一次 240×4px 清空；整屏 `uiRender()` 擦除电平条时同步失效缓存
- 安卓 `startPlayer()` 空队列由 `Thread.sleep(5)`（空闲 200 次/秒空转唤醒）改为 `playLock.wait(20)` + `enqueuePlay()` 的 `notifyAll()` 事件驱动，20ms 超时兜底防漏通知
- 安卓不再创建随后立刻 `setEnabled(false)` 的 `AutomaticGainControl` / `AcousticEchoCanceler` 两个 native effect 对象，仅保留真正启用的 `NoiseSuppressor`

### 四、评估后刻意未改的项（收益低于风险）

- **服务端 group→conn 索引**：每 20ms 遍历 `conns.values()` 在常见几十个连接规模下仅数微秒，而索引需在断线/切群/踢人/删群等多处同步维护，一致性风险高于收益，维持现状
- **服务端文本命令 SQLite 写线程化**：WAL 下提交中位数已 0.01ms，且 `sqlite3` 连接共享跨线程需额外串行化，收益有限，维持现状
- **S3 未连服务器时跳过采集**：保留电平反馈，不改行为

### 五、验证

- 新增 `tools/check_framework.py`（6 项）：成对编解码与 `adpcm_reference.py` 逐位一致（104 帧含极端幅度）、`decodeStride<2>` 立体声一致、环形缓冲 3000 次随机 push/pop 与理想 FIFO 顺序一致、跨尾端回绕正确
- `tools/check_consistency.py` 23 项、`tools/check_gain.py`、`server/test_server.py` 20 项全通过
- 安卓 `assembleDebug` 编译通过，6 个改动源文件括号平衡校验通过

---

## v0.1.3 (2026-12-30) 产品化改造（音质、稳定性、UI、保活）

安卓客户端版本升至 `0.1.3` (versionCode 4)。

本轮针对「音质与杂音、开口即丢字、锁屏久后收不到消息」三类实际问题做了三端联动改造。
所有量化数据来自仓库内 `tools/` 下的可复现脚本，按「先修硬 bug、再修架构」的顺序实施。

---

### 一、致命缺陷：ADPCM 帧头从未写入（三端）

三端 `encode()` 都漏写了帧头 4 字节（本帧起始预测样本与步长索引），导致解码端每帧从 `pred=0, idx=0` 重启，误差逐帧累积。

| 实现 | 全段 SNR | 最差帧 SNR |
|---|---|---|
| 修复前 | **0.51 dB** | −8.55 dB |
| 修复后 | **41.71 dB** | 38.75 dB |

- 修改：`firmware/src/adpcm.h`、`firmware-s3/src/adpcm.h`、`android/.../Adpcm.kt`
- 帧长保持 164 字节不变，接收端解析逻辑不变，只是把原本恒为 0 的 4 字节写成真实状态
- `tools/adpcm_reference.py` 逐位复刻三端编解码并量化误差；`tools/check_consistency.py` 用 23 项断言锁定三端实现逐位一致

### 二、音质与采集增益链

- **采集削波**：经典版 `MIC_GAIN_SHIFT` 12（+24dB）时 60.94% 的样本削波，改为 16（0dB）后 0%；S3 版 `CODEC_MIC_GAIN_REG` 0x04（18dB）→ 0x02（6dB）
- **直流阻断**：两端固件加入一阶高通（`y = x - dcPrevIn + dcPrevOut - (dcPrevOut >> 9)`），避免 DC 偏置挤占 ADPCM 动态范围
- **安卓限幅重构**：整帧限幅改为逐样本限幅 + 快攻慢放包络 + 兜底硬钳位，消除 50Hz 喘息与帧边界拉链噪声；RMS 低于门限时不抬增益，避免放大底噪
- 量化脚本：`tools/check_gain.py`（诚实记录：限幅重构相对老实现属边际改进，真正的音质收益来自采集端削波修复）

### 三、S3 全双工与开口丢字

- `micSlot` 每次进入采集都重置为 −1，导致每按一次 PTT 重探测 16 帧（320ms）；改为开机 `micProbeOnce()` 只探测一次
- I2S 采播来回 `uninstall/install` 改为全双工常驻 `i2sInstallDuplex()`，PTT 切换只剩 `ringClear()` + `codecDacMute()` + `enc.reset()`（约 1ms）
- 修复全双工改造自身引入的回归：RX DMA 常驻后空闲期无人读取，8KB 环 = 128ms 陈旧样本；新增 `micFlushRx()` 在切到 `PTT_HOLDING` 时用 `timeout=0` 抽干并重置直流阻断
- 开销核算：新增直流阻断 8µs @240MHz（占 20ms 预算 0.04%），S3 净增 8KB DMA，带宽不变（8KB/s，帧长 164B）

### 四、缓冲水位与重连退避（三端）

- 播放端 3 帧（60ms）预填充 + 25 帧（500ms）超水位丢最旧帧；安卓 `MAX_QUEUE_FRAMES` 从 150（3 秒）降到 25
- WiFi 5→10→20s、WS 2→4→8→16→30s 封顶，均叠加随机抖动，取代固定 5 秒重连

### 五、服务端并发与存储安全

- `relay_audio()` 串行扇出改为 `asyncio.gather` 并行；慢客户端积压时直接丢新帧（`send_lock.locked()` 判断，不用 `wait_for` 取消，避免截断 WebSocket 帧破坏流）
- 管理台密码明文入库改为 PBKDF2-SHA256（随机盐 + 20 万轮），启动时自动迁移旧库明文并删除；改密后清空所有已签发令牌；登录计算走 `asyncio.to_thread`，不阻塞事件循环
- SQLite 开 WAL + `synchronous=NORMAL`，实测单次提交中位数 3.09ms → 0.01ms；`.gitignore` 补 `-wal`/`-shm`
- `tools/check_fanout.py` 验证：慢端落后 10×（200ms/帧）时同组快端仍 150/150 收帧，抖动 σ 0.6ms
- `server/test_server.py` 扩展至 19 项，全部通过

### 六、UI 反馈（安卓 + S3，实用为主）

- 安卓：麦克风实时电平条（每 100ms 上报）、PTT 三态配色与按下态、连接状态着色（绿/橙/红）
- S3：解析服务器 `ptt_status` 广播（用 `holder_id` 排除自己），状态栏右上角 `RX ...` 对端讲话徽标（ASCII 字体，中文昵称回退 `RX TALK`）、底部 4px 采集电平条（100ms 局部重绘，不触发整屏刷新）、PTT 新增 `OTHERS TALKING` 灰态与按下白框反馈
- S3 峰值绝对值改用 `int32_t`，避免 −32768 取负溢出

### 七、安卓锁屏保活（本次重点）

**根因**：`onLinkDown()` 一发生短暂断线就释放 CPU/WiFi 锁并停掉前台服务，而重连交给 `ui.postDelayed` 等 1~30 秒；屏幕关闭后 CPU 休眠，普通 Handler 定时不会唤醒设备，导致永久停在「重连中」直到亮屏打开 App。

| 问题 | 修复 |
|---|---|
| 断线即放锁/停前台 | 断线期间持续持有前台服务 + `PARTIAL_WAKE_LOCK` + `WIFI_MODE_FULL_HIGH_PERF`，仅主动退出/断开/销毁时释放 |
| Handler 定时不唤醒 | `AlarmManager.setExactAndAllowWhileIdle` + `ACTION_RECONNECT`，锁屏/Doze/进程被杀也能拉起 |
| 旧 socket 迟到回调误杀新连接 | `onFailure`/`onClosed` 加 `if (ws !== webSocket) return` |
| 网络恢复慢 | 动态注册 `CONNECTIVITY_ACTION`：断网立刻拆旧 socket，联网重置退避立即重连（只判 `NET_CAPABILITY_INTERNET`，不判 `VALIDATED`，适配无外网局域网） |
| 后台消息无感知 | 独立 `CHANNEL_CHAT` 通知；界面未打开时收到消息或重连补发的离线历史弹通知，Activity 绑定时清除 |

---

## 验证状态与已知边界

- 已验证：`tools/check_consistency.py` 23 项、`tools/check_gain.py`、`tools/check_fanout.py`、`server/test_server.py` 19 项、安卓保活 14 项静态不变量、源文件括号/XML/语法检查
- **未做真机验证**：全部量化与保活结论来自离线脚本与静态审查，尚未在真实 ESP32/手机/30 分钟锁屏场景下实测
- **未做**：端到端加密（WSS/TLS + 设备接入令牌），改动面较大，留待单独一轮
- 系统限制：Android 15+ 对 `dataSync` 前台服务有 24 小时累计时长限制；无 FCM 推送时，极端长时锁屏下 `AlarmManager` 只能缓解，无法完全替代推送
