package com.vortex.driver

import android.content.Intent
import android.os.Bundle
import android.view.View
import androidx.appcompat.app.AppCompatActivity
import com.vortex.driver.databinding.ActivitySetupBinding
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.cancel
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/**
 * Connection setup. Normally this is one thing: your hub's address. The hub
 * keeps the database token, and this phone signs in with a username and
 * password like any browser would (V5.43).
 *
 * The database fields are for the older direct mode, where the phone holds
 * the database token itself and needs no hub on the same Wi-Fi. That token
 * controls every account, so it only belongs on the owner's own phones.
 */
class SetupActivity : AppCompatActivity() {

    private lateinit var b: ActivitySetupBinding
    private val scope = CoroutineScope(Dispatchers.Main + Job())

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        b = ActivitySetupBinding.inflate(layoutInflater)
        setContentView(b.root)
        b.tursoUrl.setText(Prefs.tursoUrl(this) ?: "")
        b.tursoToken.setText(Prefs.tursoToken(this) ?: "")
        b.relayUrl.setText(Prefs.bootstrapUrl(this) ?: "")
        b.saveBtn.setOnClickListener { check(save = true) }
        b.testBtn.setOnClickListener { check(save = false) }
    }

    override fun onDestroy() { scope.cancel(); super.onDestroy() }

    private data class Form(val hub: String, val dbUrl: String, val dbToken: String) {
        val direct: Boolean get() = dbUrl.isNotEmpty()
    }

    private fun check(save: Boolean) {
        val form = readForm() ?: return
        setBusy(true)
        setStatus("Checking connection…", err = false)
        scope.launch {
            val problem = if (form.direct) probe(form.dbUrl, form.dbToken)
                          else withContext(Dispatchers.IO) { HubApi.probe(form.hub) }
            setBusy(false)
            when {
                problem != null -> setStatus("Couldn't connect: $problem", err = true)
                save -> saveAndContinue(form)
                else -> setStatus("Connection OK. Ready to save.", err = false)
            }
        }
    }

    private fun saveAndContinue(form: Form) {
        if (form.direct) Prefs.saveTurso(this, form.dbUrl, form.dbToken)
        else             Prefs.clearTurso(this)
        if (form.hub.isNotEmpty()) Prefs.saveRelay(this, form.hub)
        else                       Prefs.clearRelay(this)
        // The background service picks its connection when it starts, and
        // the old sign-in may belong to a different hub.
        stopService(Intent(this, DriverService::class.java))
        Prefs.clearSession(this)
        val i = Intent(this, SignInActivity::class.java)
        i.flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK
        startActivity(i)
        finish()
    }

    /** Returns null on success, error string on failure. */
    private suspend fun probe(url: String, token: String): String? =
        withContext(Dispatchers.IO) {
            try {
                TursoClient(url, token).execute("SELECT 1")
                null
            } catch (e: TursoError) { e.message ?: "unknown error" }
            catch (e: Throwable)    { "${e.javaClass.simpleName}: ${e.message ?: ""}" }
        }

    private fun readForm(): Form? {
        val f = Form(
            hub = b.relayUrl.text.toString().trim().trimEnd('/'),
            dbUrl = b.tursoUrl.text.toString().trim(),
            dbToken = b.tursoToken.text.toString().trim(),
        )
        val problem = when {
            f.dbUrl.isEmpty() != f.dbToken.isEmpty() ->
                "Fill in both database fields, or leave both empty."
            f.hub.isEmpty() && !f.direct -> "Enter your hub's address."
            f.hub.isNotEmpty() && !NetGuard.isAllowed(f.hub) ->
                "The hub address must start with https://. Plain http:// only works on your own network."
            f.direct && listOf("libsql://", "https://", "http://", "wss://")
                .none { f.dbUrl.startsWith(it) } ->
                "The database URL should start with libsql:// or https://."
            else -> null
        }
        if (problem != null) { setStatus(problem, err = true); return null }
        return f
    }

    private fun setStatus(text: String, err: Boolean) {
        b.statusText.text = text
        b.statusText.visibility = View.VISIBLE
        b.statusText.setTextColor(if (err) 0xFFEF4444.toInt() else 0xFF67E8F9.toInt())
    }
    private fun setBusy(busy: Boolean) {
        b.saveBtn.isEnabled = !busy
        b.testBtn.isEnabled = !busy
        b.progress.visibility = if (busy) View.VISIBLE else View.GONE
    }
}
