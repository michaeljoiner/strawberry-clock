package org.strawberryclock.app.ui

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.DeleteOutline
import androidx.compose.material.icons.rounded.MoreVert
import androidx.compose.material.icons.rounded.PlayArrow
import androidx.compose.material.icons.rounded.Stop
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.FilledIconButton
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.IconButtonDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.derivedStateOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.text.font.FontStyle
import androidx.compose.ui.unit.dp
import org.strawberryclock.app.data.Ask
import org.strawberryclock.app.ui.theme.LocalBerry
import kotlinx.coroutines.delay
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.time.format.FormatStyle

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun AskLogScreen(
    state: AskLogState,
    playingId: String?,
    failedId: String?,
    clipProgress: () -> Float,
    kidName: String,
    onRefresh: () -> Unit,
    onLoadMore: () -> Unit,
    onToggleClip: (Ask) -> Unit,
    onDelete: (String) -> Unit,
    modifier: Modifier = Modifier,
) {
    val listState = rememberLazyListState()
    val nearEnd by remember {
        derivedStateOf {
            val last = listState.layoutInfo.visibleItemsInfo.lastOrNull()?.index ?: 0
            last >= listState.layoutInfo.totalItemsCount - 3
        }
    }
    LaunchedEffect(nearEnd, state.nextBefore) { if (nearEnd && state.nextBefore != null) onLoadMore() }

    val zone = remember { ZoneId.systemDefault() }
    val rows = remember(state.asks) { groupByDay(state.asks, zone) }

    PullToRefreshBox(isRefreshing = state.refreshing, onRefresh = onRefresh, modifier = modifier.fillMaxSize()) {
        LazyColumn(
            state = listState,
            modifier = Modifier.fillMaxSize(),
            contentPadding = PaddingValues(bottom = 24.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            item(key = "header") {
                BerryHeader(
                    title = "Ask log",
                    subtitle = "What $kidName asked and what Strawberry did",
                    online = null,
                    modifier = Modifier.padding(top = 8.dp),
                )
            }
            state.error?.let { err -> item(key = "error") { ErrorBanner(err) } }
            if (!state.loaded) {
                item(key = "loading") {
                    Box(Modifier.fillMaxWidth().padding(48.dp), contentAlignment = Alignment.Center) { CircularProgressIndicator() }
                }
            } else if (state.asks.isEmpty() && state.error == null) {
                item(key = "empty") { EmptyLog(kidName) }
            }
            items(rows, key = { it.key }) { row ->
                when (row) {
                    is LogRow.Day -> SectionTitle(row.label, Modifier.padding(top = 8.dp))
                    is LogRow.Entry -> AskCard(
                        ask = row.ask,
                        zone = zone,
                        kidName = kidName,
                        playing = playingId == row.ask.id,
                        failed = failedId == row.ask.id,
                        progress = clipProgress,
                        onToggleClip = { onToggleClip(row.ask) },
                        onDelete = { onDelete(row.ask.id) },
                        modifier = Modifier.padding(horizontal = 16.dp),
                    )
                }
            }
            if (state.loadingMore) {
                item(key = "more") {
                    Box(Modifier.fillMaxWidth().padding(16.dp), contentAlignment = Alignment.Center) {
                        CircularProgressIndicator(Modifier.size(28.dp))
                    }
                }
            }
        }
    }
}

private sealed interface LogRow {
    val key: String
    data class Day(val label: String) : LogRow { override val key get() = "day-$label" }
    data class Entry(val ask: Ask) : LogRow { override val key get() = ask.id }
}

private val dayFmt = DateTimeFormatter.ofPattern("EEEE, MMM d")

private fun groupByDay(asks: List<Ask>, zone: ZoneId): List<LogRow> {
    val today = LocalDate.now(zone)
    val out = mutableListOf<LogRow>()
    var lastDay: LocalDate? = null
    for (a in asks) {
        val d = Instant.ofEpochMilli((a.ts * 1000).toLong()).atZone(zone).toLocalDate()
        if (d != lastDay) {
            out += LogRow.Day(
                when (d) {
                    today -> "Today"
                    today.minusDays(1) -> "Yesterday"
                    else -> d.format(dayFmt)
                }
            )
            lastDay = d
        }
        out += LogRow.Entry(a)
    }
    return out
}

private val timeFmt = DateTimeFormatter.ofLocalizedTime(FormatStyle.SHORT)

private fun sourceLabel(source: String, kid: String) = when (source) {
    "wake" -> "Hey Strawberry"
    "tap" -> "Tapped the screen"
    "followup" -> "Follow-up"
    "app" -> "From this app"
    else -> source
}

private fun actionLabel(a: Ask): String? {
    val q = a.query?.let { " · “$it”" } ?: ""
    return when (a.action) {
        null, "", "none", "answer", "chat", "reply" -> null
        "play_music", "music" -> "Played music$q"
        "play_video", "video" -> "Showed a video$q"
        "show_image", "image" -> "Showed a picture$q"
        "stop", "stop_music" -> "Stopped playback"
        "next", "next_song" -> "Skipped to the next song"
        "bedtime" -> "Went to bedtime mode"
        "lookup" -> "Looked it up"
        "volume_up" -> "Turned it up"
        "volume_down" -> "Turned it down"
        "weather" -> "Checked the weather"
        "timer" -> "Set a timer$q"
        "blocked" -> "Said no (not kid-safe)$q"
        else -> a.action!!.replace('_', ' ').replaceFirstChar { it.uppercase() } + q
    }
}

@Composable
private fun AskCard(
    ask: Ask,
    zone: ZoneId,
    kidName: String,
    playing: Boolean,
    failed: Boolean,
    progress: () -> Float,
    onToggleClip: () -> Unit,
    onDelete: () -> Unit,
    modifier: Modifier = Modifier,
) {
    val p = LocalBerry.current
    val time = remember(ask.ts) { Instant.ofEpochMilli((ask.ts * 1000).toLong()).atZone(zone).format(timeFmt) }
    var menu by remember { mutableStateOf(false) }

    BerryCard(modifier, padding = PaddingValues(start = 18.dp, end = 8.dp, top = 14.dp, bottom = 16.dp)) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Text(time, style = MaterialTheme.typography.labelLarge, color = p.text)
            Spacer(Modifier.width(8.dp))
            Pill(
                sourceLabel(ask.source, kidName),
                bg = if (ask.source == "app") MaterialTheme.colorScheme.secondaryContainer else MaterialTheme.colorScheme.surfaceVariant,
                fg = if (ask.source == "app") MaterialTheme.colorScheme.onSecondaryContainer else p.textMuted,
            )
            Spacer(Modifier.weight(1f))
            Box {
                IconButton(onClick = { menu = true }) { Icon(Icons.Rounded.MoreVert, "More", tint = p.textMuted) }
                DropdownMenu(expanded = menu, onDismissRequest = { menu = false }) {
                    DropdownMenuItem(
                        text = { Text("Delete entry") },
                        leadingIcon = { Icon(Icons.Rounded.DeleteOutline, null) },
                        onClick = { menu = false; onDelete() },
                    )
                }
            }
        }
        Row(Modifier.padding(end = 10.dp), verticalAlignment = Alignment.CenterVertically) {
            Column(Modifier.weight(1f)) {
                val heard = ask.transcript?.takeIf { it.isNotBlank() }
                if (ask.source == "app" || heard?.startsWith("(app)") == true) {
                    Text("Started from the app", style = MaterialTheme.typography.titleMedium, color = p.text)
                } else {
                    Text(
                        if (heard != null) "“$heard”" else "(didn't catch that)",
                        style = MaterialTheme.typography.titleMedium,
                        fontStyle = if (heard == null) FontStyle.Italic else FontStyle.Normal,
                        color = if (heard != null) p.text else p.textMuted,
                    )
                }
            }
            if (ask.clipUrl != null) {
                Spacer(Modifier.width(12.dp))
                ClipButton(playing, progress, onToggleClip)
            }
        }
        if (failed) {
            Text("Couldn't play that clip.", style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.error)
        }
        ask.reply?.takeIf { it.isNotBlank() }?.let { reply ->
            Spacer(Modifier.height(10.dp))
            Row(Modifier.padding(end = 10.dp)) {
                BerryCharacter(Modifier.size(26.dp))
                Spacer(Modifier.width(8.dp))
                Box(
                    Modifier.clip(RoundedCornerShape(topStart = 4.dp, topEnd = 18.dp, bottomEnd = 18.dp, bottomStart = 18.dp))
                        .background(MaterialTheme.colorScheme.primaryContainer.copy(alpha = if (p.dark) 0.6f else 0.55f))
                        .padding(horizontal = 12.dp, vertical = 8.dp)
                ) {
                    Text(reply, style = MaterialTheme.typography.bodyMedium, color = if (p.dark) p.text else MaterialTheme.colorScheme.onPrimaryContainer)
                }
            }
        }
        actionLabel(ask)?.let { label ->
            Spacer(Modifier.height(10.dp))
            Pill(label, bg = MaterialTheme.colorScheme.tertiaryContainer.copy(alpha = if (p.dark) 0.25f else 1f), fg = if (p.dark) p.seed else Color8B6A00)
        }
    }
}

private val Color8B6A00 = androidx.compose.ui.graphics.Color(0xFF7A5C00)

@Composable
private fun ClipButton(playing: Boolean, progress: () -> Float, onClick: () -> Unit) {
    var frac by remember { mutableFloatStateOf(0f) }
    LaunchedEffect(playing) {
        frac = 0f
        while (playing) { frac = progress(); delay(100) }
    }
    Box(contentAlignment = Alignment.Center) {
        if (playing) {
            CircularProgressIndicator(
                progress = { frac }, modifier = Modifier.size(56.dp), strokeWidth = 3.dp,
                trackColor = MaterialTheme.colorScheme.primaryContainer,
            )
        }
        FilledIconButton(
            onClick = onClick,
            modifier = Modifier.size(46.dp),
            colors = IconButtonDefaults.filledIconButtonColors(containerColor = MaterialTheme.colorScheme.primary),
        ) {
            Icon(if (playing) Icons.Rounded.Stop else Icons.Rounded.PlayArrow, if (playing) "Stop clip" else "Play voice clip")
        }
    }
}

@Composable
private fun EmptyLog(kid: String) {
    val p = LocalBerry.current
    Column(Modifier.fillMaxWidth().padding(40.dp), horizontalAlignment = Alignment.CenterHorizontally) {
        BerryCharacter(Modifier.size(96.dp), face = BerryFace.SLEEPY)
        Spacer(Modifier.height(12.dp))
        Text("Nothing asked yet", style = MaterialTheme.typography.titleLarge, color = p.text)
        Text("When $kid talks to Strawberry, it shows up here.", style = MaterialTheme.typography.bodyMedium, color = p.textMuted)
    }
}
