"""远程协助：别人的电脑主动连过来，对方点同意后由 agent 查看和操作。

协议见 foxran-remote-assist 仓库的 docs/protocol.md。向宿主登记的东西都在 ``enable`` 里登记、``disable`` 里撤掉。
"""

import asyncio
from pathlib import Path

from app.logger import setup_logger

from .backend import broker, config, guard, notify, place, store, tools
from .backend.api import CLIENT, DEBUG, DOWNLOAD, FEED, router
from .backend.tools import TOOLS

logger = setup_logger(__name__)

OWNER = __name__
CLEAN_SECONDS = 600
register_tool_classes = list(TOOLS)
_sweeping = None
_tidying = None

# 实时操控单独放在两个文件里，在就接上
_HERE = Path(__file__).resolve().parent / "backend"
live = feed = caller = control_tool = None
if (_HERE / "live.py").is_file():
    from .backend import caller, feed, live

    router.include_router(live.router)
if (_HERE / "control_tool.py").is_file():
    from .backend import control_tool

    register_tool_classes += control_tool.register_tool_classes
    tools.live_picture = control_tool.live_picture


async def _session_released(session_id: str) -> None:
    """聊天删了就断开，操作记录留到期满。只是清空聊天的话不动。"""
    from app.conversation.store import get_history_store

    assist = await asyncio.to_thread(store.for_session, session_id)
    if await asyncio.to_thread(get_history_store().get_session, session_id) is not None:
        return
    await asyncio.to_thread(guard.forget, session_id)
    if assist is not None and assist["state"] != "ended":
        await broker.end(assist["id"], "会话已删除")
    await asyncio.to_thread(store.leave_session, session_id)


async def _sweep() -> None:
    while True:
        try:
            await asyncio.to_thread(guard.sweep)
            await asyncio.to_thread(store.purge)
        except Exception:
            logger.exception("清理到期的远程协助记录失败")
        await asyncio.sleep(CLEAN_SECONDS)


async def _tidy() -> None:
    while True:
        await asyncio.sleep(guard.TIDY_SECONDS)
        try:
            await guard.tidy()
        except Exception:
            logger.exception("[远程协助] 拿掉看过的过程失败")


async def enable() -> None:
    from app.api.debug_tokens import register_debug_route
    from app.api.public_paths import register_public_get_prefix, register_public_webhook
    from app.council.helper import register_kit
    from app.mcp.call_meta import register_call_meta
    from app.projects.environments import register_place
    from app.runtime.session_resources import register_release_hook
    from app.tasks.core.live_work import register_live_work

    global _sweeping, _tidying
    guard.start()  # 最先：没拦上就不要启用
    if live is not None:
        broker.live_for, broker.end_live = live.live_for, feed.end_for
        broker.drop_live, broker.say_doing = feed.drop, live.doing
        register_call_meta(caller.meta, owner=OWNER)
    if control_tool is not None:
        register_live_work(control_tool.live_work, owner=OWNER)
    register_public_webhook(CLIENT, owner=OWNER)
    await asyncio.to_thread(config.ensure_token)
    register_public_webhook(FEED, owner=OWNER)  # 只放 POST、只放下面一段；每个入口自己验令牌
    register_public_get_prefix(DOWNLOAD, owner=OWNER)
    register_place(place.assisted_place, owner=OWNER)
    register_kit(place.helper_kit, owner=OWNER)
    register_debug_route(DEBUG, "远程协助列表：谁的电脑、连没连着、对方给了哪些权限、能做哪些操作和各自的参数", owner=OWNER)
    register_debug_route(f"{DEBUG}/{{id}}/ops", "在对方电脑上做一件事，等到有结果；要对方同意的会弹窗问，reason 对方看得到",
                         method="POST", scope="exec", params="JSON: kind*, args*, title, reason, impact", owner=OWNER)
    register_release_hook(OWNER, _session_released)
    if _sweeping is None:
        _sweeping = asyncio.create_task(_sweep())
        _tidying = asyncio.create_task(_tidy())
    notify.start()
    logger.info("远程协助插件已启用")


async def disable() -> None:
    from app.api import debug_tokens, public_paths
    from app.council.helper import unregister_kits
    from app.mcp.call_meta import unregister_call_meta
    from app.projects import environments
    from app.runtime.session_resources import unregister_release_hook
    from app.tasks.core.live_work import unregister_live_work

    global _sweeping, _tidying
    for unregister in (public_paths.unregister_owner, environments.unregister_places, unregister_kits, unregister_call_meta, debug_tokens.unregister_debug_routes, unregister_release_hook,
                       unregister_live_work):
        unregister(OWNER)
    if _sweeping is not None:
        _sweeping.cancel()
        _sweeping = None
    if _tidying is not None:
        _tidying.cancel()
        _tidying = None
    notify.stop()
    guard.stop()
    if live is not None:
        caller.clear()
        await feed.shutdown()
    await broker.close()


__all__ = ["register_tool_classes", "router", "enable", "disable"]
