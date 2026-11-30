package org.strawberryclock.app.ui

import android.graphics.Bitmap
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.grid.GridCells
import androidx.compose.foundation.lazy.grid.GridItemSpan
import androidx.compose.foundation.lazy.grid.LazyVerticalGrid
import androidx.compose.foundation.lazy.grid.items
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.rounded.DeleteOutline
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.produceState
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import org.strawberryclock.app.data.Creation
import org.strawberryclock.app.ui.theme.LocalBerry
import java.text.DateFormat
import java.util.Date

/** Pictures Strawberry drew when the child said "draw me a ...". */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun GalleryScreen(
    state: GalleryState,
    kidName: String,
    load: suspend (Creation, Int) -> Bitmap?,
    onRefresh: () -> Unit,
    onDelete: (String) -> Unit,
    modifier: Modifier = Modifier,
) {
    val p = LocalBerry.current
    var open by remember { mutableStateOf<Creation?>(null) }
    LaunchedEffect(Unit) { onRefresh() }

    PullToRefreshBox(isRefreshing = state.refreshing, onRefresh = onRefresh, modifier = modifier.fillMaxSize()) {
        LazyVerticalGrid(
            columns = GridCells.Adaptive(160.dp),
            contentPadding = PaddingValues(16.dp),
            horizontalArrangement = Arrangement.spacedBy(12.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
            modifier = Modifier.fillMaxSize(),
        ) {
            item(span = { GridItemSpan(maxLineSpan) }) {
                Column(Modifier.padding(bottom = 4.dp)) {
                    Text("Pictures", style = MaterialTheme.typography.headlineSmall, color = p.text)
                    Text("What Strawberry drew for $kidName", style = MaterialTheme.typography.bodyMedium, color = p.textMuted)
                    state.error?.let { ErrorBanner(it, Modifier.padding(top = 12.dp)) }
                }
            }
            if (state.loaded && state.items.isEmpty() && state.error == null) {
                item(span = { GridItemSpan(maxLineSpan) }) {
                    Text(
                        "No drawings yet. Ask \"Hey Strawberry, draw me a dinosaur!\"",
                        color = p.textMuted, modifier = Modifier.padding(vertical = 32.dp),
                    )
                }
            }
            items(state.items, key = { it.id }) { c ->
                Surface(
                    shape = RoundedCornerShape(20.dp),
                    color = MaterialTheme.colorScheme.surface,
                    shadowElevation = if (p.dark) 0.dp else 2.dp,
                    modifier = Modifier.clickable { open = c },
                ) {
                    Column {
                        Picture(c, 512, load, Modifier.fillMaxWidth().aspectRatio(1f))
                        Text(
                            c.prompt, maxLines = 2, overflow = TextOverflow.Ellipsis,
                            style = MaterialTheme.typography.bodySmall, color = p.text,
                            modifier = Modifier.padding(horizontal = 12.dp, vertical = 10.dp),
                        )
                    }
                }
            }
        }
    }

    open?.let { c ->
        Dialog(onDismissRequest = { open = null }, properties = DialogProperties(usePlatformDefaultWidth = false)) {
            Surface(shape = RoundedCornerShape(28.dp), color = MaterialTheme.colorScheme.surface,
                modifier = Modifier.padding(16.dp).fillMaxWidth()) {
                Column {
                    Picture(c, 1024, load, Modifier.fillMaxWidth().aspectRatio(1f).clip(RoundedCornerShape(topStart = 28.dp, topEnd = 28.dp)))
                    Column(Modifier.padding(20.dp)) {
                        Text(c.prompt, style = MaterialTheme.typography.titleMedium, color = p.text)
                        c.asked?.takeIf { it.isNotBlank() }?.let {
                            Text("$kidName said: “$it”", style = MaterialTheme.typography.bodyMedium,
                                color = p.textMuted, modifier = Modifier.padding(top = 6.dp))
                        }
                        Text(DateFormat.getDateTimeInstance(DateFormat.MEDIUM, DateFormat.SHORT).format(Date((c.ts * 1000).toLong())),
                            style = MaterialTheme.typography.bodySmall, color = p.textMuted, modifier = Modifier.padding(top = 6.dp))
                        Row(Modifier.fillMaxWidth().padding(top = 8.dp), verticalAlignment = Alignment.CenterVertically) {
                            IconButton(onClick = { onDelete(c.id); open = null }) {
                                Icon(Icons.Rounded.DeleteOutline, contentDescription = "Delete picture", tint = p.textMuted)
                            }
                            Box(Modifier.weight(1f))
                            TextButton(onClick = { open = null }) { Text("Close") }
                        }
                    }
                }
            }
        }
    }
}

@Composable
private fun Picture(c: Creation, maxPx: Int, load: suspend (Creation, Int) -> Bitmap?, modifier: Modifier) {
    val bmp by produceState<Bitmap?>(null, c.id, maxPx) { value = load(c, maxPx) }
    Box(modifier.background(LocalBerry.current.bgTop), contentAlignment = Alignment.Center) {
        val b = bmp
        if (b != null) {
            Image(b.asImageBitmap(), contentDescription = c.prompt, contentScale = ContentScale.Crop, modifier = Modifier.fillMaxSize())
        } else {
            CircularProgressIndicator(Modifier.size(28.dp), strokeWidth = 3.dp)
        }
    }
}
