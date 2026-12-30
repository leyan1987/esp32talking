package com.esp32talking.app

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.AutomaticGainControl
import android.media.audiofx.NoiseSuppressor
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.wifi.WifiManager
import android.os.Binder
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.util.Log
import android.widget.Toast
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.json.JSONObject
import java.util.UUID
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/**
 * 恢复码文件持久化:写入公共 Downloads(MediaStore),
 * 卸载重装后仍可读取,启动时自动找回设备身份。
 * Android 10+ 无需任何权限;更老系统静默跳过(退回恢复码手动输入)。
 */
private object RecoveryStore {
    private const val FILE_NAME = "esp32talking_device_code.txt"

    fun load(ctx: android.content.Context): String? = try {
        if (android.os.Build.VERSION.SDK_INT >= 29) {
            val resolver = ctx.contentResolver
            val uri = android.provider.MediaStore.Downloads.EXTERNAL_CONTENT_URI
            resolver.query(
                uri, arrayOf(android.provider.MediaStore.MediaColumns._ID),
                "${android.provider.MediaStore.MediaColumns.DISPLAY_NAME}=?",
                arrayOf(FILE_NAME), null
            )?.use { c ->
                if (c.moveToFirst()) {
                    val fileUri = android.content.ContentUris.withAppendedId(uri, c.getLong(0))
                    resolver.openInputStream(fileUri)?.use {
                        it.readBytes().decodeToString().trim()
                    }
                } else null
            }
        } else null
    } catch (_: Exception) {
        null
    }

    fun save(ctx: android.content.Context, code: String) {
        try {
            if (android.os.Build.VERSION.SDK_INT >= 29) {
                val resolver = ctx.contentResolver
                val uri = android.provider.MediaStore.Downloads.EXTERNAL_CONTENT_URI
                resolver.delete(
                    uri,
                    "${android.provider.MediaStore.MediaColumns.DISPLAY_NAME}=?",
                    arrayOf(FILE_NAME)
                )
                val values = android.content.ContentValues().apply {
                    put(android.provider.MediaStore.MediaColumns.DISPLAY_NAME, FILE_NAME)
                    put(android.provider.MediaStore.MediaColumns.MIME_TYPE, "text/plain")
                    put(android.provider.MediaStore.MediaColumns.RELATIVE_PATH, "Download/")
                }
                resolver.insert(uri, values)?.let { fileUri ->
                    resolver.openOutputStream(fileUri)?.use { it.write(code.toByteArray()) }
                }
            }
        } catch (_: Exception) {
        }
    }
}

/**
 * 对讲机前台服务:持有 WebSocket 长连接与音频线程。
 *
 * 灭屏后安卓会休眠 CPU/WiFi 并冻结后台应用导致掉线,因此:
 * - 以前台服务(常驻通知)运行,划掉 App 也不被杀
 * - 连接期间持有 PARTIAL_WAKE_LOCK + WifiLock,阻止 CPU/WiFi 休眠
 * - START_STICKY:进程被杀后系统会尝试拉起
 */
class TalkService : Service() {

    companion object {
        private const val TAG = "esp32talking"
        private const val CHANNEL_ID = "esp32talking"
        private const val CHANNEL_CHAT = "esp32talking_chat"
        private const val NOTIF_ID = 1
        private const val NOTIF_ID_CHAT = 2
        private const val PREFS = "cfg"
        private const val KEY_SERVER = "server"
        private const val KEY_RECOVERY = "recovery_code"
        private const val SAMPLE_RATE = 16000
        private const val FRAME_SAMPLES = 320          // 20ms
        private const val FRAME_BYTES = FRAME_SAMPLES * 2
        // 播放水位:3 帧(60ms)预填充吸收抖动;超过 25 帧(500ms)丢最旧压延迟。
        // 原来的 150 帧(3 秒)等于允许延迟一直累积,是"越说越延迟"的根源。
        private const val PRE_FILL_FRAMES = 3
        private const val MAX_QUEUE_FRAMES = 25
        // 软件播放增益档位(不同 ROM 外放差异大,靠放大 PCM 兜底)
        private val GAIN_STEPS = floatArrayOf(1f, 2f, 3f, 4f)
        private const val KEY_GAIN = "gain_idx"
        // 接收端自动响度:把语音拉到目标 RMS,抵消发送端波动/AGC 造成
        // 的"前几句正常、后来越来越小"
        private const val TARGET_RMS = 1500f      // 约 -27dBFS
        private const val RMS_FLOOR = 400f        // 低于此视为静音,不调整
        private const val AUTO_GAIN_MIN = 0.5f
        private const val AUTO_GAIN_MAX = 4f
        private const val LIMIT_CEILING = 31000f  // 峰值限制器天花板(约 -0.5dBFS)
        const val ACTION_CONNECT = "com.esp32talking.app.CONNECT"
        const val ACTION_RECONNECT = "com.esp32talking.app.RECONNECT"
        const val EXTRA_URL = "url"
    }

    interface Listener {
        fun onStatus(status: String)
        fun onDeviceInfo(name: String)
        fun onGroups(groups: List<GroupInfo>, activeGroupId: Int?)
        fun onCreated(groupId: Int, name: String)
        fun onError(message: String)
        fun onRejected(reason: String)
        fun onTalkingChanged(talking: Boolean)

        /** 当前群组话权变化:holderName 为 null 表示空闲 */
        fun onFloorChanged(holderName: String?)

        /** list_members 查询结果 */
        fun onMembers(groupId: Int, members: List<MemberInfo>)

        /** 收到一条文字消息 */
        fun onChat(fromName: String, text: String, ts: String)

        /** 群文字消息历史(welcome/切群补发),旧→新 */
        fun onChatHistory(groupId: Int, messages: List<ChatMsg>)

        /**
         * 采集端实时电平(0.0~1.0),约每 100ms 回调一次,仅在讲话期间。
         *
         * 用途:让用户看得见"我的声音到底有没有被采集到"。半双工对讲最容易
         * 出的问题就是按住说话了、但麦克风没录到(权限被拒/被别的应用占用/
         * 静音键误触),此前界面完全没有反馈,用户只能靠对端说"听不到"。
         * 默认空实现,避免已有的监听者被迫改动。
         */
        fun onMicLevel(level: Float) {}
    }

    inner class LocalBinder : Binder() {
        fun service(): TalkService = this@TalkService
    }

    private val binder = LocalBinder()
    private val ui = Handler(Looper.getMainLooper())
    private val listeners = CopyOnWriteArrayList<Listener>()

    private val http = OkHttpClient.Builder()
        .pingInterval(15, TimeUnit.SECONDS)
        .connectTimeout(5, TimeUnit.SECONDS)
        .build()

    private var ws: WebSocket? = null
    private var serverUrl: String? = null
    private var userClosed = false
    private var reconnectAttempt = 0     // 连续重连次数,用于指数退避
    private var netReceiverRegistered = false
    private var statusText = "未连接"
    private var foreground = false

    private val groups = mutableListOf<GroupInfo>()
    private var activeGroupId: Int? = null
    private var myDeviceName: String? = null

    // ---- 采集 ----
    private val talking = AtomicBoolean(false)
    private var record: AudioRecord? = null
    private var recordThread: Thread? = null
    private val encState = IntArray(2)             // ADPCM 跨帧状态

    // 音效对象必须持有引用,否则被 GC 回收后设置会失效
    private var noiseSuppressor: NoiseSuppressor? = null
    private var agcEffect: AutomaticGainControl? = null
    private var aecEffect: AcousticEchoCanceler? = null

    // ---- 话权(M3):按键先申请,授权后才开始采集 ----
    @Volatile private var pendingTalk = false
    private var grantTimeout: Runnable? = null

    // ---- 播放 ----
    private var track: AudioTrack? = null
    private var playerThread: Thread? = null
    private val playQueue = ArrayDeque<ByteArray>()
    private val playLock = Object()
    private var playStarted = false
    private var framesDropped = 0
    private var gainIdx = 0
    private var autoGain = 1f
    // 限幅器释放包络与上一帧末尾增益:都用于避免逐帧跳变造成的喘息/拉链噪声
    private var limiterEnv = 1f
    private var lastGain = 1f

    // ---- 保活锁 ----
    private var wakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null

    // ---------------- 生命周期 ----------------

    override fun onCreate() {
        super.onCreate()
        val nm = getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(
            NotificationChannel(CHANNEL_ID, "对讲机连接", NotificationManager.IMPORTANCE_LOW)
        )
        // 后台文字消息用独立通道(不覆盖常驻连接通知),锁屏也能看到
        nm.createNotificationChannel(
            NotificationChannel(CHANNEL_CHAT, "群消息", NotificationManager.IMPORTANCE_DEFAULT)
        )
        gainIdx = getSharedPreferences(PREFS, MODE_PRIVATE).getInt(KEY_GAIN, 0)
            .coerceIn(0, GAIN_STEPS.size - 1)
        startPlayer()

        // 网络状态监听:锁屏后 WiFi 休眠/重关联、路由器重启时立刻接管,
        // 不必等 15 秒心跳超时 + 指数退避结束。动态注册(7.0+ 静态注册无效)。
        @Suppress("DEPRECATION")
        registerReceiver(netReceiver, IntentFilter(ConnectivityManager.CONNECTIVITY_ACTION))
        netReceiverRegistered = true

        // 自愈:进程被系统杀掉后重启(或服务重建)时,凭保存的地址自动重连
        val saved = getSharedPreferences(PREFS, MODE_PRIVATE).getString(KEY_SERVER, null)
        if (saved != null && ws == null) {
            try {
                connect(saved)
            } catch (e: Exception) {
                Log.w(TAG, "auto connect failed", e)
            }
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_CONNECT -> intent.getStringExtra(EXTRA_URL)?.let { connect(it) }
            // AlarmManager 唤醒的定时重连:即使进程刚被杀、Handler 已被冻结也能拉起
            ACTION_RECONNECT -> {
                cancelReconnectAlarm()
                if (!userClosed) serverUrl?.let { connect(it) }
            }
        }
        return START_STICKY
    }

    override fun onBind(intent: Intent?): IBinder = binder

    /** 用户主动退出:取消重连定时器、彻底断开、停掉前台服务与通知 */
    fun exitApp() {
        userClosed = true
        cancelReconnectAlarm()
        stopTalkingInternal()
        ws?.close(1000, "bye")
        ws = null
        releaseLocks()
        stopForegroundAndNotification()
        stopSelf()
    }

    /** 用户从最近任务划掉 App:魅族等激进 ROM 会连前台服务一起杀,1 秒后自杀重启自愈 */
    override fun onTaskRemoved(rootIntent: Intent?) {
        super.onTaskRemoved(rootIntent)
        if (userClosed) return  // 用户主动退出则不重启
        val restart = Intent(applicationContext, TalkService::class.java)
        val pi = android.app.PendingIntent.getService(
            applicationContext, 1, restart,
            android.app.PendingIntent.FLAG_ONE_SHOT or android.app.PendingIntent.FLAG_IMMUTABLE
        )
        val am = getSystemService(ALARM_SERVICE) as android.app.AlarmManager
        am.setExactAndAllowWhileIdle(
            android.app.AlarmManager.ELAPSED_REALTIME_WAKEUP,
            android.os.SystemClock.elapsedRealtime() + 1000, pi
        )
    }

    override fun onDestroy() {
        super.onDestroy()
        userClosed = true
        cancelReconnectAlarm()
        if (netReceiverRegistered) {
            unregisterReceiver(netReceiver)
            netReceiverRegistered = false
        }
        stopTalkingInternal()
        ws?.close(1000, "bye")
        ws = null
        playerThread?.interrupt()
        track?.release()
        releaseLocks()
    }

    // ---------------- 对 UI 的接口 ----------------

    fun addListener(l: Listener) {
        listeners.add(l)
        clearChatNotification()
        // 绑定后立即同步当前状态(例如从划掉的界面重新打开)
        ui.post {
            l.onStatus(statusText)
            l.onDeviceInfo(myDeviceName ?: "")
            l.onGroups(groups.toList(), activeGroupId)
            l.onTalkingChanged(talking.get())
            // 界面重建时消息区是空的:向服务器按需拉取当前群组历史
            val gid = activeGroupId
            if (ws != null && gid != null) {
                ws?.send(
                    JSONObject().put("type", "chat_history").put("group_id", gid).toString()
                )
            }
        }
    }

    fun removeListener(l: Listener) {
        listeners.remove(l)
    }

    fun isConnected(): Boolean = ws != null

    fun currentUrl(): String? = serverUrl

    /** 当前恢复码(来自服务器下发或用户手动恢复) */
    fun currentRecovery(): String =
        getSharedPreferences(PREFS, MODE_PRIVATE).getString(KEY_RECOVERY, "") ?: ""

    /**
     * 用旧恢复码恢复身份:保存后断开并以新身份重连,
     * 服务器凭恢复码找回原设备,welcome 自动下发历史群组。
     */
    fun restoreWithCode(code: String) {
        getSharedPreferences(PREFS, MODE_PRIVATE).edit().putString(KEY_RECOVERY, code).apply()
        Thread { RecoveryStore.save(this@TalkService, code) }.start()
        val url = serverUrl
        disconnect()
        if (url != null) {
            ui.post { connect(url) }
        }
    }

    fun disconnect() {
        userClosed = true
        cancelReconnectAlarm()
        stopTalkingInternal()
        ws?.close(1000, "bye")
        ws = null
        releaseLocks()
        stopForegroundAndNotification()
        updateGroups(emptyList(), null)
        setStatus("未连接")
    }

    fun selectGroup(groupId: Int) {
        ws?.send("{\"type\":\"select_group\",\"group_id\":$groupId}")
    }

    fun requestGroups() {
        ws?.send("{\"type\":\"list_groups\"}")
    }

    fun createGroup(name: String) {
        if (ws == null) {
            notifyError("请先连接服务器")
            return
        }
        ws?.send(JSONObject().put("type", "create_group").put("name", name).toString())
    }

    fun joinGroup(code: String) {
        if (ws == null) {
            notifyError("请先连接服务器")
            return
        }
        ws?.send(JSONObject().put("type", "join_group").put("code", code).toString())
    }

    /** 修改自己的昵称(设备显示名),成功后服务器回 device_info */
    fun setName(name: String) {
        if (ws == null) {
            notifyError("请先连接服务器")
            return
        }
        ws?.send(JSONObject().put("type", "set_name").put("name", name).toString())
    }

    /** 修改自己所在群组的名称(走 WS,REST 已加管理台鉴权) */
    fun renameGroup(groupId: Int, newName: String) {
        if (ws == null) {
            notifyError("请先连接服务器")
            return
        }
        ws?.send(
            JSONObject()
                .put("type", "rename_group")
                .put("group_id", groupId)
                .put("name", newName)
                .toString()
        )
    }

    /** 查询某群组成员在线状态,结果经 onMembers 回调 */
    fun requestMembers(groupId: Int) {
        if (ws == null) return
        ws?.send(JSONObject().put("type", "list_members").put("group_id", groupId).toString())
    }

    /** 发送文字消息到当前群组 */
    fun sendChat(text: String) {
        if (ws == null) {
            notifyError("请先连接服务器")
            return
        }
        if (activeGroupId == null) {
            notifyError("未加入任何群组")
            return
        }
        ws?.send(JSONObject().put("type", "chat").put("text", text).toString())
    }

    // ---------------- 连接 ----------------

    private fun connect(url: String) {
        if (ws != null) return
        serverUrl = url
        userClosed = false
        startForegroundNow()
        acquireLocks()
        setStatus("连接中…")

        val request = Request.Builder().url(url).build()
        ws = http.newWebSocket(request, object : WebSocketListener() {
        override fun onOpen(webSocket: WebSocket, response: okhttp3.Response) {
            val id = deviceId()
            val hello = JSONObject()
                .put("type", "hello")
                .put("id", id)
                .put("kind", "android")
                .put("proto", 1)
            // 恢复码:优先本地缓存,其次 Downloads 文件(卸载重装后仍存在)
            val prefs = getSharedPreferences(PREFS, MODE_PRIVATE)
            var rec = prefs.getString(KEY_RECOVERY, null)
            if (rec.isNullOrEmpty() || !rec.matches(Regex("\\d{10}"))) {
                rec = RecoveryStore.load(this@TalkService)
                if (rec != null && rec.matches(Regex("\\d{10}"))) {
                    prefs.edit().putString(KEY_RECOVERY, rec).apply()
                } else {
                    rec = null
                }
            }
            rec?.let { hello.put("recovery", it) }
            webSocket.send(hello.toString())
            reconnectAttempt = 0
            cancelReconnectAlarm()
            setStatus("已连接: $url")
        }

            override fun onMessage(webSocket: WebSocket, bytes: ByteString) {
                enqueuePlay(bytes.toByteArray())
            }

            override fun onMessage(webSocket: WebSocket, text: String) {
                handleServerText(text)
            }

                override fun onFailure(webSocket: WebSocket, t: Throwable, response: okhttp3.Response?) {
                // 忽略已作废旧连接的迟到回调,否则它会把新连接一起拆掉
                if (ws !== webSocket) return
                Log.w(TAG, "连接失败", t)
                onLinkDown("连接失败: ${t.message}")
            }

            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
                if (ws !== webSocket) return
                onLinkDown("已断开")
            }
        })
    }

    /**
     * 连接中断(含短暂 WiFi 抖动、服务器重启)。
     *
     * 关键:这里**不能**释放前台服务与 CPU/WiFi 锁。原先一断线就停前台、放锁,
     * 再用 ui.postDelayed 等 1~30 秒重连;屏幕关闭后 CPU 立即休眠,Handler
     * 定时不会唤醒设备,结果是"灭屏久了就永久离线,亮屏打开 App 才恢复"。
     * 现在断线期间继续保持前台 + 锁,并用 AlarmManager(WAKEUP)定时重连,
     * 即使进程被杀也能拉起。
     */
    private fun onLinkDown(msg: String) {
        val old = ws
        ws = null
        stopTalkingInternal()
        old?.close(1000, "link down")
        ui.post {
            updateGroups(emptyList(), null)
            if (!userClosed) {
                // 指数退避 + 随机抖动:避免服务器重启后的重连风暴。
                // 1s→2s→4s→8s… 封顶 30s,叠加 0~30% 抖动错开。
                val base = (1000L shl reconnectAttempt.coerceAtMost(5)).coerceAtMost(30000L)
                val jitter = (base * 0.3 * Math.random()).toLong()
                val delay = base + jitter
                setStatus("$msg,${delay / 1000} 秒后重连")
                scheduleReconnect(delay)
                if (reconnectAttempt < 6) reconnectAttempt++
            } else {
                setStatus("未连接")
            }
        }
    }

    /** AlarmManager 唤醒式定时重连:Doze/锁屏/进程被杀后仍能触发 */
    private fun scheduleReconnect(delay: Long) {
        cancelReconnectAlarm()
        val pi = PendingIntent.getService(
            this, 2,
            Intent(this, TalkService::class.java).setAction(ACTION_RECONNECT),
            PendingIntent.FLAG_ONE_SHOT or PendingIntent.FLAG_IMMUTABLE
        )
        val am = getSystemService(ALARM_SERVICE) as android.app.AlarmManager
        am.setExactAndAllowWhileIdle(
            android.app.AlarmManager.ELAPSED_REALTIME_WAKEUP,
            android.os.SystemClock.elapsedRealtime() + delay,
            pi
        )
    }

    /** 幂等取消:不用内存标志,进程重启后仍能清掉遗留的闹钟 */
    private fun cancelReconnectAlarm() {
        val pi = PendingIntent.getService(
            this, 2,
            Intent(this, TalkService::class.java).setAction(ACTION_RECONNECT),
            PendingIntent.FLAG_ONE_SHOT or PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_NO_CREATE
        ) ?: return
        val am = getSystemService(ALARM_SERVICE) as android.app.AlarmManager
        am.cancel(pi)
    }

    /** 网络恢复时立即重连,不等指数退避剩余时间;网络丢失时立刻拆旧 socket */
    private val netReceiver = object : BroadcastReceiver() {
        override fun onReceive(context: Context, intent: Intent) {
            if (userClosed) return
            val cm = getSystemService(ConnectivityManager::class.java) ?: return
            val net = cm.activeNetwork
            // 只判 INTERNET,不判 VALIDATED:局域网服务器在无外网时 VALIDATED 仍为 false
            val caps = if (net != null) cm.getNetworkCapabilities(net) else null
            val online = caps?.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET) == true
            Log.d(TAG, "network changed: online=$online, wsAlive=${ws != null}")
            if (!online) {
                if (ws != null) onLinkDown("网络断开")
            } else if (ws == null) {
                reconnectAttempt = 0
                cancelReconnectAlarm()
                serverUrl?.let { connect(it) }
            }
        }
    }

    private fun handleServerText(text: String) {
        val obj = runCatching { JSONObject(text) }.getOrNull() ?: return
        when (obj.optString("type")) {
            "welcome", "groups" -> {
                obj.optJSONObject("device")?.optString("name")?.let {
                    if (it.isNotEmpty()) myDeviceName = it
                }
                // 保存服务器下发的恢复码(权威值):本地缓存 + Downloads 文件
                obj.optJSONObject("device")?.optString("recovery_code")
                    ?.takeIf { it.matches(Regex("\\d{10}")) }
                    ?.let { code ->
                        val prefs = getSharedPreferences(PREFS, MODE_PRIVATE)
                        if (prefs.getString(KEY_RECOVERY, null) != code) {
                            prefs.edit().putString(KEY_RECOVERY, code).apply()
                        }
                        RecoveryStore.save(this@TalkService, code)
                    }
                val arr = obj.optJSONArray("groups") ?: return
                val list = mutableListOf<GroupInfo>()
                for (i in 0 until arr.length()) {
                    val g = arr.getJSONObject(i)
                    list.add(GroupInfo(g.getInt("id"), g.getString("name")))
                }
                val active =
                    if (obj.has("active_group_id") && !obj.isNull("active_group_id"))
                        obj.getInt("active_group_id") else null
                val nameSnapshot = myDeviceName
                ui.post {
                    if (nameSnapshot != null) listeners.forEach { it.onDeviceInfo(nameSnapshot) }
                    updateGroups(list, active)
                }
            }
            "device_info" -> {
                myDeviceName = obj.optString("name", "")
                val nameSnapshot = myDeviceName
                ui.post { listeners.forEach { it.onDeviceInfo(nameSnapshot ?: "") } }
            }
            "created" -> {
                val gid = obj.optInt("group_id")
                val name = obj.optString("name", "")
                listeners.forEach { it.onCreated(gid, name) }
            }
            "error" -> {
                listeners.forEach { it.onError(obj.optString("message", "操作失败")) }
            }
            "rejected" -> {
                listeners.forEach { it.onRejected(obj.optString("reason", "被拒绝")) }
            }
            "ptt_grant" -> ui.post {
                if (pendingTalk) {
                    cancelPendingTalk()
                    beginRecording()
                } else {
                    // 迟到的授权:退还话权
                    ws?.send("{\"type\":\"ptt_release\"}")
                }
            }
            "ptt_deny" -> {
                cancelPendingTalk()
                val holder = obj.optString("holder_name", "他人")
                listeners.forEach { it.onError("「$holder」正在讲话,请稍后再试") }
            }
            "ptt_revoke" -> ui.post {
                if (talking.get()) {
                    stopRecording()
                    listeners.forEach { it.onError("话权被更高优先级抢占") }
                }
            }
            "ptt_status" -> {
                val held = obj.optBoolean("held", false)
                val holder = if (held) obj.optString("holder_name", "") else null
                listeners.forEach { it.onFloorChanged(holder) }
            }
            "members" -> {
                val gid = obj.optInt("group_id")
                val arr = obj.optJSONArray("members")
                val list = mutableListOf<MemberInfo>()
                for (i in 0 until (arr?.length() ?: 0)) {
                    val m = arr!!.getJSONObject(i)
                    list.add(
                        MemberInfo(
                            m.getString("id"), m.getString("name"),
                            m.optBoolean("online", false)
                        )
                    )
                }
                listeners.forEach { it.onMembers(gid, list) }
            }
            "chat" -> {
                val from = obj.optString("from_name", "")
                val msgText = obj.optString("text", "")
                val ts = obj.optString("ts", "")
                if (listeners.isEmpty()) notifyChat("esp32talking 群消息", "$from: $msgText")
                listeners.forEach { it.onChat(from, msgText, ts) }
            }
            "chat_history" -> {
                val gid = obj.optInt("group_id")
                val arr = obj.optJSONArray("messages")
                val list = mutableListOf<ChatMsg>()
                for (i in 0 until (arr?.length() ?: 0)) {
                    val m = arr!!.getJSONObject(i)
                    list.add(
                        ChatMsg(
                            m.optString("from_name", ""),
                            m.optString("text", ""),
                            m.optString("ts", "")
                        )
                    )
                }
                // 重连后补发离线消息:界面没打开时用一条汇总通知告诉用户
                if (listeners.isEmpty() && list.isNotEmpty()) {
                    val last = list.last()
                    notifyChat(
                        "esp32talking 群消息",
                        "${list.size} 条离线消息 · ${last.fromName}: ${last.text}"
                    )
                }
                listeners.forEach { it.onChatHistory(gid, list) }
            }
        }
    }

    // ---------------- 群组状态 ----------------

    private fun updateGroups(list: List<GroupInfo>, active: Int?) {
        groups.clear()
        groups.addAll(list)
        activeGroupId = active ?: list.firstOrNull()?.id
        val snapshot = list.toList()
        listeners.forEach { it.onGroups(snapshot, activeGroupId) }
        updateNotification()
    }

    // ---------------- PTT 话权 ----------------

    /** PTT 按下:先向服务器申请话权,授权后自动开始采集 */
    fun startTalk() {
        if (talking.get() || pendingTalk) return
        if (ws == null) {
            ui.post { toast("请先连接服务器") }
            return
        }
        if (activeGroupId == null) {
            ui.post { toast("未加入任何群组,请先新建或加入群组") }
            return
        }
        pendingTalk = true
        ws?.send("{\"type\":\"ptt_request\"}")
        grantTimeout = Runnable {
            if (pendingTalk && !talking.get()) {
                cancelPendingTalk()
                notifyError("话权申请超时,请松开重试")
                ws?.send("{\"type\":\"ptt_release\"}")
            }
        }.also { ui.postDelayed(it, 2500) }
    }

    private fun beginRecording() {
        // 半双工:开始讲话时丢弃待播放内容,并重置预填充状态,
        // 否则松开后 resume 会直接从旧的"已开播"状态继续,第一帧依旧断续
        synchronized(playLock) {
            playQueue.clear()
            playStarted = false
            lastGain = 1f
        }
        talking.set(true)
        listeners.forEach { it.onTalkingChanged(true) }

        val minBuf = AudioRecord.getMinBufferSize(
            SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT
        )
        // 用原始 MIC 源:VOICE_COMMUNICATION 自带 AGC 自动增益,
        // 会把说得久/说得响的后续句子自动压小(实测"前几句正常,后来越来越小")
        val rec = AudioRecord(
            MediaRecorder.AudioSource.MIC,
            SAMPLE_RATE,
            AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT,
            maxOf(minBuf, FRAME_BYTES * 4)
        )
        // 音效:噪声抑制开启(去稳态底噪);AGC/回声消除保持关闭——
        // 半双工不需要回声消除,AGC 会把说得久的句子自动压小(实测问题)。
        // 音效对象存到字段防止被 GC 回收导致设置失效。
        noiseSuppressor = try {
            if (NoiseSuppressor.isAvailable())
                NoiseSuppressor.create(rec.audioSessionId).apply { setEnabled(true) }
            else null
        } catch (_: Exception) {
            null
        }
        agcEffect = try {
            if (AutomaticGainControl.isAvailable())
                AutomaticGainControl.create(rec.audioSessionId).apply { setEnabled(false) }
            else null
        } catch (_: Exception) {
            null
        }
        aecEffect = try {
            if (AcousticEchoCanceler.isAvailable())
                AcousticEchoCanceler.create(rec.audioSessionId).apply { setEnabled(false) }
            else null
        } catch (_: Exception) {
            null
        }
        record = rec
        rec.startRecording()

        recordThread = Thread {
            val shortBuf = ShortArray(FRAME_SAMPLES)
            val pcmBytes = ByteArray(FRAME_BYTES)
            val adpcmOut = ByteArray(Adpcm.ADPCM_BYTES)
            // 电平上报节流:50 帧/秒全报会让 UI 线程反复重绘,每 5 帧(~100ms)报一次就够
            var levelTick = 0
            var peak = 0
            while (talking.get()) {
                val n = rec.read(shortBuf, 0, FRAME_SAMPLES)
                if (n <= 0) continue
                // 统计本帧峰值(绝对值),用于 UI 电平条
                for (i in 0 until n) {
                    val v = shortBuf[i].toInt()
                    val a = if (v < 0) -v else v
                    if (a > peak) peak = a
                }
                if (++levelTick >= 5) {
                    val lv = (peak / 32768f).coerceIn(0f, 1f)
                    listeners.forEach { it.onMicLevel(lv) }
                    levelTick = 0
                    peak = 0
                }
                if (n == FRAME_SAMPLES) {
                    // M3:IMA ADPCM 压缩后上行(164 字节),服务器原样转发
                    Adpcm.encode(shortBuf, encState, adpcmOut)
                    ws?.send(adpcmOut.toByteString())
                } else {
                    // 采样数不足一帧(罕见):按 PCM 兜底发送
                    var j = 0
                    for (i in 0 until n) {
                        val v = shortBuf[i]
                        pcmBytes[j++] = (v.toInt() and 0xFF).toByte()
                        pcmBytes[j++] = ((v.toInt() shr 8) and 0xFF).toByte()
                    }
                    ws?.send(pcmBytes.toByteString(0, n * 2))
                }
            }
            try {
                rec.stop()
                rec.release()
            } catch (_: IllegalStateException) {
            }
        }.also { it.start() }
    }

    fun stopTalk() {
        cancelPendingTalk()
        if (talking.get()) stopRecording()
        // 无论是否真正持有话权,统一发释放(服务器无匹配时忽略)
        ws?.send("{\"type\":\"ptt_release\"}")
    }

    private fun cancelPendingTalk() {
        pendingTalk = false
        grantTimeout?.let { ui.removeCallbacks(it) }
        grantTimeout = null
    }

    private fun stopRecording() {
        talking.set(false)
        listeners.forEach { it.onTalkingChanged(false) }
        recordThread?.join(500)
        recordThread = null
        record = null
        try { noiseSuppressor?.release() } catch (_: Exception) {}
        try { agcEffect?.release() } catch (_: Exception) {}
        try { aecEffect?.release() } catch (_: Exception) {}
        noiseSuppressor = null
        agcEffect = null
        aecEffect = null
    }

    private fun stopTalkingInternal() {
        cancelPendingTalk()
        if (talking.get()) stopRecording()
    }

    // ---------------- 播放 ----------------

    /** 切换软件增益档位(1x→2x→3x→4x→1x),返回新档位下标 */
    fun cycleGain(): Int {
        gainIdx = (gainIdx + 1) % GAIN_STEPS.size
        getSharedPreferences(PREFS, MODE_PRIVATE).edit().putInt(KEY_GAIN, gainIdx).apply()
        return gainIdx
    }

    fun gainIndex(): Int = gainIdx

    fun gainLabel(): String = "音量x${GAIN_STEPS[gainIdx].toInt()}"

    /**
     * 接收端自动响度 + 手动增益 + 逐样本平滑限幅。
     *
     * 老实现的问题(听感上就是"声音一抽一抽的"):
     *  1) 限幅器按整帧生效——遇到爆破音就把整帧增益压到很低,下一帧又弹回,
     *     形成 50Hz 的喘息(pumping),而且尖峰所在的那一帧整帧变哑;
     *  2) 整帧统一乘一个增益,相邻帧差多少就跳多少,产生拉链噪声。
     *
     * 现在:
     *  - 限幅按"每个样本"计算允许增益,只压住尖峰本身,不牵连整帧;
     *  - 限幅包络快攻慢放(攻击 0.5 / 释放 0.0015,约 300ms 恢复);
     *  - 增益逐样本平滑跟随,帧边界连续;
     *  - RMS 低于门限时不抬增益,避免把底噪放大成"嘶嘶"声。
     */
    private fun applyGain(chunk: ByteArray) {
        var sum = 0.0
        var i = 0
        while (i < chunk.size) {
            val lo = chunk[i].toInt() and 0xFF
            val hi = chunk[i + 1].toInt()
            val s = (hi shl 8) or lo
            sum += (s * s).toDouble()
            i += 2
        }
        val n = (chunk.size / 2).coerceAtLeast(1)
        val rms = kotlin.math.sqrt(sum / n).toFloat()

        // 自动响度:只在有语音时抬升,抬得慢(0.03)以防把间隙噪声带起来;
        // 压得快(0.45)以防突然的大声炸耳。
        if (rms > RMS_FLOOR) {
            val desired = (TARGET_RMS / rms).coerceIn(AUTO_GAIN_MIN, AUTO_GAIN_MAX)
            autoGain = if (desired > autoGain) {
                autoGain + (desired - autoGain) * 0.03f
            } else {
                autoGain + (desired - autoGain) * 0.45f
            }
        }

        val wantGain = GAIN_STEPS[gainIdx] * autoGain

        // 逐样本限幅:爆破音的尖峰往往只占帧首几个样本,按帧整体压增益会把
        // 整帧都压哑(听感是"字被吞掉")。
        //
        // 关键点:包络本身有惯性,只靠包络一定会漏掉最快的尖峰(实测会留下
        // 硬削波样本 = 破音)。因此这里做两层:
        //   1) 包络负责"平滑过渡",快攻(0.7)慢放(0.0015,约 300ms);
        //   2) 每个样本再按 LIMIT_CEILING 做一次硬钳位兜底,保证绝不越界。
        // 硬钳位只在包络来不及跟上的个位数样本上生效,不构成可闻失真。
        var env = limiterEnv
        var g = lastGain
        var j = 0
        while (j < chunk.size) {
            val lo = chunk[j].toInt() and 0xFF
            val hi = chunk[j + 1].toInt()
            val raw = (hi shl 8) or lo
            val mag = if (raw < 0) -raw else raw
            val allow = if (mag > 0 && mag * wantGain > LIMIT_CEILING) {
                LIMIT_CEILING.toFloat() / (mag * wantGain)
            } else 1f
            env = if (allow < env) env + (allow - env) * 0.7f else env + (allow - env) * 0.0015f
            // 增益平滑跟随,避免突变产生拉链噪声
            g += (wantGain * env - g) * 0.5f
            var sample = raw * g
            // 兜底硬钳位:包络来不及跟上的极短尖峰由这里保证不破音
            if (sample > LIMIT_CEILING) sample = LIMIT_CEILING
            if (sample < -LIMIT_CEILING) sample = -LIMIT_CEILING
            val s = sample.toInt()
            chunk[j] = (s and 0xFF).toByte()
            chunk[j + 1] = ((s shr 8) and 0xFF).toByte()
            j += 2
        }
        limiterEnv = env
        lastGain = g
    }

    private fun startPlayer() {
        val minBuf = AudioTrack.getMinBufferSize(
            SAMPLE_RATE, AudioFormat.CHANNEL_OUT_MONO, AudioFormat.ENCODING_PCM_16BIT
        )
        // USAGE_MEDIA + CONTENT_TYPE_MUSIC:确保走"媒体音量"通道。
        // 部分 ROM(如 Flyme)对 SPEECH 内容类型走独立音量/路由,导致外放偏小。
        val t = AudioTrack.Builder()
            .setAudioAttributes(
                AudioAttributes.Builder()
                    .setUsage(AudioAttributes.USAGE_MEDIA)
                    .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC)
                    .build()
            )
            .setAudioFormat(
                AudioFormat.Builder()
                    .setSampleRate(SAMPLE_RATE)
                    .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                    .build()
            )
            .setTransferMode(AudioTrack.MODE_STREAM)
            .setBufferSizeInBytes(maxOf(minBuf, FRAME_BYTES * 4))
            .build()
        track = t
        t.play()

        playerThread = Thread {
            val decodeOut = ShortArray(Adpcm.FRAME_SAMPLES)
            val decodedBytes = ByteArray(Adpcm.FRAME_BYTES)
            while (!Thread.currentThread().isInterrupted) {
                val chunk: ByteArray? = synchronized(playLock) {
                    // 半双工:自己说话时不播对端缓冲,否则会拾音形成回环。
                    // 预填充:队列攒够 PRE_FILL_FRAMES 再开播,吸收网络抖动,
                    // 避免"来一帧播一帧"导致的断续(这是老实现的主要断续来源)。
                    val ready = if (!playStarted) {
                        if (playQueue.size >= PRE_FILL_FRAMES) {
                            playStarted = true
                            true
                        } else false
                    } else true
                    if (talking.get() || playQueue.isEmpty() || !ready) null
                    else playQueue.removeFirst()
                }
                if (chunk == null) {
                    // 队列被清空说明刚结束一轮播放,下次重新预填充
                    synchronized(playLock) { if (playQueue.isEmpty()) playStarted = false }
                    Thread.sleep(5)
                    continue
                }
                val pcm: ByteArray? = when (chunk.size) {
                    // 按帧长自动识别:M3 = ADPCM,旧客户端 = 裸 PCM
                    Adpcm.ADPCM_BYTES -> {
                        Adpcm.decode(chunk, decodeOut)
                        for (i in 0 until Adpcm.FRAME_SAMPLES) {
                            val v = decodeOut[i].toInt()
                            decodedBytes[2 * i] = (v and 0xFF).toByte()
                            decodedBytes[2 * i + 1] = ((v shr 8) and 0xFF).toByte()
                        }
                        decodedBytes
                    }
                    Adpcm.FRAME_BYTES -> chunk
                    else -> null
                }
                if (pcm != null) {
                    applyGain(pcm)
                    t.write(pcm, 0, pcm.size)
                }
            }
        }.also { it.start() }
    }

    private fun enqueuePlay(data: ByteArray) {
        synchronized(playLock) {
            // 水位控制:超过 500ms(25 帧)说明播放端跟不上,立刻丢最旧帧把延迟压回去。
            // 老实现上限 150 帧(3 秒)且"满了才丢",等于允许延迟累积到 3 秒才回落,
            // 体感就是"越说越慢、越说越延迟"。现在维持在 500ms 以内,
            // 网络抖动由"预填充 3 帧"吸收,而不是靠加大缓冲。
            if (playQueue.size >= MAX_QUEUE_FRAMES) {
                while (playQueue.size >= MAX_QUEUE_FRAMES) playQueue.removeFirst()
                framesDropped += 1
            }
            playQueue.addLast(data)
        }
    }

    // ---------------- 保活 / 通知 ----------------

    private fun acquireLocks() {
        if (wakeLock == null) {
            val pm = getSystemService(POWER_SERVICE) as PowerManager
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "esp32talking:ws").apply {
                setReferenceCounted(false)
                acquire()
            }
        }
        if (wifiLock == null) {
            val wm = applicationContext.getSystemService(WIFI_SERVICE) as WifiManager
            @Suppress("DEPRECATION")
            wifiLock = wm.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "esp32talking:wifi")
                .apply {
                    setReferenceCounted(false)
                    acquire()
                }
        }
    }

    private fun releaseLocks() {
        wakeLock?.let { if (it.isHeld) it.release() }
        wakeLock = null
        wifiLock?.let { if (it.isHeld) it.release() }
        wifiLock = null
    }

    private fun startForegroundNow() {
        startForeground(NOTIF_ID, buildNotification())
        foreground = true
    }

    /** 状态/群组变化后刷新常驻通知 */
    private fun updateNotification() {
        if (!foreground) return
        try {
            getSystemService(NotificationManager::class.java)
                .notify(NOTIF_ID, buildNotification())
        } catch (_: Exception) {
        }
    }

    private fun buildNotification(): Notification {
        val pi = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE
        )
        val groupName = groups.firstOrNull { it.id == activeGroupId }?.name
        val text = when {
            ws != null && groupName != null -> "已连接 · 当前群组:$groupName"
            statusText.isNotEmpty() -> statusText
            else -> "保持连接中"
        }
        return Notification.Builder(this, CHANNEL_ID)
            .setContentTitle("esp32talking 对讲机")
            .setContentText(text)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentIntent(pi)
            .setOngoing(true)
            .build()
    }

    private fun stopForegroundAndNotification() {
        if (foreground) {
            stopForeground(STOP_FOREGROUND_REMOVE)
            foreground = false
        }
    }

    /** 界面未打开时收到消息的通知:用独立 ID,不会顶掉常驻连接通知 */
    private fun notifyChat(title: String, body: String) {
        val pi = PendingIntent.getActivity(
            this, 3, Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE
        )
        val n = Notification.Builder(this, CHANNEL_CHAT)
            .setContentTitle(title)
            .setContentText(body)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentIntent(pi)
            .setAutoCancel(true)
            .build()
        try {
            getSystemService(NotificationManager::class.java).notify(NOTIF_ID_CHAT, n)
        } catch (_: Exception) {
        }
    }

    private fun clearChatNotification() {
        try {
            getSystemService(NotificationManager::class.java).cancel(NOTIF_ID_CHAT)
        } catch (_: Exception) {
        }
    }

    // ---------------- 杂项 ----------------

    /**
     * 设备唯一 ID。
     * 优先用 ANDROID_ID 派生:同一签名重装 App 后不变(恢复出厂或换签名才会变),
     * 因此重装后服务器仍能认出这台设备,群组关系不丢。
     * ANDROID_ID 不可用时回退到持久化随机 UUID。
     */
    private fun deviceId(): String {
        val p = getSharedPreferences(PREFS, MODE_PRIVATE)
        val aid = android.provider.Settings.Secure.getString(
            contentResolver, android.provider.Settings.Secure.ANDROID_ID
        )
        if (!aid.isNullOrEmpty() && aid != "9774d56d682e549c" && aid.length >= 8) {
            return UUID.nameUUIDFromBytes(aid.toByteArray()).toString()
        }
        p.getString("device_id", null)?.let { return it }
        val id = UUID.randomUUID().toString()
        p.edit().putString("device_id", id).apply()
        return id
    }

    private fun setStatus(s: String) {
        statusText = s
        listeners.forEach { it.onStatus(s) }
        updateNotification()
    }

    private fun notifyError(msg: String) {
        listeners.forEach { it.onError(msg) }
    }

    private fun toast(s: String) {
        Toast.makeText(this, s, Toast.LENGTH_SHORT).show()
    }
}
