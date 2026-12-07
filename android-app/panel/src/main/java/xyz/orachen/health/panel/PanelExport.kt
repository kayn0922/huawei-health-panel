package xyz.orachen.health.panel

import android.content.ClipData
import android.content.ClipDescription
import android.content.ClipboardManager
import android.content.Context
import android.net.Uri
import android.os.Build
import android.os.PersistableBundle
import java.io.File
import java.io.IOException
import java.util.concurrent.TimeUnit
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream
import java.time.LocalDate
import java.time.format.DateTimeFormatter

internal fun copySensitive(context: Context, label: String, text: String) {
    val clip = ClipData.newPlainText(label, text)
    clip.description.extras = PersistableBundle().apply {
        putBoolean(
            if (Build.VERSION.SDK_INT >= 33) ClipDescription.EXTRA_IS_SENSITIVE
            else "android.content.extra.IS_SENSITIVE",
            true,
        )
    }
    context.getSystemService(ClipboardManager::class.java).setPrimaryClip(clip)
}

internal enum class PanelExport(val label: String, val prefix: String, val extension: String) {
    DECRYPTED("导出已解密全量数据库", "huawei_health_full_decrypted", "zip"),
    ENCRYPTED("导出原始数据库快照", "hihealth_003", "db"),
    PANEL("导出面板数据库", "panel", "sqlite"),
    KEY("导出 SQLCipher 密钥文件", "hihealth_sqlcipher_key", "txt");

    fun filename() = "${prefix}_${LocalDate.now().format(DateTimeFormatter.BASIC_ISO_DATE)}.$extension"

    fun write(context: Context, uri: Uri): String? {
        if (this == KEY) {
            val hex = resolveKey(context)
            val instructions = "PRAGMA key = \"x'$hex'\";\nPRAGMA cipher_compatibility = 4;\n"
            (context.contentResolver.openOutputStream(uri, "wt") ?: throw IOException()).use {
                it.write(instructions.toByteArray(Charsets.UTF_8))
            }
            return null
        }
        return withTemp(context) { file ->
            val warning = when (this) {
                PANEL -> {
                    panelPython(context).callAttr(
                        "export_panel_database", File(context.noBackupFilesDir, "panel.sqlite").path, file.path,
                    )
                    null
                }
                ENCRYPTED -> {
                    HuaweiHealthSync.copySourceSnapshot(context, file)
                    null
                }
                DECRYPTED -> writeFullExport(context, file)
                KEY -> error("Key export is handled separately")
            }
            (context.contentResolver.openOutputStream(uri, "wt") ?: throw IOException()).use { output ->
                file.inputStream().use { it.copyTo(output) }
            }
            warning
        }
    }

    companion object {
        private fun <T> withTemp(context: Context, block: (File) -> T): T {
            val file = File.createTempFile("panel-export-", ".sqlite", context.cacheDir)
            return try { block(file) } finally { file.delete() }
        }

        fun resolveKey(context: Context): String {
            val cache = KeyCache(context)
            return cache.loadHex() ?: withTemp(context) { snapshot ->
                val result = HuaweiHealthSync.snapshotAndResolveKey(context, snapshot, null, false) {}
                val key = result.effectiveKeyHex ?: throw SyncError("当前数据库没有可导出的密钥")
                cache.saveHex(key)
                key
            }
        }

        private const val RESEARCH_PACKAGE = "com.huawei.study.hiresearch"
        private const val RESEARCH_DIRECTORY = "/data/data/$RESEARCH_PACKAGE/databases"

        /** Newest modification time of the research databases in millis, 0 when unavailable. */
        internal fun researchDatabaseModifiedAt(): Long {
            val command = "for f in $RESEARCH_DIRECTORY/*.db; do [ -f \"\$f\" ] && stat -c '%Y' \"\$f\"; done"
            val process = try {
                ProcessBuilder("su", "-M", "-c", command)
                    .redirectError(ProcessBuilder.Redirect.to(File("/dev/null"))).start()
            } catch (_: IOException) {
                return 0L
            }
            return try {
                process.outputStream.close()
                if (!process.waitFor(10, TimeUnit.SECONDS)) return 0L
                process.inputStream.bufferedReader().use { reader ->
                    reader.readLines().mapNotNull { it.trim().toLongOrNull() }.maxOrNull()?.times(1000L) ?: 0L
                }
            } catch (_: IOException) {
                0L
            } finally {
                if (process.isAlive) process.destroyForcibly()
            }
        }

        private fun researchDatabaseNames(): List<String> {
            val command = "test -d $RESEARCH_DIRECTORY && ls -1 $RESEARCH_DIRECTORY"
            val process = ProcessBuilder("su", "-M", "-c", command)
                .redirectError(ProcessBuilder.Redirect.to(File("/dev/null"))).start()
            try {
                process.outputStream.close()
                if (!process.waitFor(15, TimeUnit.SECONDS) || process.exitValue() != 0) {
                    throw SyncError("无法读取华为创新研究数据库目录")
                }
                val names = process.inputStream.bufferedReader().use { it.readLines() }
                    .filterNot { it.endsWith("-wal") || it.endsWith("-shm") || it.endsWith("-journal") }
                    .sorted()
                if (names.isEmpty() || names.any { !it.matches(Regex("[A-Za-z0-9_][A-Za-z0-9_.-]*")) }) {
                    throw SyncError("华为创新研究数据库目录为空或有无法识别的文件")
                }
                return names
            } finally {
                if (process.isAlive) process.destroyForcibly()
            }
        }

        private fun runResearchRoot(command: String): Boolean {
            val process = ProcessBuilder("su", "-M", "-c", command)
                .redirectOutput(ProcessBuilder.Redirect.to(File("/dev/null")))
                .redirectError(ProcessBuilder.Redirect.to(File("/dev/null"))).start()
            return try {
                process.outputStream.close()
                process.waitFor(20, TimeUnit.SECONDS) && process.exitValue() == 0
            } finally {
                if (process.isAlive) process.destroyForcibly()
            }
        }

        private class ResearchSession {
            private var started = false

            fun wake(): Boolean {
                if (started) return false
                started = true
                // A provider lookup initializes the main process without opening an activity.
                // Some Huawei builds return no MIME type even after a successful process start.
                return runResearchRoot(
                    "if pidof $RESEARCH_PACKAGE >/dev/null; then exit 1; fi; " +
                        "content gettype --uri content://$RESEARCH_PACKAGE.projectstatus.provider >/dev/null 2>&1; " +
                        "for attempt in 1 2 3 4 5; do " +
                        "if pidof $RESEARCH_PACKAGE >/dev/null; then sleep 3; exit 0; fi; sleep 1; done; exit 1"
                )
            }
        }

        private fun withResearchFiles(context: Context, name: String, block: (File) -> Unit) {
            val directory = java.nio.file.Files.createTempDirectory(context.cacheDir.toPath(), "research-snapshot-").toFile()
            try {
                val snapshot = File(directory, name)
                val suffixes = listOf("", "-wal", "-journal")
                val copies = suffixes.joinToString(" && ") { suffix ->
                    val from = HelperProtocol.shellQuote("$RESEARCH_DIRECTORY/$name$suffix")
                    val file = File(directory, "$name$suffix")
                    file.outputStream().close()
                    val to = HelperProtocol.shellQuote(file.path)
                    if (suffix.isEmpty()) "cat $from > $to" else "(if [ -f $from ]; then cat $from > $to; else : > $to; fi)"
                }
                val rootPath = HelperProtocol.shellQuote("$RESEARCH_DIRECTORY/$name")
                val stamp = """stat -c '%i:%s:%y:%z' $rootPath ${'$'}(for suffix in -wal -journal; do
                    if [ -f "${'$'}{source}${'$'}suffix" ]; then printf '%s ' "${'$'}{source}${'$'}suffix"; fi
                    done)""".trimIndent()
                // Compare file identity, size and timestamps across the copy.
                val stableCopy = """source=$rootPath; before=${'$'}($stamp) && $copies &&
                    after=${'$'}($stamp) && [ "${'$'}before" = "${'$'}after" ]""".trimIndent()
                if (!(1..3).any { runResearchRoot(stableCopy) }) throw SyncError("无法取得稳定数据库快照")
                suffixes.drop(1).map { File(directory, "$name$it") }.filter { it.length() == 0L }.forEach { it.delete() }
                block(snapshot)
            } finally {
                directory.deleteRecursively()
            }
        }

        internal data class ResearchRefresh(
            val changed: Boolean,
            val missing: Int,
            val failures: List<String> = emptyList(),
        )

        /** Keep UI diagnostics useful without exposing exception text, paths, keys or research data. */
        private fun safeResearchFailure(name: String, error: Exception): String {
            val message = error.message.orEmpty()
            val category = when {
                message.contains("WAL/Journal", ignoreCase = true) ||
                    message.contains("正在写入", ignoreCase = true) ||
                    message.contains("WAL") -> "数据库仍在写入"
                message.contains("稳定数据库快照") -> "快照不稳定"
                message.contains("Root", ignoreCase = true) ||
                    message.contains("权限", ignoreCase = true) -> "Root 读取失败"
                message.contains("未运行") || message.contains("尚未打开") ||
                    message.contains("NO_DAEMON") || message.contains("NO_SALT") ||
                    message.contains("NO_LIBSQLCIPHER") -> "研究应用尚未打开该库"
                message.contains("未能从") || message.contains("密钥") ||
                    message.contains("NO_CTX") || message.contains("UNMASK_FAILED") -> "密钥恢复失败"
                message.contains("校验") || message.contains("SQLite") ||
                    error is com.chaquo.python.PyException -> "数据库校验失败"
                else -> "读取或解密失败"
            }
            return "$name（$category）"
        }

        internal fun refreshResearchSummary(context: Context): ResearchRefresh {
            val apk = try {
                context.packageManager.getApplicationInfo(RESEARCH_PACKAGE, 0).sourceDir
            } catch (_: android.content.pm.PackageManager.NameNotFoundException) {
                return ResearchRefresh(false, 0)
            }
            val supported = listOf(
                "db_huawei_research.db",
                "Plugin_heartstudy_heart.db",
                "Plugin_respHealth_resp_health_plugin.db",
                "Plugin_apneastudy_apneastudy.db",
                "Plugin_vascularhealth_vascular_study.db",
                "Plugin_plateau_plateauspo2_health_study.db",
                "Plugin_liverfat_liver_fat_risk_study.db",
                "blood_pressure.db",
            )
            val available = try {
                researchDatabaseNames().toSet()
            } catch (_: Exception) {
                val summary = File(context.noBackupFilesDir, "research-summary.json")
                val changed = panelPython(context).callAttr(
                    "update_research_summary", "", summary.path, "failed", "failed",
                ).toJava(Boolean::class.javaObjectType)
                return ResearchRefresh(changed, 1, listOf("数据库目录（Root 读取失败）"))
            }
            val sources = supported.filter(available::contains)
            val directory = java.nio.file.Files.createTempDirectory(context.cacheDir.toPath(), "research-import-").toFile()
            try {
                val python = panelPython(context)
                val apkRange = python.callAttr("research_cipher_apk_range", apk).toString()
                val session = ResearchSession()
                var missing = 0
                val failures = mutableListOf<String>()
                for (name in sources) {
                    val output = File(directory, name)
                    try {
                        writeResearchDatabase(context, name, apkRange, output, session) {}
                    } catch (error: Exception) {
                        output.delete()
                        missing++
                        failures += safeResearchFailure(name, error)
                    }
                }
                fun state(name: String) = when {
                    File(directory, name).isFile -> "ok"
                    name in available -> "failed"
                    else -> "absent"
                }
                val summary = File(context.noBackupFilesDir, "research-summary.json")
                val changed = python.callAttr(
                    "update_research_summary", directory.path, summary.path,
                    state("Plugin_respHealth_resp_health_plugin.db"), state("db_huawei_research.db"),
                ).toJava(Boolean::class.javaObjectType)
                return ResearchRefresh(changed, missing, failures)
            } finally {
                directory.deleteRecursively()
            }
        }

        private fun writeFullExport(context: Context, output: File): String? {
            val names = researchDatabaseNames()
            val apk = context.packageManager.getApplicationInfo(RESEARCH_PACKAGE, 0).sourceDir
            val apkRange = panelPython(context).callAttr("research_cipher_apk_range", apk).toString()
            val skipped = mutableListOf<Pair<String, String>>()
            val researchSession = ResearchSession()
            val diagnostics = mutableListOf<String>()
            ZipOutputStream(output.outputStream().buffered()).use { zip ->
                withTemp(context) { health ->
                    writeDecrypted(context, health)
                    addDatabase(zip, health, "huawei-health/hihealth_003.sqlite")
                }
                for (name in names) {
                    withTemp(context) { clear ->
                        val startedAt = android.os.SystemClock.elapsedRealtime()
                        diagnostics += "[$name]"
                        val result = runCatching {
                            writeResearchDatabase(context, name, apkRange, clear, researchSession, diagnostics::add)
                        }
                        if (result.isSuccess) {
                            addDatabase(zip, clear, "huawei-research/$name")
                            diagnostics += "结果：SQLite 校验通过，${clear.length()} 字节"
                        } else {
                            var rawSaved = false
                            try {
                                withResearchFiles(context, name) { raw ->
                                    raw.parentFile!!.listFiles().orEmpty().forEach { file ->
                                        addDatabase(zip, file, "huawei-research-unresolved/${file.name}")
                                        diagnostics += "保留快照：${file.name}，${file.length()} 字节"
                                    }
                                    rawSaved = true
                                }
                            } catch (error: SyncError) {
                                diagnostics += "原始快照失败：${error.message}"
                            }
                            val reason = result.exceptionOrNull()?.message ?: "未知错误"
                            diagnostics += "结果：明文导出失败，${result.exceptionOrNull()?.javaClass?.simpleName}，$reason"
                            skipped += name to "$reason · ${if (rawSaved) "已保留原库及日志" else "未能取得稳定快照"}"
                        }
                        diagnostics += "耗时：${android.os.SystemClock.elapsedRealtime() - startedAt} ms"
                        diagnostics += ""
                    }
                }
                if (skipped.isNotEmpty()) {
                    val report = buildString {
                        appendLine("以下数据库未取得已验证的明文。已保留的原始文件位于 huawei-research-unresolved。请打开对应研究页面后重试：")
                        for ((name, reason) in skipped) {
                            appendLine("- $name: $reason")
                        }
                    }
                    zip.putNextEntry(ZipEntry("huawei-research/_EXPORT_SKIPPED.txt"))
                    zip.write(report.toByteArray(Charsets.UTF_8))
                    zip.closeEntry()
                }
                zip.putNextEntry(ZipEntry("huawei-research/_EXPORT_REPORT.txt"))
                val report = "研究库：${names.size}；已验证明文：${names.size - skipped.size}；未解密：${skipped.size}\n\n" +
                    diagnostics.joinToString("\n")
                zip.write(report.toByteArray(Charsets.UTF_8))
                zip.closeEntry()
                if (researchDatabaseNames() != names) throw SyncError("导出期间研究数据库目录发生变化，请重试")
            }
            if (skipped.isEmpty()) return null
            val skippedNames = skipped.joinToString("、") { it.first }
            return "已保存部分解密的导出包（${skipped.size} 个研究库未解密：$skippedNames）"
        }

        private fun addDatabase(zip: ZipOutputStream, file: File, entry: String) {
            zip.putNextEntry(ZipEntry(entry))
            file.inputStream().use { it.copyTo(zip) }
            zip.closeEntry()
        }

        private fun writeResearchDatabase(context: Context, name: String, apkRange: String, output: File, session: ResearchSession, diagnostic: (String) -> Unit) =
            withTemp(context) { snapshot ->
                val cache = KeyCache.forResearchDatabase(context, name)
                val cachedHex = cache.loadHex()
                diagnostic("缓存密钥：${if (cachedHex == null) "无" else "有，待验证"}")
                fun recover(process: String) = HuaweiHealthSync.snapshotAndResolveKey(
                    context, snapshot, cachedHex, false,
                    sourcePath = "$RESEARCH_DIRECTORY/$name",
                    researchProcess = process,
                    researchApkRange = apkRange,
                    onDiagnostic = diagnostic,
                ) {}
                fun recoverEither(): HuaweiHealthSync.SnapshotResult = try {
                    recover(RESEARCH_PACKAGE)
                } catch (_: SyncError) {
                    recover("$RESEARCH_PACKAGE:plugin")
                }
                val result = try {
                    recoverEither()
                } catch (error: SyncError) {
                    if (error.message?.contains("WAL/Journal") == true) {
                        diagnostic("存在 WAL 或 Journal，尝试合并明文快照")
                        withResearchFiles(context, name) { raw ->
                            panelPython(context).callAttr("merge_plain_research_snapshot", raw.path, output.path)
                        }
                        return@withTemp
                    }
                    val woke = session.wake()
                    diagnostic("后台启动：${if (woke) "成功，重试取钥" else "未启动或已尝试"}")
                    if (!woke) throw error
                    try {
                        recoverEither()
                    } catch (_: SyncError) {
                        diagnostic("后台启动后首次取钥失败，等待后再试")
                        Thread.sleep(1500)
                        recoverEither()
                    }
                }
                snapshot.inputStream().buffered().use { source ->
                    output.outputStream().buffered().use { target ->
                        if (result.isPlain) source.copyTo(target)
                        else {
                            val key = DatabaseDecryptor.rawKey(result.effectiveKeyHex.orEmpty())
                            try {
                                DatabaseDecryptor.decrypt(source, target, key)
                            } finally {
                                key.fill(0)
                            }
                        }
                    }
                }
                PanelSyncManager.normalizeSqliteHeader(output)
                panelPython(context).callAttr("verify_exported_sqlite", output.path)
                if (result.recoveredNewKey) result.effectiveKeyHex?.let(cache::saveHex)
            }

        private fun writeDecrypted(context: Context, output: File) = withTemp(context) { snapshot ->
            val cache = KeyCache(context)
            val result = HuaweiHealthSync.snapshotAndResolveKey(context, snapshot, cache.loadHex(), false) {}
            snapshot.inputStream().buffered().use { source ->
                output.outputStream().buffered().use { target ->
                    if (result.isPlain) {
                        source.copyTo(target)
                    } else {
                        val raw = DatabaseDecryptor.rawKey(result.effectiveKeyHex.orEmpty())
                        try {
                            DatabaseDecryptor.decrypt(source, target, raw)
                        } finally {
                            raw.fill(0)
                        }
                    }
                }
            }
            PanelSyncManager.normalizeSqliteHeader(output)
            panelPython(context).callAttr("verify_exported_sqlite", output.path)
            if (result.recoveredNewKey) result.effectiveKeyHex?.let(cache::saveHex)
        }
    }
}
