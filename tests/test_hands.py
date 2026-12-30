"""小循环：假模型照剧本答，真的走 WebSocket 和假客户端。"""

import asyncio
import json
import sys

import pytest

from test_live import stage, until, use  # noqa: F401
from conftest import NAME

pytestmark = pytest.mark.asyncio


def act(*steps):
    return "<act>\n" + "\n".join(json.dumps(step, ensure_ascii=False) for step in steps) + "\n</act>"


DONE = act({"do": "done", "say": "打印机设好了"})
CLICK = {"do": "click", "part": 7}


@pytest.fixture
def script(stage, monkeypatch):
    """answers 里依次是模型的回答，可以是函数（现做）、异常；用完了一直答最后一个。asked 是问过它的话。"""
    hands = sys.modules.get(f"{NAME}.backend.hands") or __import__(f"{NAME}.backend.hands", fromlist=["x"])
    answers, asked = [], []

    async def think(messages, ctx=None):
        asked.append(messages)
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if callable(answer):
            answer = await answer()
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(hands, "think", think)
    think.answers, think.asked, think.hands = answers, asked, hands
    return think


def moved(stage, text):
    """换一下画面再答。"""
    async def answer():
        stage.client.box[0] = 300 if stage.client.box[0] > 500 else 900
        await asyncio.sleep(0.15)
        return text
    return answer


async def test_works_until_done(stage, use, script):
    script.answers += [act(CLICK, {"do": "type", "text": "秘密的话"}), moved(stage, DONE)]
    result = await use("do", title="设打印机", goal="把打印机设成默认")
    assert result.success, result.error
    assert "说做完了：打印机设好了" in result.data and "点「设为默认」，输入 4 个字" in result.data and "图附在下面" in result.data
    assert stage.client.did == [("click", 7), ("type", "秘密的话")]
    first, second = (one[1]["content"][0]["text"] for one in script.asked)
    assert "把打印机设成默认" in first and "7 按钮 \"设为默认\"" in first and "还没做" in first
    assert "输入「秘密的话」" in second and len(script.asked[0]) == 2  # 没有聊天和记忆
    ops = stage.store.ops(stage.assist["id"])
    assert [op["title"] for op in ops] == ["开始实时操控", "点「设为默认」，输入 4 个字"] and "秘密" not in json.dumps(ops, ensure_ascii=False)
    assert any(one["t"] == "status" and "点「设为默认」" in one["text"] for one in stage.client.said)
    assert stage.live.current(stage.assist["id"]).hands is None and (await use("stop")).success


async def test_only_the_first_block_counts(script):
    read = script.hands.read
    assert read(act(CLICK) + "\nfinal</act><act>\n" + json.dumps(CLICK) + "</act>") == [CLICK]
    assert read(json.dumps(CLICK) + json.dumps({"do": "wait", "ms": 5})) == [CLICK, {"do": "wait", "ms": 5}]
    for bad in ("", "<act></act>", '<act>{"do":"click",</act>'):
        with pytest.raises(script.hands.LiveError):
            read(bad)


async def test_done_needs_a_new_picture(stage, use, script):
    """动作和「做完了」写在一起：先做，下一张图上还这么说才算。"""
    script.answers += [act(CLICK, {"do": "done", "say": "好了"}), DONE]
    assert (await use("do", title="设", goal="设默认")).success
    assert len(script.asked) == 2 and stage.client.did == [("click", 7)]


async def test_hands_back_when_unsure(stage, use, script):
    script.answers += [act({"do": "ask", "say": "要付 30 元，付不付"})]
    result = await use("do", title="领奖励", goal="领奖励")
    assert result.success and "等你决定：要付 30 元" in result.data and not stage.client.did
    assert "什么都没动" in result.data


@pytest.mark.parametrize("answers, why, clicks", [
    ([act(CLICK)], "画面都没变", 3),
    (["不知道"], "没拿到能用的动作", 0),
    ([act({"do": "double-click", "part": 7})], "没拿到能用的动作", 0),
    ([RuntimeError("额度用完了")], "额度用完了", 0),
])
async def test_gives_up_instead_of_looping(stage, use, script, answers, why, clicks):
    script.answers += answers
    result = await use("do", title="设", goal="设默认")
    assert not result.success and why in result.error and len(stage.client.did) == clicks
    assert "图附在下面" in result.error


async def test_same_thing_again_and_again(stage, use, script):
    """画面一直在动，看不出没点中，也不能没完没了。"""
    script.answers += [moved(stage, act(CLICK))]
    result = await use("do", title="设", goal="设默认")
    assert not result.success and "同样的动作" in result.error and len(stage.client.did) == 3


async def test_wrong_format_is_told_and_fixed(stage, use, script):
    script.answers += [act({"do": "double-click", "part": 7}), DONE]
    assert (await use("do", title="设", goal="设默认")).success
    assert "没有执行" in script.asked[1][1]["content"][0]["text"] and not stage.client.did


async def test_stop_while_it_thinks(stage, use, script):
    """想到一半叫停：马上停，不等模型。做的时候她自己不能动手。"""
    async def forever():
        await asyncio.sleep(60)
    script.answers += [forever]
    doing = asyncio.create_task(use("do", title="设", goal="设默认"))
    await until(lambda: script.asked)
    assert "小循环正在做「设默认」" in (await use("act", steps=[{"do": "wait", "ms": 1}])).error
    work = stage.tool.live_work(use.ctx)
    assert "顶掉" in work.guidance and work.first_token_seconds is None
    assert (await use("look")).success
    assert (await use("stop")).success
    result = await asyncio.wait_for(doing, 2)
    assert not result.success and "实时操控已经结束" in result.error


async def test_a_new_goal_takes_over(stage, use, script):
    async def forever():
        await asyncio.sleep(60)
    script.answers += [forever, DONE]
    old = asyncio.create_task(use("do", title="设", goal="旧目标"))
    await until(lambda: script.asked)
    new = await asyncio.wait_for(use("do", goal="新目标"), 5)
    assert new.success and "新目标" in script.asked[-1][1]["content"][0]["text"]
    assert "换了新的目标" in (await old).error and stage.client.connections == 1


async def test_waits_for_the_owner_to_finish(stage, use, script, monkeypatch):
    async def owner_moves():
        await stage.client.pause("user")
        asyncio.get_running_loop().call_later(0.5, lambda: asyncio.ensure_future(stage.client.resume()))
        await asyncio.sleep(0.1)
        return act(CLICK)
    script.answers += [owner_moves, DONE]
    assert (await use("do", title="设", goal="设默认")).success
    assert "对方自己动过" in script.asked[-1][1]["content"][0]["text"]
    monkeypatch.setattr(script.hands, "RESUME_SECONDS", 0.2)

    async def button():
        await stage.client.pause("button")
        await asyncio.sleep(0.1)
        return act(CLICK)
    script.answers[:] = [button]
    result = await use("do", goal="设默认")
    assert not result.success and "对方点了暂停" in result.error and not stage.client.did


async def test_looks_again_when_the_spot_changed(stage, use, script):
    """想的时候要点的地方变了样，先不点。"""
    spot = act({"do": "click", "x": 620, "y": 360})  # 白方块在 (900,500)，图上约 (600–667, 333–400)
    script.answers += [moved(stage, spot), DONE]
    assert (await use("do", title="点", goal="点白方块")).success
    assert not stage.client.did and "刚变了样" in script.asked[1][1]["content"][0]["text"]


async def test_can_be_turned_off_and_needs_a_goal(stage, use, script, monkeypatch):
    assert "goal" in (await use("do", title="设")).error
    monkeypatch.setattr(script.hands.config, "load_config", lambda: script.hands.config.RemoteAssistConfig(hands=False))
    assert "关掉了" in (await use("do", title="设", goal="设默认")).error
    assert stage.client.connections == 0


@pytest.mark.parametrize("effort", ["low", "none"])
async def test_asks_the_chosen_model_and_stops_at_the_end_tag(script, monkeypatch, effort, plugin):
    """结束标签一到就回来；设置里选的模型排最前，不行再换别的能看图的。"""
    import importlib
    import app.openai_client as client

    hands = importlib.reload(script.hands)
    monkeypatch.setattr(hands.config, "load_config", lambda: hands.config.RemoteAssistConfig(hands_model="小模型", hands_effort=effort))
    monkeypatch.setattr(hands, "TAIL_SECONDS", 0.1)
    seen, ended = {}, []

    async def ask_model(**kwargs):
        seen.update(kwargs)
        try:
            for token in ("<act>", json.dumps(CLICK), "</a", "ct>", "乱码"):
                kwargs["on_token"](token)
                await asyncio.sleep(0)
            await asyncio.sleep(60)
        finally:
            ended.append(1)

    monkeypatch.setattr(client, "ask_model", ask_model)
    assert hands.read(await asyncio.wait_for(hands.think([]), 1)) == [CLICK]
    await until(lambda: ended)
    assert seen["model_names"] == ["小模型"] and seen["tags"] == ["chat", "vision"] and seen["purpose"] == "subagent"
    assert (seen["override"].thinking, seen["override"].reasoning_effort) == ((False, None) if effort == "none" else (None, "low"))
