import argparse
import socket

import uvicorn

from .config import get_token


def lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def main():
    ap = argparse.ArgumentParser(description="Jarvis 서버")
    ap.add_argument("--host", default="127.0.0.1", help="폰에서 접속하려면 0.0.0.0")
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    from . import updater
    if updater.auto():
        raise SystemExit(updater.RESTART_CODE)
    from .server import create_app
    tok = get_token()
    print("=" * 56)
    print(f" Jarvis  PC : http://127.0.0.1:{a.port}")
    if a.host == "0.0.0.0":
        print(f"         폰 : http://{lan_ip()}:{a.port}   (같은 Wi-Fi/Tailscale)")
    print(f" 접속 토큰 : {tok}")
    print("=" * 56)
    uvicorn.run(create_app(port=a.port), host=a.host, port=a.port, log_level="warning")


if __name__ == "__main__":
    main()
