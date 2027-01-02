"""防护中的会话用 GameSight：对着对方的电脑不用每步问，对着这台服务器照旧问，而且票据碰不到这台服务器。

假的 GameSight 和真的一样判：每个请求拿票据来问，说不能用本机的，选着本机就不做。用真的 ToolManager、审批流程和 MCP 包装。
"""

import asyncio
import json
import sys
import time
from types import SimpleNamespace

import pytest
import pytest_asyncio
from conftest import NAME, connect, load
from test_guard import Session, world  # noqa: F401

from app.mcp import call_meta
from app.mcp.models import ToolDefinition, ToolResult
from app.mcp.tool_adapter import MCPToolWrapper
from app.tools.registry import tool_registry
from app.tools.tool_manager import ToolManager

load()
caller, config, game, guard, rules, store = (sys.modules.get(f"{NAME}.backend.{name}") or __import__(f"{NAME}.backend.{name}", fromlist=["x"])
                                      for name in ("caller", "config", "game", "guard", "rules", "store"))
pytestmark = pytest.mark.asyncio
ON = {"feed_enabled": True, "feed_control": True, "guard_game": True, "guard_game_server": "my-games"}


class GameSight:
    """选着哪台、做成了什么。aware 是网页服务认不认票据（新版本而且填了令牌）。"""

    def __init__(self):
        self.selected, self.done, self.tickets, self.aware, self.delay = "", [], [], True, 0.0
        self.busy, self.runs = "", {}  # 哪次运行是对着哪台跑的
        self.games = [{"id": "wuwa", "remote_only": True, "editable": True}, {"id": "rail", "editable": False}]
        self.switch = None  # 核对完以后、真的做之前，有人换了来源

    async def call_tool(self, _connection, tool, args, timeout=None, meta=None):
        ticket = (meta or {}).get(caller.KEY)
        who = await asyncio.to_thread(caller.look_up, ticket) if self.aware and ticket else None
        local = who["local"] if who else ticket is None or not self.aware
        devices = {f"remote:{item['id']}": item for item in (who or {}).get("assists", [])}
        if who is None or who["name"].startswith("check-"):  # 核对用的
            if tool == game.SOURCES:
                return self.said(sources=[], **({"caller": who["name"], "in_use_by": self.busy} if who else {}))
            if tool == game.STATUS:
                seen = self.selected in devices or not self.selected and local
                return self.said(selected={"id": self.selected or "window:1"} if seen else None)
        await asyncio.sleep(self.delay)
        if self.switch is not None:
            self.selected = self.switch
        self.tickets.append((tool, dict(args), who))
        if tool == "list_runnables":
            return self.said(games=self.games, scripts=[{"id": "wuwa_daily", "game_id": "wuwa"}, {"id": "rail_daily", "game_id": "rail"}])
        target = self.runs.get(args.get("run_id"), args.get("source_id") or self.selected)
        if game.TOOLS.get(tool) == game.ANY:
            return self.said()
        if target not in devices if target else not local:
            return ToolResult(content=[{"type": "text", "text": "你没有这台电脑上的游戏的使用权"}], isError=True)
        if tool == "auto_bind_capture":
            self.selected = target
        self.done.append((tool, target))
        return self.said()

    @staticmethod
    def said(**what):
        return ToolResult(content=[{"type": "text", "text": json.dumps(what)}])


class Slow(Session):
    """关卡放行以后、票据发出之前隔一会儿，别的调用正好插进来。"""

    async def get_tool_output_callback(self):
        await asyncio.sleep(0.03)


def _tool(sight, server, name):
    return MCPToolWrapper(sight, "c1", ToolDefinition(name=name, description="", inputSchema={}), server)


@pytest_asyncio.fixture
async def play(world, monkeypatch):  # noqa: F811
    made, _ = await connect(world.web)
    session, remote, sight = made["session_id"], f"remote:{made['id']}", GameSight()
    tools = {}
    for server in ("my-games", "other"):
        for name in (*game.TOOLS, "launch_game", "run_stamina_clear", "get_stamina_status", "update_script", "pick_ui_object", "some_new_tool"):
            tool = _tool(sight, server, name)
            tools[tool.name] = tool
    find = tool_registry.get_tool
    monkeypatch.setattr(tool_registry, "get_tool", lambda name: tools.get(name) or find(name))
    monkeypatch.setattr(ToolManager, "get_tool", lambda self, name: tools.get(name) or find(name))
    call_meta.register_call_meta(caller.meta, owner=NAME)
    runner = ToolManager.__new__(ToolManager)

    def ctx(session_id=session, platform="webui"):
        return Slow(session_id=session_id, platform=platform, bot_name="bot")

    def call(name, server="my_games", on=None, **args):
        return asyncio.create_task(runner.execute_tool(f"{server}_{name}", args, on or ctx(), f"c{time.time_ns()}", invocation_source="agent_ast"))

    async def asks(name, answer="deny", **more):
        waiting = call(name, **more)
        await asyncio.sleep(0.15)
        if waiting.done() and "还没去问超管" in str(waiting.result().error):  # 会动服务器的先提醒她一次
            waiting = call(name, **more)
        request = await world.asked()
        world.manager.resolve(request.approval_id, answer)
        return await waiting

    def settings(**change):
        config.save_config(config.validate({**ON, **change}))

    settings()
    yield SimpleNamespace(call=call, asks=asks, ctx=ctx, sight=sight, remote=remote, session=session, id=made["id"], tools=tools,
                          settings=settings, pending=world.manager.pending, web=world.web, world=world)
    call_meta.unregister_call_meta(NAME)


async def test_turned_off_everything_is_asked(play):
    play.settings(guard_game=False)
    play.sight.selected = play.remote
    for name in game.TOOLS:
        if name not in game._LISTS:
            assert not (await play.asks(name, source_id=play.remote)).success
    assert play.sight.tickets == [] and play.sight.done == []
    assert (await play.asks("probe_step", "allow_once", step="click(x=1,y=1)")).success
    assert play.sight.tickets[-1][2]["local"] is True  # 票据也和以前一样


async def test_result_of_a_remote_run_after_the_picture_is_let_go(play):
    """跑完 GameSight 就放开对方的画面：查那次的结果不问，也不说成动服务器；服务器上的运行照旧问。"""
    play.sight.runs = {"there": play.remote, "here": ""}
    assert (await play.call("get_run_result", run_id="there", wait_seconds=40)).success and not play.pending()
    assert not (await play.asks("get_run_result", run_id="here")).success
    assert not (await play.asks("get_run_result")).success
    assert not (await play.asks("start_run", run_id="there")).success


async def test_the_question_says_which_computer(play):
    """设置没打开、没写 GameSight 叫什么时也要说清楚。"""
    play.settings(guard_game=False, guard_game_server="")

    async def said(name, **args):
        waiting = play.call(name, **args)
        request = await play.world.asked()
        play.world.manager.resolve(request.approval_id, "deny", "怎么不是操作我电脑")
        return request.summary, str((await waiting).error)

    for name in ("start_run", "launch_game", "run_stamina_clear", "get_stamina_status"):
        warned = await play.call(name)  # 连着对方的电脑，先提醒她，不拿去问人
        assert not warned.success and "还没去问超管" in warned.error and "服务器" in warned.error and not play.pending()
        summary, told = await said(name)
        assert "这台服务器" in summary and "这台服务器" in told and "怎么不是操作我电脑" in told
    play.sight.selected = play.remote
    summary, _ = await said("start_run")
    assert "对方的电脑「" in summary and "服务器" not in summary
    assert "对方的电脑「" in (await said("auto_bind_capture", source_id=play.remote))[0]
    assert "对方的电脑「" in (await said("request_remote_control", game_id="demo"))[0]
    assert "动的是" not in (await said("update_script"))[0]
    play.sight.selected, play.sight.aware = "", False
    assert "动的是" not in (await said("probe_step"))[0]  # 问不出来就不说，不猜
    assert play.sight.done == []


async def test_the_next_message_is_warned_again(play):
    def turn(message):
        ctx = play.ctx()
        ctx.session_notes["current_task_message_ids"] = [message]
        return ctx

    assert "还没去问超管" in (await play.call("launch_game", on=turn("m1"))).error
    assert not (await play.asks("launch_game", on=turn("m1"))).success
    assert "还没去问超管" in (await play.call("launch_game", on=turn("m2"))).error


async def test_lists_are_never_asked_and_not_private(play):
    """只列有哪些脚本的不问，票据只限远程；看过也不算看过本机，不然往对方电脑上做每一步都要再问。"""
    play.settings(guard_game=False, guard_game_server="")
    mark = guard.of(play.session)
    for name in game._LISTS:
        assert (await play.call(name)).success and play.sight.tickets[-1][2]["local"] is False
    assert not play.pending() and mark.read == []
    play.sight.aware = False  # 不认票据的旧版本照旧问
    assert (await play.asks("list_runnables", "allow_once")).success and mark.read == []
    mark.read = ["my_games_list_runnables", "看了本机文件"]  # 旧版本记下的
    guard._save(mark)
    guard.load()
    assert guard.of(play.session).read == ["看了本机文件"]


async def test_the_other_computer_is_not_asked_about(play):
    assert (await play.call("list_capture_sources")).success
    assert (await play.call("auto_bind_capture", source_id=play.remote)).success
    for name in ("capture_snapshot", "probe_step", "start_run", "assist_act", "stop_run"):
        assert (await play.call(name)).success, name
    assert not play.pending() and {target for _, target in play.sight.done} == {play.remote}
    assert all(who["local"] is False for *_, who in play.sight.tickets)


async def test_this_server_is_still_asked_every_time(play):
    for name in ("capture_snapshot", "probe_step", "start_run", "assist_act"):
        assert not (await play.asks(name)).success
    for args in ({"game_id": "demo"}, {"source_id": "window:1"}, {"source_id": "remote:someone-else"}, {"source_id": ["x"]}):
        assert not (await play.asks("auto_bind_capture", **args)).success
    assert play.sight.tickets == []
    play.sight.selected = "remote:someone-else"
    assert not (await play.asks("capture_snapshot")).success


async def test_a_superadmins_yes_is_a_full_ticket_once(play):
    assert (await play.asks("launch_game", "allow_once", game_id="demo")).success
    assert play.sight.done == [("launch_game", "")] and play.sight.tickets[-1][2]["local"] is True
    result = await play.tools["my_games_launch_game"].execute(session_ctx=play.ctx())  # 没再过关卡的，正常票据已经用掉了
    assert not result.success and play.sight.tickets[-1][2]["local"] is False


async def test_switched_to_this_server_after_it_was_let_through(play):
    """核对时还选着对方的电脑，真正做的时候已经是本机：放行的那张票据碰不到。"""
    play.sight.selected, play.sight.switch = play.remote, ""
    for name in ("probe_step", "start_run", "capture_snapshot"):
        play.sight.selected = play.remote
        assert not (await play.call(name)).success
        assert play.sight.tickets[-1][2]["local"] is False
    assert play.sight.done == [] and not play.pending()


async def test_tickets_do_not_get_mixed_up(play):
    """放行的和等超管点的同时跑，同一个工具也一样：点过的才是正常票据。"""
    play.sight.selected, play.sight.delay = play.remote, 0.02
    guard.of(play.session).read = ["看了本机文件"]  # 带参数的要问，不带的放行
    waiting = play.call("start_run", target_id="asked", params={"n": 1})
    request = await play.world.asked()
    passed = [play.call("start_run", target_id=f"free{index}") for index in range(8)]
    await asyncio.sleep(0.01)
    play.world.manager.resolve(request.approval_id, "allow_once")
    await asyncio.sleep(0.005)
    more = [play.call("start_run", target_id=f"free{index}") for index in range(8, 16)]
    assert all(result.success for result in await asyncio.gather(waiting, *passed, *more))
    rights = {args["target_id"]: who["local"] for _, args, who in play.sight.tickets}
    assert rights.pop("asked") is True
    assert len(rights) == 16 and not any(rights.values())


async def test_unknown_tools_and_other_servers_are_asked(play):
    play.sight.selected = play.remote
    for name in ("launch_game", "update_script", "pick_ui_object", "some_new_tool"):
        assert not (await play.asks(name, source_id=play.remote)).success
    for name in game.TOOLS:
        assert not (await play.asks(name, server="other", source_id=play.remote)).success
    play.settings(guard_game_server="my")  # 名字只对一半不算
    assert not (await play.asks("capture_snapshot")).success
    assert {tool for tool, *_ in play.sight.tickets} == {"list_runnables"}  # 只查过 update_script 改的是哪个游戏


async def test_a_plain_tool_with_the_same_name_is_asked(play):
    play.tools.pop("my_games_probe_step")  # 换成别的插件里同名的工具
    assert not (await play.asks("probe_step")).success


async def test_a_service_that_does_not_check_tickets_is_asked(play):
    """旧的网页服务、没填令牌的 GameSight 不看票据，本机照样能碰，所以不放行。"""
    play.sight.selected, play.sight.aware = play.remote, False
    for name in ("capture_snapshot", "probe_step", "list_capture_sources"):
        assert not (await play.asks(name)).success
    assert play.sight.tickets == []


async def test_a_service_that_is_down_is_asked(play, monkeypatch):
    play.sight.selected = play.remote

    async def down(*_, **__):
        raise ConnectionError("没连上")

    monkeypatch.setattr(play.sight, "call_tool", down)
    assert not (await play.asks("probe_step")).success


@pytest.mark.parametrize("off", [{"feed_enabled": False}, {"feed_control": False}])
async def test_the_door_must_be_open(play, off):
    play.sight.selected = play.remote
    play.settings(**off)
    assert not (await play.asks("probe_step")).success


async def test_only_who_may_use_that_computer(play):
    """别人插进来的、子代理的轮次用不了对方的电脑，照旧问。"""
    play.sight.selected = play.remote
    child = Session(session_id=play.session, platform="webui", bot_name="bot", is_subagent=True)
    assert not (await play.asks("probe_step", on=child)).success
    assert not (await play.asks("probe_step", on=play.ctx(platform="onebot"))).success


async def test_after_the_assist_ends_it_is_asked(play):
    play.sight.selected = play.remote
    await play.web.post(f"/api/v1/remote-assist/{play.id}/end")
    assert guard.of(play.session) and not (await play.asks("probe_step")).success


async def test_things_read_here_are_not_pressed_out_there(play):
    play.sight.selected = play.remote
    guard.of(play.session).read = ["看了本机文件"]
    for name, args in (("probe_step", {"step": "press_chord(a)"}), ("start_run", {"params": {"x": 1}}), ("assist_act", {"key": "a"})):
        assert not (await play.asks(name, **args)).success
    assert (await play.call("assist_act", x=1, y=2)).success and (await play.call("capture_snapshot")).success


async def test_he_was_just_using_this_server(play):
    play.sight.busy = "网页"
    assert not (await play.asks("auto_bind_capture", source_id=play.remote)).success
    play.sight.busy = "别人"
    assert (await play.call("auto_bind_capture", source_id=play.remote)).success


async def test_no_way_to_end_up_without_a_ticket(play, monkeypatch):
    """放行以后关掉接口、认不出是谁：不带票据的话那边会按老办法来，所以给的是用不了的票据。"""
    guard._let.set(guard._Let(play.session, "my_games_probe_step", True))
    play.settings(feed_enabled=False)
    given = caller.meta(play.ctx(), "my-games", "probe_step")
    assert caller.look_up(given[caller.KEY])["local"] is False
    monkeypatch.setattr(caller.rules, "turn_of", lambda *_: 1 / 0)
    given = caller.meta(play.ctx(), "my-games", "probe_step")
    assert caller.look_up(given[caller.KEY]) is None


async def test_ordinary_sessions_keep_their_tickets(play):
    result = await play.call("launch_game", on=play.ctx("别的对话"))
    assert result.success and play.sight.tickets[-1][2]["local"] is True and not play.pending()


async def test_the_name_may_be_left_out(play):
    """默认就开着，不写名字自己认；写了就只认那一个。"""
    assert config.validate({}).guard_game is True
    play.settings(guard_game_server=" ")
    assert (await play.call("auto_bind_capture", source_id=play.remote)).success
    assert (await play.call("request_remote_control", game_id="demo")).success and not play.pending()
    assert all(who["local"] is False for *_, who in play.sight.tickets)
    assert caller.look_up(caller.meta(play.ctx(), "my-games", "get_run_result")[caller.KEY])["local"] is False  # 没经过关卡的
    play.sight.selected = ""
    assert not (await play.asks("start_run")).success  # 动服务器的照旧问


async def test_writing_scripts_for_a_game_on_his_computer(play):
    """从远程电脑上登记的游戏，写脚本不问；服务器上也有的照旧问。票据始终只限远程。"""
    play.sight.selected = play.remote
    assert (await play.call("add_remote_game", window="0xd")).success
    for name, args in (("create_script", {"game_id": "wuwa"}), ("update_script", {"script_id": "wuwa_daily"}), ("capture_crop_asset", {"game_id": "wuwa"}),
                       ("update_game_guide", {"game_id": "wuwa"})):
        assert (await play.call(name, **args)).success, name
        assert play.sight.tickets[-1][2]["local"] is False and play.sight.tickets[-1][2]["trusted"] is True
    assert not play.pending()
    for name, args in (("create_script", {"game_id": "rail"}), ("update_script", {"script_id": "rail_daily"}), ("update_script", {"script_id": "nope"}), ("update_script", {})):
        assert not (await play.asks(name, **args)).success
    play.sight.games[0]["editable"] = False  # 别人登记的
    assert not (await play.asks("create_script", game_id="wuwa")).success


async def test_scripts_cannot_carry_what_she_read_here(play):
    play.sight.selected = play.remote
    guard.of(play.session).read = ["看了本机文件"]
    assert not (await play.asks("create_script", game_id="wuwa")).success
    assert (await play.call("capture_crop_asset", game_id="wuwa")).success


async def test_a_replay_needs_to_be_named(play, monkeypatch):
    """重放默认碰不到对方的电脑；点了名的算他本人的，但还是用不了这台服务器。"""
    from types import SimpleNamespace

    from app.runtime import turn_replay

    play.sight.selected = play.remote
    ctx = play.ctx()
    ctx.session_id = f"{play.session}~replay~0123abcd"
    replay = SimpleNamespace(allow=set())
    monkeypatch.setitem(turn_replay._replays, "0123abcd", replay)
    assert rules.turn_of(ctx).replay and not game._devices(rules.turn_of(ctx), True)
    replay.allow = {"remote_assist"}
    turn = rules.turn_of(ctx)
    assert turn.session_id == play.session and game._devices(turn, True) == {play.remote} and not rules.local(turn)
    ctx.is_subagent = True
    assert not game._devices(rules.turn_of(ctx), True)
    ctx.is_subagent = False
    assert (await play.call("probe_step", on=ctx)).success and play.sight.tickets[-1][2]["local"] is False
    monkeypatch.delitem(turn_replay._replays, "0123abcd")
    assert not game._devices(rules.turn_of(ctx), True)
