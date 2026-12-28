"""不登录就能碰到的入口用的：认来源、限次、占位、解析不可信的 JSON。

都只放内存，来源再多也只记有限个。反向代理没把真实地址带过来时，所有人看着是同一个内网地址，
分不出谁是谁，按来源的限制就不算在它头上：宁可少拦一点，也不能让一个人乱试把所有人锁在外面。
"""

from __future__ import annotations

import ipaddress
import json
import re
import time
from collections import OrderedDict, deque
from contextlib import contextmanager
from typing import Any, Deque, Dict, Iterator, Union

MAX_SOURCES = 5000
_LONE = re.compile(r"\\u[dD][89a-fA-F]")


def source(connection: Any) -> str:
    """这个请求或 WebSocket 从哪来；分不清是谁时返回空。IPv6 一家通常分到整个 /64，算一个来源。"""
    try:
        address = ipaddress.ip_address(connection.client.host if connection.client else "")
    except ValueError:
        return ""
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is None:
            return str(ipaddress.ip_network((int(address) >> 64 << 64, 64))) if address.is_global else ""
        address = address.ipv4_mapped
    return str(address) if address.is_global else ""


class Tally:
    """每个来源最近一段时间有几次。"""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self._at: "OrderedDict[str, Deque[float]]" = OrderedDict()

    def count(self, who: str) -> int:
        times = self._at.get(who)
        while times and times[0] <= time.monotonic() - self.seconds:
            times.popleft()
        return len(times or ())

    def add(self, who: str) -> None:
        self._at.setdefault(who, deque()).append(time.monotonic())
        self._at.move_to_end(who)
        if len(self._at) > MAX_SOURCES:
            self._at.popitem(last=False)

    def give_back(self, who: str) -> None:
        if times := self._at.get(who):
            times.pop()

    def clear(self) -> None:
        self._at.clear()


class Busy(Exception):
    """占满了。mine 为真是这个来源自己占满的。"""

    def __init__(self, mine: bool) -> None:
        super().__init__(mine)
        self.mine = mine


class Slots:
    """同时最多几个。who 是空的只算总数。"""

    def __init__(self) -> None:
        self._held: Dict[str, int] = {}

    @contextmanager
    def hold(self, who: str, each: int, total: int) -> Iterator[None]:
        if who and self._held.get(who, 0) >= each:
            raise Busy(True)
        if sum(self._held.values()) >= total:
            raise Busy(False)
        self._held[who] = self._held.get(who, 0) + 1
        try:
            yield
        finally:
            self._held[who] -= 1
            if not self._held[who]:
                del self._held[who]


def read_json(data: Union[str, bytes, bytearray]) -> Any:
    """解析对方发来的 JSON，不对就 ValueError。落单的代理字符换成问号：它存不进库，也发不出去。"""
    text = data if isinstance(data, str) else data.decode("utf-8")
    try:
        found = json.loads(text)
        if _LONE.search(text):
            found = json.loads(json.dumps(found, ensure_ascii=False).encode("utf-8", "replace"))
    except RecursionError:
        raise ValueError("套得太深") from None
    return found
