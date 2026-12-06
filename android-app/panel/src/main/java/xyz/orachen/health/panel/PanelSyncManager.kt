package xyz.orachen.health.panel

import android.app.Activity
import android.app.ActivityManager
import android.content.Context
import android.content.Intent
import android.os.Handler
import android.os.Looper
import android.os.PowerManager
import com.chaquo.python.PyException
import com.chaquo.python.PyObject
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import org.json.JSONObject
import java.io.BufferedInputStream
import java.io.File
import java.io.IOException
import java.io.RandomAccessFile
import java.util.TimeZone
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

internal fun panelPython(context: Context): PyObject = synchronized(Python::class.java) {
    if (!Python.isStarted()) Python.start(AndroidPlatform(context.applicationContext))
    Python.getInstance().getModule("local_panel")
}

internal object PanelSyncManager {
    private const val PREFS_NAME = "panel_prefs"
    private const val KEY_AUTO_SYNC = "auto_sync_on_open"
    private const val KEY_SOURCE_SIG = "source_db_signature"
    private const val KEY_IMPORT_SCHEMA = "source_import_schema"
    private const val IMPORT_SCHEMA = 3
    private const val INCREMENTAL_BASE_SCHEMA = 2

    private const val RESEARCH_PACKAGE = "com.huawei.study.hiresearch"
    private const val RESEARCH_COMPONENT =
        "$RESEARCH_PACKAGE/com.huawei.hiresearch.ui.view.activity.SplashActivity"
    private const val PANEL_COMPONENT = "xyz.orachen.health.panel/xyz.orachen.health.panel.PanelActivity"
    private const val KEY_RESEARCH_ATTEMPT_AT = "research_attempt_at"
    /** Time the research app needs on screen before it has started its HealthKit refresh. */
    private const val QUICK_RETURN_MS = 400L
    /** A visible visit is only worth it when the research data is a day old. */
    private const val RESEARCH_QUICK_STALE_MS = 24 * 60 * 60 * 1000L
    /** Background sync refreshes research data at most every six hours. */
    private const val RESEARCH_SILENT_STALE_MS = 6 * 60 * 60 * 1000L
    private const val RESEARCH_RETRY_GAP_MS = 15 * 60 * 1000L
    private const val SILENT_SYNC_DELAY_MS = 5000L

    enum class SyncTrigger { AUTO, PULL, MANUAL }

    data class SyncState(
        val busy: Boolean = false,
        val message: String? = null,
        val shortLabel: String? = null,
        val error: Boolean = false,
        val needsHuaweiHealth: Boolean = false,
        val canLaunchHuaweiHealth: Boolean = false,
        val hasCachedKey: Boolean = false,
        val autoSyncOnOpen: Boolean = true,
        val revision: Int = 0,
        val syncResult: String? = null,
        val syncTrigger: String? = null,
        val eventSeq: Int = 0,
    ) {
        fun toJson(): String = JSONObject().apply {
            put("busy", busy)
            put("message", message ?: JSONObject.NULL)
            put("short_label", shortLabel ?: JSONObject.NULL)
            put("error", error)
            put("needs_huawei_health", needsHuaweiHealth)
            put("can_launch_huawei_health", canLaunchHuaweiHealth)
            put("has_cached_key", hasCachedKey)
            put("auto_sync_on_open", autoSyncOnOpen)
            put("revision", revision)
            put("sync_result", syncResult ?: JSONObject.NULL)
            put("sync_trigger", syncTrigger ?: JSONObject.NULL)
            put("event_seq", eventSeq)
        }.toString()
    }

    private val syncExecutor = Executors.newSingleThreadExecutor()
    private val silentExecutor = Executors.newSingleThreadExecutor()
    fun queueFileOperation(operation: () -> Unit) = syncExecutor.execute(operation)

    private var initialized = false
    @Volatile
    private var panelVisible = false
    private var suppressNextAutoSync = false
    private var listener: ((SyncState) -> Unit)? = null
    @Volatile
    private var state = SyncState()

    @Synchronized
    fun setListener(context: Context, cb: ((SyncState) -> Unit)?) {
        listener = cb
        if (cb != null) {
            cb(currentState(context))
        }
    }

    @Synchronized
    fun currentState(context: Context): SyncState {
        val appContext = context.applicationContext
        val prefs = appContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val hasKey = KeyCache(appContext).hasKey()
        val autoSync = prefs.getBoolean(KEY_AUTO_SYNC, true)
        val canLaunch = canLaunchHuaweiHealth(appContext)
        state = state.copy(
            hasCachedKey = hasKey,
            autoSyncOnOpen = autoSync,
            canLaunchHuaweiHealth = canLaunch,
        )
        return state
    }

    @Synchronized
    fun suppressNextAutoSync() {
        suppressNextAutoSync = true
    }

    @Synchronized
    fun clearSourceDbSignature(context: Context) {
        context.applicationContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .edit()
            .remove(KEY_SOURCE_SIG)
            .remove(KEY_IMPORT_SCHEMA)
            .apply()
    }

    @Synchronized
    fun notifyExternalUpdate(context: Context, message: String) {
        val appContext = context.applicationContext
        updateState(
            currentState(appContext).copy(
                busy = false,
                message = message,
                shortLabel = null,
                error = false,
                needsHuaweiHealth = false,
                revision = state.revision + 1,
                syncResult = "updated",
                syncTrigger = null,
                eventSeq = state.eventSeq + 1,
            ),
        )
    }

    @Synchronized
    fun setAutoSyncOnOpen(context: Context, enabled: Boolean): SyncState {
        val appContext = context.applicationContext
        appContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
            .edit()
            .putBoolean(KEY_AUTO_SYNC, enabled)
            .apply()
        val updated = currentState(appContext).copy(autoSyncOnOpen = enabled)
        updateState(updated)
        return updated
    }

    /** Start another component through root, without blocking the caller on failures. */
    private fun amStart(component: String, extra: String = ""): Boolean = runCatching {
        val process = ProcessBuilder(
            "su", "-M", "-c",
            "/system/bin/am start -n $component $extra >/dev/null 2>&1"
        ).redirectOutput(ProcessBuilder.Redirect.to(File("/dev/null")))
            .redirectError(ProcessBuilder.Redirect.to(File("/dev/null")))
            .start()
        val finished = process.waitFor(10, TimeUnit.SECONDS)
        if (process.isAlive) process.destroyForcibly()
        finished && runCatching { process.exitValue() == 0 }.getOrDefault(false)
    }.getOrDefault(false)

    private fun researchInstalled(context: Context): Boolean = runCatching {
        context.packageManager.getApplicationInfo(RESEARCH_PACKAGE, 0)
    }.isSuccess

    /** Launch the research app so it pulls fresh HealthKit data. False when unavailable. */
    private fun launchResearch(context: Context): Boolean {
        if (!researchInstalled(context)) return false
        if (amStart(RESEARCH_COMPONENT)) return true
        val intent = context.packageManager.getLaunchIntentForPackage(RESEARCH_PACKAGE) ?: return false
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        return runCatching { context.startActivity(intent) }.isSuccess
    }

    private fun restorePanel(context: Context) {
        // Reorder instead of relaunching so the WebView keeps its scroll position.
        if (amStart(PANEL_COMPONENT, "--activity-reorder-to-front")) return
        val intent = context.packageManager.getLaunchIntentForPackage(context.packageName) ?: return
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        runCatching { context.startActivity(intent) }
    }

    /** Age of the newest research database write, or Long.MAX_VALUE when unknown. */
    private fun researchAgeMs(): Long {
        val modified = runCatching { PanelExport.researchDatabaseModifiedAt() }.getOrDefault(0L)
        return if (modified <= 0L) Long.MAX_VALUE else System.currentTimeMillis() - modified
    }

    /**
     * Only a genuinely stale research database justifies a visible visit; a normal
     * launch after a silent sync skips the research app entirely. A user-initiated
     * refresh always asks for the latest research data, so it skips the staleness check.
     */
    private fun maybeQuickPrimeResearch(context: Context, userInitiated: Boolean) {
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val last = prefs.getLong(KEY_RESEARCH_ATTEMPT_AT, 0L)
        if (System.currentTimeMillis() - last < RESEARCH_RETRY_GAP_MS) return
        if (!userInitiated && researchAgeMs() < RESEARCH_QUICK_STALE_MS) return
        prefs.edit().putLong(KEY_RESEARCH_ATTEMPT_AT, System.currentTimeMillis()).apply()
        if (!launchResearch(context)) return
        Handler(Looper.getMainLooper()).postDelayed({ restorePanel(context) }, QUICK_RETURN_MS)
    }

    /**
     * When the panel is left while the screen is off (the user locked the phone), the
     * research sync runs silently: an activity launched on a dozing screen never lights
     * the display, so no UI is seen and the next launch already has fresh data.
     */
    fun onPanelHidden(context: Context) {
        val appContext = context.applicationContext
        panelVisible = false
        val prefs = appContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        if (!prefs.getBoolean(KEY_AUTO_SYNC, true)) return
        val power = appContext.getSystemService(PowerManager::class.java) ?: return
        if (power.isInteractive) return
        val last = prefs.getLong(KEY_RESEARCH_ATTEMPT_AT, 0L)
        if (System.currentTimeMillis() - last < RESEARCH_RETRY_GAP_MS) return
        val before = runCatching { PanelExport.researchDatabaseModifiedAt() }.getOrDefault(0L)
        if (before > 0L && System.currentTimeMillis() - before < RESEARCH_SILENT_STALE_MS) return
        prefs.edit().putLong(KEY_RESEARCH_ATTEMPT_AT, System.currentTimeMillis()).apply()

        silentExecutor.execute {
            Thread.sleep(SILENT_SYNC_DELAY_MS)
            if (panelVisible || power.isInteractive) return@execute
            // An auto sync started while the panel was open may still be running.
            var waited = 0
            while (state.busy && waited < 30) {
                Thread.sleep(1000)
                waited++
                if (panelVisible) return@execute
            }
            if (panelVisible || power.isInteractive || state.busy || state.needsHuaweiHealth) return@execute
            if (!launchResearch(appContext)) return@execute
            for (round in 1..20) {
                Thread.sleep(1000)
                if (panelVisible) return@execute
                if (before <= 0L) {
                    if (round >= 15) break
                } else {
                    val now = runCatching { PanelExport.researchDatabaseModifiedAt() }.getOrDefault(0L)
                    if (now > before) break
                }
            }
            if (panelVisible || power.isInteractive) return@execute
            restorePanel(appContext)
        }
    }

    fun onAppStart(context: Context) {
        val appContext = context.applicationContext
        panelVisible = true
        if (!initialized) {
            initialized = true
            cleanupTempFiles(appContext)
            appContext.cacheDir.listFiles()?.filter { it.name.startsWith("panel-export-") }?.forEach(File::delete)
            currentState(appContext)
        }
        val wasSuppressed = suppressNextAutoSync
        suppressNextAutoSync = false
        if (wasSuppressed) return

        val cur = currentState(appContext)
        if (!cur.autoSyncOnOpen || cur.busy) return

        silentExecutor.execute { maybeQuickPrimeResearch(appContext, userInitiated = false) }
        startSync(appContext, forceRecoverKey = false, trigger = SyncTrigger.AUTO)
    }

    @Synchronized
    fun startSync(
        context: Context,
        forceRecoverKey: Boolean = false,
        trigger: SyncTrigger = SyncTrigger.MANUAL,
    ): SyncState {
        val appContext = context.applicationContext
        val cur = currentState(appContext)
        if (cur.busy) return cur

        val initialMsg = when (trigger) {
            SyncTrigger.AUTO -> "正在检查华为运动健康数据更新…"
            SyncTrigger.PULL -> "正在增量检查数据更新…"
            SyncTrigger.MANUAL -> "正在准备自动同步…"
        }
        val initialShort = when (trigger) {
            SyncTrigger.AUTO, SyncTrigger.PULL -> "检查更新"
            SyncTrigger.MANUAL -> "准备同步"
        }
        val pending = cur.copy(
            busy = true,
            message = initialMsg,
            shortLabel = initialShort,
            error = false,
            needsHuaweiHealth = false,
            syncResult = null,
            syncTrigger = trigger.name.lowercase(),
        )
        updateState(pending)

        if (trigger != SyncTrigger.AUTO) maybeQuickPrimeResearch(appContext, userInitiated = true)
        syncExecutor.execute {
            runSyncWorker(appContext, forceRecoverKey = forceRecoverKey, trigger = trigger)
        }
        return pending
    }

    fun clearAll(context: Context, onDone: (SyncState) -> Unit) {
        val appContext = context.applicationContext
        syncExecutor.execute {
            val database = File(appContext.noBackupFilesDir, "panel.sqlite")
            runCatching { panelPython(appContext).callAttr("clear_database", database.path) }
            KeyCache(appContext).clear()
            appContext.noBackupFilesDir.listFiles()?.filter {
                it.name.startsWith("research-key-") && it.name.endsWith(".bin")
            }?.forEach(File::delete)
            clearSourceDbSignature(appContext)
            cleanupTempFiles(appContext)
            val next = synchronized(this) {
                val updated = currentState(appContext).copy(
                    busy = false,
                    message = "已清除本机健康数据与缓存密钥",
                    shortLabel = null,
                    error = false,
                    needsHuaweiHealth = false,
                    hasCachedKey = false,
                    revision = state.revision + 1,
                    syncResult = "updated",
                    syncTrigger = null,
                    eventSeq = state.eventSeq + 1,
                )
                updateState(updated)
                updated
            }
            onDone(next)
        }
    }

    fun launchHuaweiHealth(context: Context): Boolean {
        val intent = context.packageManager.getLaunchIntentForPackage(HuaweiHealthSync.HUAWEI_HEALTH_PACKAGE)
            ?: return false
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
        return runCatching { context.startActivity(intent) }.isSuccess
    }

    fun canLaunchHuaweiHealth(context: Context): Boolean =
        context.packageManager.getLaunchIntentForPackage(HuaweiHealthSync.HUAWEI_HEALTH_PACKAGE) != null

    fun normalizeSqliteHeader(file: File) {
        if (!file.isFile) return
        RandomAccessFile(file, "rw").use { raf ->
            if (raf.length() < 20L) return
            val header = ByteArray(20)
            raf.readFully(header)
            if (DatabaseDecryptor.isPlain(header.copyOfRange(0, 16)) &&
                header[18] == 2.toByte() &&
                header[19] == 2.toByte()
            ) {
                raf.seek(18L)
                raf.write(1)
                raf.write(1)
            }
        }
    }

    /**
     * Wake the Huawei Research datacenter service without opening any UI. The service
     * initialises the HealthKit subscription and its timer-driven sync when the panel
     * pulls health data, so research databases are kept fresh in the background.
     */
    private fun wakeResearchDataService(context: Context) {
        val packageName = "com.huawei.study.hiresearch"
        try {
            context.packageManager.getApplicationInfo(packageName, 0)
        } catch (_: android.content.pm.PackageManager.NameNotFoundException) {
            return
        }
        val component = "$packageName/com.huawei.study.datacenter.HUAWEIResearchDataManagerService"
        val command = "/system/bin/am start-foreground-service -n $component >/dev/null 2>&1"
        val process = try {
            ProcessBuilder("su", "-M", "-c", command)
                .redirectOutput(ProcessBuilder.Redirect.to(File("/dev/null")))
                .redirectError(ProcessBuilder.Redirect.to(File("/dev/null")))
                .start()
        } catch (_: IOException) {
            return
        }
        try {
            process.outputStream.close()
            process.waitFor(15, TimeUnit.SECONDS)
        } catch (_: InterruptedException) {
            Thread.currentThread().interrupt()
        } finally {
            if (process.isAlive) process.destroyForcibly()
        }
    }

    private fun runSyncWorker(context: Context, forceRecoverKey: Boolean, trigger: SyncTrigger) {
        wakeResearchDataService(context)
        val database = File(context.noBackupFilesDir, "panel.sqlite")
        val snapshotFile = File(context.noBackupFilesDir, "huawei-snapshot.db")
        val keyCache = KeyCache(context)
        val prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
        val importSchema = prefs.getInt(KEY_IMPORT_SCHEMA, 0)
        val importSchemaCurrent = importSchema == IMPORT_SCHEMA
        val ifChangedMeta = if (!forceRecoverKey && trigger != SyncTrigger.MANUAL && database.exists() && importSchemaCurrent) {
            prefs.getString(KEY_SOURCE_SIG, null)
        } else {
            null
        }

        fun refreshResearch(): PanelExport.Companion.ResearchRefresh {
            publishProgress("正在检查华为创新研究…", "研究数据")
            return runCatching { PanelExport.refreshResearchSummary(context) }
                .getOrDefault(PanelExport.Companion.ResearchRefresh(false, 3))
        }

        var finalState: SyncState? = null
        for (attempt in 0..1) {
            var decryptedTemp: File? = null
            try {
                val cachedHex = if (forceRecoverKey) null else keyCache.loadHex()
                val snapResult = HuaweiHealthSync.snapshotAndResolveKey(
                    context = context,
                    snapshotFile = snapshotFile,
                    cachedKeyHex = cachedHex,
                    forceRecoverKey = forceRecoverKey,
                    ifChangedMeta = ifChangedMeta,
                    onProgress = { msg -> publishProgress(msg) },
                )

                if (snapResult.unchanged && database.exists()) {
                    val research = refreshResearch()
                    val unchangedMsg = when {
                        research.changed -> "华为创新研究数据已更新"
                        research.missing > 0 -> "运动健康数据已是最新，${research.missing} 个研究数据源暂不可读"
                        trigger == SyncTrigger.PULL -> "已是最新健康数据"
                        else -> null
                    }
                    val unchangedShort = when {
                        research.missing > 0 -> "部分研究库暂不可读"
                        trigger == SyncTrigger.PULL && !research.changed -> "已是最新"
                        else -> null
                    }
                    finalState = currentState(context).copy(
                        busy = false,
                        message = unchangedMsg,
                        shortLabel = unchangedShort,
                        error = false,
                        needsHuaweiHealth = false,
                        revision = if (research.changed) state.revision + 1 else state.revision,
                        syncResult = when {
                            research.missing > 0 -> "partial"
                            research.changed -> "updated"
                            else -> "unchanged"
                        },
                        syncTrigger = trigger.name.lowercase(),
                        eventSeq = state.eventSeq + 1,
                    )
                    break
                }

                val effectiveHex = if (snapResult.isPlain) "" else snapResult.effectiveKeyHex.orEmpty()
                val totalBytes = snapResult.copiedBytes ?: snapshotFile.length()
                decryptedTemp = File.createTempFile("health-import-", ".sqlite", context.cacheDir)

                BufferedInputStream(snapshotFile.inputStream()).use { input ->
                    input.mark(16)
                    val header = ByteArray(16)
                    if (readBlock(input, header) != header.size) throw ImportError("数据库文件不完整")
                    input.reset()
                    decryptedTemp.outputStream().buffered().use { output ->
                        if (DatabaseDecryptor.isPlain(header)) {
                            publishProgress("检测到明文数据库，正在读取…")
                            input.copyTo(output)
                        } else {
                            val key = DatabaseDecryptor.rawKey(effectiveHex)
                            try {
                                DatabaseDecryptor.decrypt(input, output, key, totalBytes) { done, total ->
                                    if (total > 0) {
                                        val pct = ((done * 100L) / total).coerceIn(0L, 100L)
                                        publishProgress("正在解密数据库… $pct%", "解密 $pct%")
                                    }
                                }
                            } finally {
                                key.fill(0)
                            }
                        }
                    }
                }
                snapshotFile.delete()
                normalizeSqliteHeader(decryptedTemp)

                publishProgress("正在解析健康记录…", "解析数据")
                val offsetMinutes = TimeZone.getDefault().getOffset(System.currentTimeMillis()) / 60000
                val modeLabel = when (trigger) {
                    SyncTrigger.AUTO -> "自动同步"
                    SyncTrigger.PULL -> "下拉增量同步"
                    SyncTrigger.MANUAL -> "一键同步"
                }
                val allowIncremental = !forceRecoverKey && importSchema in INCREMENTAL_BASE_SCHEMA..IMPORT_SCHEMA
                val resultJson = JSONObject(
                    panelPython(context).callAttr(
                        "import_snapshot",
                        decryptedTemp.path,
                        database.path,
                        offsetMinutes,
                        modeLabel,
                        snapResult.dbMeta.orEmpty(),
                        allowIncremental,
                    ).toString(),
                )

                if (snapResult.recoveredNewKey && effectiveHex.isNotEmpty()) {
                    keyCache.saveHex(effectiveHex)
                }
                if (!snapResult.dbMeta.isNullOrBlank()) {
                    prefs.edit().putString(KEY_SOURCE_SIG, snapResult.dbMeta)
                        .putInt(KEY_IMPORT_SCHEMA, IMPORT_SCHEMA).apply()
                }

                val research = refreshResearch()
                val researchStatus = when {
                    research.missing > 0 -> "；${research.missing} 个研究数据源暂不可读"
                    research.changed -> "；已更新华为创新研究"
                    else -> ""
                }
                val dailyCount = resultJson.optInt("daily", 0)
                val workoutCount = resultJson.optInt("workouts", 0)
                val usedIncremental = resultJson.optBoolean("incremental", false)
                val keyStatus = when {
                    snapResult.isPlain -> "明文数据库"
                    snapResult.recoveredNewKey -> "已自动获取并缓存新密钥"
                    else -> "已使用缓存密钥"
                }
                val prefix = when (trigger) {
                    SyncTrigger.AUTO -> "已自动同步"
                    SyncTrigger.PULL -> if (usedIncremental) "增量同步完成" else "同步完成"
                    SyncTrigger.MANUAL -> "同步完成"
                }
                finalState = currentState(context).copy(
                    busy = false,
                    message = "$prefix（$keyStatus）：$dailyCount 天记录，$workoutCount 项训练$researchStatus",
                    shortLabel = if (research.missing > 0) "部分研究库暂不可读" else null,
                    error = false,
                    needsHuaweiHealth = false,
                    hasCachedKey = keyCache.hasKey(),
                    revision = state.revision + 1,
                    syncResult = if (research.missing > 0) "partial" else "updated",
                    syncTrigger = trigger.name.lowercase(),
                    eventSeq = state.eventSeq + 1,
                )
                break
            } catch (e: SyncError) {
                finalState = currentState(context).copy(
                    busy = false,
                    message = e.message,
                    shortLabel = "同步失败",
                    error = true,
                    needsHuaweiHealth = e.needsHuaweiHealth,
                    syncResult = "error",
                    syncTrigger = trigger.name.lowercase(),
                    eventSeq = state.eventSeq + 1,
                )
                break
            } catch (e: ImportError) {
                if (attempt == 0 && !e.message.orEmpty().contains("密钥不正确")) {
                    Thread.sleep(350)
                    continue
                }
                finalState = currentState(context).copy(
                    busy = false,
                    message = e.message,
                    shortLabel = "同步失败",
                    error = true,
                    needsHuaweiHealth = false,
                    syncResult = "error",
                    syncTrigger = trigger.name.lowercase(),
                    eventSeq = state.eventSeq + 1,
                )
                break
            } catch (e: PyException) {
                val msg = e.message.orEmpty()
                if (attempt == 0 && (msg.contains("完整性") || msg.contains("malformed") || msg.contains("disk image"))) {
                    Thread.sleep(350)
                    continue
                }
                finalState = currentState(context).copy(
                    busy = false,
                    message = "解析数据库失败（${formatExceptionDetail(e)}）",
                    shortLabel = "同步失败",
                    error = true,
                    needsHuaweiHealth = false,
                    syncResult = "error",
                    syncTrigger = trigger.name.lowercase(),
                    eventSeq = state.eventSeq + 1,
                )
                break
            } catch (e: IOException) {
                finalState = currentState(context).copy(
                    busy = false,
                    message = "同步失败，请检查存储空间和文件权限（${formatExceptionDetail(e)}）",
                    shortLabel = "同步失败",
                    error = true,
                    needsHuaweiHealth = false,
                    syncResult = "error",
                    syncTrigger = trigger.name.lowercase(),
                    eventSeq = state.eventSeq + 1,
                )
                break
            } catch (e: Exception) {
                finalState = currentState(context).copy(
                    busy = false,
                    message = "自动同步失败（${formatExceptionDetail(e)}）",
                    shortLabel = "同步失败",
                    error = true,
                    needsHuaweiHealth = false,
                    syncResult = "error",
                    syncTrigger = trigger.name.lowercase(),
                    eventSeq = state.eventSeq + 1,
                )
                break
            } finally {
                snapshotFile.delete()
                decryptedTemp?.delete()
            }
        }

        finalState?.let { updateState(it) }
    }

    private fun publishProgress(message: String, explicitShort: String? = null) {
        val shortText = explicitShort ?: when {
            message.contains("Root") && message.contains("请求") -> "请求权限"
            message.contains("检查数据库快照") || message.contains("复制数据库") -> "读取快照"
            message.contains("校验密钥") -> "校验密钥"
            message.contains("内存恢复") -> "恢复密钥"
            message.contains("明文") -> "读取明文"
            message.contains("解析") -> "解析数据"
            else -> "同步中"
        }
        synchronized(this) {
            updateState(state.copy(busy = true, message = message, shortLabel = shortText, error = false))
        }
    }

    @Synchronized
    private fun updateState(next: SyncState) {
        state = next
        listener?.invoke(next)
    }

    private fun cleanupTempFiles(context: Context) {
        runCatching { File(context.noBackupFilesDir, "huawei-snapshot.db").delete() }
        runCatching {
            context.cacheDir.listFiles()
                ?.filter { it.name.startsWith("health-import-") && it.name.endsWith(".sqlite") }
                ?.forEach(File::delete)
        }
    }

    private fun formatExceptionDetail(error: Throwable): String {
        val msg = error.message?.trim()?.lineSequence()?.firstOrNull()?.take(140).orEmpty()
        return if (msg.isNotEmpty()) "${error.javaClass.simpleName}: $msg" else error.javaClass.simpleName
    }
}
