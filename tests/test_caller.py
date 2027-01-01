"""调用票据：GameSight 拿它问这一次是替谁调用的、他能用什么；画面和操作照那个人的来，收回就停。"""

import asyncio
import logging
import time
from unittest.mock import ANY

import pytest
import test_live
from conftest import load
from test_chat_owner import place  # noqa: F401
from test_feed import FEED, Local, apart, api, come_from, config, feed, live, local, scene  # noqa: F401
from test_feed_control import game, press, release  # noqa: F401
from test_live import WINDOW, stage, until, use  # noqa: F401
from test_remote_assist import context
from test_share import tell, wake

load()
from remote_assist_plugin_under_test.backend import caller, guard, shares, store  # noqa: E402

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def other_port(apart, monkeypatch):  # noqa: F811
    monkeypatch.setattr(test_live, "PORT", 2481)
    monkeypatch.setattr(test_live, "URL", "ws://127.0.0.1:2481/remote-assist/live")
    monkeypatch.setattr(api, "_arriving", asyncio.Lock())
    yield
    feed._jobs.clear()


def ticket(ctx):
    return caller.meta(ctx, "gamesight", "start_run")[caller.KEY]


@pytest.fixture
def play(game, web, place, monkeypatch):  # noqa: F811
    """网页上新建的一台，画面和操作都开着；give 分享出去。"""
    monkeypatch.setattr(game.broker, "drop_live", feed.drop)
    game.web, game.place, game.assist = web, place, store.get(game.id)

    async def give(target="8", kind="person", level="operate"):
        return await shares.add(game.assist, kind, "onebot", target, "", level, "网页")

    async def ask(who):
        return await game.local("caller", ticket=ticket(who))

    async def control(who, window=WINDOW["id"]):
        return await game.local("control", id=game.id, window=window, title="玩", **({"ticket": ticket(who)} if who else {}))

    async def start(who):
        return await game.local("start", id=game.id, **({"ticket": ticket(who)} if who else {}))

    game.give, game.ask, game.control, game.start = give, ask, control, start
    game.eight = tell(place.privates["8"], "8")
    game.owner = context(game.assist["session_id"])
    return game


async def test_no_ticket_unless_the_door_is_open(web, place):  # noqa: F811
    ctx = tell(place.privates["8"], "8")
    assert caller.meta(ctx, "x", "y") is None
    config.save_config(config.RemoteAssistConfig(feed_enabled=True))
    first, second = ticket(ctx), ticket(ctx)
    assert first != second and len(first) >= 32
    assert not any(ctx is part for _, turn, _ in caller._tickets.values() for part in vars(turn).values())  # 会话本身不留


async def test_what_it_says(play, caplog):
    caplog.set_level(logging.DEBUG)
    kept = ticket(play.eight)
    assert (await play.local("caller", ticket=kept)).json() == {"name": "人8", "who": ANY, "local": False, "trusted": False, "assists": []}
    assert guard.of(play.eight.session_id) is None
    given = await play.give(level="watch")
    said = (await play.local("caller", ticket=kept)).json()["assists"]  # 同一张票，每次现算
    assert said == [{"id": play.id, "name": play.assist["name"], "watch": True, "operate": False, "why": "主人只分享了看，没分享操作"}]
    assert guard.of(play.eight.session_id) is not None
    await play.give()
    assert (await play.local("caller", ticket=kept)).json()["assists"][0] == {"id": play.id, "name": play.assist["name"], "watch": True, "operate": True, "why": ""}
    config.save_config(config.load_config().model_copy(update={"feed_control": False}))
    off = (await play.local("caller", ticket=kept)).json()["assists"][0]
    assert off["watch"] and not off["operate"] and "没有打开" in off["why"]
    await shares.remove(play.id, given["id"], "网页")
    assert (await play.local("caller", ticket=kept)).json()["assists"] == []
    owner = (await play.ask(play.owner)).json()  # 防护中的对话，没经超管点过的只限远程
    assert owner["local"] is False and [item["id"] for item in owner["assists"]] == [play.id]
    admin = (await play.ask(tell(play.place.group, "42"))).json()
    assert admin == {"name": "人42", "who": ANY, "local": True, "trusted": False, "assists": []}
    assert kept not in caplog.text


async def test_unknown_and_expired(play):
    for bad in ("", "x" * 32):
        assert (await play.local("caller", ticket=bad)).status_code == 404
        for name, more in (("start", {}), ("control", {"window": WINDOW["id"]})):
            got = await play.local(name, id=play.id, ticket=bad, **more)
            assert got.status_code == 403 and "认不出" in got.json()["detail"]
    kept = ticket(play.owner)
    until_, turn, born = caller._tickets[kept]
    assert abs(until_ - time.monotonic() - 600) < 5
    caller._tickets[kept] = (time.monotonic() + 1, turn, born)  # 一直有人来问的顺延，最多一天
    assert (await play.local("caller", ticket=kept)).status_code == 200 and caller._tickets[kept][0] > time.monotonic() + 590
    caller._tickets[kept] = (time.monotonic() + 1, turn, born - caller.LONGEST_SECONDS)
    assert (await play.local("caller", ticket=kept)).status_code == 200 and caller._tickets[kept][0] < time.monotonic() + 2
    caller._tickets[kept] = (time.monotonic() - 1, turn, born)
    assert (await play.local("caller", ticket=kept)).status_code == 404
    ticket(play.owner)
    assert kept not in caller._tickets  # 过期的顺手清掉


async def test_no_rights_no_start(play):
    for who in (play.eight, tell(play.place.group, "8"), tell(play.place.group, "42")):
        for got in (await play.start(who), await play.control(who)):
            assert got.status_code == 403 and "没有分享" in got.json()["detail"]
    await play.give(level="watch")
    refused = await play.control(play.eight)
    assert refused.status_code == 403 and "没分享操作" in refused.json()["detail"]
    assert play.now() is None and play.asked() == []
    await play.give("100", "group")
    assert (await play.control(wake(play.place.group, "8"))).status_code == 403  # 定时的不知道替谁
    assert (await play.start(play.eight)).status_code == 202
    await until(play.ready)


async def test_taking_it_back_stops_the_game(play):
    given = await play.give()
    assert (await play.control(play.eight)).status_code == 202
    await until(play.ready)
    now = play.now()
    assert now.by.who == "人8" and (await play.web.get(play.page)).json()["live"]["who"] == "人8"
    assert (await play.act(press())).status_code == 200
    assert (await play.web.delete(f"{play.page}/shares/{given['id']}")).status_code == 200
    assert now.state == "ended" and now.reason == "分享收回了"
    stopped = await play.act(press())
    assert stopped.status_code == 409 and "分享收回了" in stopped.json()["detail"]
    frame = await play.local("frame", id=play.id)
    assert frame.status_code == 404 and "分享收回了" in frame.json()["detail"]
    assert [(op["title"], op["who"]) for op in await play.finished()] == [("GameSight 开始操作", "人8"), ("GameSight 停止操作", "人8")]
    assert (await play.control(play.eight)).status_code == 403


async def test_no_peeking_at_what_others_opened(play):
    """收回以后，网页上还有人在看，他也搭不上。人自己在 GameSight 上点就又能看。"""
    given = await play.give(level="watch")
    assert (await play.web.post(f"{play.page}/live/watch")).status_code == 200
    assert (await play.start(play.eight)).status_code == 202
    await until(play.ready)
    assert (await play.local("frame", id=play.id)).status_code == 200
    await shares.remove(play.id, given["id"], "网页")
    assert play.now() is not None and play.now().state == "ready"  # 网页上的人接着看
    assert (await play.local("frame", id=play.id)).status_code == 404
    assert (await play.local("windows", id=play.id)).status_code == 409
    assert feed.LOCAL not in feed._feeds[play.id].wants
    assert (await play.start(None)).status_code == 202 and (await play.local("frame", id=play.id)).status_code == 200


async def test_turning_it_down_keeps_the_picture(play):
    await play.give()
    assert (await play.start(play.eight)).status_code == 202
    await until(play.ready)
    await play.give(level="watch")
    assert play.now().state == "ready" and (await play.local("frame", id=play.id)).status_code == 200
    await play.give()
    assert (await play.control(play.eight)).status_code == 202
    await until(lambda: play.ready() and play.now().purpose == "program")
    playing = play.now()
    await play.give(level="watch")
    assert playing.state == "ended" and "只能看" in playing.reason
    assert (await play.control(play.eight)).status_code == 403


async def test_one_at_a_time(play):
    await play.give()
    await play.give("100", "group")
    assert (await play.control(play.eight)).status_code == 202
    await until(play.ready)
    other = tell(play.place.group, "7")
    for got in (await play.control(other), await play.start(other), await play.control(play.owner)):
        assert got.status_code == 409 and "人8正在用" in got.json()["detail"]
    assert (await play.control(play.eight)).status_code == 202 and play.now().state == "ready"


async def test_without_a_ticket_nothing_changes(play):
    given = await play.give()
    assert (await play.control(None)).status_code == 202
    await until(play.ready)
    assert (await play.control(play.eight)).status_code == 409  # 人自己正在用，抢不走
    await shares.remove(play.id, given["id"], "网页")
    assert play.now().state == "ready" and (await play.act(press(), release())).status_code == 200


async def test_her_own_session_of_control(play, use):  # noqa: F811
    """她用 remote_control 替 8 操作：只有看的开成只看的；收回就停；别的聊天不能接着用这一场。"""
    given = await play.give(level="watch")
    started = await use("start", title="看看", ctx=play.eight)
    assert started.success and "只能看" in started.data and play.asked()[-1]["control"] is False, started.error
    assert "只分享了看" in (await use("act", steps=[{"do": "key", "keys": ["enter"]}], ctx=play.eight)).error
    assert "另一个聊天" in (await use("look")).error
    assert (await use("stop")).success  # 主人能停
    await play.give()
    await use("start", title="弄一下", ctx=play.eight)
    now = play.now()
    assert now.control and now.by.share_id == given["id"]
    waiting = asyncio.create_task(use("look", wait=5, ctx=play.eight))
    await asyncio.sleep(0.1)
    await shares.remove(play.id, given["id"], "网页")
    assert now.state == "ended" and not (await asyncio.wait_for(waiting, 2)).success
    assert not (await use("look", ctx=play.eight)).success and play.now() is None
    assert [op["who"] for op in store.ops(play.id) if op["title"] == "开始实时操控"] == ["人8", "人8"]


async def test_she_opens_the_game_then_the_script_takes_over(play, use):  # noqa: F811
    """她用 remote_control 打开了游戏，接着申请跑脚本：自己那场让出来；别的聊天的还是要等。"""
    await play.give()
    await play.give("100", "group")
    assert (await use("start", title="打开游戏", ctx=play.eight)).success
    hers = play.now()
    got = await play.control(tell(play.place.group, "7"))
    assert got.status_code == 409 and "等她停" in got.json()["detail"] and hers.state == "ready"
    assert (await play.control(play.eight)).status_code == 202 and hers.state == "ended"
    await until(play.ready)
    assert play.now().purpose == "program" and (await play.act(press(), release())).status_code == 200


async def test_taken_back_while_the_other_side_is_deciding(play):
    play.client.answer = "silent"
    given = await play.give()
    assert (await play.control(play.eight)).status_code == 202
    await until(lambda: play.now() is not None and play.now().state == "asking")
    asking = play.now()
    await shares.remove(play.id, given["id"], "网页")
    assert asking.state == "ended" and play.now() is None


async def test_the_program_missed_it(play):
    """没走到收回那一步（比如直接改了库）：几秒内也会停。"""
    given = await play.give()
    await play.control(play.eight)
    await until(play.ready)
    now = play.now()
    store.unshare(play.id, given["id"])
    await until(lambda: now.state == "ended")


async def test_a_word_from_the_admin_does_not_lift_the_whole_turn(play):
    """别人要的事和超管一句闲话并在同一轮，谁最后说话都不算超管的；同一个人编号不变，不同的人不一样。"""
    for people in (("8", "42"), ("42", "8")):
        said = (await play.ask(play.place.speak(*people))).json()
        assert said["local"] is False and said["assists"] == []
        refused = await guard.gate(play.place.group, "cron", {"task": "x"}, True)
        assert ("没有加" in (refused or "")) is (people[-1] == "42")
    alone = [(await play.ask(play.place.speak(who))).json() for who in ("42", "42", "8")]
    assert alone[0]["local"] is True and alone[0]["who"] == alone[1]["who"] != alone[2]["who"]
    config.save_config(config.load_config().model_copy(update={"local_use": "listed", "local_people": ["onebot:8"]}))
    assert (await play.ask(play.place.speak("8", "42"))).json()["local"] is True
    assert (await play.ask(play.place.speak("7", "42"))).json()["local"] is False
