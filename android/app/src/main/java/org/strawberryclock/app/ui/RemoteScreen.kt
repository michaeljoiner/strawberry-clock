package org.strawberryclock.app.ui

import androidx.compose.animation.AnimatedVisibility
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ExperimentalLayoutApi
import androidx.compose.foundation.layout.FlowRow
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardActions
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.Bedtime
import androidx.compose.material.icons.rounded.GraphicEq
import androidx.compose.material.icons.rounded.MusicNote
import androidx.compose.material.icons.rounded.OndemandVideo
import androidx.compose.material.icons.rounded.PlayArrow
import androidx.compose.material.icons.rounded.Remove
import androidx.compose.material.icons.rounded.Add
import androidx.compose.material.icons.rounded.Search
import androidx.compose.material.icons.rounded.SkipNext
import androidx.compose.material.icons.rounded.Stop
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.FilledIconButton
import androidx.compose.material3.FilledTonalIconButton
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButtonDefaults
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.SegmentedButton
import androidx.compose.material3.SegmentedButtonDefaults
import androidx.compose.material3.SingleChoiceSegmentedButtonRow
import androidx.compose.material3.SuggestionChip
import androidx.compose.material3.SuggestionChipDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.vector.ImageVector
import androidx.compose.ui.platform.LocalFocusManager
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import org.strawberryclock.app.data.ClockStatus
import org.strawberryclock.app.data.PlayKind
import org.strawberryclock.app.ui.theme.LocalBerry

@Composable
fun RemoteScreen(
    state: RemoteState,
    onPlay: (String, PlayKind) -> Unit,
    onStop: () -> Unit,
    onNext: () -> Unit,
    onVolume: (Boolean) -> Unit,
    modifier: Modifier = Modifier,
) {
    val st = state.status
    val kid = st?.kidName?.takeIf { it.isNotBlank() } ?: "your child"
    Column(
        modifier.fillMaxSize().verticalScroll(rememberScrollState()).padding(bottom = 24.dp),
        verticalArrangement = Arrangement.spacedBy(16.dp),
    ) {
        BerryHeader(
            title = st?.assistantName ?: "Strawberry",
            subtitle = when {
                state.error != null -> "Not connected"
                st == null -> "Connecting…"
                else -> "$kid's clock · ${modeLabel(st)}"
            },
            online = if (st == null && state.error == null) null else state.error == null,
            modifier = Modifier.padding(top = 8.dp),
        )
        state.error?.let { ErrorBanner(it) }
        NowPlayingCard(st, state.pendingVolume, onStop, onNext, onVolume, Modifier.padding(horizontal = 16.dp))
        StartCard(state.playing, onPlay, Modifier.padding(horizontal = 16.dp))
    }
}

private fun modeLabel(st: ClockStatus): String = when {
    st.nowPlaying?.kind == "video" -> "showing a video"
    st.nowPlaying != null -> "playing music"
    st.bedtime -> "bedtime"
    st.mode == "listening" -> "listening"
    st.mode == "thinking" -> "thinking"
    st.mode == "speaking" -> "talking"
    else -> "idle"
}

@Composable
private fun NowPlayingCard(
    st: ClockStatus?,
    volumeBusy: Boolean,
    onStop: () -> Unit,
    onNext: () -> Unit,
    onVolume: (Boolean) -> Unit,
    modifier: Modifier = Modifier,
) {
    val p = LocalBerry.current
    val np = st?.nowPlaying
    val isVideo = np?.kind == "video"
    val active = np != null
    val gradient = if (active) {
        if (p.dark) Brush.linearGradient(listOf(Color(0xFF4A1420), Color(0xFF2A0C14)))
        else Brush.linearGradient(listOf(p.berry, Color(0xFFFF6F86)))
    } else Brush.linearGradient(listOf(MaterialTheme.colorScheme.surface, MaterialTheme.colorScheme.surface))
    val onCard = if (active) (if (p.dark) Color(0xFFE6CCD3) else Color.White) else p.text
    val onCardMuted = if (active) onCard.copy(alpha = 0.78f) else p.textMuted

    BerryCard(modifier, color = Color.Transparent, padding = androidx.compose.foundation.layout.PaddingValues(0.dp)) {
        Column(Modifier.background(gradient).padding(20.dp)) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                val icon: ImageVector = when {
                    isVideo -> Icons.Rounded.OndemandVideo
                    active -> Icons.Rounded.MusicNote
                    st?.bedtime == true -> Icons.Rounded.Bedtime
                    st != null && st.mode != "idle" -> Icons.Rounded.GraphicEq
                    else -> Icons.Rounded.MusicNote
                }
                Box(
                    Modifier.size(56.dp).clip(RoundedCornerShape(18.dp))
                        .background(if (active) Color.White.copy(alpha = if (p.dark) 0.08f else 0.22f) else MaterialTheme.colorScheme.primaryContainer),
                    contentAlignment = Alignment.Center,
                ) {
                    if (active) Icon(icon, null, tint = onCard, modifier = Modifier.size(30.dp))
                    else BerryCharacter(Modifier.size(40.dp), face = if (st?.bedtime == true) BerryFace.SLEEPY else BerryFace.HAPPY)
                }
                Spacer(Modifier.width(14.dp))
                Column(Modifier.weight(1f)) {
                    Text(
                        if (isVideo) "NOW SHOWING" else "NOW PLAYING",
                        style = MaterialTheme.typography.labelMedium, color = onCardMuted,
                    )
                    Text(
                        np?.title ?: np?.query ?: if (st == null) "…" else "Nothing playing",
                        style = MaterialTheme.typography.titleLarge, color = onCard,
                        maxLines = 2, overflow = TextOverflow.Ellipsis,
                    )
                    val sub = when {
                        np != null && np.title != null && np.query != null -> (if (isVideo) "Video" else "YouTube Music") + " · “${np.query}”"
                        np != null -> if (isVideo) "Video on the clock" else "YouTube Music"
                        st?.caption != null -> st.caption
                        else -> null
                    }
                    if (sub != null) Text(sub, style = MaterialTheme.typography.bodyMedium, color = onCardMuted, maxLines = 2, overflow = TextOverflow.Ellipsis)
                }
            }
            Spacer(Modifier.height(20.dp))
            Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                val btnColors = if (active) IconButtonDefaults.filledIconButtonColors(
                    containerColor = if (p.dark) Color(0xFFE6CCD3) else Color.White, contentColor = if (p.dark) Color(0xFF2A0C14) else p.berry,
                ) else IconButtonDefaults.filledIconButtonColors()
                FilledIconButton(onClick = onStop, enabled = active, modifier = Modifier.size(60.dp), colors = btnColors) {
                    Icon(Icons.Rounded.Stop, "Stop", Modifier.size(32.dp))
                }
                Spacer(Modifier.width(12.dp))
                val tonal = IconButtonDefaults.filledTonalIconButtonColors(
                    containerColor = if (active) Color.White.copy(alpha = if (p.dark) 0.08f else 0.22f) else MaterialTheme.colorScheme.surfaceContainerHighest,
                    contentColor = onCard,
                    disabledContainerColor = if (active) Color.White.copy(alpha = 0.08f) else MaterialTheme.colorScheme.surfaceContainerHighest.copy(alpha = 0.5f),
                    disabledContentColor = onCard.copy(alpha = 0.35f),
                )
                FilledTonalIconButton(onClick = onNext, enabled = active && !isVideo, modifier = Modifier.size(52.dp), colors = tonal) {
                    Icon(Icons.Rounded.SkipNext, "Next track", Modifier.size(28.dp))
                }
                Spacer(Modifier.weight(1f))
                FilledTonalIconButton(onClick = { onVolume(false) }, enabled = st != null, modifier = Modifier.size(48.dp), colors = tonal) {
                    Icon(Icons.Rounded.Remove, "Volume down")
                }
                Box(Modifier.width(56.dp), contentAlignment = Alignment.Center) {
                    Column(horizontalAlignment = Alignment.CenterHorizontally) {
                        Text(st?.volume?.let { "$it" } ?: "–", style = MaterialTheme.typography.titleLarge, color = onCard)
                        Text("volume", style = MaterialTheme.typography.labelSmall, color = onCardMuted)
                    }
                }
                FilledTonalIconButton(onClick = { onVolume(true) }, enabled = st != null, modifier = Modifier.size(48.dp), colors = tonal) {
                    Icon(Icons.Rounded.Add, "Volume up")
                }
            }
            AnimatedVisibility(volumeBusy) {
                LinearProgressIndicator(Modifier.fillMaxWidth().padding(top = 12.dp).clip(CircleShape), color = onCard, trackColor = onCard.copy(alpha = 0.2f))
            }
        }
    }
}

private val musicIdeas = listOf("Baby Shark", "Wheels on the Bus", "Raffi", "Moana songs", "Lullabies")
private val videoIdeas = listOf("Fire trucks", "Bluey", "Trains for kids", "Dinosaurs", "Garbage trucks")

@OptIn(ExperimentalLayoutApi::class)
@Composable
private fun StartCard(busy: Boolean, onPlay: (String, PlayKind) -> Unit, modifier: Modifier = Modifier) {
    val p = LocalBerry.current
    var kind by rememberSaveable { mutableStateOf(PlayKind.MUSIC) }
    var query by rememberSaveable { mutableStateOf("") }
    val focus = LocalFocusManager.current
    val go = { if (query.isNotBlank()) { focus.clearFocus(); onPlay(query, kind) } }

    BerryCard(modifier) {
        Text("Start something", style = MaterialTheme.typography.titleLarge, color = p.text)
        Spacer(Modifier.height(12.dp))
        SingleChoiceSegmentedButtonRow(Modifier.fillMaxWidth()) {
            PlayKind.entries.forEachIndexed { i, k ->
                SegmentedButton(
                    selected = kind == k,
                    onClick = { kind = k },
                    shape = SegmentedButtonDefaults.itemShape(i, PlayKind.entries.size),
                    icon = {
                        Icon(if (k == PlayKind.MUSIC) Icons.Rounded.MusicNote else Icons.Rounded.OndemandVideo, null, Modifier.size(18.dp))
                    },
                ) { Text(if (k == PlayKind.MUSIC) "Music" else "Video") }
            }
        }
        Spacer(Modifier.height(12.dp))
        OutlinedTextField(
            value = query,
            onValueChange = { query = it },
            modifier = Modifier.fillMaxWidth(),
            placeholder = { Text(if (kind == PlayKind.MUSIC) "Song or artist on YouTube Music" else "YouTube video to show on the clock") },
            leadingIcon = { Icon(Icons.Rounded.Search, null) },
            singleLine = true,
            shape = RoundedCornerShape(20.dp),
            keyboardOptions = KeyboardOptions(imeAction = ImeAction.Go),
            keyboardActions = KeyboardActions(onGo = { go() }),
            colors = OutlinedTextFieldDefaults.colors(unfocusedBorderColor = MaterialTheme.colorScheme.outline),
        )
        Spacer(Modifier.height(10.dp))
        FlowRow(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            (if (kind == PlayKind.MUSIC) musicIdeas else videoIdeas).forEach { idea ->
                SuggestionChip(
                    onClick = { query = idea },
                    label = { Text(idea) },
                    shape = RoundedCornerShape(50),
                    colors = SuggestionChipDefaults.suggestionChipColors(containerColor = MaterialTheme.colorScheme.surfaceVariant),
                    border = null,
                )
            }
        }
        Spacer(Modifier.height(12.dp))
        Button(
            onClick = go,
            enabled = query.isNotBlank() && !busy,
            modifier = Modifier.fillMaxWidth().height(56.dp),
            shape = RoundedCornerShape(20.dp),
            colors = ButtonDefaults.buttonColors(containerColor = if (kind == PlayKind.MUSIC) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.secondary),
        ) {
            if (busy) {
                CircularProgressIndicator(Modifier.size(22.dp), strokeWidth = 2.5.dp, color = MaterialTheme.colorScheme.onPrimary)
                Spacer(Modifier.width(10.dp))
                Text(if (kind == PlayKind.VIDEO) "Finding the video…" else "Finding it…")
            } else {
                Icon(Icons.Rounded.PlayArrow, null)
                Spacer(Modifier.width(6.dp))
                Text(if (kind == PlayKind.MUSIC) "Play on Strawberry" else "Show on Strawberry", style = MaterialTheme.typography.titleMedium)
            }
        }
    }
}
