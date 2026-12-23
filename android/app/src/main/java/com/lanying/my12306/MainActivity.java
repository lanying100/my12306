package com.lanying.my12306;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.Intent;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.util.Log;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.TextView;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

/**
 * 安卓入口：后台启动内嵌 Python 本地服务，再用全屏 WebView 直接打开界面，
 * 无需用户手动打开浏览器或输入网址。
 */
public class MainActivity extends Activity {
    private static final String TAG = "my12306";
    private static final int PORT = 8765;
    private static volatile boolean serverReady = false;
    private static volatile String serverUrl = "http://127.0.0.1:" + PORT + "/";

    private WebView webView;
    private TextView statusView;

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.WHITE);

        webView = new WebView(this);
        webView.setLayoutParams(new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        webView.setBackgroundColor(Color.WHITE);
        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setDatabaseEnabled(true);
        settings.setLoadWithOverviewMode(true);
        settings.setUseWideViewPort(true);
        webView.setWebChromeClient(new WebChromeClient());
        webView.setWebViewClient(new WebViewClient() {
            @Override
            public void onPageFinished(WebView view, String url) {
                hideStatus();
            }

            @Override
            public boolean shouldOverrideUrlLoading(WebView view, String url) {
                return openExternalLink(url);
            }

            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                return openExternalLink(request.getUrl() == null ? null : request.getUrl().toString());
            }
        });
        root.addView(webView);

        statusView = new TextView(this);
        statusView.setText("正在启动本地服务…");
        statusView.setTextSize(15);
        statusView.setTextColor(Color.parseColor("#334155"));
        statusView.setGravity(Gravity.CENTER);
        statusView.setPadding(48, 48, 48, 48);
        root.addView(statusView, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));
        setContentView(root);

        if (serverReady) {
            webView.loadUrl(serverUrl);
        } else {
            startServerAndLoad();
        }
    }

    /** 本地页面继续在 WebView 内打开，外部链接（如发布页）交给系统浏览器。 */
    private boolean openExternalLink(String url) {
        if (url == null) return false;
        if (url.startsWith("http://127.0.0.1") || url.startsWith("http://localhost")) {
            return false;
        }
        if (url.startsWith("http://") || url.startsWith("https://")) {
            try {
                startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url)));
            } catch (Exception exc) {
                Log.w(TAG, "open external link failed", exc);
            }
            return true;
        }
        return false;
    }

    private void hideStatus() {
        if (statusView != null) statusView.setVisibility(View.GONE);
    }

    private void startServerAndLoad() {
        final String filesDir = getFilesDir().getAbsolutePath();
        new Thread(new Runnable() {
            @Override
            public void run() {
                try {
                    if (!Python.isStarted()) {
                        Python.start(new AndroidPlatform(MainActivity.this));
                    }
                    PyObject url = Python.getInstance().getModule("spike")
                            .callAttr("ensure_app_server", filesDir, PORT);
                    serverUrl = url.toString();
                    serverReady = true;
                    runOnUiThread(new Runnable() {
                        @Override
                        public void run() {
                            if (isFinishing() || isDestroyed()) return;
                            if (statusView != null) statusView.setText("正在加载界面…");
                            webView.loadUrl(serverUrl);
                        }
                    });
                } catch (final Throwable t) {
                    final String err = Log.getStackTraceString(t);
                    Log.e(TAG, "start server failed", t);
                    runOnUiThread(new Runnable() {
                        @Override
                        public void run() {
                            if (statusView != null) {
                                statusView.setText("服务启动失败：\n" + err);
                            }
                        }
                    });
                }
            }
        }, "backend-start").start();
    }

    @Override
    public void onBackPressed() {
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onDestroy() {
        if (webView != null) {
            webView.stopLoading();
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }
}
