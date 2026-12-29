"""网页和同一台机器上的程序（GameSight）要来的场次。画面只在内存里。

只看的一场没有键鼠：两家可以同时看，谁要得多按谁的规格。agent 要操控时 live.start 会先把它停掉；看的人接着看 agent 那场。
本机程序操作的一场：对方给了看屏幕和键盘鼠标才行，只能动选定的那一个窗口。它和 agent 谁先开就是谁的，后来的等前面的停。
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import time
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set

from app.logger import setup_logger

from . import broker, config, rules, store
from . import live as realtime
from .live import Done, Live, LiveError

logger = setup_logger(__name__)

TITLE = "协助人要看你的屏幕，只看，不动键盘鼠标"
KEEP_SECONDS = 30.0  # 这么久没人来取画面就停
TICK_SECONDS = 1.0
DECLINED_SECONDS = 300.0  # 对方拒绝或停掉以后，这么久之内本机程序不能再去要，只有网页上的人可以
RECORD_SECONDS = 3.0
NOT_OPEN = "设置里没有打开「让本机程序操作」"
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
        self.by: Any = None  # 本机程序这会儿是替谁在看（shares.Grant）；人在 GameSight 网页上点的没有
        self.barred = ""  # 分享收回了，本机程序再来取画面也不给，重新 start 才行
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


def using(assist_id: str) -> List[Dict[str, str]]:
    """现在谁在看、在操控。"""
    live, feed, found = realtime.current(assist_id), _feeds.get(assist_id), []
    if live is None:
        return []
    asking = "，等对方同意" if live.state in ("calling", "asking") else ""
    if live.purpose != "watch":
        return [{"who": live.by.name if live.by else "GameSight 网页", "doing": ("正在操控" if live.purpose == "control" else "正在用 GameSight 操作") + asking}]
    for who in feed.wants if feed else ():
        name = "网页" if who == PAGE else feed.by.name if feed.by else "GameSight 网页"
        found.append({"who": name, "doing": ("正在看画面" if who == PAGE else "正在用 GameSight 看") + asking})
    return found


def _refusal(assist: Dict[str, Any]) -> str:
    """能不能看，不能就说原因。网页和本机接口都从这里过。"""
    if assist["state"] != "connected":
        return "协助已经结束，或者对方还没连上"
    if not broker.online(assist):
        return "对方的电脑没连着（可能睡眠了、断网了，或者关了窗口）"
    if why := rules.refused(assist, "screenshot"):
        return why
    if broker.allow(assist["id"])["screenshot"] == "never":
        return "对方没有给看屏幕的权限，只有对方自己能放开"
    return ""


def _lately(when: Dict[str, float], assist_id: str) -> bool:
    return assist_id in when and time.monotonic() - when[assist_id] < DECLINED_SECONDS


def _same(one: Any, two: Any) -> bool:
    return (one.share_id if one else 0) == (two.share_id if two else 0)


def _turn_away(feed: _Feed, assist_id: str, by: Any, need: bool) -> None:
    """替别人来的：分享刚收回的不行，抢不了正在用的。不带票据的是人自己在网页上点的，照旧。"""
    if by is None:
        return
    if why := by.lost(need):
        raise LiveError(why)
    job = _jobs.get(assist_id)
    operating = job is not None and (not job.begun or (now := realtime.current(assist_id)) is not None and now.purpose == "program")
    holder = job.by if operating else feed.by
    if (operating or LOCAL in feed.wants) and not _same(holder, by):
        raise LiveError(f"{holder.name if holder else '协助人'}正在用 GameSight 看这台电脑，等 TA 用完")


async def want(assist: Dict[str, Any], who: str, view: Optional[Dict[str, Any]] = None, by: Any = None) -> None:
    """要看。已经有一场就搭着看，没有就在后台开，不等对方同意。不能开就抛 LiveError。by 是本机程序替谁要的。"""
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
    elif now is None and _lately(realtime.declined, assist_id):
        raise LiveError("对方停止了共享，过几分钟再要，或者在网页上重新点看画面")
    feed = _feeds.setdefault(assist_id, _Feed())
    if who == LOCAL:
        _turn_away(feed, assist_id, by, False)
        feed.by, feed.barred = by, ""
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
    if who == LOCAL and (job := _jobs.get(assist_id)):
        job.seen = time.monotonic()
    feed = _feeds.get(assist_id)
    if who == LOCAL and barred(assist_id):
        return
    if feed is None or _watching(assist_id) is None:
        return
    if who in feed.wants:
        feed.wants[who].seen = time.monotonic()
    else:  # 没说要看、直接来取别人开着的
        feed.wants[who] = _Want({"mode": "screen", **SPECS[who]}, time.monotonic())
        _poke(assist_id, feed)


def barred(assist_id: str) -> str:
    """分享收回以后，本机程序取不了画面的原因。"""
    feed = _feeds.get(assist_id)
    return feed.barred if feed else ""


def drop(assist_id: str, share_id: int, gone: bool, reason: str) -> None:
    """分享收回（gone）或改成只能看：靠它开的停下。只是改小的，看的那份留着。"""
    def hit(by: Any, operate: bool) -> bool:
        return by is not None and by.share_id == share_id and (gone or operate and by.level == "operate" and not by.mine)

    live, job, feed = realtime.current(assist_id), _jobs.get(assist_id), _feeds.get(assist_id)
    if job is not None and hit(job.by, True):
        _halt(assist_id, reason)
        if feed is not None:
            feed.error = reason
    if live is not None and live.purpose == "control" and hit(live.by, live.control):
        live.stop(reason)
    if feed is not None and hit(feed.by, False):
        leave(assist_id, LOCAL)
        feed.by, feed.barred, feed.error = None, reason, reason


def leave(assist_id: str, who: str) -> None:
    """不看了。没有别人在看就停；本机程序说不看了，它操作的那场也停；agent 的那场不动。"""
    if who == LOCAL:
        _halt(assist_id, "GameSight 停了")
    feed = _feeds.get(assist_id)
    if feed is None or feed.wants.pop(who, None) is None:
        return
    if feed.wants:
        _poke(assist_id, feed)
    else:
        _close(assist_id, feed, "协助人不看了")


def stop(assist_id: str, reason: str) -> None:
    """不管谁在看、是不是本机程序在操作，都停。"""
    _halt(assist_id, reason)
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
    _jobs.pop(assist_id, None)
    realtime.end_for(assist_id, reason)


async def shutdown() -> None:
    """插件停用。先让 live 把话说完，再收拾还没停下的任务。"""
    for assist_id in list(_feeds):
        if feed := _feeds.pop(assist_id, None):
            feed.task = None
            feed.wants.clear()
    ending = []
    for assist_id in list(_jobs):
        _halt(assist_id, "服务器停了")
        ending.append(_jobs.pop(assist_id).task)
    await realtime.shutdown()
    if ending:
        await asyncio.wait(ending, timeout=RECORD_SECONDS)  # 等它们把结束记下来
    left = list(_tasks)
    for task in left:
        task.cancel()
    await asyncio.gather(*left, return_exceptions=True)


# ---- 本机程序操作一个窗口 ----

class ActFailed(LiveError):
    """一串动作没做成。"""

    def __init__(self, text: str, step: Optional[int] = None, paused: str = "", sent: bool = False) -> None:
        super().__init__(text)
        self.step, self.paused = step, paused
        self.sent = sent  # 这次交来的那一串发没发给对方


class _Job:
    """本机程序操作的一场。停了以后也留着，下一次 act 要用它说原因。"""

    def __init__(self, window: str, by: Any = None) -> None:
        self.window, self.by = window, by  # by 是替谁操作的（shares.Grant）
        self.seen = time.monotonic()
        self.begun = self.ours = False  # 开始去要了没有；是不是我们自己要停的
        self.live: Optional[Live] = None  # 开起来以后才有
        self.why = ""  # 停下的原因
        self.steps = self.doing = 0  # 做完了几步；有几串还没回话
        self.late: List[ActFailed] = []  # 没等结果的那些里没做成的，下一次 act 带出去
        self.task: Optional["asyncio.Task[None]"] = None

    def take_late(self) -> Optional[ActFailed]:
        """取走攒着的错误，几个并成一个。"""
        late, self.late = self.late, []
        if len(late) < 2:
            return late[0] if late else None
        texts = "；".join(dict.fromkeys(str(one) for one in late))
        return ActFailed(f"有 {len(late)} 串没做成：{texts}", late[0].step, next((one.paused for one in late if one.paused), ""))


_jobs: Dict[str, _Job] = {}


def _switched_off() -> bool:
    settings = config.load_config()
    return not (settings.feed_enabled and settings.feed_control)


async def control(assist: Dict[str, Any], window: str, title: str, by: Any = None) -> None:
    """要操作一个窗口。马上返回，不等对方同意；不能开就抛 LiveError。只看的那场会被顶掉。"""
    assist_id, now, job = assist["id"], realtime.current(assist["id"]), _jobs.get(assist["id"])
    if why := (NOT_OPEN if _switched_off() else "") or _refusal(assist) or rules.refused(assist, "control"):
        raise LiveError(why)
    if broker.allow(assist_id)["control"] == "never":
        raise LiveError("对方没有给操作键盘鼠标的权限，只有对方自己能放开")
    feed = _feeds.setdefault(assist_id, _Feed())
    _turn_away(feed, assist_id, by, True)
    if job is not None and (not job.begun or (now is not None and now.purpose == "program")):
        if job.window != window:
            raise LiveError("正在操作另一个窗口，先停了再换")
        return
    # 她自己先用远程操控打开了游戏，现在交给 GameSight 跑脚本：是同一个对话的就接过来，别让她自己等自己
    hers = now is not None and now.purpose == "control" and now.control and by is not None and now.by is not None and now.by.session_id == by.session_id
    if now is not None and now.purpose != "watch" and not hers:
        raise LiveError("她正在操控这台电脑，等她停了再来")
    if _lately(realtime.declined, assist_id) or _lately(realtime.declined_control, assist_id):
        raise LiveError("对方刚拒绝或停掉过，过几分钟再要")
    view = realtime.check_view({"mode": "window", "window": window, **SPECS[LOCAL]})
    if hers:
        now.stop("接着由 GameSight 在选定的窗口里做")
    feed.by, feed.barred, feed.error = by, "", ""
    job = _jobs[assist_id] = _Job(window, by)
    job.task = asyncio.create_task(_operate(assist, job, view, title))
    _tasks.add(job.task)
    job.task.add_done_callback(_tasks.discard)
    await asyncio.sleep(0)  # 让它跑到登记好，这样马上就查得到状态


def _halt(assist_id: str, reason: str) -> None:
    """我们自己要停的，不算出错。按着的键由 live 先松开。"""
    job, live = _jobs.get(assist_id), realtime.current(assist_id)
    if job is None or job.task is None:
        return
    if not job.begun:
        job.begun, job.why = True, reason
        job.task.cancel()
    elif live is not None and live.purpose == "program":
        job.ours, job.why = True, reason
        live.stop(reason)


async def _operate(assist: Dict[str, Any], job: _Job, view: Dict[str, Any], title: str) -> None:
    """开一场，管到它停，开始和结束各记一条。"""
    job.begun = True
    assist_id, asked, started, who = assist["id"], {"by": "GameSight", "window": job.window, "title": title}, False, job.by.who if job.by else ""
    try:
        live = await realtime.start(assist, view, True, title, "program", job.window, by=job.by)
        job.live, started, job.seen = live, True, time.monotonic()  # 等对方点同意的时间不算没人用
        await _record(assist_id, "GameSight 开始操作", asked, "done", who=who)
        while True:
            if _switched_off():  # 聊天里发起的那几项限制，live 自己会看
                _halt(assist_id, NOT_OPEN)
            elif not job.doing and time.monotonic() - job.seen > KEEP_SECONDS:
                _halt(assist_id, f"GameSight {KEEP_SECONDS:.0f} 秒没来取画面，也没有动作")
            await live.until(lambda: False, TICK_SECONDS)
    except LiveError as exc:
        job.why = live.reason if started else str(exc)
        state = "done" if started else "refused" if isinstance(exc, realtime.Refused) else "failed"
    except Exception:
        logger.exception("[远程协助] %s 本机程序操作的一场出错了", assist_id)
        job.why, state = "服务器这边出错了，看日志", "failed"
        if (live := realtime.current(assist_id)) is not None and live.purpose == "program":
            live.stop(job.why)
    if not job.ours and _jobs.get(assist_id) is job and (feed := _feeds.get(assist_id)):
        feed.error = job.why
    if started:
        await _record(assist_id, "GameSight 停止操作", {**asked, "steps": job.steps}, state, f"{job.why}。一共做了 {job.steps} 步", who)
    else:
        await _record(assist_id, "GameSight 开始操作", asked, state, job.why, who)


async def _record(assist_id: str, title: str, args: Dict[str, Any], state: str, text: str = "", who: str = "") -> None:
    try:
        await asyncio.to_thread(store.record, assist_id, "control", title, args, state, text, who)
    except Exception:
        logger.warning("[远程协助] 本机程序的操作没记上", exc_info=True)


def _operating(assist_id: str) -> tuple[_Job, Live]:
    job, live = _jobs.get(assist_id), realtime.current(assist_id)
    if job is None or live is None or live.purpose != "program":
        late = job.take_late() if job else None
        why = job and (job.why or (job.live.reason if job.live else ""))  # 刚停的，那个任务可能还没来得及写 why
        said = f"现在没有在操作{f'：{why}' if why else '，先 control'}"
        raise ActFailed(f"{said}。之前{late}" if late else said, late.step if late else None)
    return job, live


def act(assist_id: str, on: int, steps: List[Dict[str, Any]], wait: bool) -> Optional["asyncio.Future[Done]"]:
    """发一串动作。中间没有 await，谁先调就先发给谁的。要等结果就返回 Future；没做成的抛 ActFailed。

    之前没等结果的那些里有没做成的，这次先报出来，这一串不发：它多半是照着“前面都做了”写的。只有松开的照样发。"""
    job, live = _operating(assist_id)
    job.seen = time.monotonic()
    late, release = job.take_late(), realtime.lets_go(steps)
    if late is not None and not release:
        raise ActFailed(f"之前{late}。这一串没有发", late.step, live.paused or late.paused)
    try:
        frame = live.frame_at(on) if on and not release else None  # 松开的不看是哪张图
        future = live.send_act(steps, frame if frame is not None and realtime.placed(steps) else None)
    except LiveError as exc:
        if late is not None:
            job.late.insert(0, late)
        raise ActFailed(str(exc), paused=live.paused) from exc
    carry, job.doing = not wait or late is not None, job.doing + 1

    def finished(done: "asyncio.Future[Done]") -> None:
        job.seen, job.doing, said = time.monotonic(), job.doing - 1, done.result()
        job.steps += len(steps) if said.ok else said.step or 0
        if carry and not said.ok and live.state != "ended":  # 整场停了的，原因在 job.why 里
            job.late.append(failed(assist_id, said))

    future.add_done_callback(finished)
    if late is not None:
        raise ActFailed(f"之前{late}。这一串松开的已经发了", late.step, live.paused or late.paused, True)
    return future if wait else None


def failed(assist_id: str, done: Done) -> ActFailed:
    live = realtime.current(assist_id)
    where = f"停在第 {done.step + 1} 步" if done.step is not None else "没有做完"
    return ActFailed(f"{where}：{done.text or '对方的程序没说原因'}", done.step, live.paused if live is not None else "", True)


def hold(assist_id: str) -> None:
    """按着键的时候每秒来一次。只是转告对方，不算有人在用。"""
    _operating(assist_id)[1].hold()


# ---- 本机接口的门 ----

def _near(host: str, lan: bool) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    return address.is_loopback or (lan and any(address in net for net in _LAN))


def closed(request: Any, control: bool = False) -> Optional[tuple[int, str]]:
    """这个请求放不放：放返回 None，不放返回状态码和原因。control 是要操作的那几个入口。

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
    if control and not settings.feed_control:
        return 403, NOT_OPEN
    return None
