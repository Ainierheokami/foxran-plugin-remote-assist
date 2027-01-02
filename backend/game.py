"""防护中的会话里，用 GameSight 帮别人玩他电脑上的游戏，不用每一步都问超管：对方在自己电脑上给的权限就算数（设置里能关）。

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

ANY, NAMED, THERE, OURS = "any", "named", "there", "ours"
# 工具名 -> 什么时候不用问。不在里面的都问：开关游戏、改配置、看日志和以前的运行
TOOLS: Dict[str, str] = {
    # 选着哪台都行：只是列出有什么；GameSight 本来就给不能用本机的人看
    **dict.fromkeys(("list_runnables", "step_reference", "get_game_guide", SOURCES, "remote_control_status", "inspect_script", "validate_script"), ANY),
    # 参数里写明了是对方哪台电脑
    **dict.fromkeys(("auto_bind_capture", "list_remote_windows", "request_remote_control", "add_remote_game"), NAMED),
    # GameSight 正选着对方的电脑
    **dict.fromkeys((STATUS, "capture_snapshot", "read_screen_text", "detect_ui_objects", "probe_step",
                     "start_run", "stop_run", "get_run_result", "assist_act", "assist_finish", "test_template",
                     "inspect_combat_perception"), THERE),
    # 改的是从远程电脑上登记的游戏：这些脚本只能在远程跑，到不了这台服务器。服务器上也有的游戏，改脚本照旧问
    **dict.fromkeys(("create_script", "update_script", "rollback_script", "create_task", "update_task", "update_game_guide",
                     "capture_crop_asset", "list_assets", "get_asset_image", "get_stamina_status",
                     "list_combat_profiles", "save_combat_profile"), OURS),
}
# 只说有哪些脚本、怎么写、游戏里按什么键，没有这台服务器上的私人内容。窗口标题会带出网页名，所以列来源、看状态的不算
_LISTS = ("list_runnables", "step_reference", "get_game_guide", "remote_control_status")
FINDS = {"list_remote_windows", "request_remote_control", "add_remote_game"}  # 不写 source_id 就是他能用的那一台远程电脑
OPERATE = {"request_remote_control", "add_remote_game", *(tool for tool, when in TOOLS.items() if when == OURS), "probe_step", "start_run", "stop_run", "assist_act", "assist_finish"}


def only_lists(name: str) -> bool:
    """经允许用过也不算她看过本机的内容，不然以后往对方电脑上做每一步都要问。"""
    return name.endswith(tuple(f"_{tool}" for tool in _LISTS))


def _sends(tool: str, args: Dict[str, Any]) -> bool:
    """参数里能不能夹带内容到对方电脑上，比如一个键一个键地按出来。"""
    return tool in ("probe_step", "create_script", "update_script", "save_combat_profile") or bool(tool == "start_run" and args.get("params") or tool == "assist_act" and (args.get("key") or args.get("text")))


def _devices(turn: Turn, operate: bool) -> Set[str]:
    """这一轮现在能看（operate 是能操作）的电脑，写成 GameSight 的来源编号。"""
    return {f"remote:{grant.assist['id']}" for grant in shares.grants(turn) if grant.assist["state"] == "connected" and not caller.why_not(grant, operate)}


async def _ask(tool: Any, name: str, ticket: str, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    answer = await tool.mcp_client.call_tool(tool.connection_id, name, args or {}, timeout=CHECK_SECONDS, meta={caller.KEY: ticket})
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


async def _ours(tool: Any, turn: Turn, args: Dict[str, Any]) -> bool:
    """要改的游戏是不是从远程电脑上登记的、这个人能改。问不出来的算不是，照旧问超管。"""
    try:
        listed = await _ask(tool, "list_runnables", caller.issue(replace(turn, remote_only=True)))
        target = args.get("script_id") or args.get("task_id")
        found = next((item.get("game_id") for kind in ("scripts", "tasks") for item in listed.get(kind) or [] if target and item.get("id") == target), None)
        game = args.get("game_id") or found
        return any(item.get("id") == game and item.get("remote_only") is True and item.get("editable") is True for item in listed.get("games") or [])
    except Exception as exc:
        logger.warning("[远程协助] 问不到 GameSight 里这个游戏能不能改，这一步照旧问超管：%s", exc)
        return False


async def _ran_there(tool: Any, turn: Turn, args: Dict[str, Any]) -> bool:
    """跑完后 GameSight 会放开对方的画面，这时查结果不算动服务器。给只限远程的票据它都肯答，就是对方那台上跑的。"""
    run_id = str(args.get("run_id") or "").strip()
    if not run_id:
        return False
    try:
        await _ask(tool, "get_run_result", caller.issue(replace(turn, remote_only=True)), {"run_id": run_id})
        return True
    except Exception:
        return False


HERE = "这台服务器，不是对方的电脑"
_ONLY_HERE = ("launch_game", "close_game", "run_stamina_clear", "sync_stamina", "get_stamina_status")  # 只能动、只能查服务器上的游戏


def _gamesight(name: str) -> Any:
    """是 GameSight 的工具就给出来。设置里写了它叫什么就只认那个，没写就看同一个服务有没有那两个查来源的工具。"""
    from app.mcp.tool_adapter import MCPToolWrapper
    from app.tools.registry import tool_registry

    tool = tool_registry.get_tool(name)
    if not isinstance(tool, MCPToolWrapper) or config.load_config().guard_game_server not in ("", tool.mcp_server):
        return None
    prefix = name.removesuffix(tool.tool_def.name)
    return tool if all(isinstance(tool_registry.get_tool(prefix + one), MCPToolWrapper) for one in (SOURCES, STATUS)) else None


async def where(turn: Turn, name: str, args: Dict[str, Any]) -> str:
    """这一步会动哪台电脑，写给点头的人和她看；不是 GameSight 的工具、问不出来的返回空。"""
    tool = _gamesight(name)
    if tool is None or not config.load_config().feed_enabled:
        return ""
    what = tool.tool_def.name
    names = {f"remote:{grant.assist['id']}": grant.assist["name"] for grant in await asyncio.to_thread(shares.grants, turn) if grant.assist["state"] == "connected"}
    if what in _ONLY_HERE:
        return HERE
    asked = str(args.get("source_id") or "").strip()
    if asked in names:
        return f"对方的电脑「{names[asked]}」"
    if what == "auto_bind_capture" and not asked:
        return HERE
    if what in FINDS and not asked and len(names) == 1:
        return f"对方的电脑「{next(iter(names.values()))}」"
    if TOOLS.get(what) != THERE:
        return ""
    state = await _state(tool, turn)
    if state is None:
        return ""
    return f"对方的电脑「{names[state['selected']]}」" if state["selected"] in names else HERE


async def wrong_computer(turn: Turn, where: str) -> str:
    """连着对方的电脑，这一步却会动服务器：多半是弄错了，先跟她说，不拿去问人。没有就是空的。"""
    if where != HERE:
        return ""
    names = [grant.assist["name"] for grant in await asyncio.to_thread(shares.grants, turn) if grant.assist["state"] == "connected"]
    if not names:
        return ""
    return (f"没有执行，也还没去问超管：这一步动的是你所在的服务器，而这个对话正连着「{'」「'.join(names)}」。他要的多半是在那台上做："
            "游戏没开就用 remote_control 或 remote_computer 在那台上打开，再用 GameSight 的 request_remote_control（只写 game_id 就行）申请操作，对方同意后 start_run；GameSight 里还没有这个游戏，就用 list_remote_windows 找到窗口、add_remote_game 登记。"
            "从对话里分不清他说的是哪台，就先问他一句；他说清了就是要动服务器上的，再原样调用一次，会去问超管。")


async def passes(turn: Turn, read_host: bool, name: str, args: Dict[str, Any]) -> bool:
    """这一步能不能不问。放行的，调用方必须让这一次只拿到“只限远程”的票据（guard.only_remote）。"""
    from app.mcp.tool_adapter import MCPToolWrapper
    from app.tools.registry import tool_registry

    tool, settings = tool_registry.get_tool(name), config.load_config()
    if not isinstance(tool, MCPToolWrapper):
        return False
    what = tool.tool_def.name
    if what in _LISTS and _gamesight(name) is not None:  # 只是清单，设置没打开也不用问，照样只发只限远程的票据
        return await _state(tool, turn) is not None
    if not settings.guard_game or _gamesight(name) is None:
        return False
    when = TOOLS.get(what)
    if when is None or read_host and _sends(what, args):
        return False
    devices = await asyncio.to_thread(_devices, turn, what in OPERATE)
    asked = str(args.get("source_id") or "").strip()
    if not devices or when == NAMED and asked not in devices and not (what in FINDS and not asked):
        return False
    state = await _state(tool, turn)
    if state is None:
        return False
    if when == THERE:
        return state["selected"] in devices or what == "get_run_result" and await _ran_there(tool, turn, args)
    if when == OURS:
        return await _ours(tool, turn, args)
    # 他刚经超管允许用过这台服务器上的游戏，GameSight 还替他占着；只限远程的票据换不走，要再点一次
    return when == ANY or bool(state["selected"]) or not turn.name or state["in_use_by"] != turn.name[:40]
