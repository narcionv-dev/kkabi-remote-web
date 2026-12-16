package com.kkabi.remoteweb.web

import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Rect
import android.os.Build
import android.os.Handler
import android.util.Base64
import android.view.PixelCopy
import android.view.View
import android.view.Window
import android.webkit.WebView
import com.kkabi.remoteweb.relay.ScreenshotPolicy
import java.io.ByteArrayOutputStream

/** 캡처 결과(리사이즈·압축 후). base64는 이 객체 밖으로 나갈 때만 쓰고 로그에 남기지 않는다. */
data class CapturedImage(
    val width: Int,
    val height: Int,
    val quality: Int,
    val base64: String,
)

/**
 * WebView 영역 캡처.
 *
 * 1) 화면에 붙어 있으면 `PixelCopy`(API 26+)로 실제 그려진 픽셀을 뜬다.
 * 2) 화면에 없으면(백그라운드) `Canvas`에 직접 그리는 방식으로 대체한다.
 * 3) 둘 다 실패하거나 완전히 빈 화면이면 null — 빈 이미지를 성공으로 속이지 않는다.
 *
 * MediaProjection은 쓰지 않는다(권한·범위 최소화).
 */
object ScreenCapture {

    fun capture(view: WebView, window: Window?, handler: Handler, onCaptured: (Bitmap?) -> Unit) {
        val width = view.width
        val height = view.height
        if (width <= 0 || height <= 0) {
            onCaptured(null)
            return
        }

        // PixelCopy는 View가 아니라 Window/Surface 단위로만 동작한다. 화면에 붙어 있을 때만 시도한다.
        if (window != null && view.isAttachedToWindow && Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val bitmap = runCatching { Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888) }.getOrNull()
            if (bitmap != null) {
                val location = IntArray(2)
                view.getLocationInWindow(location)
                val source = Rect(location[0], location[1], location[0] + width, location[1] + height)
                try {
                    PixelCopy.request(
                        window,
                        source,
                        bitmap,
                        { result ->
                            if (result == PixelCopy.SUCCESS) {
                                onCaptured(bitmap)
                            } else {
                                bitmap.recycle()
                                onCaptured(drawToBitmap(view))
                            }
                        },
                        handler,
                    )
                    return
                } catch (t: Throwable) {
                    bitmap.recycle()
                    // 아래 Canvas 경로로 넘어간다.
                }
            }
        }

        handler.post { onCaptured(drawToBitmap(view)) }
    }

    private fun drawToBitmap(view: WebView): Bitmap? {
        val width = view.width
        val height = view.height
        if (width <= 0 || height <= 0) return null
        return runCatching {
            val bitmap = Bitmap.createBitmap(width, height, Bitmap.Config.ARGB_8888)
            val canvas = Canvas(bitmap)
            view.draw(canvas)
            bitmap
        }.getOrNull()
    }

    /** 완전히 빈 캡처(검은 알파 0)인지 확인한다. 전부 투명하면 실패로 본다. */
    fun isBlank(bitmap: Bitmap): Boolean {
        val stepX = (bitmap.width / 8).coerceAtLeast(1)
        val stepY = (bitmap.height / 8).coerceAtLeast(1)
        var y = 0
        while (y < bitmap.height) {
            var x = 0
            while (x < bitmap.width) {
                if (bitmap.getPixel(x, y) != 0) return false
                x += stepX
            }
            y += stepY
        }
        return true
    }

    fun encodeJpeg(bitmap: Bitmap, maxEdge: Int = ScreenshotPolicy.MAX_EDGE_PX, quality: Int = ScreenshotPolicy.JPEG_QUALITY): CapturedImage? {
        val scaled = scale(bitmap, maxEdge) ?: return null
        val width = scaled.width
        val height = scaled.height
        return runCatching {
            val output = ByteArrayOutputStream()
            val ok = scaled.compress(Bitmap.CompressFormat.JPEG, quality, output)
            if (scaled !== bitmap) scaled.recycle()
            if (!ok) return null
            CapturedImage(
                width = width,
                height = height,
                quality = quality,
                base64 = Base64.encodeToString(output.toByteArray(), Base64.NO_WRAP),
            )
        }.getOrNull()
    }

    private fun scale(bitmap: Bitmap, maxEdge: Int): Bitmap? {
        val (width, height) = ScreenshotPolicy.scaledSize(bitmap.width, bitmap.height, maxEdge)
        if (width <= 0 || height <= 0) return null
        if (width == bitmap.width && height == bitmap.height) return bitmap
        return runCatching { Bitmap.createScaledBitmap(bitmap, width, height, true) }.getOrNull()
    }

    /** View가 붙어 있지 않아도 크기를 갖게 한다(WebView 렌더링 요구사항). */
    fun ensureMeasured(view: View, width: Int = 1080, height: Int = 1920) {
        if (view.parent == null && (view.width == 0 || view.height == 0)) {
            view.measure(
                View.MeasureSpec.makeMeasureSpec(width, View.MeasureSpec.EXACTLY),
                View.MeasureSpec.makeMeasureSpec(height, View.MeasureSpec.EXACTLY),
            )
            view.layout(0, 0, view.measuredWidth, view.measuredHeight)
        }
    }
}
