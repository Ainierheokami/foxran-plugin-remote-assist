"""MCP 调用带的票据：让本机程序（GameSight）知道这一次是替谁调用的。

票据只在内存里，随机、十分钟没人来问就作废（在跑的脚本一直在问，最多顺延一天），只对应那一轮的会话和说话的人；他能用什么每次来问都现算。票据不写日志。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from collections import OrderedDict
from dataclasses import replace
from typing import Any, Dict, Optional

from app.logger import setup_logger

from . import config, guard, rules, shares
from .feed import NOT_OPEN
from .rules import Turn
from .shares import CannotUse, Grant

logger = setup_logger(__name__)

KEY = "foxran/caller"
KEEP_SECONDS, LONGEST_SECONDS = 600.0, 24 * 3600.0
MOST = 5000
UNKNOWN = "认不出是替谁调用的（票据过期了，或者不是这里发的），让她重新调用一次"

_tickets: "OrderedDict[str, tuple[float, Turn, float]]" = OrderedDict()


def meta(session_ctx: Any, server: str, tool: str) -> Optional[Dict[str, str]]:
    """宿主每次调用 MCP 工具都来问要附带什么。"""
    remote_only = guard.only_remote(str(getattr(session_ctx, "session_id", "") or ""), server, tool)
    if not remote_only and not config.load_config().feed_enabled:
        return None
    try:
        turn = rules.turn_of(session_ctx)
        return {KEY: issue(replace(turn, remote_only=remote_only or turn.remote_only))}
    except Exception:
        if not remote_only:
            raise
        # 没有票据的会被当成老办法来的，本机照样能碰；给一张不认识的，那边什么都不让做
        logger.exception("没认出是替谁调用的")
        return {KEY: secrets.token_urlsafe(24)}


def issue(turn: Turn) -> str:
    now = time.monotonic()
    while _tickets and (len(_tickets) >= MOST or next(iter(_tickets.values()))[0] <= now):
        _tickets.popitem(last=False)
    ticket = secrets.token_urlsafe(24)
    _tickets[ticket] = (now + KEEP_SECONDS, turn, now)
    return ticket


def clear() -> None:
    _tickets.clear()


def _turn(ticket: str) -> Optional[Turn]:
    """还有效就顺延。能用什么每次现算，顺延不会多给权限，收回了照样马上知道。"""
    now = time.monotonic()
    until, turn, born = _tickets.get(ticket, (0.0, None, 0.0))
    if turn is None or until <= now:
        return None
    _tickets[ticket] = (max(until, min(now + KEEP_SECONDS, born + LONGEST_SECONDS)), turn, born)
    _tickets.move_to_end(ticket)
    return turn


def why_not(grant: Grant, operate: bool) -> str:
    """这台电脑现在不能看（operate 是不能操作）的原因；能就是空的。对方那边给没给另算，开的时候会说。"""
    if why := rules.refused(grant.assist, "screenshot"):
        return why
    if not operate:
        return ""
    if grant.level != "operate":
        return "主人只分享了看，没分享操作"
    settings = config.load_config()
    return rules.refused(grant.assist, "control") or ("" if settings.feed_control else NOT_OPEN)


def _who(turn: Turn) -> str:
    """同一个人每次都一样的编号：名字会重。看不出是哪个账号。"""
    mine = "\n".join([turn.platform, *(turn.people or (turn.session_id,))]) if turn.platform != "webui" else "webui"
    return hmac.new(config.load_config().feed_token.encode(), mine.encode(), hashlib.sha256).hexdigest()[:16]


def look_up(ticket: str) -> Optional[Dict[str, Any]]:
    """这张票是谁的、现在能用什么；不认识的返回 None。"""
    if (turn := _turn(ticket)) is None:
        return None
    # 接下来画面和字会经 MCP 到她那里，先标上防护
    usable = [shares.shown(grant) for grant in shares.grants(turn) if grant.assist["state"] == "connected"]
    return {"name": turn.name, "who": _who(turn), "local": rules.local(turn),
            # 本来能用这台服务器，只是这一次限在远程：改从远程电脑上登记的游戏时，算他自己的
            "trusted": turn.remote_only and rules.local(replace(turn, remote_only=False)), "assists": [
        {"id": grant.assist["id"], "name": grant.assist["name"], "watch": not why_not(grant, False), "operate": not why_not(grant, True),
         "why": why_not(grant, False) or why_not(grant, True)} for grant in usable]}


def allowed(ticket: str, assist_id: str, operate: bool) -> Grant:
    """拿着这张票能不能看（operate 是操作）这一台，不能就抛 CannotUse。"""
    if (turn := _turn(ticket)) is None:
        raise CannotUse(UNKNOWN)
    grant = next((item for item in shares.grants(turn) if item.assist["id"] == assist_id), None)
    if grant is None:
        raise CannotUse("这台电脑不是让她来做的这个人的，主人也没有分享给他")
    if why := why_not(grant, operate):
        raise CannotUse(why)
    return shares.shown(grant)
