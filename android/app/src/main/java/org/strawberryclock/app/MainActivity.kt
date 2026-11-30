package org.strawberryclock.app

import android.os.Bundle
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.safeDrawing
import androidx.compose.foundation.layout.windowInsetsPadding
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.Forum
import androidx.compose.material.icons.rounded.Palette
import androidx.compose.material.icons.rounded.Settings
import androidx.compose.material.icons.rounded.SettingsRemote
import androidx.compose.material3.Icon
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.NavigationBarItemDefaults
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.repeatOnLifecycle
import androidx.lifecycle.viewmodel.compose.viewModel
import org.strawberryclock.app.ui.AppViewModel
import org.strawberryclock.app.ui.AskLogScreen
import org.strawberryclock.app.ui.GalleryScreen
import org.strawberryclock.app.ui.RemoteScreen
import org.strawberryclock.app.ui.SettingsScreen
import org.strawberryclock.app.ui.SetupScreen
import org.strawberryclock.app.ui.theme.LocalBerry
import org.strawberryclock.app.ui.theme.StrawberryTheme

class MainActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        enableEdgeToEdge()
        setContent { StrawberryTheme { StrawberryApp() } }
    }
}

private enum class Tab(val label: String) { REMOTE("Remote"), LOG("Ask log"), PICTURES("Pictures"), SETTINGS("Settings") }

/** Runs [block] while the screen is at least STARTED (pauses in the background). */
@Composable
private fun WhileStarted(key: Any?, block: suspend () -> Unit) {
    val lifecycle = LocalLifecycleOwner.current.lifecycle
    LaunchedEffect(lifecycle, key) { lifecycle.repeatOnLifecycle(Lifecycle.State.STARTED) { block() } }
}

@Composable
fun StrawberryApp(vm: AppViewModel = viewModel()) {
    val p = LocalBerry.current
    val settings by vm.settings.collectAsStateWithLifecycle()
    Box(Modifier.fillMaxSize().background(p.background)) {
        if (!settings.isConfigured) {
            SetupScreen(vm::testConnection, vm::saveSettings, Modifier.windowInsetsPadding(WindowInsets.safeDrawing))
            return@Box
        }
        var tab by rememberSaveable { mutableIntStateOf(0) }
        val remote by vm.remote.collectAsStateWithLifecycle()
        val log by vm.log.collectAsStateWithLifecycle()
        val gallery by vm.gallery.collectAsStateWithLifecycle()
        val playingClip by vm.clips.current.collectAsStateWithLifecycle()
        val failedClip by vm.clips.failed.collectAsStateWithLifecycle()
        val snackbar = remember { SnackbarHostState() }

        LaunchedEffect(Unit) { vm.messages.collect { snackbar.showSnackbar(it) } }
        // Status polling keeps the header and remote fresh on every tab.
        WhileStarted(settings) { vm.pollStatus() }
        if (Tab.entries[tab] == Tab.LOG) WhileStarted(settings) { vm.pollAsks() }

        Scaffold(
            containerColor = Color.Transparent,
            snackbarHost = { SnackbarHost(snackbar) },
            bottomBar = {
                NavigationBar(containerColor = MaterialTheme.colorScheme.surface, tonalElevation = 0.dp) {
                    Tab.entries.forEachIndexed { i, t ->
                        NavigationBarItem(
                            selected = tab == i,
                            onClick = { tab = i },
                            icon = {
                                Icon(
                                    when (t) {
                                        Tab.REMOTE -> Icons.Rounded.SettingsRemote
                                        Tab.LOG -> Icons.Rounded.Forum
                                        Tab.PICTURES -> Icons.Rounded.Palette
                                        Tab.SETTINGS -> Icons.Rounded.Settings
                                    }, null,
                                )
                            },
                            label = { Text(t.label) },
                            colors = NavigationBarItemDefaults.colors(indicatorColor = MaterialTheme.colorScheme.primaryContainer),
                        )
                    }
                }
            },
        ) { inner ->
            val mod = Modifier.padding(inner)
            when (Tab.entries[tab]) {
                Tab.REMOTE -> RemoteScreen(remote, vm::play, vm::stop, vm::next, vm::volume, mod)
                Tab.LOG -> AskLogScreen(
                    state = log,
                    playingId = playingClip,
                    failedId = failedClip,
                    clipProgress = vm.clips::progress,
                    kidName = remote.status?.kidName?.takeIf { it.isNotBlank() } ?: "your child",
                    onRefresh = vm::pullRefresh,
                    onLoadMore = vm::loadMore,
                    onToggleClip = vm::toggleClip,
                    onDelete = vm::deleteAsk,
                    modifier = mod,
                )
                Tab.PICTURES -> GalleryScreen(
                    state = gallery,
                    kidName = remote.status?.kidName?.takeIf { it.isNotBlank() } ?: "your child",
                    load = vm::picture,
                    onRefresh = { vm.refreshGallery() },
                    onDelete = vm::deleteCreation,
                    modifier = mod,
                )
                Tab.SETTINGS -> SettingsScreen(settings, remote.status, vm::testConnection, vm::saveSettings, mod)
            }
        }
    }
}

