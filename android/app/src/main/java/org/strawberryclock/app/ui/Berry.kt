package org.strawberryclock.app.ui

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.CornerRadius
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.drawscope.DrawScope
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.drawscope.withTransform
import org.strawberryclock.app.ui.theme.BerryPalette
import org.strawberryclock.app.ui.theme.LocalBerry

enum class BerryFace { HAPPY, MUSIC, SLEEPY }

/**
 * The Strawberry character, redrawn from build_berry_sprite in clock/ui.py.
 * Geometry is in sprite units: x -90..90, y -116..98 around the body centre.
 */
@Composable
fun BerryCharacter(modifier: Modifier = Modifier, face: BerryFace = BerryFace.HAPPY, palette: BerryPalette = LocalBerry.current) {
    Canvas(modifier.aspectRatio(184f / 220f)) { drawBerry(palette, face) }
}

private const val W = 184f   // -92..92
private const val H = 220f   // -118..102
private const val OX = 92f
private const val OY = 118f

fun DrawScope.drawBerry(p: BerryPalette, face: BerryFace) {
    val s = minOf(size.width / W, size.height / H)
    val dx = (size.width - W * s) / 2f
    val dy = (size.height - H * s) / 2f
    withTransform({
        translate(dx, dy)
        scale(s, s, Offset.Zero)
        translate(OX, OY)
    }) {
        fun oval(x0: Float, x1: Float, y0: Float, y1: Float, c: androidx.compose.ui.graphics.Color) =
            drawOval(c, Offset(x0, y0), Size(x1 - x0, y1 - y0))
        fun dot(x: Float, y: Float, rx: Float, ry: Float, c: androidx.compose.ui.graphics.Color) = oval(x - rx, x + rx, y - ry, y + ry, c)

        oval(-90f, 90f, -76f, 68f, p.berry)
        oval(-60f, 60f, -10f, 98f, p.berry)
        oval(-65f, -34f, -55f, -14f, p.highlight)
        listOf(-64f to 14f, -48f to 56f, 62f to 16f, 48f to 56f, 0f to 78f, -25f to 72f, 25f to 72f)
            .forEach { (x, y) -> dot(x, y, 4f, 6f, p.seed) }

        val leaves = listOf(
            listOf(0f, -64f, -58f, -86f, -22f, -50f),
            listOf(0f, -64f, 58f, -86f, 22f, -50f),
            listOf(0f, -70f, -26f, -104f, 26f, -104f),
            listOf(-38f, -58f, -75f, -52f, -34f, -34f),
            listOf(38f, -58f, 75f, -52f, 34f, -34f),
        )
        val leafPath = Path().apply {
            leaves.forEach { t -> moveTo(t[0], t[1]); lineTo(t[2], t[3]); lineTo(t[4], t[5]); close() }
        }
        drawPath(leafPath, p.leaf)
        drawRoundRect(p.leafDark, Offset(-6f, -116f), Size(12f, 38f), CornerRadius(5f, 5f))

        dot(-47f, 20f, 15f, 9f, p.cheek)
        dot(47f, 20f, 15f, 9f, p.cheek)

        // Face (idle look from ui.py: eyes at (+-33, -8), smile at y +22)
        val stroke = Stroke(width = 6f, cap = StrokeCap.Round)
        when (face) {
            BerryFace.HAPPY -> for (side in listOf(-1f, 1f)) {
                val ex = side * 33f
                dot(ex, -8f, 15f, 15f, p.ink)
                oval(ex - 7.5f, ex + 1.5f, -17.5f, -8.5f, p.eyeShine)
                dot(ex + 5.5f, -2.5f, 2.5f, 2.5f, p.eyeShine)
            }
            BerryFace.MUSIC -> for (side in listOf(-1f, 1f)) {
                val ex = side * 33f
                drawArc(p.ink, 195f, 150f, false, Offset(ex - 18f, -22f), Size(36f, 28f), style = stroke)
            }
            BerryFace.SLEEPY -> for (side in listOf(-1f, 1f)) {
                val ex = side * 33f
                drawArc(p.ink, 15f, 150f, false, Offset(ex - 18f, -16f), Size(36f, 24f), style = Stroke(5f, cap = StrokeCap.Round))
            }
        }
        drawArc(p.ink, 15f, 150f, false, Offset(-22f, 15f), Size(44f, 25f), style = stroke)
    }
}
