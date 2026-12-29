"""只看的一场：网页的缩略图和同一台机器上的认图程序要来的画面。没有键鼠，画面只在内存里。

两家可以同时看，谁要得多按谁的规格。agent 要操控时 live.start 会先把它停掉；看的人接着看 agent 那场。
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional, Set

from app.logger import setup_logger

from . import broker, config, rules
from . import live as realtime
from .live import Live, LiveError

logger = setup_logger(__name__)

TITLE = "协助人要看你的屏幕，只看，不动键盘鼠标"
KEEP_SECONDS = 30.0  # 这么久没人来取画面就停
TICK_SECONDS = 1.0
DECLINED_SECONDS = 300.0  # 对方拒绝或停掉以后，这么久之内本机程序不能再去要，只有网页上的人可以
PAGE, LOCAL = "page", "local"
SPECS: Dict[str, Dict[str, Any]] = {PAGE: {"fps": 2, "max": 640, "quality": 50}, LOCAL: {"fps": 15, "max": 1920, "quality": 80}}
_LAN = [ipaddress.ip_network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")]
_FORWARDED = ("x-real-ip", "forwarded")


@dataclass
class _Want:
    view: Dict[str, Any]
    seen: float


class _Feed:
    """一次协助里谁在看、开没开起来。"""

    def __init__(self) -> None:
        self.wants: Dict[str, _Want] = {}
        self.error = ""
        self.task: Optional["asyncio.Task[None]"] = None
        self.begun = False  # 那个任务已经去开了；没开始之前 live.current 还是空的
        self.changed = False
        self.failed_view: Optional[Dict[str, Any]] = None  # 对方换不成的，没人再要就不反复试


_feeds: Dict[str, _Feed] = {}
_tasks: Set["asyncio.Task[None]"] = set()


def _merged(feed: _Feed) -> Dict[str, Any]:
    """画面范围听本机程序的，清楚程度取最高的。"""
    views = [want.view for want in feed.wants.values()]
    base = feed.wants[LOCAL].view if LOCAL in feed.wants else {"mode": "screen"}
    return {**base, **{key: max(view[key] for view in views) for key in ("fps", "max", "quality")}}


def _poke(assist_id: str, feed: _Feed) -> None:
    feed.changed = True
    if live := _watching(assist_id):
        live.nudge()


def _watching(assist_id: str) -> Optional[Live]:
    live = realtime.current(assist_id)
    return live if live is not None and live.purpose == "watch" else None


def error(assist_id: str) -> str:
    """上次没开起来，或者看着看着停了的原因。"""
    feed = _feeds.get(assist_id)
    return feed.error if feed else ""


def _refusal(assist: Dict[str, Any]) -> str:
    """能不能开一场只看的，不能就说原因。网页和本机接口都从这里过。"""
    if assist["state"] != "connected":
        return "协助已经结束，或者对方还没连上"
    if not broker.online(assist):
        return "对方的电脑没连着（可能睡眠了、断网了，或者关了窗口）"
    if why := rules.refused(assist, "screenshot"):
        return why
    if broker.allow(assist["id"])["screenshot"] == "never":
        return "对方没有给看屏幕的权限，只有对方自己能放开"
    return ""


async def want(assist: Dict[str, Any], who: str, view: Optional[Dict[str, Any]] = None) -> None:
    """要看。已经有一场就搭着看，没有就在后台开，不等对方同意。不能开就抛 LiveError。"""
    if view is not None:
        view = realtime.check_view(view)
        if view["mode"] not in ("screen", "window"):
            raise LiveError("只看的时候，画面范围只能是整屏或一个窗口")
    assist_id = assist["id"]
    now = realtime.current(assist_id)
    if now is None and (why := _refusal(assist)):
        raise LiveError(why)
    if who == PAGE:
        realtime.declined.pop(assist_id, None)
    elif now is None and time.monotonic() - realtime.declined.get(assist_id, -DECLINED_SECONDS) < DECLINED_SECONDS:
        raise LiveError("对方停止了共享，过几分钟再要，或者在网页上重新点看画面")
    feed = _feeds.setdefault(assist_id, _Feed())
    feed.error = ""
    if now is not None and now.purpose != "watch":
        return
    kept = feed.wants[who].view if who in feed.wants else SPECS[who]
    feed.wants[who] = _Want({"mode": "screen", **SPECS[who], **view} if view is not None else {"mode": "screen", **kept}, time.monotonic())
    feed.failed_view = None
    if feed.task is None or (feed.begun and now is None):  # 后一种：刚停，那个任务还没来得及收尾
        feed.begun = False
        feed.task = asyncio.create_task(_run(assist, feed))
        _tasks.add(feed.task)
        feed.task.add_done_callback(_tasks.discard)
        await asyncio.sleep(0)  # 让它跑到登记好，这样马上就查得到状态
    else:
        _poke(assist_id, feed)


def seen(assist_id: str, who: str) -> None:
    """来取画面了，算有人在看。"""
    feed = _feeds.get(assist_id)
    if feed is None or _watching(assist_id) is None:
        return
    if who in feed.wants:
        feed.wants[who].seen = time.monotonic()
    else:  # 没说要看、直接来取别人开着的
        feed.wants[who] = _Want({"mode": "screen", **SPECS[who]}, time.monotonic())
        _poke(assist_id, feed)


def leave(assist_id: str, who: str) -> None:
    """不看了。没有别人在看就停；agent 的那场不动。"""
    feed = _feeds.get(assist_id)
    if feed is None or feed.wants.pop(who, None) is None:
        return
    if feed.wants:
        _poke(assist_id, feed)
    else:
        _close(assist_id, feed, "协助人不看了")


def stop(assist_id: str, reason: str) -> None:
    """不管谁在看都停。"""
    if feed := _feeds.get(assist_id):
        _close(assist_id, feed, reason)


def _close(assist_id: str, feed: _Feed, reason: str) -> None:
    """自己要停的，不算出错。任务从这里摘下来，它收尾时就不会再动后来的人留下的东西。"""
    task, feed.task = feed.task, None
    feed.wants.clear()
    if live := _watching(assist_id):
        live.stop(reason)
    if task is not None and not feed.begun:
        task.cancel()


async def _run(assist: Dict[str, Any], feed: _Feed) -> None:
    """开一场，一直管到它停。"""
    me, live, problem = asyncio.current_task(), None, ""
    feed.begun = True
    try:
        live = await realtime.start(assist, _merged(feed), control=False, title=TITLE, purpose="watch")
        for one in feed.wants.values():  # 等对方点同意的时间不算没人看
            one.seen = time.monotonic()
        await _keep(assist["id"], live, feed)
    except realtime.Replaced:
        pass
    except LiveError as exc:
        problem = str(exc)
    except Exception:
        logger.exception("[远程协助] %s 只看的画面出错了", assist["id"])
        problem = "服务器这边出错了，看日志"
    finally:
        if live is not None:
            live.stop("不看了")
        if feed.task is me:
            feed.task = None
            feed.wants.clear()
            feed.error = problem


async def _keep(assist_id: str, live: Live, feed: _Feed) -> None:
    """有人看就留着，要的规格变了就换。这一场停了，live.until 会抛 Ended。"""
    while feed.task is asyncio.current_task():
        now = time.monotonic()
        for who in [who for who, one in feed.wants.items() if now - one.seen > KEEP_SECONDS]:
            del feed.wants[who]
        if not feed.wants:
            _close(assist_id, feed, "没有人在看了")
            return
        feed.changed, view = False, _merged(feed)
        if live.state == "ready" and view not in (live.view, feed.failed_view):
            try:
                await live.set_view(view)
                feed.error = ""
            except LiveError as exc:
                if live.state == "ready":  # 断线的等连回来再换
                    feed.failed_view, feed.error = view, str(exc)
        await live.until(lambda: feed.changed, TICK_SECONDS)


def end_for(assist_id: str, reason: str) -> None:
    """协助结束：什么场都停，也不用再记着谁在看。"""
    stop(assist_id, reason)
    _feeds.pop(assist_id, None)
    realtime.end_for(assist_id, reason)


async def shutdown() -> None:
    """插件停用。先让 live 把话说完，再收拾还没停下的任务。"""
    for assist_id in list(_feeds):
        if feed := _feeds.pop(assist_id, None):
            feed.task = None
            feed.wants.clear()
    await realtime.shutdown()
    left = list(_tasks)
    for task in left:
        task.cancel()
    await asyncio.gather(*left, return_exceptions=True)


# ---- 本机接口的门 ----

def _near(host: str, lan: bool) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    return address.is_loopback or (lan and any(address in net for net in _LAN))


def closed(request: Any) -> Optional[tuple[int, str]]:
    """这个请求放不放：放返回 None，不放返回状态码和原因。

    反向代理多半就在同一台机器上，来源也是回环地址，所以带转发头的一律不收。令牌最后才看，外面的人试不了。"""
    settings = config.load_config()
    if not settings.feed_enabled:
        return 404, "没有打开本机画面接口"
    if any(name in _FORWARDED or name.startswith("x-forwarded-") for name in request.headers.keys()):
        return 403, "只收直接来的请求，不收转发的"
    if not _near(request.client.host if request.client else "", settings.feed_lan):
        return 403, "只收这台机器自己的请求" if not settings.feed_lan else "只收本机和局域网的请求"
    given = request.headers.get("x-feed-token", "")
    if not settings.feed_token or not hmac.compare_digest(given.encode(), settings.feed_token.encode()):
        return 401, "令牌不对"
    return None
