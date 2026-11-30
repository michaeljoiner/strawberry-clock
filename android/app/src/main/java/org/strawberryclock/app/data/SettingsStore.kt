package org.strawberryclock.app.data

import android.content.Context

data class ClockSettings(val address: String, val token: String) {
    val isConfigured get() = address.isNotBlank() && token.isNotBlank()
}

/** Address and token live in app-private prefs (not backed up; allowBackup=false). */
class SettingsStore(context: Context) {
    private val prefs = context.getSharedPreferences("clock", Context.MODE_PRIVATE)

    fun load() = ClockSettings(prefs.getString("address", "") ?: "", prefs.getString("token", "") ?: "")

    fun save(s: ClockSettings) {
        prefs.edit().putString("address", s.address.trim()).putString("token", s.token.trim()).apply()
    }
}
