"""在聊天里发起一次协助。

群里开口发起的，协助也绑在发起人和她的私聊上，之后都在那边做，群里什么都不留。只有超管发起、设置里又关了「只听发起的人」，
才留在发起的那个聊天。配对码只私聊发给发起人本人，发不过去就不建，也不写进工具结果（工具结果会留在历史里）。
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from app.logger import setup_logger

from . import broker, config, program, rules, store
from .api import invite

logger = setup_logger(__name__)

OPERATOR_SHOWN = 40  # 对方的程序只显示这么长的协助人名字
_KEPT = "从对方电脑里查到的内容会留在这个聊天的记录里，不想留就到网页「远程协助」里新建。"
_NOT_PRIVATE = "这个聊天不是隐私会话，从对方电脑里查到的内容会和平常的聊天一样留在记录里；不想留就到网页「远程协助」里新建。这一点跟他说一声。"


class CannotStart(Exception):
    """发起不了，内容可以直接给她看。"""


def _private_session_of(platform: str, user_id: str) -> Optional[tuple[str, str, str]]:
    """和发起人本人的私聊：（平台, 账号, 会话）。

    有的平台上同一个人在群里和私聊里是两个账号。换账号找时要已经确认是同一个人；只许超管发起时，那个账号自己也得是超管。"""
    from app.adapters.control.policy import platform_policy
    from app.conversation.store import get_history_store

    history = get_history_store()
    if sessions := history.private_sessions_for(platform, user_id):
        return platform, user_id, sessions[0]
    only_admins = config.load_config().chat_start == "admin"
    for account in rules.accounts((platform, user_id))[1:]:
        if only_admins and not platform_policy.is_admin(account[0], None, account[1], "private", None):
            continue
        if sessions := history.private_sessions_for(*account):
            return (*account, sessions[0])
    return None


async def _private_chat(session_ctx: Any, user_id: str) -> Any:
    """能把配对码私下交给发起人的会话。网页里返回 None：那里本来就只有他自己。"""
    if str(getattr(session_ctx, "platform", "") or "") == "webui":
        return None
    conversation = getattr(session_ctx, "conversation", None)
    if conversation is not None and conversation.scope == "private":
        return session_ctx

    from app.tasks.core.wake import revive_session

    try:
        found = _private_session_of(session_ctx.platform, user_id)
        session = await revive_session(found[2], platform=found[0], params={"session_id": found[2]}) if found else None
    except Exception:
        logger.exception("[远程协助] 找不到和发起人的私聊")
        found = session = None
    # 拿到的必须真是和他本人的私聊，拿不准就当没有
    where = getattr(session, "conversation", None)
    if where is None or where.scope != "private" or str(where.id) != found[1]:
        raise CannotStart("配对码不能发在群里，但你和发起人还没有私聊过，私聊发不过去。让他先私聊你说一句话，再到这里重新发起；也可以直接在私聊里发起。")
    return session


async def _hand_over(session: Any, name: str, text: str, notice: str = "") -> None:
    from app.message import MessageChain
    from app.outbound.reply import send_reply

    core = session.core
    await send_reply(core, MessageChain([f"{f'「{name}」的' if name else ''}远程协助建好了，{notice}把下面这段整段转给电脑主人："]))
    # 带配对码的这段只发出去，不写进聊天记录
    if not await core.sender.send_message(MessageChain([text])):
        raise RuntimeError("没有可用的发送通道")


def _starter(session_ctx: Any) -> dict:
    """谁在哪发起的。对方连上时在这个会话里叫醒她，用的是他的身份，所以记真正要发起的那个人，不记最后说话的人。"""
    from app.projects.access import _is_admin
    from app.tasks.core.wake import conversation_params

    notes = getattr(session_ctx, "session_notes", None) or {}
    speaker = str(notes.get("current_user_id") or "")
    on_web = str(session_ctx.platform) == "webui"
    user_id = speaker if on_web else rules.asker(session_ctx)
    admin = on_web or bool(user_id) and _is_admin(session_ctx, str(session_ctx.platform), user_id)
    names = [str(notes.get("current_user_name") or "")] if user_id == speaker else [
        str(getattr(item, "user_name", "") or "") for item in reversed(session_ctx.history) if str(getattr(item, "user_id", "")) == user_id]
    return {"user_id": user_id, "user_name": next(filter(None, names), user_id), "admin": admin, **conversation_params(session_ctx)}


def _units(text: str) -> int:
    return len(text.encode("utf-16-le", "replace")) // 2  # 对方的程序按这个数长短


def _signed(operator: str, starter: dict) -> str:
    """不是超管发起的，对方看到的协助人名字：设置里的名字，后面一定带着是谁发起的。"""
    who = starter["user_id"]
    if len(who) > 12:  # 太长的编号人认不出来，用昵称；括号去掉，免得假装成别的说明
        plain = "".join(char if char.isprintable() and char not in "（）()" else " " for char in starter["user_name"])
        who = " ".join(plain.split())[:10] or who[-12:]
    tail = f"（{who} 发起）"
    operator = " ".join(operator.split())
    while _units(operator + tail) > OPERATOR_SHOWN:
        operator = operator[:-1]
    return operator + tail


async def start(session_ctx: Any, name: str, minutes: int, operator: str) -> str:
    from app.conversation.replay_id import is_replay_session
    from app.runtime import private_sessions
    from app.tasks.core.wake import conversation_params

    session_id = str(session_ctx.session_id)
    if is_replay_session(session_id):
        raise CannotStart("重放里不真的发起协助。")
    settings, on_web = config.load_config(), str(session_ctx.platform) == "webui"
    if settings.chat_start == "off":
        raise CannotStart("设置里关了，不能在聊天里发起远程协助。请到网页「远程协助」里新建。")
    starter = _starter(session_ctx)
    if not on_web:
        if not starter["user_id"]:
            raise CannotStart("分不清是谁要发起：没有人开口，或者这一轮不止一个人说话。让要帮忙的人自己单独说一次。")
        if not rules.may_start(store.account(starter), starter["admin"]):
            raise CannotStart(f"只有超管{'和名单里的人' if settings.chat_start == 'listed' else ''}可以在聊天里发起远程协助，刚才说话的人不行。")
    site, problem = config.site()
    if problem:
        raise CannotStart(f"发不出下载链接。{problem}。")
    minutes = minutes or settings.minutes
    if starter["admin"]:
        operator = (operator.strip() or settings.shown_operator())[:30]
    else:
        operator, minutes = _signed(settings.shown_operator(), starter), min(minutes, settings.minutes)
    target = await _private_chat(session_ctx, starter["user_id"])
    moved = target is not None and target is not session_ctx and (settings.owner_only or not starter["admin"])
    if moved:
        starter = {**starter, "user_id": str(target.conversation.id), **conversation_params(target)}
        session_id = str(target.session_id)
    before = await asyncio.to_thread(store.for_session, session_id)
    if before is not None and before["state"] != "ended":
        if moved and before["state"] == "connected":
            raise CannotStart("发起人和你的私聊里还有一次没结束的，让他到私聊里先结束。")
        if not on_web and store.account(store.starter(before["id"])) not in rules.accounts(store.account(starter)):
            raise CannotStart("这个聊天里已经有别人发起的协助，不能顶掉，等它结束再发起。超管可以先用 end 结束它。")
        if before["state"] == "connected":
            raise CannotStart(f"这个聊天正连着「{before['name']}」，要换一台先用 end 结束。")
        await broker.end(before["id"], "重新发起了一次")
    try:
        assist, code = await asyncio.to_thread(
            store.create, name.strip()[:40], operator, minutes, session_id, starter=starter, most=settings.max_open if starter["admin"] else max(1, settings.max_open // 2),
            only_one=() if starter["admin"] else rules.accounts(store.account(starter)))
    except store.Taken as exc:
        raise CannotStart(str(exc)) from exc
    program.warm()
    text = invite(site, code)
    logger.info("[远程协助] %s 在聊天里发起", assist["id"])
    notice = "" if private_sessions.is_private(session_id) else _NOT_PRIVATE
    if target is None:
        return f"建好了。把下面这段原样给用户，让他整段转给电脑主人：\n\n{text}\n\n对方连上时会在这里叫醒你，不用守着等。{notice}"
    try:
        # 群里不提查到的内容，留不留记录就直接在私聊里告诉他
        await _hand_over(target, assist["name"], text, ("之后的事也在这里说。" + (_KEPT if notice else "")) if moved else "")
    except Exception as exc:
        await broker.end(assist["id"], "说明没有发出去")
        await asyncio.to_thread(store.delete, assist["id"])
        logger.warning("[远程协助] %s 的说明没有发出去：%s", assist["id"], type(exc).__name__)
        raise CannotStart("私聊没有发出去，这次没有建。让他先私聊你说一句话再重新发起，配对码别发在群里。") from exc
    if moved:
        return ("建好了，下载链接和配对码已经私聊发给发起人，对方连上后也在那个私聊里叫醒你、接着做。"
                "在这里只回一句“私聊里说”，别提是谁的电脑、配对码和之后查到的东西。")
    where = "已经发在这个私聊里" if target is session_ctx else "已经私聊发给发起人，群里不要提配对码"
    return f"建好了。下载链接和配对码{where}，由他整段转给电脑主人，{store.CODE_SECONDS // 60} 分钟内有效。对方连上时会在这里叫醒你，不用守着等；没收到的话让他先私聊你一句再重新发起。{notice}"
