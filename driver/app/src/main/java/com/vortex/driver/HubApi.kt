package com.vortex.driver

import android.content.Context
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.IOException
import java.util.concurrent.TimeUnit

/** The hub answered, but refused. [code] is the HTTP status. */
class HubError(val code: Int, message: String) : RuntimeException(message)

/**
 * V5.43: account access through a hub, so this phone never holds the
 * database token (which gives full control of every account on it).
 *
 * Signing in uses the username + password once. Everything after that uses
 * this device's own credentials, which only reach devices on its account and
 * stop working when the device is removed from the dashboard.
 *
 * Blocking; call from a background thread.
 */
object HubApi {

    private val http: OkHttpClient by lazy {
        OkHttpClient.Builder()
            .connectTimeout(8, TimeUnit.SECONDS)
            .callTimeout(20, TimeUnit.SECONDS)
            .followRedirects(false)
            .followSslRedirects(false)
            .build()
    }

    /** [cookie] is the short-lived session used to enroll this phone. */
    data class Session(
        val userId: Long, val username: String, val isAdmin: Boolean, val cookie: String,
    )

    /** Null if [baseUrl] is a reachable Vortex hub, otherwise the reason. */
    fun probe(baseUrl: String): String? = try {
        val (j, _) = send("GET", baseUrl, "/health", null, emptyMap())
        if (j.optString("status") == "up") null else "That address isn't a Vortex hub."
    } catch (e: Exception) { e.message ?: e.javaClass.simpleName }

    fun signIn(baseUrl: String, username: String, password: String): Session =
        session(baseUrl, "/api/session-login",
                JSONObject().put("username", username).put("password", password))

    fun register(baseUrl: String, username: String, password: String, invite: String): Session =
        session(baseUrl, "/api/session-register",
                JSONObject().put("username", username).put("password", password)
                    .put("invite", invite))

    private fun session(baseUrl: String, path: String, body: JSONObject): Session {
        val (j, cookies) = send("POST", baseUrl, path, body, emptyMap())
        val cookie = cookies.firstOrNull { it.startsWith("vortex_session=") }
            ?.substringBefore(';')
            ?: throw IOException("The hub didn't start a session. Is it up to date?")
        return Session(j.getLong("user_id"), j.getString("username"),
                       j.optBoolean("is_admin"), cookie)
    }

    /** Add this phone to the signed-in account and save its credentials.
     *  Keeps the existing ones when they already belong to that account. */
    fun ensureEnrolled(ctx: Context, baseUrl: String, s: Session, name: String): String {
        val id = Prefs.deviceId(ctx)
        val tok = Prefs.deviceToken(ctx)
        if (!id.isNullOrBlank() && !tok.isNullOrBlank()) {
            try {
                val (j, _) = send("GET", baseUrl, "/api/account/devices", null, deviceHeaders(id, tok))
                if (j.optLong("user_id") == s.userId) {
                    Prefs.saveDevice(ctx, id, tok, name, listOf(baseUrl))
                    return id
                }
            } catch (e: HubError) {
                if (e.code != 403) throw e      // 403: removed, or another account
            }
        }
        val (j, _) = send("POST", baseUrl, "/api/session-enroll",
                          JSONObject().put("device_name", name), mapOf("Cookie" to s.cookie))
        val newId = j.getString("device_id")
        Prefs.saveDevice(ctx, newId, j.getString("token"), j.optString("name", name),
                         listOf(baseUrl) + strings(j.optJSONArray("nodes")))
        return newId
    }

    /** Call an endpoint as this device, trying each known hub in turn. */
    fun asDevice(ctx: Context, method: String, path: String, body: JSONObject? = null): JSONObject {
        val id = Prefs.deviceId(ctx).orEmpty()
        val tok = Prefs.deviceToken(ctx).orEmpty()
        if (id.isBlank() || tok.isBlank()) throw IOException("This phone isn't signed in.")
        var last: Exception = IOException("No hub address is set. Open Connection setup.")
        for (base in Prefs.hubUrls(ctx)) {
            try {
                return send(method, base, path, body, deviceHeaders(id, tok)).first
            } catch (e: HubError) {
                if (e.code < 500) throw e       // a real answer; others will agree
                last = e
            } catch (e: IOException) {
                last = e
            }
        }
        throw last
    }

    fun strings(a: JSONArray?): List<String> =
        if (a == null) emptyList()
        else (0 until a.length()).mapNotNull { a.optString(it).takeIf(String::isNotBlank) }

    private fun deviceHeaders(id: String, token: String) =
        mapOf("X-Vortex-Device" to id, "X-Vortex-Token" to token)

    private fun send(
        method: String, baseUrl: String, path: String, body: JSONObject?,
        headers: Map<String, String>,
    ): Pair<JSONObject, List<String>> {
        val url = baseUrl.trimEnd('/') + path
        if (!NetGuard.isAllowed(url)) {
            throw IOException("Use an https:// address. Plain http:// only works on your own network.")
        }
        val req = Request.Builder().url(url)
        for ((k, v) in headers) req.header(k, v)
        req.method(method, body?.toString()?.toRequestBody("application/json".toMediaType()))
        http.newCall(req.build()).execute().use { rsp ->
            val text = rsp.body?.string().orEmpty()
            val json = try { JSONObject(text) } catch (_: Exception) { null }
            if (!rsp.isSuccessful) {
                throw HubError(rsp.code, json?.optString("detail")?.takeIf { it.isNotBlank() }
                    ?: "The hub answered HTTP ${rsp.code}.")
            }
            return (json ?: throw IOException("That address isn't a Vortex hub.")) to
                rsp.headers("Set-Cookie")
        }
    }
}
