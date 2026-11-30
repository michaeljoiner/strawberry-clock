package org.strawberryclock.app.ui.theme

import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Shapes
import androidx.compose.material3.Typography
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.Immutable
import androidx.compose.runtime.staticCompositionLocalOf
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.Font
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontVariation
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import org.strawberryclock.app.R

/** Colors from clock/ui.py (day palette and the night palette). */
@Immutable
data class BerryPalette(
    val berry: Color,
    val highlight: Color,
    val leaf: Color,
    val leafDark: Color,
    val seed: Color,
    val cheek: Color,
    val ink: Color,       // face ink on the berry
    val bgTop: Color,
    val bgBottom: Color,
    val card: Color,
    val text: Color,
    val textMuted: Color,
    val eyeShine: Color,
    val dark: Boolean,
) {
    val background get() = Brush.verticalGradient(listOf(bgTop, bgBottom))
}

val DayPalette = BerryPalette(
    berry = Color(0xFFF23E57), highlight = Color(0xFFFF7A8E), leaf = Color(0xFF40C057), leafDark = Color(0xFF2B8A3E),
    seed = Color(0xFFFFE066), cheek = Color(0xFFFF94B2), ink = Color(0xFF2D2438),
    bgTop = Color(0xFFFFF4F7), bgBottom = Color(0xFFFFE5D4), card = Color(0xFFFFFFFF),
    text = Color(0xFF2D2438), textMuted = Color(0xFF7A6E86), eyeShine = Color.White, dark = false,
)

val NightPalette = BerryPalette(
    berry = Color(0xFF731C2A), highlight = Color(0xFF912D3E), leaf = Color(0xFF225C30), leafDark = Color(0xFF184022),
    seed = Color(0xFF877030), cheek = Color(0xFF8A3E52), ink = Color(0xFF100C16),
    bgTop = Color(0xFF000000), bgBottom = Color(0xFF0B0710), card = Color(0xFF15101C),
    text = Color(0xFFB4A9C9), textMuted = Color(0xFF8C80A5), eyeShine = Color(0xFF9691A5), dark = true,
)

val LocalBerry = staticCompositionLocalOf { DayPalette }

val Inter = FontFamily(
    listOf(400, 500, 600, 700, 800).map { w ->
        Font(R.font.inter, FontWeight(w), variationSettings = FontVariation.Settings(FontVariation.weight(w)))
    }
)

private fun typography(): Typography {
    val base = Typography()
    fun TextStyle.inter() = copy(fontFamily = Inter)
    return Typography(
        displaySmall = base.displaySmall.inter().copy(fontWeight = FontWeight.ExtraBold),
        headlineMedium = base.headlineMedium.inter().copy(fontWeight = FontWeight.ExtraBold, fontSize = 26.sp),
        headlineSmall = base.headlineSmall.inter().copy(fontWeight = FontWeight.Bold),
        titleLarge = base.titleLarge.inter().copy(fontWeight = FontWeight.Bold),
        titleMedium = base.titleMedium.inter().copy(fontWeight = FontWeight.SemiBold),
        titleSmall = base.titleSmall.inter().copy(fontWeight = FontWeight.SemiBold),
        bodyLarge = base.bodyLarge.inter(),
        bodyMedium = base.bodyMedium.inter(),
        bodySmall = base.bodySmall.inter(),
        labelLarge = base.labelLarge.inter().copy(fontWeight = FontWeight.SemiBold),
        labelMedium = base.labelMedium.inter().copy(fontWeight = FontWeight.SemiBold),
        labelSmall = base.labelSmall.inter().copy(fontWeight = FontWeight.SemiBold),
    )
}

@Composable
fun StrawberryTheme(dark: Boolean = isSystemInDarkTheme(), content: @Composable () -> Unit) {
    val p = if (dark) NightPalette else DayPalette
    val scheme = if (dark) darkColorScheme(
        primary = Color(0xFFC0485E), onPrimary = Color(0xFF12080C),
        primaryContainer = p.berry, onPrimaryContainer = Color(0xFFE8C9D0),
        secondary = Color(0xFF4F9A60), onSecondary = Color.Black,
        secondaryContainer = p.leafDark, onSecondaryContainer = Color(0xFFBFE0C6),
        tertiary = p.seed, background = Color.Black, onBackground = p.text,
        surface = p.card, onSurface = p.text, surfaceVariant = Color(0xFF221A2B), onSurfaceVariant = p.textMuted,
        surfaceContainer = p.card, surfaceContainerHigh = Color(0xFF1C1524), surfaceContainerHighest = Color(0xFF241B2E),
        outline = Color(0xFF3A2F45), outlineVariant = Color(0xFF2A2133), error = Color(0xFFE07A86),
    ) else lightColorScheme(
        primary = p.berry, onPrimary = Color.White,
        primaryContainer = Color(0xFFFFDDE2), onPrimaryContainer = Color(0xFF6B0F1F),
        secondary = p.leafDark, onSecondary = Color.White,
        secondaryContainer = Color(0xFFD7F5DC), onSecondaryContainer = Color(0xFF123D1C),
        tertiary = Color(0xFFB08A00), tertiaryContainer = Color(0xFFFFF3BF),
        background = p.bgTop, onBackground = p.text,
        surface = Color.White, onSurface = p.text, surfaceVariant = Color(0xFFFBEFF1), onSurfaceVariant = p.textMuted,
        surfaceContainer = Color.White, surfaceContainerHigh = Color(0xFFFFF7F8), surfaceContainerHighest = Color(0xFFFBEAEC),
        outline = Color(0xFFE9CBD1), outlineVariant = Color(0xFFF3DDE1), error = Color(0xFFC92A3D),
    )
    CompositionLocalProvider(LocalBerry provides p) {
        MaterialTheme(
            colorScheme = scheme,
            typography = typography(),
            shapes = Shapes(
                small = RoundedCornerShape(12.dp), medium = RoundedCornerShape(20.dp),
                large = RoundedCornerShape(28.dp), extraLarge = RoundedCornerShape(32.dp),
            ),
            content = content,
        )
    }
}
