package app.duosub.tablet

import android.content.Context
import android.os.Environment

class TabletSettings(context: Context) {
    private val prefs = context.getSharedPreferences("tablet", Context.MODE_PRIVATE)
    val address: PcAddress? get() = prefs.getString("address", null)?.let { PcAddress(it) }
    val token: String? get() = prefs.getString("token", null)
    var storage: String?
        get() = prefs.getString("storage", null)
        set(value) { check(prefs.edit().putString("storage", value).commit()) }
    var moving: String?
        get() = prefs.getString("moving", null)
        set(value) { check(prefs.edit().putString("moving", value).commit()) }
    var skipSeconds: Int
        get() = prefs.getInt("skip", 5)
        set(value) { require(value == 5 || value == 10); prefs.edit().putInt("skip", value).apply() }
    fun pair(address: PcAddress, token: String) {
        check(prefs.edit().putString("address", address.base).putString("token", token).commit())
    }
    fun unpair() { check(prefs.edit().remove("address").remove("token").commit()) }
    fun playbackPosition(key: String): Long = prefs.getLong(key, 0)
    fun savePlaybackPosition(key: String, positionMs: Long) {
        check(prefs.edit().putLong(key, positionMs.coerceAtLeast(0)).commit())
    }
    fun client() = TabletClient(requireNotNull(address), requireNotNull(token))
    companion object {
        fun volumes(context: Context): List<StorageVolume> = context.getExternalFilesDirs(null)
            .filterNotNull().filter { Environment.getExternalStorageState(it) == Environment.MEDIA_MOUNTED }
            .map { StorageVolume(it, Environment.isExternalStorageRemovable(it)) }
            .ifEmpty { listOf(StorageVolume(context.filesDir, false)) }
    }
}
