"""PC 앱: 서버를 백그라운드로 띄우고 전용 창(pywebview)으로 연다. pywebview가 없으면 브라우저로 연다."""
import os
import threading
import time
import webbrowser

import uvicorn

from .config import get_token
from .server import create_app

PORT = 8765
_restart = threading.Event()


def main():
    from . import updater
    if updater.auto():
        raise SystemExit(updater.RESTART_CODE)
    cfg = uvicorn.Config(create_app(port=PORT), host="0.0.0.0", port=PORT, log_level="warning")
    server = uvicorn.Server(cfg)
    threading.Thread(target=server.run, daemon=True).start()
    while not server.started:
        time.sleep(0.1)
    from .__main__ import lan_ip
    print(f"PC: http://127.0.0.1:{PORT} | 폰: http://{lan_ip()}:{PORT} | 토큰: {get_token()}")
    url = f"http://127.0.0.1:{PORT}/"
    try:
        import webview  # pip install pywebview
        # 대화 모드에서 클릭 없이도 답변을 소리로 읽을 수 있게(WebView2 자동 재생 허용)
        flag = "--autoplay-policy=no-user-gesture-required"
        cur = os.environ.get("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "")
        if flag not in cur:
            os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (cur + " " + flag).strip()
        webview.create_window("Jarvis", url, width=1100, height=800)
        webview.start()
    except ImportError:
        webbrowser.open(url)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
    server.should_exit = True
    if _restart.is_set():
        raise SystemExit(75)


if __name__ == "__main__":
    main()
