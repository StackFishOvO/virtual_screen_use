package com.sj010.ghid

import android.os.Build
import android.os.Bundle
import android.os.SystemClock
import android.view.WindowManager
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.dp
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import kotlinx.coroutines.delay
import kotlin.math.sin

/**
 * A deliberately sparse, always-on screen for long-running HID sessions.
 *
 * The screen is black (OLED-safe), system bars are hidden, and a very dim point
 * slowly travels across the panel so that no fixed pixel is driven continuously.
 * Tap anywhere to leave this screen; the HID foreground service keeps running.
 */
class AmbientActivity : ComponentActivity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        WindowCompat.setDecorFitsSystemWindows(window, false)

        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            window.attributes = window.attributes.apply {
                layoutInDisplayCutoutMode =
                    WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES
            }
        }

        WindowInsetsControllerCompat(window, window.decorView).apply {
            systemBarsBehavior =
                WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
            hide(WindowInsetsCompat.Type.systemBars())
        }

        Toast.makeText(this, "Anti-burn-in mode: tap to leave", Toast.LENGTH_SHORT).show()

        setContent {
            AmbientBurnInScreen(onExit = { finish() })
        }
    }

    override fun onWindowFocusChanged(hasFocus: Boolean) {
        super.onWindowFocusChanged(hasFocus)
        if (hasFocus) {
            WindowInsetsControllerCompat(window, window.decorView).apply {
                systemBarsBehavior =
                    WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
                hide(WindowInsetsCompat.Type.systemBars())
            }
        }
    }
}

@Composable
private fun AmbientBurnInScreen(onExit: () -> Unit) {
    var elapsedMs by remember { mutableLongStateOf(0L) }
    LaunchedEffect(Unit) {
        val startedAt = SystemClock.uptimeMillis()
        while (true) {
            elapsedMs = SystemClock.uptimeMillis() - startedAt
            delay(60L)
        }
    }

    Canvas(
        modifier = Modifier
            .fillMaxSize()
            .background(Color.Black)
            .clickable(onClick = onExit)
    ) {
        val seconds = elapsedMs / 1000f
        val center = Offset(
            x = size.width * (0.5f + 0.34f * sin(seconds * 0.31f)),
            y = size.height * (0.5f + 0.34f * sin(seconds * 0.23f + 1.3f))
        )
        // Keep the moving marker extremely dim: enough to see, far below the
        // brightness that would age an OLED panel at one location.
        drawCircle(
            color = Color(0xFF1C1C1C),
            radius = 7.dp.toPx(),
            center = center
        )
        drawCircle(
            color = Color(0xFF0B0B0B),
            radius = 44.dp.toPx(),
            center = center
        )
    }
}
