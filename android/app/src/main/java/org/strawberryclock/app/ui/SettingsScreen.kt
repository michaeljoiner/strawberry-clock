package org.strawberryclock.app.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.CheckCircle
import androidx.compose.material.icons.rounded.ErrorOutline
import androidx.compose.material.icons.rounded.Key
import androidx.compose.material.icons.rounded.Router
import androidx.compose.material.icons.rounded.Visibility
import androidx.compose.material.icons.rounded.VisibilityOff
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.input.VisualTransformation
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import org.strawberryclock.app.data.ClockSettings
import org.strawberryclock.app.data.ClockStatus
import org.strawberryclock.app.data.Health
import org.strawberryclock.app.ui.theme.LocalBerry
import kotlinx.coroutines.launch

private sealed interface TestState {
    data object Idle : TestState
    data object Running : TestState
    data class Ok(val health: Health) : TestState
    data class Failed(val message: String) : TestState
}

/** Address + token form with a "connect" step that checks both before saving. */
@Composable
private fun ConnectionForm(
    initial: ClockSettings,
    buttonText: String,
    onTest: suspend (ClockSettings) -> Result<Health>,
    onSaved: (ClockSettings) -> Unit,
) {
    val p = LocalBerry.current
    var address by rememberSaveable { mutableStateOf(initial.address.ifBlank { "strawberry.local" }) }
    var token by rememberSaveable { mutableStateOf(initial.token) }
    var showToken by remember { mutableStateOf(false) }
    var test by remember { mutableStateOf<TestState>(TestState.Idle) }
    val scope = rememberCoroutineScope()

    Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
        OutlinedTextField(
            value = address, onValueChange = { address = it; test = TestState.Idle },
            label = { Text("Clock address") },
            supportingText = { Text("Hostname or IP on your Wi-Fi, like strawberry.local or the clock's IP address (port 8787 is assumed)") },
            leadingIcon = { Icon(Icons.Rounded.Router, null) },
            singleLine = true, shape = RoundedCornerShape(20.dp), modifier = Modifier.fillMaxWidth(),
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri),
        )
        OutlinedTextField(
            value = token, onValueChange = { token = it; test = TestState.Idle },
            label = { Text("API token") },
            supportingText = { Text("On the clock at /data/strawberry/api_token") },
            leadingIcon = { Icon(Icons.Rounded.Key, null) },
            trailingIcon = {
                IconButton(onClick = { showToken = !showToken }) {
                    Icon(if (showToken) Icons.Rounded.VisibilityOff else Icons.Rounded.Visibility, if (showToken) "Hide token" else "Show token")
                }
            },
            visualTransformation = if (showToken) VisualTransformation.None else PasswordVisualTransformation(),
            singleLine = true, shape = RoundedCornerShape(20.dp), modifier = Modifier.fillMaxWidth(),
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
        )
        when (val t = test) {
            is TestState.Ok -> Row(verticalAlignment = Alignment.CenterVertically) {
                Icon(Icons.Rounded.CheckCircle, null, tint = p.leaf)
                Spacer(Modifier.width(8.dp))
                Text("Connected to ${t.health.name ?: "Strawberry"}", color = p.text, style = MaterialTheme.typography.bodyMedium)
            }
            is TestState.Failed -> Row(verticalAlignment = Alignment.CenterVertically) {
                Icon(Icons.Rounded.ErrorOutline, null, tint = MaterialTheme.colorScheme.error)
                Spacer(Modifier.width(8.dp))
                Text(t.message, color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodyMedium)
            }
            else -> {}
        }
        Button(
            onClick = {
                val s = ClockSettings(address.trim(), token.trim())
                test = TestState.Running
                scope.launch {
                    onTest(s).fold(
                        onSuccess = { test = TestState.Ok(it); onSaved(s) },
                        onFailure = { test = TestState.Failed(it.friendly()) },
                    )
                }
            },
            enabled = address.isNotBlank() && token.isNotBlank() && test != TestState.Running,
            modifier = Modifier.fillMaxWidth().height(56.dp),
            shape = RoundedCornerShape(20.dp),
        ) {
            if (test == TestState.Running) CircularProgressIndicator(Modifier.size(22.dp), strokeWidth = 2.5.dp, color = MaterialTheme.colorScheme.onPrimary)
            else Text(buttonText, style = MaterialTheme.typography.titleMedium)
        }
    }
}

@Composable
fun SetupScreen(onTest: suspend (ClockSettings) -> Result<Health>, onSaved: (ClockSettings) -> Unit, modifier: Modifier = Modifier) {
    val p = LocalBerry.current
    Column(
        modifier.fillMaxSize().verticalScroll(rememberScrollState()).imePadding().padding(24.dp),
        horizontalAlignment = Alignment.CenterHorizontally,
    ) {
        Spacer(Modifier.height(32.dp))
        BerryCharacter(Modifier.size(140.dp))
        Spacer(Modifier.height(16.dp))
        Text("Hi! Let's find Strawberry", style = MaterialTheme.typography.headlineMedium, color = p.text, textAlign = TextAlign.Center)
        Spacer(Modifier.height(6.dp))
        Text(
            "Connect to the clock on your home Wi-Fi to see what's playing, control it, and hear what your child asked.",
            style = MaterialTheme.typography.bodyLarge, color = p.textMuted, textAlign = TextAlign.Center,
        )
        Spacer(Modifier.height(24.dp))
        BerryCard {
            ConnectionForm(ClockSettings("", ""), "Connect", onTest, onSaved)
        }
        Spacer(Modifier.height(12.dp))
        Text("Type \"demo\" as the address to try the app without a clock.", style = MaterialTheme.typography.bodySmall, color = p.textMuted, textAlign = TextAlign.Center)
    }
}

@Composable
fun SettingsScreen(
    settings: ClockSettings,
    status: ClockStatus?,
    onTest: suspend (ClockSettings) -> Result<Health>,
    onSaved: (ClockSettings) -> Unit,
    modifier: Modifier = Modifier,
) {
    val p = LocalBerry.current
    Column(
        modifier.fillMaxSize().verticalScroll(rememberScrollState()).imePadding().padding(bottom = 24.dp),
        verticalArrangement = Arrangement.spacedBy(16.dp),
    ) {
        BerryHeader("Settings", "Connection to the clock", null, Modifier.padding(top = 8.dp))
        BerryCard(Modifier.padding(horizontal = 16.dp)) {
            Text("Clock connection", style = MaterialTheme.typography.titleLarge, color = p.text)
            Spacer(Modifier.height(12.dp))
            ConnectionForm(settings, "Test and save", onTest, onSaved)
        }
        if (status != null) {
            BerryCard(Modifier.padding(horizontal = 16.dp)) {
                Text("About this clock", style = MaterialTheme.typography.titleLarge, color = p.text)
                Spacer(Modifier.height(8.dp))
                InfoRow("Assistant", status.assistantName ?: "Strawberry")
                InfoRow("Kid", status.kidName ?: "–")
                InfoRow("Mood", status.mood ?: "–")
                InfoRow("Bedtime mode", if (status.bedtime) "On" else "Off")
                status.uptimeS?.let { InfoRow("Up for", formatUptime(it)) }
            }
        }
    }
}

@Composable
private fun InfoRow(label: String, value: String) {
    val p = LocalBerry.current
    Row(Modifier.fillMaxWidth().padding(vertical = 6.dp)) {
        Text(label, style = MaterialTheme.typography.bodyLarge, color = p.textMuted, modifier = Modifier.weight(1f))
        Text(value, style = MaterialTheme.typography.bodyLarge, color = p.text)
    }
}

private fun formatUptime(s: Long): String {
    val d = s / 86400; val h = (s % 86400) / 3600; val m = (s % 3600) / 60
    return when {
        d > 0 -> "${d}d ${h}h"
        h > 0 -> "${h}h ${m}m"
        else -> "${m}m"
    }
}
