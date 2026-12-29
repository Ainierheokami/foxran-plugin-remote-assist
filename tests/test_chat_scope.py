"""聊天里发起的协助：设置里没勾的，对方给了也用不了；连着的电脑有上限。"""

import asyncio
import base64
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest
from conftest import ALL_ASK, C, NAME, PLUGIN_ROOT, answer, connect, join, load
from test_live import stage, until, use  # noqa: F401  两个 fixture
from test_remote_assist import PNG

load()
from remote_assist_plugin_under_test.backend import broker, config, place, rules, store  # noqa: E402
from remote_assist_plugin_under_test.backend.tools import RemoteComputerTool  # noqa: E402

pytestmark = pytest.mark.asyncio
URL, SETTINGS = "/api/v1/remote-assist", "/api/v1/plugins/remote_assist/config"
ALWAYS = dict.fromkeys(ALL_ASK, "always")
STARTER = {"user_id": "42", "user_name": "老王"}


def allow_only(*kinds, **more):
    config.save_config(config.RemoteAssistConfig(chat_kinds=list(kinds), **more))


async def from_chat(web, allow=ALWAYS):
    assist, code = await asyncio.to_thread(store.create, "王先生的电脑", "老王", 60, "群", starter=STARTER)
    side = await join(web, code, allow)
    return store.get(assist["id"]), side


def make_chat(assist_id):
    """把网页新建的改成聊天里发起的。"""
    with sqlite3.connect(store._file()) as db:
        db.execute("UPDATE assists SET starter=? WHERE id=?", (json.dumps(STARTER), assist_id))


async def test_this_is_the_code_under_test():
    assert str(PLUGIN_ROOT) in rules.__file__ and rules.__name__.startswith(NAME)


async def test_only_what_the_page_made_is_free(web):
    allow_only()
    page, _ = await connect(web)
    chat, _ = await from_chat(web)
    assert store.starter(page["id"]) == {} and not rules.from_chat(store.get(page["id"])) and rules.from_chat(chat)
    unsure, _code = store.create("", "", 60, "别的", starter={})
    assert rules.from_chat(unsure) and rules.from_chat({"id": "没标的"})
    assert not any(rules.refused(store.get(page["id"]), kind) for kind in config.KINDS)
    assert all(rules.refused(chat, kind) for kind in config.KINDS)


@pytest.mark.parametrize("kind, args, needs", [
    ("list_dir", {"path": "C:\\"}, "folder"), ("read_file", {"path": "C:\\a"}, "folder"), ("screenshot", {}, "screenshot"), ("windows", {}, "screenshot"),
    ("run", {"command": "x", "timeout": 5}, "run"), ("write_file", {"path": "C:\\a", "content": ""}, "write_file")])
async def test_every_kind_is_stopped_here(web, kind, args, needs):
    chat, side = await from_chat(web)
    others = [item for item in config.KINDS if item != needs and (needs, item) != ("screenshot", "control")]
    allow_only(*others)
    with pytest.raises(ValueError, match="别去请对方"):
        await broker.ask(chat, kind, args, title="t", reason="r")
    assert store.ops(chat["id"]) == []  # 没交过去
    allow_only(*others, needs)  # 勾回来马上能用
    done, _ = await asyncio.gather(broker.ask(chat, kind, args, title="t", reason="r"), answer(web, side, ALWAYS, state="done", text="好"))
    assert done["state"] == "done"


async def test_every_kind_is_covered():
    """新加一种操作时，权限要在能勾的里面，不然设置管不到它。"""
    assert {permission for _, permission in broker.KINDS.values()} <= {None, *config.KINDS} and tuple(broker.ALLOW) == config.KINDS


async def test_asking_for_what_is_off_is_stopped_and_queries_are_not(web):
    allow_only("folder")
    chat, side = await from_chat(web)
    with pytest.raises(ValueError, match="运行命令"):
        await broker.ask(chat, "request", {"want": ["folder", "run"]}, reason="r")
    done, _ = await asyncio.gather(broker.ask(chat, "query", {"name": "disks"}), answer(web, side, ALWAYS, state="done", text="C 盘"))
    assert done["text"] == "C 盘"
    ctx = SimpleNamespace(session_id="群", platform="webui", is_subagent=False, session_notes={}, history=[], conversation=None)
    asked = RemoteComputerTool().execute(action="request", want=["folder"], reason="r", session_ctx=ctx)
    told, _ = await asyncio.gather(asked, answer(web, side, ALWAYS, state="done", text=json.dumps(ALWAYS)))
    assert told.success and "不用再问：看文件夹和文件。设置里不让用：看屏幕、运行命令" in told.data


async def test_changing_it_while_waiting_in_line(web):
    chat, side = await from_chat(web)
    first = asyncio.create_task(broker.ask(chat, "query", {"name": "disks"}))
    await asyncio.sleep(0.05)
    second = asyncio.create_task(broker.ask(chat, "run", {"command": "x", "timeout": 5}, reason="r"))
    await asyncio.sleep(0.05)
    allow_only("folder")
    await answer(web, side, ALWAYS, state="done")
    await first
    with pytest.raises(ValueError, match="运行命令"):
        await second


async def test_she_is_told_what_is_off(web):
    allow_only("folder", "screenshot")
    waiting, code = store.create("甲", "乙", 60, "群", starter=STARTER)
    assert any("设置里不让用：运行命令、改文件、操作键盘鼠标" in fact for fact in place.describe(waiting))
    await join(web, code, ALWAYS)
    said = " ".join(place.describe(store.get(waiting["id"])))
    assert "不用再问：看文件夹和文件、看屏幕。设置里不让用：运行命令、改文件、操作键盘鼠标" in said and "别去请对方" in said
    page, _ = await connect(web, ALWAYS)
    assert "设置里不让用" not in " ".join(place.describe(store.get(page["id"])))


async def take(web, side):
    return (await web.post(f"{C}/poll", json={"allow": ALWAYS}, headers=side)).json()["op"]


@pytest.mark.parametrize("kind, args, image", [("run", {"command": "x", "timeout": 5}, b""), ("screenshot", {}, PNG)])
async def test_a_result_already_on_its_way_is_not_given(web, kind, args, image):
    chat, side = await from_chat(web)
    asking = asyncio.create_task(broker.ask(chat, kind, args, reason="r"))
    await asyncio.sleep(0.05)
    op = await take(web, side)
    allow_only("folder")
    await web.post(f"{C}/result", json={"op_id": op["id"], "state": "done", "text": "秘密", "image": base64.b64encode(image).decode()}, headers=side)
    done = await asyncio.wait_for(asking, 2)
    assert done["text"].startswith("设置刚改了，这一步的结果没有给") and not done["image"] and ("可能已经做了" in done["text"]) == (kind == "run")
    assert not store.folder(chat["id"]).exists() and "秘密" not in str(store.ops(chat["id"]))


async def test_what_was_not_taken_yet_is_not_sent(web):
    chat, side = await from_chat(web)
    asking = asyncio.create_task(broker.ask(chat, "run", {"command": "x", "timeout": 5}, reason="r"))
    await asyncio.sleep(0.05)
    allow_only("folder")
    assert await take(web, side) is None
    done = await asyncio.wait_for(asking, 2)
    assert done["state"] == "failed" and "没有做" in done["text"]


@pytest.mark.parametrize("sees", [True, False])
async def test_a_screenshot_stays_out_of_the_media_cache(web, monkeypatch, sees):
    from app.media import cache_store
    from app.tasks.core import inline_vision
    from app.tools import seen_media

    monkeypatch.setattr(inline_vision, "main_model_sees_images", lambda ctx: sees)
    monkeypatch.setattr(cache_store, "cache_bytes", lambda *a, **k: pytest.fail("存进媒体缓存了"))
    inline_vision.reset_deferred()
    chat, side = await from_chat(web)
    ctx = SimpleNamespace(session_id="群", platform="webui", is_subagent=False, session_notes={}, history=[], conversation=None)
    with seen_media.tracking() as kept:
        shot, _ = await asyncio.gather(RemoteComputerTool().execute(action="screenshot", session_ctx=ctx),
                                       answer(web, side, ALWAYS, state="done", image=base64.b64encode(PNG).decode()))
    given = inline_vision.take_deferred("群")
    assert shot.success and not kept and "[image" not in shot.data and "url" not in shot.data
    assert (base64.b64encode(PNG).decode() in str(given)) == sees and ("看不了图" in shot.data) != sees
    assert list(store.folder(chat["id"]).glob("*"))  # 协助记录里照样有


# ---- 实时操控 ----

async def test_without_control_it_opens_for_looking_only(stage, use):
    make_chat(stage.assist["id"])
    allow_only("screenshot")
    started = await use("start", title="看看")
    assert started.success and "只能看" in started.data and "别去请对方" in started.data and "want 写 control" not in started.data
    assert [m["control"] for m in stage.client.said if m["t"] == "start"] == [False]  # 对方看到的也是只看
    acted = await use("act", steps=[{"do": "key", "keys": ["a"]}])
    assert not acted.success and "设置里没让" in acted.error and not stage.client.did
    assert stage.store.ops(stage.assist["id"])[0]["args"]["control"] is False
    await stage.live.follow_rules()
    assert stage.live.current(stage.assist["id"])  # 只看的不受影响


async def test_without_the_screen_it_does_not_open(stage):
    make_chat(stage.assist["id"])
    allow_only("folder", "run")
    with pytest.raises(stage.live.LiveError, match="看屏幕.*别去请对方"):
        await stage.begin()
    assert stage.live.current(stage.assist["id"]) is None and not stage.client.said


async def test_tightening_stops_it_at_once(stage, web):
    live = await stage.begin()
    tight = {**config.RemoteAssistConfig().model_dump(), "chat_kinds": ["screenshot"]}
    assert (await web.post(SETTINGS, json={"config": tight})).status_code == 200
    assert live.state == "ready"  # 网页新建的不管
    make_chat(stage.assist["id"])
    doing = asyncio.create_task(live.act([{"do": "wait", "ms": 5000}], await live.latest()))
    await asyncio.sleep(0.1)
    assert (await web.post(SETTINGS, json={"config": tight})).status_code == 200
    assert live.state == "ended" and not (await asyncio.wait_for(doing, 1)).ok
    await until(lambda: any(m["t"] == "stop" and "操作键盘鼠标" in m["reason"] for m in stage.client.said))
    assert (await stage.begin()).control is False  # 重新开就是只看的


async def test_editing_the_file_stops_it_too(stage, monkeypatch):
    monkeypatch.setattr(stage.live, "WATCH_SECONDS", 0.05)
    make_chat(stage.assist["id"])
    live = await stage.begin()
    allow_only("folder")
    await until(lambda: live.state == "ended")


# ---- 最多连几台 ----

async def test_full_keeps_the_code_and_is_not_a_wrong_guess(web):
    allow_only(*config.KINDS, max_connected=1, tries_per_source=3)
    first, side = await connect(web)
    second, code = store.create("乙", "", 60, "群", starter=STARTER)
    for _ in range(5):
        full = await web.post(f"{C}/join", json={"code": code, "allow": ALL_ASK})
        assert full.status_code == 503 and "到上限" in full.json()["detail"]
    assert store.get(second["id"])["state"] == "waiting" and store.waiting_code(second) == code
    assert (await web.post(f"{C}/join", json={"code": "AAAA-AAAA-AAAA"})).status_code == 404  # 满了也不说乱编的码是对的
    assert (await web.post(f"{C}/poll", json={"allow": ALL_ASK}, headers=side)).status_code == 200  # 连着的接着用
    broker._seen.clear()  # 掉线了又连回来，不算新的
    assert (await web.post(f"{C}/poll", json={"allow": ALL_ASK}, headers=side)).status_code == 200
    await web.post(f"{URL}/{first['id']}/end")
    await join(web, code)


async def test_two_at_the_same_time_do_not_both_get_in(web):
    allow_only(*config.KINDS, max_connected=1)
    codes = [store.create(name, "", 60, name)[1] for name in "甲乙丙"]
    got = await asyncio.gather(*(web.post(f"{C}/join", json={"code": code, "allow": ALL_ASK}) for code in codes))
    assert sorted(reply.status_code for reply in got) == [200, 503, 503] and len(store.connected()) == 1


async def test_one_that_ran_out_of_time_makes_room(web, monkeypatch):
    allow_only(*config.KINDS, max_connected=1)
    await connect(web, minutes=10)
    later = time.time() + 601
    monkeypatch.setattr(store.time, "time", lambda: later)
    await connect(web)


# ---- 设置 ----

async def test_settings_have_the_new_ones(web):
    got = (await web.get(SETTINGS)).json()
    assert got["config"]["chat_start"] == "admin" and got["config"]["chat_kinds"] == list(config.KINDS) and got["config"]["owner_only"] is True
    assert {"key": "max_connected", "label": "同时最多连着几台电脑", "min": 1, "max": 200} in got["limits"]
    for bad in ({"chat_kinds": ["control"]}, {"chat_kinds": ["别的"]}, {"chat_start": "谁都行"}, {"max_connected": 0}):
        assert (await web.post(SETTINGS, json={"config": {**got["config"], **bad}})).status_code == 400
    new = {**got["config"], "chat_start": "anyone", "chat_kinds": ["screenshot", "folder"], "owner_only": False, "max_connected": 3}
    saved = (await web.post(SETTINGS, json={"config": new})).json()["config"]
    assert saved == {**new, "chat_kinds": ["folder", "screenshot"]}
    assert (await web.post(SETTINGS, json={"config": {**new, "chat_kinds": []}})).json()["config"]["chat_kinds"] == []


async def test_a_broken_file_does_not_open_things_up(web):
    allow_only("folder")
    chat, _ = await from_chat(web)
    config._path().write_text("chat_kinds: [control]\n", encoding="utf-8")
    assert config.load_config().chat_start == "off" and all(rules.refused(chat, kind) for kind in config.KINDS)


async def test_the_template_is_the_defaults():
    from app.utils.yaml_utils import load_yaml_file

    assert config.validate(load_yaml_file(config.TEMPLATE_PATH)) == config.RemoteAssistConfig()
