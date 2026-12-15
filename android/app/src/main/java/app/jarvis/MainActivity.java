package app.jarvis;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.SharedPreferences;
import android.os.Bundle;
import android.text.InputType;
import android.view.Menu;
import android.view.MenuItem;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.EditText;

/** Jarvis 서버(PC)의 웹 화면을 보여주는 얇은 앱. 서버 주소는 처음 한 번 입력해 저장한다. */
public class MainActivity extends Activity {
    private WebView web;
    private SharedPreferences sp;
    private boolean dialogOpen = false;

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        sp = getSharedPreferences("jarvis", MODE_PRIVATE);
        web = new WebView(this);
        setContentView(web);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true); // 접속 토큰(localStorage) 유지
        s.setCacheMode(WebSettings.LOAD_DEFAULT);
        web.setWebViewClient(new WebViewClient() {
            @Override
            public void onReceivedError(WebView v, WebResourceRequest r, WebResourceError e) {
                if (r.isForMainFrame()) askUrl("연결 실패: " + e.getDescription() + "\nPC에서 Jarvis가 켜져 있고 같은 Wi-Fi인지 확인하세요.");
            }
        });
        String u = sp.getString("url", "");
        if (u.isEmpty()) askUrl(null);
        else if (b == null) web.loadUrl(u);
        else web.restoreState(b);
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        web.saveState(out);
    }

    private void askUrl(String msg) {
        if (dialogOpen) return;
        dialogOpen = true;
        final EditText in = new EditText(this);
        in.setInputType(InputType.TYPE_TEXT_VARIATION_URI);
        in.setHint("http://192.168.0.10:8765");
        in.setText(sp.getString("url", ""));
        new AlertDialog.Builder(this)
                .setTitle("Jarvis 서버 주소")
                .setMessage(msg != null ? msg : "PC 터미널에 표시된 '폰 주소'를 입력하세요.")
                .setView(in)
                .setCancelable(false)
                .setPositiveButton("연결", (d, w) -> {
                    dialogOpen = false;
                    String u = in.getText().toString().trim();
                    if (u.isEmpty()) { askUrl("주소를 입력하세요."); return; }
                    if (!u.startsWith("http://") && !u.startsWith("https://")) u = "http://" + u;
                    sp.edit().putString("url", u).apply();
                    web.loadUrl(u);
                })
                .setNegativeButton("닫기", (d, w) -> dialogOpen = false)
                .show();
    }

    @Override
    public boolean onCreateOptionsMenu(Menu m) {
        m.add(0, 1, 0, "서버 주소 변경");
        m.add(0, 2, 1, "새로고침");
        return true;
    }

    @Override
    public boolean onOptionsItemSelected(MenuItem i) {
        if (i.getItemId() == 1) { askUrl(null); return true; }
        if (i.getItemId() == 2) { web.reload(); return true; }
        return super.onOptionsItemSelected(i);
    }

    @Override
    public void onBackPressed() {
        if (web.canGoBack()) web.goBack();
        else super.onBackPressed();
    }
}
