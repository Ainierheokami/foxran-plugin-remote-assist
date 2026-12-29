"""防护中的会话里，用 GameSight 帮别人玩他电脑上的游戏，不用每一步都问超管（设置里打开才有）。

同一个工具既能对着对方的电脑，也能对着这台服务器，对方屏幕上的字可能指使她切过来，所以这里放行的每一次都只发“只限远程”的票据
（``rules.Turn.remote_only``）：GameSight 每个请求都拿票据来问，答的是不能用这台服务器，它自己就不做。
这里看它选着哪台，只是为了决定要不要问；看完以后它换了来源，靠的还是票据。

放行之前先用这种票据调两个只读的，确认对面真的认票据：票据上的名字是临时编的，GameSight 的网页服务（真正动手的那边）
要拿票据来问过才说得出来。不认票据的旧版本、没填令牌的说不出来。
"""

from __future__ import annotations

import asyncio
import json
import secrets
from dataclasses import replace
from typing import Any, Dict, Optional, Set

from app.logger import setup_logger

from . import caller, config, shares
from .rules import Turn

logger = setup_logger(__name__)

SOURCES, STATUS = "list_capture_sources", "get_capture_status"
CHECK_SECONDS = 10.0

ANY, NAMED, THERE = "any", "named", "there"
# 工具名 -> 什么时候不用问。不在里面的都问：开关游戏、改脚本素材和配置、看日志和以前的运行
TOOLS: Dict[str, str] = {
    # 选着哪台都行：只是列出有什么；GameSight 本来就给不能用本机的人看
    **dict.fromkeys(("list_runnables", "step_reference", "get_game_guide", SOURCES, "remote_control_status"), ANY),
    # 参数里写明了是对方哪台电脑
    **dict.fromkeys(("auto_bind_capture", "list_remote_windows", "request_remote_control"), NAMED),
    # GameSight 正选着对方的电脑
    **dict.fromkeys((STATUS, "capture_snapshot", "read_screen_text", "detect_ui_objects", "probe_step",
                     "start_run", "stop_run", "get_run_result", "assist_act", "assist_finish"), THERE),
}
OPERATE = {"request_remote_control", "probe_step", "start_run", "stop_run", "assist_act", "assist_finish"}


def _sends(tool: str, args: Dict[str, Any]) -> bool:
    """参数里能不能夹带内容到对方电脑上，比如一个键一个键地按出来。"""
    return tool == "probe_step" or bool(tool == "start_run" and args.get("params") or tool == "assist_act" and (args.get("key") or args.get("text")))


def _devices(turn: Turn, operate: bool) -> Set[str]:
    """这一轮现在能看（operate 是能操作）的电脑，写成 GameSight 的来源编号。"""
    return {f"remote:{grant.assist['id']}" for grant in shares.grants(turn) if grant.assist["state"] == "connected" and not caller.why_not(grant, operate)}


async def _ask(tool: Any, name: str, ticket: str) -> Dict[str, Any]:
    answer = await tool.mcp_client.call_tool(tool.connection_id, name, {}, timeout=CHECK_SECONDS, meta={caller.KEY: ticket})
    said = json.loads(answer.content[0]["text"])
    if answer.isError or not isinstance(said, dict):
        raise ValueError("答的看不懂")
    return said


async def _state(tool: Any, turn: Turn) -> Optional[Dict[str, Any]]:
    """GameSight 现在选着哪台（selected）、谁在用（in_use_by）。没连上、不认票据的返回 None。"""
    code = f"check-{secrets.token_hex(12)}"
    ticket = caller.issue(replace(turn, name=code, remote_only=True))
    try:
        found = await _ask(tool, SOURCES, ticket)
        if found.get("caller") != code:
            logger.warning("[远程协助] MCP 服务 %s 没有核对票据，这一步照旧问超管。看看 GameSight 里填了令牌没有、是不是旧版本", tool.mcp_server)
            return None
        selected = (await _ask(tool, STATUS, ticket)).get("selected") or {}
        return {"selected": str(selected.get("id") or ""), "in_use_by": found.get("in_use_by")}
    except Exception as exc:
        logger.warning("[远程协助] 问不到 GameSight 的状态，这一步照旧问超管：%s", exc)
        return None


async def passes(turn: Turn, read_host: bool, name: str, args: Dict[str, Any]) -> bool:
    """这一步能不能不问。放行的，调用方必须让这一次只拿到“只限远程”的票据（guard.only_remote）。"""
    from app.mcp.tool_adapter import MCPToolWrapper
    from app.tools.registry import tool_registry

    tool = tool_registry.get_tool(name)
    if not isinstance(tool, MCPToolWrapper) or tool.mcp_server != config.load_config().guard_game_server:
        return False
    what = tool.tool_def.name
    when = TOOLS.get(what)
    if when is None or read_host and _sends(what, args):
        return False
    devices = await asyncio.to_thread(_devices, turn, what in OPERATE)
    asked = str(args.get("source_id") or "").strip()
    if not devices or when == NAMED and asked not in devices:
        return False
    state = await _state(tool, turn)
    if state is None:
        return False
    if when == THERE:
        return state["selected"] in devices
    # 他刚经超管允许用过这台服务器上的游戏，GameSight 还替他占着；只限远程的票据换不走，要再点一次
    return when == ANY or bool(state["selected"]) or not turn.name or state["in_use_by"] != turn.name[:40]
