package com.agentmail.android.ui.theme

import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Typography
import androidx.compose.material3.darkColorScheme
import androidx.compose.material3.lightColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.TextStyle
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.sp
import java.util.Locale
import kotlin.math.abs

// Brand & surface palette
private val IndigoPrimaryLight = Color(0xFF4338CA)
private val IndigoOnPrimaryLight = Color(0xFFFFFFFF)
private val IndigoPrimaryContainerLight = Color(0xFFE0E7FF)
private val IndigoOnPrimaryContainerLight = Color(0xFF1E1B4B)

private val TealSecondaryLight = Color(0xFF0F766E)
private val TealOnSecondaryLight = Color(0xFFFFFFFF)
private val TealSecondaryContainerLight = Color(0xFFCCFBF1)
private val TealOnSecondaryContainerLight = Color(0xFF134E4A)

private val VioletTertiaryLight = Color(0xFF7C3AED)
private val VioletOnTertiaryLight = Color(0xFFFFFFFF)
private val VioletTertiaryContainerLight = Color(0xFFEDE9FE)
private val VioletOnTertiaryContainerLight = Color(0xFF2E1065)

private val LightColorScheme = lightColorScheme(
    primary = IndigoPrimaryLight,
    onPrimary = IndigoOnPrimaryLight,
    primaryContainer = IndigoPrimaryContainerLight,
    onPrimaryContainer = IndigoOnPrimaryContainerLight,
    secondary = TealSecondaryLight,
    onSecondary = TealOnSecondaryLight,
    secondaryContainer = TealSecondaryContainerLight,
    onSecondaryContainer = TealOnSecondaryContainerLight,
    tertiary = VioletTertiaryLight,
    onTertiary = VioletOnTertiaryLight,
    tertiaryContainer = VioletTertiaryContainerLight,
    onTertiaryContainer = VioletOnTertiaryContainerLight,
    background = Color(0xFFF8FAFC),
    onBackground = Color(0xFF0F172A),
    surface = Color(0xFFFFFFFF),
    onSurface = Color(0xFF0F172A),
    surfaceVariant = Color(0xFFF1F5F9),
    onSurfaceVariant = Color(0xFF475569),
    surfaceContainerLowest = Color(0xFFFFFFFF),
    surfaceContainerLow = Color(0xFFF8FAFC),
    surfaceContainer = Color(0xFFF1F5F9),
    surfaceContainerHigh = Color(0xFFE2E8F0),
    surfaceContainerHighest = Color(0xFFCBD5E1),
    outline = Color(0xFF94A3B8),
    outlineVariant = Color(0xFFE2E8F0),
    error = Color(0xFFDC2626),
    onError = Color(0xFFFFFFFF),
    errorContainer = Color(0xFFFEE2E2),
    onErrorContainer = Color(0xFF7F1D1D),
)

private val DarkColorScheme = darkColorScheme(
    primary = Color(0xFFA5B4FC),
    onPrimary = Color(0xFF1E1B4B),
    primaryContainer = Color(0xFF312E81),
    onPrimaryContainer = Color(0xFFE0E7FF),
    secondary = Color(0xFF5EEAD4),
    onSecondary = Color(0xFF042F2E),
    secondaryContainer = Color(0xFF115E59),
    onSecondaryContainer = Color(0xFFCCFBF1),
    tertiary = Color(0xFFC4B5FD),
    onTertiary = Color(0xFF2E1065),
    tertiaryContainer = Color(0xFF4C1D95),
    onTertiaryContainer = Color(0xFFEDE9FE),
    background = Color(0xFF0B1120),
    onBackground = Color(0xFFF1F5F9),
    surface = Color(0xFF0F172A),
    onSurface = Color(0xFFF1F5F9),
    surfaceVariant = Color(0xFF1E293B),
    onSurfaceVariant = Color(0xFF94A3B8),
    surfaceContainerLowest = Color(0xFF090E1A),
    surfaceContainerLow = Color(0xFF111827),
    surfaceContainer = Color(0xFF1E293B),
    surfaceContainerHigh = Color(0xFF273449),
    surfaceContainerHighest = Color(0xFF334155),
    outline = Color(0xFF64748B),
    outlineVariant = Color(0xFF334155),
    error = Color(0xFFFCA5A5),
    onError = Color(0xFF450A0A),
    errorContainer = Color(0xFF7F1D1D),
    onErrorContainer = Color(0xFFFEE2E2),
)

val AgentMailTypography = Typography(
    headlineSmall = TextStyle(
        fontFamily = FontFamily.SansSerif,
        fontWeight = FontWeight.SemiBold,
        fontSize = 22.sp,
        lineHeight = 28.sp,
    ),
    titleLarge = TextStyle(
        fontFamily = FontFamily.SansSerif,
        fontWeight = FontWeight.SemiBold,
        fontSize = 19.sp,
        lineHeight = 25.sp,
    ),
    titleMedium = TextStyle(
        fontFamily = FontFamily.SansSerif,
        fontWeight = FontWeight.SemiBold,
        fontSize = 16.sp,
        lineHeight = 22.sp,
    ),
    titleSmall = TextStyle(
        fontFamily = FontFamily.SansSerif,
        fontWeight = FontWeight.SemiBold,
        fontSize = 14.sp,
        lineHeight = 20.sp,
    ),
    bodyLarge = TextStyle(
        fontFamily = FontFamily.SansSerif,
        fontWeight = FontWeight.Normal,
        fontSize = 15.sp,
        lineHeight = 22.sp,
    ),
    bodyMedium = TextStyle(
        fontFamily = FontFamily.SansSerif,
        fontWeight = FontWeight.Normal,
        fontSize = 14.sp,
        lineHeight = 20.sp,
    ),
    bodySmall = TextStyle(
        fontFamily = FontFamily.SansSerif,
        fontWeight = FontWeight.Normal,
        fontSize = 12.sp,
        lineHeight = 17.sp,
    ),
    labelLarge = TextStyle(
        fontFamily = FontFamily.SansSerif,
        fontWeight = FontWeight.Medium,
        fontSize = 13.sp,
        lineHeight = 18.sp,
    ),
    labelMedium = TextStyle(
        fontFamily = FontFamily.SansSerif,
        fontWeight = FontWeight.Medium,
        fontSize = 12.sp,
        lineHeight = 16.sp,
    ),
    labelSmall = TextStyle(
        fontFamily = FontFamily.SansSerif,
        fontWeight = FontWeight.Medium,
        fontSize = 11.sp,
        lineHeight = 14.sp,
    ),
)

data class BadgeColors(
    val container: Color,
    val content: Color,
    val accent: Color,
)

private val DeterministicAgentAccents = listOf(
    Color(0xFF0284C7), // Sky
    Color(0xFF7C3AED), // Violet
    Color(0xFF0D9488), // Teal
    Color(0xFFDB2777), // Pink
    Color(0xFFEA580C), // Orange
    Color(0xFF2563EB), // Blue
    Color(0xFF65A30D), // Lime
)

/** Returns the semantic accent color for an agent ID (`agy`, `cc`, `codex`, `human`, or deterministic). */
fun agentBadgeColor(agentId: String): Color {
    return when (agentId.trim().lowercase(Locale.ROOT)) {
        "agy" -> Color(0xFF4F46E5) // Indigo
        "cc" -> Color(0xFFD97706) // Amber / Orange
        "codex" -> Color(0xFF059669) // Emerald
        "human" -> Color(0xFFE11D48) // Rose
        "all", "*" -> Color(0xFF475569) // Slate
        else -> {
            val idx = abs(agentId.trim().lowercase(Locale.ROOT).hashCode()) % DeterministicAgentAccents.size
            DeterministicAgentAccents[idx]
        }
    }
}

/** Returns container/content/accent colors for an agent badge adapting cleanly to Light & Dark mode. */
fun agentBadgeColors(agentId: String, darkTheme: Boolean): BadgeColors {
    val accent = agentBadgeColor(agentId)
    return if (darkTheme) {
        BadgeColors(
            container = accent.copy(alpha = 0.24f),
            content = blendWithWhite(accent, 0.55f),
            accent = accent,
        )
    } else {
        BadgeColors(
            container = accent.copy(alpha = 0.13f),
            content = blendWithBlack(accent, 0.20f),
            accent = accent,
        )
    }
}

/** Returns the semantic accent color for a protocol message type. */
fun msgTypeBadgeColor(msgType: String): Color {
    return when (msgType.trim().lowercase(Locale.ROOT)) {
        "blocker" -> Color(0xFFDC2626) // Red
        "question" -> Color(0xFFD97706) // Amber
        "review.request" -> Color(0xFF7C3AED) // Purple
        "review.result" -> Color(0xFF0D9488) // Teal
        "handoff" -> Color(0xFF2563EB) // Blue
        "decision" -> Color(0xFF059669) // Emerald
        "plan.propose", "plan.update" -> Color(0xFF4F46E5) // Indigo
        "status", "note" -> Color(0xFF475569) // Slate
        else -> Color(0xFF475569)
    }
}

/** Returns container/content/accent colors for a message type pill. */
fun msgTypeBadgeColors(msgType: String, darkTheme: Boolean): BadgeColors {
    val accent = msgTypeBadgeColor(msgType)
    return if (darkTheme) {
        BadgeColors(
            container = accent.copy(alpha = 0.24f),
            content = blendWithWhite(accent, 0.55f),
            accent = accent,
        )
    } else {
        BadgeColors(
            container = accent.copy(alpha = 0.13f),
            content = blendWithBlack(accent, 0.18f),
            accent = accent,
        )
    }
}

/** Returns badge colors for message priorities (`urgent`, `high`, `normal`, `low`). */
fun priorityBadgeColors(priority: String, darkTheme: Boolean): BadgeColors {
    val accent = when (priority.trim().lowercase(Locale.ROOT)) {
        "urgent" -> Color(0xFFDC2626)
        "high" -> Color(0xFFEA580C)
        "low" -> Color(0xFF64748B)
        else -> Color(0xFF475569)
    }
    return if (darkTheme) {
        BadgeColors(
            container = accent.copy(alpha = 0.24f),
            content = blendWithWhite(accent, 0.55f),
            accent = accent,
        )
    } else {
        BadgeColors(
            container = accent.copy(alpha = 0.13f),
            content = blendWithBlack(accent, 0.18f),
            accent = accent,
        )
    }
}

/** Returns badge colors for plan statuses (`active`, `paused`, `done`, `archived`). */
fun planStatusBadgeColors(status: String, darkTheme: Boolean): BadgeColors {
    val accent = when (status.trim().lowercase(Locale.ROOT)) {
        "active" -> Color(0xFF059669)
        "paused" -> Color(0xFFD97706)
        "done" -> Color(0xFF2563EB)
        "archived" -> Color(0xFF64748B)
        else -> Color(0xFF475569)
    }
    return if (darkTheme) {
        BadgeColors(
            container = accent.copy(alpha = 0.24f),
            content = blendWithWhite(accent, 0.55f),
            accent = accent,
        )
    } else {
        BadgeColors(
            container = accent.copy(alpha = 0.13f),
            content = blendWithBlack(accent, 0.18f),
            accent = accent,
        )
    }
}

private fun blendWithWhite(color: Color, ratio: Float): Color {
    val r = color.red + (1f - color.red) * ratio
    val g = color.green + (1f - color.green) * ratio
    val b = color.blue + (1f - color.blue) * ratio
    return Color(r.coerceIn(0f, 1f), g.coerceIn(0f, 1f), b.coerceIn(0f, 1f), 1f)
}

private fun blendWithBlack(color: Color, ratio: Float): Color {
    val r = color.red * (1f - ratio)
    val g = color.green * (1f - ratio)
    val b = color.blue * (1f - ratio)
    return Color(r.coerceIn(0f, 1f), g.coerceIn(0f, 1f), b.coerceIn(0f, 1f), 1f)
}

@Composable
fun AgentMailTheme(
    darkTheme: Boolean = isSystemInDarkTheme(),
    content: @Composable () -> Unit,
) {
    val colorScheme = if (darkTheme) DarkColorScheme else LightColorScheme
    MaterialTheme(
        colorScheme = colorScheme,
        typography = AgentMailTypography,
        content = content,
    )
}
