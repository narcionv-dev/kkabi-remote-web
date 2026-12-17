package com.kkabi.remoteweb.torrent

import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.nio.file.AtomicMoveNotSupportedException
import java.nio.file.Files
import java.nio.file.StandardCopyOption

/**
 * 토렌트 작업 메타데이터·리줌 데이터 저장소 (순수 Kotlin, Android 타입 없음).
 *
 * - 메타데이터: `filesDir/torrents/tasks.json` — **원자적 쓰기**(같은 폴더 `tasks.json.tmp`에 쓰고
 *   fsync 뒤 rename). 내용은 [TorrentPolicy.encodeRecords]가 허용 필드만 담는다
 *   (원본 마그넷·URL·트래커·passkey 저장 안 함).
 * - 리줌 데이터: `filesDir/torrents/session/<id>.fastresume` — 앱 내부 저장소에만 두고
 *   밖으로 내보내거나 결과·로그에 넣지 않는다.
 * - 다운로드 파일: `getExternalFilesDir(DIRECTORY_DOWNLOADS)/torrents/<taskId>/` (외부 저장소가
 *   없으면 `filesDir/torrents/<taskId>/`로 폴백하며 [storage]가 `internal`이 된다). 권한 0.
 */
class TorrentStore(
    val metaDir: File,
    val downloadRoot: File,
    /** `external` 또는 `internal` — 내부 저장소 폴백이면 `internal`. */
    val storage: String = "external",
) {

    val tasksFile: File get() = File(metaDir, TASKS_FILE_NAME)

    val sessionDir: File get() = File(metaDir, SESSION_DIR_NAME)

    /** `tasks.json`을 읽는다. 파일이 없거나 깨졌으면 빈 목록(예외를 던지지 않는다). */
    fun load(): List<TorrentRecord> {
        return try {
            if (!tasksFile.isFile) return emptyList()
            val text = tasksFile.readText(Charsets.UTF_8)
            TorrentPolicy.decodeRecords(text)
        } catch (e: Exception) {
            emptyList()
        }
    }

    /** 작업 목록을 원자적으로 저장한다. 성공하면 true. */
    fun save(records: List<TorrentRecord>): Boolean {
        val payload = TorrentPolicy.encodeRecords(records).toByteArray(Charsets.UTF_8)
        return writeAtomic(tasksFile, payload)
    }

    /** 작업별 다운로드 폴더 `<downloadRoot>/<id>` — 없으면 만든다. id가 틀리면 null. */
    fun ensureTaskDir(taskId: String): File? {
        val dir = TorrentPolicy.taskDir(downloadRoot, taskId) ?: return null
        return try {
            if (!dir.exists() && !dir.mkdirs()) return null
            if (!dir.isDirectory) null else dir
        } catch (e: Exception) {
            null
        }
    }

    /** 작업별 다운로드 폴더(만들지 않고 경로만). id가 틀리거나 root 밖이면 null. */
    fun taskDir(taskId: String): File? = TorrentPolicy.taskDir(downloadRoot, taskId)

    /** 리줌 데이터 파일 경로(아직 없을 수 있음). id가 틀리면 null. */
    fun fastResumeFile(taskId: String): File? {
        if (!TorrentPolicy.isValidId(taskId)) return null
        return File(sessionDir, "$taskId.fastresume")
    }

    /** 리줌 데이터 쓰기(원자적). 성공하면 true. */
    fun writeFastResume(taskId: String, bytes: ByteArray): Boolean {
        val file = fastResumeFile(taskId) ?: return false
        return writeAtomic(file, bytes)
    }

    /** 리줌 데이터 읽기. 없거나 읽지 못하면 null. */
    fun readFastResume(taskId: String): ByteArray? {
        val file = fastResumeFile(taskId) ?: return null
        return try {
            if (!file.isFile) null else FileInputStream(file).use { it.readBytes() }
        } catch (e: Exception) {
            null
        }
    }

    /** 리줌 데이터 삭제. 없으면 true. */
    fun deleteFastResume(taskId: String): Boolean {
        val file = fastResumeFile(taskId) ?: return false
        return try {
            !file.exists() || file.delete()
        } catch (e: Exception) {
            false
        }
    }

    /**
     * 작업 폴더 삭제(`deleteFiles:true`). canonical 검증을 통과한 `<downloadRoot>/<id>`만 지우고
     * 심볼릭 링크는 따라가지 않는다. 폴더가 없으면 true.
     */
    fun deleteTaskFiles(taskId: String): Boolean {
        if (!TorrentPolicy.isValidId(taskId)) return false
        return TorrentPolicy.deleteTaskDir(downloadRoot, taskId)
    }

    /** 임시 파일에 쓰고 fsync한 뒤 rename한다(중간에 죽어도 반쪽 파일이 남지 않게). */
    private fun writeAtomic(target: File, bytes: ByteArray): Boolean {
        return try {
            val parent = target.parentFile ?: return false
            if (!parent.exists() && !parent.mkdirs()) return false
            val tmp = File(parent, target.name + ".tmp")
            FileOutputStream(tmp).use { out ->
                out.write(bytes)
                out.flush()
                runCatching { out.fd.sync() }
            }
            try {
                Files.move(
                    tmp.toPath(),
                    target.toPath(),
                    StandardCopyOption.REPLACE_EXISTING,
                    StandardCopyOption.ATOMIC_MOVE,
                )
            } catch (e: AtomicMoveNotSupportedException) {
                Files.move(tmp.toPath(), target.toPath(), StandardCopyOption.REPLACE_EXISTING)
            }
            true
        } catch (e: Exception) {
            false
        }
    }

    companion object {
        const val TASKS_FILE_NAME = "tasks.json"
        const val SESSION_DIR_NAME = "session"
    }
}
