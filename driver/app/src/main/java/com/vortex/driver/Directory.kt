package com.vortex.driver

import android.content.Context
import org.json.JSONObject

/**
 * V5.43: one place that answers "where are my devices" and "what's queued",
 * whichever way this phone is set up:
 *
 *   - through a hub (the default), via [HubApi]
 *   - straight to the database, for phones that already have its token
 *     saved ([PeerRegistry] / [CommandQueue])
 *
 * Blocking; call from a background thread.
 */
object Directory {

    fun listFresh(ctx: Context): Map<String, PeerRegistry.PeerInfo> {
        tursoClientFrom(ctx)?.let { return PeerRegistry.listFresh(it) }
        val arr = HubApi.asDevice(ctx, "GET", "/api/account/peers").optJSONArray("peers")
            ?: return emptyMap()
        val out = LinkedHashMap<String, PeerRegistry.PeerInfo>()
        for (i in 0 until arr.length()) {
            val p = arr.optJSONObject(i) ?: continue
            val id = p.optString("device_id")
            out[id] = PeerRegistry.PeerInfo(
                deviceId = id,
                hosts = HubApi.strings(p.optJSONArray("hosts")),
                port = p.optInt("port"),
                ticket = p.optString("ticket"),
                updatedAt = p.optLong("updated_at"),
            )
        }
        return out
    }

    fun publish(ctx: Context, deviceId: String, ips: List<String>, port: Int, ticket: String) {
        val cli = tursoClientFrom(ctx)
        if (cli != null) {
            PeerRegistry.publish(cli, deviceId, ips.map { "$it:$port" }, port, ticket)
            return
        }
        HubApi.asDevice(ctx, "POST", "/api/device/peer", JSONObject()
            .put("hosts", org.json.JSONArray(ips)).put("port", port).put("ticket", ticket))
    }

    fun retract(ctx: Context, deviceId: String) {
        val cli = tursoClientFrom(ctx)
        if (cli != null) { PeerRegistry.retract(cli, deviceId); return }
        HubApi.asDevice(ctx, "POST", "/api/device/peer",
                        JSONObject().put("hosts", org.json.JSONArray()))
    }

    fun enqueue(ctx: Context, deviceId: String, op: String, args: JSONObject) {
        val cli = tursoClientFrom(ctx)
        if (cli != null) {
            CommandQueue.ensureSchema(cli)
            CommandQueue.enqueue(cli, deviceId, op, args,
                createdBy = Prefs.userId(ctx).takeIf { it > 0 }?.toString())
            return
        }
        HubApi.asDevice(ctx, "POST", "/api/account/commands", JSONObject()
            .put("device_id", deviceId).put("op", op).put("args", args))
    }

    fun pending(ctx: Context, deviceId: String): List<CommandQueue.Pending> {
        tursoClientFrom(ctx)?.let { return CommandQueue.pendingFor(it, deviceId) }
        val arr = HubApi.asDevice(ctx, "GET", "/api/device/commands").optJSONArray("commands")
            ?: return emptyList()
        return (0 until arr.length()).mapNotNull { i ->
            val c = arr.optJSONObject(i) ?: return@mapNotNull null
            val args = try { JSONObject(c.optString("args_json", "{}")) }
                       catch (_: Exception) { JSONObject() }
            CommandQueue.Pending(c.optLong("id"), c.optString("op"), args, c.optLong("created_at"))
        }
    }

    fun markDone(ctx: Context, id: Long, result: JSONObject? = null, error: String? = null) {
        val cli = tursoClientFrom(ctx)
        if (cli != null) { CommandQueue.markExecuted(cli, id, result, error); return }
        HubApi.asDevice(ctx, "POST", "/api/device/commands/$id/done",
                        JSONObject().put("result", result).put("error", error))
    }

    /** Keep the list of hub addresses current. Best-effort. */
    fun refreshHubs(ctx: Context) {
        val cli = tursoClientFrom(ctx)
        if (cli != null) {
            Prefs.saveRelayDiscovered(ctx, HubDiscovery.queryFreshest(cli))
            return
        }
        val nodes = try {
            HubApi.strings(HubApi.asDevice(ctx, "GET", "/api/nodes").optJSONArray("nodes"))
        } catch (_: Exception) { return }
        val id = Prefs.deviceId(ctx) ?: return
        val tok = Prefs.deviceToken(ctx) ?: return
        if (nodes.isNotEmpty()) Prefs.saveDevice(ctx, id, tok, Prefs.deviceName(ctx), nodes)
    }
}
