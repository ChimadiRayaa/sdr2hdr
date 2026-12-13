package com.sdr2hdr.app

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.content.ContentValues
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.os.Environment
import android.provider.MediaStore
import android.system.Os
import android.webkit.URLUtil
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Toast
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import java.io.File
import java.net.HttpURLConnection
import java.net.URL

class MainActivity : Activity() {
    private lateinit var web: WebView
    private var chooser: ValueCallback<Array<Uri>>? = null
    private val reqFile = 11
    private lateinit var outDir: File

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        outDir = File(getExternalFilesDir(Environment.DIRECTORY_MOVIES), "SDR2HDR")

        web = WebView(this)
        setContentView(web)
        web.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            mediaPlaybackRequiresUserGesture = false
            allowFileAccess = false
        }
        web.webViewClient = WebViewClient()
        web.webChromeClient = object : WebChromeClient() {
            override fun onShowFileChooser(
                w: WebView,
                cb: ValueCallback<Array<Uri>>,
                p: WebChromeClient.FileChooserParams
            ): Boolean {
                chooser?.onReceiveValue(null)
                chooser = cb
                val i = Intent(Intent.ACTION_GET_CONTENT).apply {
                    addCategory(Intent.CATEGORY_OPENABLE)
                    type = "video/*"
                }
                return try {
                    @Suppress("DEPRECATION")
                    startActivityForResult(i, reqFile)
                    true
                } catch (e: Exception) {
                    chooser = null
                    false
                }
            }
        }
        // tombol "Unduh" di GUI -> simpan ke Movies/SDR2HDR lewat MediaStore
        web.setDownloadListener { url, _, cd, mime, _ ->
            saveToMovies(url, URLUtil.guessFileName(url, cd, mime))
        }

        requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), 1)
        startForegroundService(Intent(this, KeepAliveService::class.java))
        startBackend()
    }

    private fun startBackend() {
        Thread {
            try {
                Os.setenv("SDR2HDR_NATIVE", applicationInfo.nativeLibraryDir, true)
                Os.setenv("SDR2HDR_BIN", File(filesDir, "bin").absolutePath, true)
                Os.setenv("SDR2HDR_TMP", File(cacheDir, "work").absolutePath, true)
                Os.setenv("SDR2HDR_OUT", outDir.absolutePath, true)
                if (!Python.isStarted()) Python.start(AndroidPlatform(this))
                val port = Python.getInstance().getModule("sdr2hdr")
                    .callAttr("start_server", 18080).toInt()
                runOnUiThread { web.loadUrl("http://127.0.0.1:$port/") }
            } catch (e: Throwable) {
                runOnUiThread {
                    web.loadData("<pre>Gagal memulai:\n$e</pre>", "text/html", "utf-8")
                }
            }
        }.start()
    }

    private fun saveToMovies(url: String, name: String) {
        Thread {
            try {
                val conn = URL(url).openConnection() as HttpURLConnection
                val values = ContentValues().apply {
                    put(MediaStore.Video.Media.DISPLAY_NAME, name)
                    put(MediaStore.Video.Media.MIME_TYPE, "video/mp4")
                    put(MediaStore.Video.Media.RELATIVE_PATH, Environment.DIRECTORY_MOVIES + "/SDR2HDR")
                    put(MediaStore.Video.Media.IS_PENDING, 1)
                }
                val uri = contentResolver.insert(MediaStore.Video.Media.EXTERNAL_CONTENT_URI, values)!!
                contentResolver.openOutputStream(uri)!!.use { o ->
                    conn.inputStream.use { it.copyTo(o, 1 shl 20) }
                }
                values.clear()
                values.put(MediaStore.Video.Media.IS_PENDING, 0)
                contentResolver.update(uri, values, null, null)
                File(outDir, name).delete() // hapus salinan internal supaya tidak memakan dua kali ruang
                runOnUiThread { toast("Tersimpan di Movies/SDR2HDR") }
            } catch (e: Exception) {
                runOnUiThread { toast("Gagal menyimpan: ${e.message}") }
            }
        }.start()
    }

    private fun toast(s: String) = Toast.makeText(this, s, Toast.LENGTH_LONG).show()

    @Deprecated("Deprecated in Java")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        if (requestCode == reqFile) {
            chooser?.onReceiveValue(WebChromeClient.FileChooserParams.parseResult(resultCode, data))
            chooser = null
        } else {
            @Suppress("DEPRECATION")
            super.onActivityResult(requestCode, resultCode, data)
        }
    }

    override fun onDestroy() {
        if (isFinishing) stopService(Intent(this, KeepAliveService::class.java))
        super.onDestroy()
    }
}
