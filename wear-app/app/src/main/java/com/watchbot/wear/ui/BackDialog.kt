package com.watchbot.wear.ui

import android.app.Activity
import android.app.Dialog
import android.content.Context
import android.os.Build
import android.os.SystemClock
import android.view.MotionEvent
import android.view.View
import android.view.ViewConfiguration
import android.widget.FrameLayout
import android.window.OnBackInvokedCallback
import android.window.OnBackInvokedDispatcher
import kotlin.math.abs

/**
 * A full-screen dialog with pages. The system can close a dialog in several ways (a key, a gesture, a callback), and that
 * differs between versions of Wear OS and between watches. All of them end in [goBack], as in `SettingsDialog`; only
 * [close] closes.
 */
internal class BackDialog(context: Context, private val goBack: () -> Unit) :
    Dialog(context, android.R.style.Theme_Black_NoTitleBar_Fullscreen) {
    private val behind = context as? Activity
    private var closed = false
    private var wentBackAt = 0L
    private var stopListening = {}

    init {
        setCancelable(true)
        setCanceledOnTouchOutside(false)
    }

    fun back() {
        val now = SystemClock.uptimeMillis()
        if (now - wentBackAt < 400L) return // one press can arrive in more than one way
        wentBackAt = now
        goBack()
    }

    fun close() {
        closed = true
        dismiss()
    }

    @Deprecated("Deprecated in Java")
    override fun onBackPressed() = back()

    override fun dismiss() = if (closed || !isShowing) super.dismiss() else back()

    override fun onStart() {
        super.onStart()
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return
        onBackInvokedDispatcher.registerOnBackInvokedCallback(OnBackInvokedDispatcher.PRIORITY_DEFAULT) { back() }
        val dispatcher = behind?.onBackInvokedDispatcher ?: return
        val fromBehind = OnBackInvokedCallback { back() }
        dispatcher.registerOnBackInvokedCallback(OnBackInvokedDispatcher.PRIORITY_OVERLAY, fromBehind)
        stopListening = { dispatcher.unregisterOnBackInvokedCallback(fromBehind) }
    }

    override fun onStop() {
        stopListening()
        stopListening = {}
        super.onStop()
    }
}

/** Swiping to the right goes back, and [page] follows the finger. */
internal class SwipeBackLayout(context: Context, private val page: () -> View, private val goBack: () -> Unit) : FrameLayout(context) {
    private val slop = ViewConfiguration.get(context).scaledTouchSlop
    private var startX = 0f
    private var startY = 0f
    private var watching = false

    override fun onInterceptTouchEvent(ev: MotionEvent): Boolean {
        when (ev.actionMasked) {
            MotionEvent.ACTION_DOWN -> {
                startX = ev.x
                startY = ev.y
                watching = true
            }
            MotionEvent.ACTION_POINTER_DOWN -> watching = false // two thumbs typing, not a swipe
            MotionEvent.ACTION_MOVE -> if (watching) {
                val dx = ev.x - startX
                val dy = abs(ev.y - startY)
                if (dx > slop * 2.2f && dx > dy * 1.7f) return true
                if (dy > slop * 1.8f && dy > abs(dx)) watching = false
            }
        }
        return false
    }

    override fun onTouchEvent(ev: MotionEvent): Boolean {
        val dx = (ev.x - startX).coerceAtLeast(0f)
        when (ev.actionMasked) {
            MotionEvent.ACTION_POINTER_DOWN -> watching = false
            MotionEvent.ACTION_MOVE -> if (watching) {
                page().translationX = dx * 0.45f
                page().alpha = (1f - dx / width * 0.45f).coerceIn(0.45f, 1f)
            }
            MotionEvent.ACTION_UP, MotionEvent.ACTION_CANCEL -> {
                val moved = page()
                if (watching && ev.actionMasked == MotionEvent.ACTION_UP && dx > width * 0.24f) goBack()
                watching = false
                moved.animate().translationX(0f).alpha(1f).setDuration(140L).start()
            }
        }
        return true
    }
}
