"""다른 PC의 Jarvis와 연결한다.
각 PC의 Claude 작업 기록은 그 PC 안에만 있으므로, PC마다 Jarvis를 켜 두고 서로 주소+토큰으로 연결하면
한쪽에서 말해도 '어느 PC에서 하던 작업인지' 찾아 그 PC의 Jarvis에게 일을 맡길 수 있다."""
from __future__ import annotations

import asyncio
import getpass
import json
import os
import re
import socket
import time

import httpx

from .config import os_info

PORT = 8765
BEACON_PORT = 8766
MAGIC = b"JARVIS-WHO"
POLL_EVERY = 1.2    # 다른 PC의 답을 기다리며 확인하는 간격(초)
WATCH_EVERY = 15.0  # 맡긴 일의 뒷소식(작업 알림)을 확인하는 간격(초)


def me() -> dict:
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001
        user = ""
    return {"host": os.environ.get("JARVIS_PC_NAME") or socket.gethostname(), "user": user, "os": os_info()}


def lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def norm_url(url: str) -> str:
    """'192.168.0.5' / 'raven-pc:8765' / 'http://…/' → 'http://host:port'"""
    u = (url or "").strip().rstrip("/")
    if not u:
        raise ValueError("주소가 비어 있습니다")
    if not re.match(r"^https?://", u, re.I):
        u = "http://" + u
    m = re.match(r"^(https?)://(\[[0-9a-fA-F:]+\]|[^/:\s]+)(?::(\d+))?$", u, re.I)
    if not m:
        raise ValueError("주소 형식이 올바르지 않습니다 (예: 192.168.0.5:8765)")
    return f"{m[1].lower()}://{m[2]}:{m[3] or PORT}"


class Peers:
    def __init__(self, db, transport=None):
        self.db = db
        self.transport = transport  # 테스트용: url -> httpx transport
        self._online: dict[int, tuple[float, bool]] = {}

    def all(self) -> list[dict]:
        return self.db.q("SELECT * FROM peers ORDER BY id")

    def find(self, name) -> dict | None:
        """이름(대소문자 무시, 일부만 말해도 됨) 또는 id 로 찾기."""
        ps, key = self.all(), str(name or "").strip().lower()
        if not key:
            return ps[0] if len(ps) == 1 else None
        for p in ps:
            if key in (str(p["id"]), p["name"].lower()):
                return p
        hit = [p for p in ps if key in p["name"].lower() or p["name"].lower() in key]
        return hit[0] if len(hit) == 1 else None

    def client(self, url: str, token: str, timeout: float) -> httpx.AsyncClient:
        kw = {"transport": self.transport(url)} if self.transport else {}
        return httpx.AsyncClient(base_url=url, headers={"Authorization": "Bearer " + token}, timeout=timeout,
                                 trust_env=False, **kw)  # 같은 네트워크 안의 PC라 프록시를 거치지 않는다

    async def call(self, peer: dict, method: str, path: str, body=None, timeout: float = 20, params=None):
        try:
            async with self.client(peer["url"], peer["token"], timeout) as c:
                r = await c.request(method, "/api" + path, json=body, params=params)
        except (httpx.HTTPError, OSError) as e:
            self._online[peer.get("id", 0)] = (time.time(), False)
            raise ConnectionError(f"{peer.get('name') or peer['url']} PC에 연결할 수 없습니다 (꺼져 있거나 Jarvis가 실행 중이 아님): {type(e).__name__}") from e
        if r.status_code == 401:
            raise PermissionError(f"{peer.get('name') or peer['url']} PC의 접속 토큰이 맞지 않습니다")
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail")
            except Exception:  # noqa: BLE001
                detail = r.text[:200]
            raise RuntimeError(f"{peer.get('name') or peer['url']} PC 오류: {detail}")
        self._online[peer.get("id", 0)] = (time.time(), True)
        return r.json()

    async def add(self, url: str, token: str, my_host: str = "") -> dict:
        url = norm_url(url)
        who = await self.call({"url": url, "token": token.strip(), "name": ""}, "GET", "/whoami", timeout=8)
        name = who.get("host") or url
        if name.lower() == my_host.lower():  # 두 PC의 이름이 같으면 주소를 붙여 구분
            name = f"{name}-{url.split('//')[1].split(':')[0]}"
        old = self.db.one("SELECT id FROM peers WHERE url=? OR lower(name)=?", (url, name.lower()))
        if old:
            self.db.update("peers", old["id"], name=name, url=url, token=token.strip())
            pid = old["id"]
        else:
            pid = self.db.x("INSERT INTO peers(name,url,token,created) VALUES(?,?,?,?)", (name, url, token.strip(), time.time()))
        self._online[pid] = (time.time(), True)
        return self.db.one("SELECT * FROM peers WHERE id=?", (pid,))

    def remove(self, pid: int):
        self.db.x("DELETE FROM peers WHERE id=?", (pid,))
        self.db.x("DELETE FROM peer_convs WHERE peer_id=?", (pid,))

    async def online(self, peer: dict, max_age: float = 30) -> bool:
        ts, ok = self._online.get(peer["id"], (0, False))
        if time.time() - ts < max_age:
            return ok
        try:
            await self.call(peer, "GET", "/whoami", timeout=2.5)
            return True
        except Exception:  # noqa: BLE001
            self._online[peer["id"]] = (time.time(), False)
            return False

    async def status(self) -> list[dict]:
        ps = self.all()
        on = await asyncio.gather(*(self.online(p) for p in ps))
        return [{"id": p["id"], "name": p["name"], "url": p["url"], "online": o} for p, o in zip(ps, on)]


# ---------- 같은 네트워크에서 다른 Jarvis 자동 찾기(UDP 방송). 주소만 알려 주며, 연결에는 여전히 그 PC의 토큰이 필요하다.
class _Beacon(asyncio.DatagramProtocol):
    def __init__(self, port):
        self.port, self.transport = port, None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, addr):
        if data.strip() == MAGIC:
            self.transport.sendto(json.dumps({"jarvis": 1, "host": socket.gethostname(), "port": self.port}).encode(), addr)


async def start_beacon(http_port: int, beacon_port: int = BEACON_PORT):
    try:
        t, _ = await asyncio.get_running_loop().create_datagram_endpoint(
            lambda: _Beacon(http_port), local_addr=("0.0.0.0", beacon_port), allow_broadcast=True)
        return t
    except OSError:
        return None  # 포트 사용 중/차단: 자동 찾기만 안 될 뿐 직접 주소 입력으로는 연결 가능


def discover(wait: float = 1.5, beacon_port: int = BEACON_PORT, targets=("255.255.255.255",), mine: str | None = None) -> list[dict]:
    """같은 네트워크의 다른 Jarvis 목록 [{host, url}] (이 PC 자신은 제외)."""
    found, mine = {}, mine or socket.gethostname()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(0.3)
        for t in targets:
            try:
                s.sendto(MAGIC, (t, beacon_port))
            except OSError:
                pass
        end = time.time() + wait
        while time.time() < end:
            try:
                data, addr = s.recvfrom(2048)
                d = json.loads(data.decode())
            except socket.timeout:
                continue
            except (OSError, ValueError):
                break
            if d.get("jarvis") and d.get("host") != mine:
                found[addr[0]] = {"host": str(d.get("host"))[:80], "url": f"http://{addr[0]}:{int(d.get('port') or PORT)}"}
    finally:
        s.close()
    return list(found.values())
