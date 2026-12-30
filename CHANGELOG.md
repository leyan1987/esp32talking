# 改动明细 / Changelog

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
