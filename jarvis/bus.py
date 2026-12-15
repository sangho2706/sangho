import asyncio


class Bus:
    """서버 → 모든 접속 클라이언트(PC/폰)로 실시간 이벤트 전달."""

    def __init__(self):
        self.subs: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self.subs.add(q)
        return q

    def unsubscribe(self, q):
        self.subs.discard(q)

    def publish(self, ev: dict):
        for q in list(self.subs):
            try:
                q.put_nowait(ev)
            except asyncio.QueueFull:
                self.subs.discard(q)  # 느린 클라이언트는 끊고 재접속 시 재동기화
