package com.vortex.driver

import java.net.URI

/**
 * V5.43: which addresses may be contacted without encryption.
 *
 * Android blocks plain `ws://` / `http://` by default, which also blocked
 * the direct device-to-device connections this app is built on. The manifest
 * now allows it, and because Android's own setting can't be limited to
 * "local network only", this does: unencrypted traffic is allowed to private
 * and Tailscale addresses, never across the internet.
 */
object NetGuard {

    fun isAllowed(url: String): Boolean {
        val u = try { URI(url.trim()) } catch (_: Exception) { return false }
        val host = u.host ?: return false
        return when (u.scheme?.lowercase()) {
            "https", "wss" -> true
            "http", "ws" -> isLocalHost(host)
            else -> false
        }
    }

    private fun isLocalHost(host: String): Boolean {
        val h = host.lowercase()
        if (h == "localhost" || h.endsWith(".local")) return true
        val parts = h.split('.')
        if (parts.size != 4) return false
        val o = parts.map { it.toIntOrNull()?.takeIf { n -> n in 0..255 } ?: return false }
        return o[0] == 10 || o[0] == 127 ||
            (o[0] == 172 && o[1] in 16..31) ||
            (o[0] == 192 && o[1] == 168) ||
            (o[0] == 169 && o[1] == 254) ||
            (o[0] == 100 && o[1] in 64..127)       // Tailscale
    }
}
