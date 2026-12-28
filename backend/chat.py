"""在聊天里发起一次协助。

协助绑在发起的那个会话上，配对码只私聊发：群里发起时发给发起的超管本人，发不过去就不建，绝不写进群里，
也不写进工具结果（工具结果会留在群的历史里）。
"""

from __future__ import annotations

import asyncio
from typing import Any, Optional

from app.logger import setup_logger

from . import broker, config, program, store
from .api import TOO_MANY, invite

logger = setup_logger(__name__)

_NOT_PRIVATE = "这个聊天不是隐私会话，从对方电脑里查到的内容会和平常的聊天一样留在记录里；不想留就到网页「远程协助」里新建。这一点跟他说一声。"


class CannotStart(Exception):
    """发起不了，内容可以直接给她看。"""


def _private_session_of(platform: str, user_id: str) -> Optional[tuple[str, str, str]]:
    """和这个超管的私聊：（平台, 账号, 会话）。

    有的平台上同一个人在群里和私聊里是两个账号。换账号找时要求两样都成立：已经确认是同一个人，那个账号自己也是超管。"""
    from app.adapters.control.policy import platform_policy
    from app.conversation.store import get_history_store
    from app.memory.identity_links import IdentityLinkStore, confirmed_people
    from app.memory.memory_manager import memory_manager

    history = get_history_store()
    if sessions := history.private_sessions_for(platform, user_id):
        return platform, user_id, sessions[0]
    db = memory_manager.db_session
    person = confirmed_people(db, [(platform, user_id)]).get((platform, user_id))
    if not person:
        return None
    accounts = [(str(item.platform), str(item.external_user_id)) for item in IdentityLinkStore(db).accounts(person)]
    same = confirmed_people(db, accounts)
    for account in accounts:
        if same.get(account) != same.get((platform, user_id)) or not platform_policy.is_admin(account[0], None, account[1], "private", None):
            continue
        if sessions := history.private_sessions_for(*account):
            return (*account, sessions[0])
    return None


async def _private_chat(session_ctx: Any) -> Any:
    """能把配对码私下交给发起人的会话。网页里返回 None：那里本来就只有他自己。"""
    if str(getattr(session_ctx, "platform", "") or "") == "webui":
        return None
    conversation = getattr(session_ctx, "conversation", None)
    if conversation is not None and conversation.scope == "private":
        return session_ctx

    from app.projects.access import superadmin_id
    from app.tasks.core.wake import revive_session

    user_id = superadmin_id(session_ctx)
    try:
        found = _private_session_of(session_ctx.platform, user_id) if user_id else None
        session = await revive_session(found[2], platform=found[0], params={"session_id": found[2]}) if found else None
    except Exception:
        logger.exception("[远程协助] 找不到和发起人的私聊")
        found = session = None
    # 拿到的必须真是和他本人的私聊，拿不准就当没有
    where = getattr(session, "conversation", None)
    if where is None or where.scope != "private" or str(where.id) != found[1]:
        raise CannotStart("配对码不能发在群里，但你和发起人还没有私聊过，私聊发不过去。让他先私聊你说一句话，再到这里重新发起；也可以直接在私聊里发起。")
    return session


async def _hand_over(session: Any, name: str, text: str) -> None:
    from app.message import MessageChain
    from app.outbound.reply import send_reply

    core = session.core
    await send_reply(core, MessageChain([f"「{name}」的远程协助建好了，把下面这段整段转给电脑主人："]))
    # 带配对码的这段只发出去，不写进聊天记录
    if not await core.sender.send_message(MessageChain([text])):
        raise RuntimeError("没有可用的发送通道")


def _starter(session_ctx: Any) -> dict:
    """谁在哪发起的。对方连上时在这个会话里叫醒她，用的是他的身份，所以记放行的那个超管，不记当前说话人。"""
    from app.projects.access import superadmin_id
    from app.tasks.core.wake import conversation_params

    notes = getattr(session_ctx, "session_notes", None) or {}
    speaker = str(notes.get("current_user_id") or "")
    user_id = speaker if str(session_ctx.platform) == "webui" else superadmin_id(session_ctx) or ""
    names = [str(notes.get("current_user_name") or "")] if user_id == speaker else [
        str(getattr(item, "user_name", "") or "") for item in reversed(session_ctx.history) if str(getattr(item, "user_id", "")) == user_id]
    return {"user_id": user_id, "user_name": next(filter(None, names), user_id), **conversation_params(session_ctx)}


async def start(session_ctx: Any, name: str, minutes: int, operator: str) -> str:
    from app.conversation.replay_id import is_replay_session
    from app.runtime import private_sessions

    session_id = str(session_ctx.session_id)
    if is_replay_session(session_id):
        raise CannotStart("重放里不真的发起协助。")
    settings = config.load_config()
    site, problem = config.site()
    if problem:
        raise CannotStart(f"发不出下载链接。{problem}。")
    notes = getattr(session_ctx, "session_notes", None) or {}
    operator = (operator.strip() or settings.operator or str(notes.get("current_user_name") or "").strip())[:30]
    if not operator:
        raise CannotStart("要写 operator：对方会先看到是谁要连。")
    before = await asyncio.to_thread(store.for_session, session_id)
    if before is not None and before["state"] == "connected":
        raise CannotStart(f"这个聊天正连着「{before['name']}」，要换一台先用 end 结束。")
    replacing = before is not None and before["state"] == "waiting"
    if await asyncio.to_thread(store.open_count) - replacing >= settings.max_open:
        raise CannotStart(TOO_MANY)
    target = await _private_chat(session_ctx)
    if replacing:
        await broker.end(before["id"], "重新发起了一次")
    assist, code = await asyncio.to_thread(store.create, name.strip()[:40], operator, minutes or settings.minutes, session_id,
                                             starter=_starter(session_ctx))
    program.warm()
    text = invite(site, code)
    logger.info("[远程协助] %s 在聊天里发起", assist["id"])
    notice = "" if private_sessions.is_private(session_id) else _NOT_PRIVATE
    if target is None:
        return f"建好了。把下面这段原样给用户，让他整段转给电脑主人：\n\n{text}\n\n对方连上时会在这里叫醒你，不用守着等。{notice}"
    try:
        await _hand_over(target, assist["name"], text)
    except Exception as exc:
        await broker.end(assist["id"], "说明没有发出去")
        await asyncio.to_thread(store.delete, assist["id"])
        logger.warning("[远程协助] %s 的说明没有发出去：%s", assist["id"], type(exc).__name__)
        raise CannotStart("私聊没有发出去，这次没有建。让他先私聊你说一句话再重新发起，配对码别发在群里。") from exc
    where = "已经发在这个私聊里" if target is session_ctx else "已经私聊发给发起人，群里不要提配对码"
    return f"建好了。下载链接和配对码{where}，由他整段转给电脑主人，{store.CODE_SECONDS // 60} 分钟内有效。对方连上时会在这里叫醒你，不用守着等；没收到的话让他先私聊你一句再重新发起。{notice}"
