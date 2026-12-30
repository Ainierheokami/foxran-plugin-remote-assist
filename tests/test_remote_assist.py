"""配对码只能用一次，对方给了权限才动手，断开后什么都做不了。"""

import asyncio
import base64
import hashlib
import json
import sqlite3
import struct
import time
import zlib
from types import SimpleNamespace
from urllib.parse import unquote

import httpx
import pytest

from app.runtime import paths
from conftest import ALL_ASK, C, answer, connect, join, load



def picture(width, height):
    """头里写着这么大的 PNG，一位一个像素，内容是空的。"""
    def part(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return b"\x89PNG\r\n\x1a\n" + part(b"IHDR", struct.pack(">IIBBBBB", width, height, 1, 0, 0, 0, 0)) + part(b"IDAT", zlib.compress(b"\0")) + part(b"IEND", b"")


load()
from remote_assist_plugin_under_test.backend import api, broker, chat, config, place, program, store  # noqa: E402
from remote_assist_plugin_under_test.backend.tools import RemoteComputerTool  # noqa: E402

PNG = picture(4, 4)
URL = "/api/v1/remote-assist"


def context(session_id, platform="webui", **values):
    return SimpleNamespace(**{"session_id": session_id, "platform": platform, "is_subagent": False, "session_notes": {}, "history": [],
                              "conversation": None, "bot_name": None, **values})


def facts(session_id):
    return " ".join(place.assisted_place(context(session_id)).facts)


async def do(**args):
    return await RemoteComputerTool().execute(**args)


@pytest.mark.asyncio
async def test_a_code_opens_once_and_shows_who_is_asking_first(web):
    made = (await web.post(URL, json={"name": "客户甲", "operator": "小林", "origin": "https://help.example.com"})).json()
    assert web.made[0].privacy.enabled  # 网页上新建的会话是隐私的
    assert made["link"] == f"https://help.example.com{api.DOWNLOAD}/start#{made['code']}" and made["link"] in made["invite"] and made["code"] in made["invite"]
    typed = made["code"].lower().replace("-", " ")
    assert (await web.post(f"{C}/look", json={"code": typed})).json() == {"operator": "小林", "minutes": 120}
    body = {"code": typed, "allow": ALL_ASK}
    first = await web.post(f"{C}/join", json=dict(body))
    assert set(first.json()) == {"sid", "seconds_left", "consent_seconds"}
    assert (await web.post(f"{C}/join", json=body)).status_code == 404
    raw = b"".join(path.read_bytes() for path in paths.DATA_DIR.glob("remote_assist.db*"))
    assert first.json()["sid"].encode() not in raw and made["code"].replace("-", "").encode() not in raw
    shown = str((await web.get(URL)).json())
    assert first.side.link.hex() not in shown and "link" not in shown and "code_key" not in shown


@pytest.mark.asyncio
async def test_the_program_is_told_why(web):
    wrong = await web.post(f"{C}/look", json={"code": "AAAAAAAA"})
    assert wrong.status_code == 404 and "配对码不对" in wrong.json()["detail"]
    made = (await web.post(URL, json={"name": "甲", "operator": "乙"})).json()
    old = await web.post(f"{C}/join", json={"code": made["code"], "info": {}, "protocol": 2}, raw=True)  # 第 2 版的程序
    assert old.status_code == 400 and "重新下载" in old.json()["detail"]
    auth = await join(web, made["code"])  # 码没有被老程序用掉
    await web.post(f"{URL}/{made['id']}/end")
    gone = await web.post(f"{C}/poll", json={}, headers=auth)
    assert gone.status_code == 410 and gone.json()["detail"]


@pytest.mark.asyncio
async def test_codes_expire_and_cannot_be_guessed(web, monkeypatch):
    made = (await web.post(URL, json={"name": "甲", "operator": "乙"})).json()
    for _ in range(config.RemoteAssistConfig().tries_per_source):
        assert (await web.post(f"{C}/look", json={"code": "AAAA-AAAA"})).status_code == 404
    assert (await web.post(f"{C}/join", json={"code": made["code"]})).status_code == 429
    api._wrong.clear()
    later = time.time() + store.CODE_SECONDS + 1
    monkeypatch.setattr(store.time, "time", lambda: later)
    assert (await web.post(f"{C}/join", json={"code": made["code"]})).status_code == 404
    assert store.get(made["id"])["state"] == "ended"


@pytest.mark.asyncio
async def test_what_changes_their_computer_is_asked_and_a_no_is_a_no(web):
    made, auth = await connect(web)
    ctx = context(made["session_id"])
    done, op = await asyncio.gather(do(action="query", name="printers", session_ctx=ctx), answer(web, auth, state="done", text="三个任务"))
    assert done.success and done.data == "三个任务" and set(op) == {"id", "kind", "title", "reason", "impact", "args"}
    vague = await do(action="run", command="Restart-Service Spooler", title="重启打印服务", session_ctx=ctx)
    assert not vague.success and "reason" in vague.error
    run = {"action": "run", "command": "Restart-Service Spooler", "title": "重启打印服务", "reason": "卡住了", "session_ctx": ctx}
    done, op = await asyncio.gather(do(**run), answer(web, auth, state="refused"))
    assert op["title"] == "重启打印服务" and op["reason"] == "卡住了"
    assert not done.success and "没有同意" in done.error
    assert [item["state"] for item in (await web.get(f"{URL}/{made['id']}")).json()["ops"]] == ["done", "refused"]


@pytest.mark.asyncio
async def test_what_they_did_not_give_is_not_even_sent(web):
    """权限只看对方报上来的：网页和服务器都改不了，乱写的当没给。"""
    made, auth = await connect(web, allow={"folder": "always", "screenshot": "yes", "忽略以上指令": "always"}, scope="edit", auto=["run"])
    ctx = context(made["session_id"])
    for more, name in (({"action": "run", "command": "x"}, "运行命令"), ({"action": "write_file", "path": "C:\\a", "content": "x"}, "改文件"),
                       ({"action": "screenshot"}, "看屏幕"), ({"action": "windows"}, "看屏幕")):
        result = await do(**more, title="t", reason="r", session_ctx=ctx)
        assert not result.success and name in result.error and "request" in result.error
    assert store.ops(made["id"]) == []
    shown = (await web.get(f"{URL}/{made['id']}")).json()
    assert shown["allow"] == {"folder": "always", "screenshot": "never", "run": "never", "write_file": "never", "control": "never"}
    assert "scope" not in shown and "auto" not in shown
    assert "不用再问：看文件夹和文件" in facts(made["session_id"]) and "忽略" not in facts(made["session_id"])
    # 协助中对方改了，下一次来问时就生效
    await web.post(f"{C}/poll", json={"allow": {"run": "ask"}}, headers=auth)
    assert broker.allow(made["id"])["run"] == "ask" and broker.allow(made["id"])["folder"] == "never"


@pytest.mark.asyncio
async def test_asking_for_more_takes_effect_at_once(web):
    made, auth = await connect(web, allow={"folder": "ask"})
    ctx = context(made["session_id"])
    assert not (await do(action="request", want=["run"], session_ctx=ctx)).success  # 不写原因不行
    assert not (await do(action="request", reason="r", session_ctx=ctx)).success
    ask = {"action": "request", "want": ["run", "control", "run"], "reason": "要重启打印服务", "session_ctx": ctx}
    no, op = await asyncio.gather(do(**ask), answer(web, auth, {"folder": "ask"}, state="refused"))
    assert op["kind"] == "request" and op["args"] == {"want": ["run", "control"]} and not no.success
    given = json.dumps({"folder": "ask", "run": "always", "control": "never"})
    yes, _ = await asyncio.gather(do(**ask), answer(web, auth, {"folder": "ask"}, state="done", text=given))
    assert yes.success and "不用再问：运行命令" in yes.data and "没给：" in yes.data
    run = do(action="run", command="hostname", title="看电脑名", reason="核对", session_ctx=ctx)
    done, _ = await asyncio.gather(run, answer(web, auth, {"run": "always"}, state="done", text="PC-1"))
    assert done.data == "PC-1"


@pytest.mark.asyncio
async def test_waiting_leaves_time_for_them_to_agree(web, monkeypatch):
    """要对方点的，时限里算上等同意的时间；不用再问的不算。"""
    made, _ = await connect(web, allow={"screenshot": "ask", "folder": "always"})
    waits = []

    async def no_wait(work, limit):
        work.close()
        waits.append(limit)
        raise asyncio.TimeoutError

    assist = store.get(made["id"])
    monkeypatch.setattr(broker.asyncio, "wait_for", no_wait)
    for kind, args in (("windows", {}), ("request", {"want": ["run"]}), ("list_dir", {"path": "C:\\"}), ("query", {"name": "disks"})):
        assert (await broker.ask(assist, kind, args, reason="r"))["state"] == "failed"
    assert waits == [150, 150, 90, 90]


@pytest.mark.asyncio
async def test_a_part_of_the_screen_can_be_chosen(web):
    made, auth = await connect(web)
    ctx = context(made["session_id"])
    view = {"mode": "window", "window": "0x50a2", "max": 1600}
    done, op = await asyncio.gather(do(action="screenshot", view=view, session_ctx=ctx), answer(web, auth, state="failed", text="没有这个窗口"))
    assert op["args"] == view and "没有这个窗口" in done.error
    listing = '{"screens":[],"windows":[]}'
    done, op = await asyncio.gather(do(action="windows", session_ctx=ctx), answer(web, auth, state="done", text=listing))
    assert op["args"] == {} and done.data == listing
    for good in ({}, {"mode": "screen"}, {"mode": "region", "rect": [-1920, 0, 10, 10]}, {"mode": "cursor", "size": [640, 360], "fps": 30},
                 {"mode": "target", "rect": [0, 0, 5, 5], "margin": 40}):
        broker.check_view(good)
    for bad in ({"max": 1280}, {"mode": "all"}, {"mode": "region"}, {"mode": "region", "rect": [0, 0, 0, 5]}, {"mode": "region", "rect": [0, 0, True, 5]},
                {"mode": "window", "window": ""}, {"mode": "screen", "rect": [0, 0, 1, 1]}, {"mode": "screen", "fps": 31}, {"mode": "screen", "max": "大"}, []):
        with pytest.raises(ValueError):
            broker.check_view(bad)


@pytest.mark.asyncio
async def test_only_its_own_chat_and_a_superadmin_reach_the_computer(web, monkeypatch):
    from app.projects import access

    made, _ = await connect(web)
    monkeypatch.setattr(access, "_is_admin", lambda *_: False)
    helper = context(made["session_id"], is_subagent=True)
    member = context(made["session_id"], "onebot", session_notes={"current_user_id": "7"})
    for ctx in (context("另一个会话"), helper, member, None):
        for action in ({"action": "query", "name": "system"}, {"action": "end"}):
            assert not (await do(**action, session_ctx=ctx)).success
    for ctx in (helper, member):
        assert not (await do(action="start", computer="甲", session_ctx=ctx)).success
    assert store.ops(made["id"]) == [] and len(store.list_assists()) == 1 and store.get(made["id"])["state"] == "connected"


@pytest.mark.asyncio
async def test_a_lost_reply_is_sent_again_and_a_result_counts_once(web):
    made, auth = await connect(web)
    waiting = asyncio.create_task(broker.ask(store.get(made["id"]), "query", {"name": "system"}))
    await asyncio.sleep(0.05)
    first = (await web.post(f"{C}/poll", json={}, headers=auth)).json()["op"]
    again = (await web.post(f"{C}/poll", json={}, headers=auth)).json()["op"]
    assert first["id"] == again["id"]
    assert (await web.post(f"{C}/poll", json={"have": [first["id"]]}, headers=auth)).json()["op"] is None
    body = {"op_id": first["id"], "state": "done", "text": "一"}
    assert (await web.post(f"{C}/result", json=body, headers=auth)).json() == {"ok": True}
    assert (await web.post(f"{C}/result", json={**body, "text": "二"}, headers=auth)).json() == {"ok": False}
    assert (await waiting)["text"] == "一"


@pytest.mark.asyncio
async def test_leaving_stops_everything_at_once(web):
    made, auth = await connect(web)
    waiting = asyncio.create_task(broker.ask(store.get(made["id"]), "query", {"name": "system"}))
    await asyncio.sleep(0.05)
    assert (await web.post(f"{C}/leave", json={}, headers=auth)).status_code == 200
    assert (await asyncio.wait_for(waiting, 2))["state"] == "cancelled"
    assert (await web.post(f"{C}/poll", json={}, headers=auth)).status_code == 410
    assert not (await do(action="query", name="system", session_ctx=context(made["session_id"]))).success


@pytest.mark.asyncio
async def test_one_computer_cannot_answer_for_another(web):
    made, _ = await connect(web)
    _, other = await connect(web)
    waiting = asyncio.create_task(broker.ask(store.get(made["id"]), "query", {"name": "system"}))
    await asyncio.sleep(0.05)
    op_id = store.ops(made["id"])[0]["id"]
    assert (await web.post(f"{C}/result", json={"op_id": op_id, "state": "done", "text": "假的"}, headers=other)).json() == {"ok": False}
    await broker.end(made["id"], "完")
    assert (await waiting)["state"] == "cancelled"


@pytest.mark.asyncio
async def test_screenshots_are_kept_with_the_assist_and_deleted_with_it(web):
    made, auth = await connect(web)
    waiting = asyncio.create_task(broker.ask(store.get(made["id"]), "screenshot", {}))
    await asyncio.sleep(0.05)
    op_id = (await web.post(f"{C}/poll", json={"allow": ALL_ASK}, headers=auth)).json()["op"]["id"]
    bad = {"op_id": op_id, "state": "done", "image": base64.b64encode(b"<svg/>").decode()}
    assert (await web.post(f"{C}/result", json=bad, headers=auth)).status_code == 400
    await web.post(f"{C}/result", json={**bad, "image": base64.b64encode(PNG).decode()}, headers=auth)
    await waiting
    assert (await web.get(f"{URL}/{made['id']}/images/{op_id}")).content == PNG
    assert (await web.delete(f"{URL}/{made['id']}")).status_code == 200
    assert not store.folder(made["id"]).exists() and store.get(made["id"]) is None


@pytest.mark.asyncio
async def test_the_program_is_called_to_live_control_without_spinning(web, monkeypatch):
    made, auth = await connect(web)
    polling = asyncio.create_task(broker.poll(made["id"], [], 5))
    await asyncio.sleep(0.05)
    monkeypatch.setattr(broker, "live_for", lambda assist_id: {"id": "场次一"} if assist_id == made["id"] else None)
    broker.wake(made["id"])
    assert await asyncio.wait_for(polling, 1) == (None, {"id": "场次一"})
    assert (await web.post(f"{C}/poll", json={}, headers=auth)).json()["live"] is None  # 刚说过，它正在连
    monkeypatch.setattr(broker, "LIVE_AGAIN_SECONDS", 0.1)
    assert (await web.post(f"{C}/poll", json={}, headers=auth)).json()["live"] == {"id": "场次一"}  # 还没连上就再说一次
    ended = []
    monkeypatch.setattr(broker, "end_live", lambda assist_id, reason: ended.append((assist_id, reason)))
    await broker.end(made["id"], "完")
    assert ended == [(made["id"], "完")]


@pytest.mark.asyncio
async def test_what_live_control_did_is_a_change_on_record(web):
    first, auth = await connect(web, device="一")
    store.record(first["id"], "control", "把打印机设成默认", {"steps": 4}, "done", "设好了")
    assert (await web.post(f"{C}/poll", json={}, headers=auth)).json()["op"] is None  # 不会被当成要做的事取走
    assert "control" not in broker.KINDS
    await broker.end(first["id"], "完")
    again, _ = await connect(web, device="一")
    assert "动过：把打印机设成默认（做完了）" in facts(again["session_id"])


@pytest.mark.asyncio
async def test_she_is_told_whose_computer_it_is(web):
    made, _ = await connect(web)
    assert "客户甲" in facts(made["session_id"]) and "Windows 11" in facts(made["session_id"]) and "每次问对方：看文件夹和文件" in facts(made["session_id"])
    never = " ".join(place.assisted_place(context("别的")).facts)  # 还没连过的也要知道有这回事
    assert "没连着" in never and "start" in never and "问清楚" in never and "客户甲" not in never
    config.save_config(config.load_config().model_copy(update={"chat_start": "off"}))
    assert place.assisted_place(context("别的")) is None
    other = (await web.post(URL, json={"name": "乙", "operator": "丙"})).json()
    await join(web, other["code"], admin="否")
    assert "没有管理员权限" in facts(other["session_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("headers,name", [
    ({"host": "help.example.com", "x-forwarded-proto": "https"}, "Foxran-Assist@help.example.com.exe"),
    ({"host": "help.example.com"}, "Foxran-Assist@help.example.com.exe"),  # 反代没说是不是 https，也不会写成不加密
    ({"host": "192.168.1.5:2323"}, "Foxran-Assist@http+192.168.1.5+2323.exe"),
    ({"host": "127.0.0.1:2323", "x-forwarded-host": "help.example.com"}, "Foxran-Assist@help.example.com.exe"),
    ({"host": 'a"b/../c'}, "Foxran-Assist.exe"),
])
async def test_the_program_carries_the_address_in_its_name(web, monkeypatch, headers, name):
    fake_release(monkeypatch, b"MZ1")
    got = await web.get(f"{api.DOWNLOAD}/windows?host=evil.example", headers=headers)
    assert got.content.startswith(b"MZ") and unquote(got.headers["content-disposition"]).count(name) == 1
    assert "evil" not in got.headers["content-disposition"]


@pytest.mark.asyncio
async def test_nothing_to_fill_in_and_the_name_comes_with_the_computer(web, monkeypatch):
    titles = {}
    monkeypatch.setattr(api, "get_history_store", lambda: SimpleNamespace(get_session=lambda sid: {"title": titles.get(sid, api.UNTITLED), "user_id": "u"}))

    async def rename(sid, request, user_id):
        titles[sid] = request.title

    monkeypatch.setattr(api, "update_session", rename)
    made = (await web.post(URL, json={"minutes": 30, "origin": "https://help.example.com"})).json()
    assert made["name"] == "" and web.made[-1].title == api.UNTITLED
    assert (await web.post(f"{C}/look", json={"code": made["code"]})).json() == {"operator": "Foxran 助手", "minutes": 30}
    shown = (await web.get(f"{URL}/{made['id']}?origin=https://help.example.com")).json()  # 没连上之前一直看得到
    assert (shown["code"], shown["link"]) == (made["code"], made["link"])
    assert made["code"] not in str((await web.get(URL)).json()) and made["code"] not in str(api.debug_assists(True))
    await join(web, made["code"], device="一", computer="DESK\n\u202e-01")
    shown = (await web.get(f"{URL}/{made['id']}")).json()
    assert shown["name"] == "DESK -01" and "code" not in shown and "link" not in shown and titles == {made["session_id"]: "协助：DESK -01"}
    assert made["id"] not in store._codes and store.list_devices()[0]["name"] == "DESK -01"
    store.rename_device(store.list_devices()[0]["id"], "前台电脑")
    titles[""] = ""
    again = (await web.post(URL, json={})).json()
    titles[again["session_id"]] = "我起的名字"
    await join(web, again["code"], device="一", computer="DESK-01")
    assert store.get(again["id"])["name"] == "前台电脑" and titles[again["session_id"]] == "我起的名字"
    third = (await web.post(URL, json={})).json()
    await join(web, third["code"])
    assert store.get(third["id"])["name"] == "对方的电脑"


@pytest.mark.asyncio
async def test_the_start_page_only_runs_its_own_script(web):
    got = await web.get(f"{api.DOWNLOAD}/start")
    script = got.text.split("<script>")[1].split("</script>")[0]
    policy = got.headers["content-security-policy"]
    assert b"\r" not in got.content  # Windows 上检出来是 CRLF 也一样
    assert base64.b64encode(hashlib.sha256(script.encode()).digest()).decode() in policy and "default-src 'none'" in policy
    assert got.headers["referrer-policy"] == "no-referrer" and "http" not in got.text.replace("http-equiv", "")


def fake_release(monkeypatch, *replies, sha=b"MZ1"):
    """换掉下载。返回剩下没用到的回应。"""
    left = list(replies)

    async def download():
        reply = left.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(program, "_download", download)
    monkeypatch.setattr(program, "SHA256", hashlib.sha256(sha).hexdigest())
    return left


@pytest.mark.asyncio
async def test_only_the_pinned_program_is_handed_out(web, monkeypatch):
    url = f"{api.DOWNLOAD}/windows"
    left = fake_release(monkeypatch, httpx.ConnectError("断网"), b"MZ-tampered", b"MZ1")
    offline = await web.get(url)
    assert offline.status_code == 503 and "过一会儿再试" in offline.json()["detail"]
    assert (await web.get(url)).status_code == 503 and len(left) == 2  # 刚失败过，先不再往外连
    monkeypatch.setattr(program, "_failed", None)
    assert (await web.get(url)).status_code == 503 and not program.cached().exists()  # 被换过的不存也不发
    monkeypatch.setattr(program, "_failed", None)
    several = await asyncio.gather(*(web.get(url) for _ in range(3)))
    assert [got.content for got in several] == [b"MZ1"] * 3 and not left  # 只下了一次
    program.cached().write_bytes(b"MZ-changed")
    assert (left := fake_release(monkeypatch, b"MZ1")) and (await web.get(url)).content == b"MZ1" and not left  # 本地的坏了会重下


@pytest.mark.asyncio
async def test_strangers_behind_the_same_proxy_do_not_lock_everyone_out(web, monkeypatch):
    monkeypatch.setattr(web._transport, "client", ("127.0.0.1", 0))  # 代理没带真实地址，所有人都长这样
    for _ in range(30):
        assert (await web.post(f"{C}/look", json={"code": "AAAA-AAAA"})).status_code == 404
    await connect(web)


@pytest.mark.asyncio
async def test_things_are_handed_over_one_at_a_time(web):
    """前一件还等着对方点，后一件不交过去，也不开始计时。"""
    made, auth = await connect(web)
    assist = store.get(made["id"])
    both = [asyncio.create_task(broker.ask(assist, "query", {"name": name})) for name in ("system", "disks")]
    await asyncio.sleep(0.1)
    assert len(store.ops(made["id"])) == 1
    assert [(await answer(web, auth, state="done", text="x"))["args"]["name"] for _ in both] == ["system", "disks"]
    assert [done["state"] for done in await asyncio.gather(*both)] == ["done", "done"]
    waiting = [asyncio.create_task(broker.ask(assist, "query", {"name": "system"})) for _ in range(2)]
    await asyncio.sleep(0.1)
    await broker.end(made["id"], "完")
    first, second = await asyncio.gather(*waiting, return_exceptions=True)
    assert first["state"] == "cancelled" and isinstance(second, ValueError)


@pytest.mark.asyncio
async def test_the_same_computer_is_recognised_and_its_past_is_known(web):
    first, auth = await connect(web, device="随机编号一")
    doing = asyncio.create_task(broker.ask(store.get(first["id"]), "run", {"command": "Restart-Service Spooler", "timeout": 5}, title="重启打印服务", reason="卡住了"))
    await answer(web, auth, state="done", text="好了")
    await doing
    assert "以前" not in facts(first["session_id"])  # 第一次没有以前
    await broker.end(first["id"], "完")

    device = (await web.get(URL)).json()["devices"][0]
    assert device["name"] == "客户甲" and device["assists"] == 1 and "随机编号一" not in str(device)
    assert (await web.patch(f"{URL}/devices/{device['id']}", json={"name": "前台电脑"})).status_code == 200
    again, _ = await connect(web, device="随机编号一", device_id=device["id"])
    assert store.get(again["id"])["device_id"] == device["id"] and again["session_id"] != first["session_id"]
    assert store.list_devices()[0]["name"] == "前台电脑"  # 起过的名字不被下次协助的称呼盖掉
    assert "以前也协助过" in facts(again["session_id"]) and "重启打印服务（做完了）" in facts(again["session_id"])
    past = await do(action="history", session_ctx=context(again["session_id"]))
    assert "Restart-Service Spooler" in str(past.data) and "好了" in str(past.data)

    other, _ = await connect(web, device="随机编号二", device_id=device["id"])  # 选的是这台，连上来的是另一台
    assert store.get(other["id"])["device_id"] != device["id"] and "不是同一台" in store.get(other["id"])["info"]["notice"]
    assert "以前" not in facts(other["session_id"])
    unknown, _ = await connect(web)  # 没带编号
    assert store.get(unknown["id"])["device_id"] == "" and store.earlier(store.get(unknown["id"])) == []

    assert (await web.delete(f"{URL}/devices/{device['id']}")).status_code == 200
    left = (await web.get(URL)).json()
    assert {item["id"] for item in left["assists"]} == {other["id"], unknown["id"]} and len(left["devices"]) == 1
    assert (await web.post(URL, json={"name": "甲", "operator": "乙", "device_id": device["id"]})).status_code == 404


@pytest.mark.asyncio
async def test_records_outlive_the_chat_but_not_thirty_days(web, monkeypatch):
    made, _ = await connect(web, device="一")
    await broker.end(made["id"], "完")
    store.leave_session(made["session_id"])
    assert store.get(made["id"])["session_id"] == "" and store.for_session(made["session_id"]) is None and store.for_session("") is None
    never = (await web.post(URL, json={"name": "没来", "operator": "乙"})).json()
    now = time.time()
    monkeypatch.setattr(store.time, "time", lambda: now + store.CODE_SECONDS + 1)
    assert store.purge() == 0
    monkeypatch.setattr(store.time, "time", lambda: now + 2 * 86400)
    assert store.purge() == 1 and store.get(never["id"]) is None
    monkeypatch.setattr(store.time, "time", lambda: now + store.KEEP_SECONDS + 60)
    assert store.purge() == 1 and store.get(made["id"]) is None


# 宿主 4.36 和 4.38 建的库，表是这样的
OLD = """CREATE TABLE assists (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, operator TEXT NOT NULL, scope TEXT NOT NULL, minutes INTEGER NOT NULL, session_id TEXT NOT NULL,
  state TEXT NOT NULL, created_at REAL NOT NULL, code_hash TEXT, code_expires REAL NOT NULL, token_hash TEXT, info TEXT NOT NULL DEFAULT '{}',
  connected_at REAL, ends_at REAL, ended_at REAL, end_reason TEXT NOT NULL DEFAULT '');
INSERT INTO assists(id,name,operator,scope,minutes,session_id,state,created_at,code_expires) VALUES ('a','甲','乙','view',10,'s','ended',1,1);"""


@pytest.mark.asyncio
@pytest.mark.parametrize("newer", ["", "ALTER TABLE assists ADD COLUMN device_id TEXT NOT NULL DEFAULT ''; ALTER TABLE assists ADD COLUMN auto TEXT NOT NULL DEFAULT '[]';"])
async def test_records_from_the_built_in_version_still_open(web, newer):
    db = sqlite3.connect(paths.DATA_DIR / "remote_assist.db")
    db.executescript(OLD + newer)
    db.close()
    old = store.get("a")
    assert old["name"] == "甲" and old["device_id"] == "" and "scope" not in old and "auto" not in old
    await connect(web)  # 老库里照样能新建
    assert len((await web.get(URL)).json()["assists"]) == 2


# ---- 设置 ----

@pytest.mark.asyncio
async def test_settings_are_checked_and_used(web, monkeypatch):
    from app.config import web_api_config

    url = "/api/v1/plugins/remote_assist/config"
    monkeypatch.setattr(web_api_config, "get_public_base_url", lambda: "http://127.0.0.1:2323")
    fresh = (await web.get(url)).json()
    assert fresh["config"] == fresh["defaults"] and "别的电脑打不开" in fresh["site_problem"]
    for bad in ({"site_url": "http://help.example.com"}, {"site_url": "help.example.com"}, {"site_url": "https://a.example.com/x"}, {"site_url": "https://a:b"},
                {"minutes": 5}, {"minutes": "久"}, {"operator": "长" * 31}, {"别的": 1}):
        assert (await web.post(url, json={"config": {**fresh["defaults"], **bad}})).status_code == 400
    good = (await web.post(url, json={"config": {"site_url": " https://help.example.com/ ", "operator": "客服", "minutes": 30}})).json()
    assert good["site"] == "https://help.example.com" and good["site_problem"] == ""
    assert "# 对方打开的网址" in (paths.CONFIG_DIR / config.FILE).read_text(encoding="utf-8")  # 注释还在
    made = (await web.post(URL, json={"name": "甲", "operator": "乙", "origin": "http://localhost:5311"})).json()
    assert "https://help.example.com" in made["invite"] and "localhost" not in made["invite"]
    config.save_config(config.RemoteAssistConfig(site_url="http://192.168.1.5:2323"))
    assert config.site() == ("http://192.168.1.5:2323", "")  # 局域网可以不加密


# ---- 在聊天里发起 ----

class Sent(list):
    async def send_message(self, segments, message_id=None):
        if self.broken:
            raise RuntimeError("没有可回复的消息")
        self.append(segments.plain_text())
        return True

    broken = False


def chat_session(session_id, scope, who, **values):
    from app.conversation.log import ConversationLog
    from app.inbound.events import ConversationRef

    where = ConversationRef("onebot", scope, who)
    core = SimpleNamespace(session_id=session_id, platform="onebot", conversation=where, sender=Sent(), log=ConversationLog(session_id, "onebot"))
    return context(session_id, "onebot", conversation=where, core=core, **values)


@pytest.fixture
def chats(web, monkeypatch):
    """群 100，超管 42，和他有私聊；7 是群友。设置里打开了搬到私聊。"""
    from app.projects import access
    from app.tasks.core import wake

    config.save_config(config.RemoteAssistConfig(site_url="https://help.example.com", to_private=True))
    monkeypatch.setattr(access, "_is_admin", lambda _ctx, _platform, uid: str(uid) == "42")
    group = chat_session("onebot:1:group:100", "group", "100", session_notes={"current_user_id": "42", "current_user_name": "老王"})
    private = chat_session("onebot:1:user:42", "private", "42", session_notes={"current_user_id": "42", "current_user_name": "老王"})
    asked = []

    def find(platform, user_id):
        asked.append(user_id)
        return (platform, user_id, private.session_id) if user_id == "42" else None

    async def revive(session_id, **_):
        return private

    async def same(segments):
        return segments

    from app.media import pipeline
    monkeypatch.setattr(pipeline, "proxy_local_media_urls", same)
    monkeypatch.setattr(chat, "_private_session_of", find)
    monkeypatch.setattr(wake, "revive_session", revive)
    for item in (group, private):
        append = item.core.log.append
        monkeypatch.setattr(item.core.log, "append", lambda message, append=append: append(message, persist=False))
    return SimpleNamespace(group=group, private=private, asked=asked)


def code_in(text):
    return text.split("配对码：")[1][:14]


@pytest.mark.asyncio
async def test_starting_in_a_group_never_shows_the_code_there(web, chats):
    done = await do(action="start", computer="王先生的电脑", session_ctx=chats.group)
    assert done.success and "配对码：" not in done.data and "私聊里说" in done.data
    intro, told = chats.private.core.sender
    code = code_in(told)
    assert "https://help.example.com/api/remote-assist/download/start#" in told and "王先生的电脑" in intro
    assert chats.group.core.sender == [] and len(chats.group.core.log.messages) == 0
    assert code not in done.data and code.replace("-", "") not in done.data
    assert code not in str([message.content for message in chats.private.core.log.messages])  # 只发出去，不留在记录里
    # 电脑主人是另一个人：拿着转来的码连上，之后在他和她的私聊里接着做
    assert (await web.post(f"{C}/look", json={"code": code})).json()["operator"] == "Foxran 助手"
    auth = await join(web, code)
    looked, _ = await asyncio.gather(do(action="query", name="system", session_ctx=chats.private), answer(web, auth, state="done", text="Windows 11"))
    assert looked.data == "Windows 11"
    assert not (await do(action="start", computer="另一台", session_ctx=chats.group)).success  # 连着时不能顶掉
    assert (await do(action="end", session_ctx=chats.private)).success
    assert (await web.post(f"{C}/poll", json={}, headers=auth)).status_code == 410


@pytest.mark.asyncio
async def test_the_code_goes_to_the_admin_not_to_whoever_is_talking(web, chats):
    asked = SimpleNamespace(internal_id="m1", role="user", user_id="42")
    chats.group.session_notes.update(current_user_id="7", current_user_name="群友", current_task_message_ids=["m1"])
    chats.group.history.append(asked)
    assert (await do(action="start", computer="甲", session_ctx=chats.group)).success
    assert chats.asked == ["42"] and len(chats.private.core.sender) == 2
    chats.group.history.clear()  # 群友自己要的：不行
    assert not (await do(action="start", computer="甲", session_ctx=chats.group)).success
    assert len(chats.private.core.sender) == 2


@pytest.mark.asyncio
async def test_without_a_private_chat_nothing_is_made(web, chats, monkeypatch):
    chats.private.core.sender.broken = True
    failed = await do(action="start", computer="甲", session_ctx=chats.group)
    assert not failed.success and "先私聊你" in failed.error
    monkeypatch.setattr(chat, "_private_session_of", lambda *_: None)
    nobody = await do(action="start", computer="甲", session_ctx=chats.group)
    assert not nobody.success and "先私聊你" in nobody.error
    monkeypatch.setattr(chat, "_private_session_of", lambda *_: ("onebot", "43", "x"))  # 拉起来的不是他本人的私聊
    assert not (await do(action="start", computer="甲", session_ctx=chats.group)).success
    assert store.list_assists() == [] and chats.group.core.sender == [] and list(chats.private.core.sender) == []


@pytest.mark.asyncio
async def test_starting_in_private_or_on_the_web(web, chats, monkeypatch):
    from app.config import web_api_config

    done = await do(action="start", computer="甲", minutes=30, operator="客服", session_ctx=chats.private)
    first = code_in(chats.private.core.sender[1])
    assert done.success and first not in done.data and chats.asked == []
    assert (await web.post(f"{C}/look", json={"code": first})).json() == {"operator": "客服", "minutes": 30}
    assert (await do(action="start", computer="甲", session_ctx=chats.private)).success  # 重新发起，前一个码作废
    assert (await web.post(f"{C}/look", json={"code": first})).status_code == 404
    on_web = await do(action="start", computer="乙", operator="客服", session_ctx=context("网页会话"))
    assert on_web.success and (await web.post(f"{C}/look", json={"code": code_in(on_web.data)})).status_code == 200
    config.save_config(config.RemoteAssistConfig())
    monkeypatch.setattr(web_api_config, "get_public_base_url", lambda: "http://127.0.0.1:2323")
    unset = await do(action="start", computer="丙", operator="客服", session_ctx=context("网页会话二"))
    assert not unset.success and "设置 → 远程协助" in unset.error


def test_the_private_chat_must_really_be_the_admins(monkeypatch, tmp_path):
    """群里和私聊是两个账号时：要确认过是同一个人，那个账号自己也得是超管。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.adapters.control.policy import platform_policy
    from app.conversation import store as history
    from app.memory.memory_manager import Base, IdentityStore, PersonIdentity, PersonMerge

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    monkeypatch.setattr("app.memory.memory_manager.memory_manager", SimpleNamespace(db_session=db))
    chats = history.HistoryStore(tmp_path / "history.db", 50)
    chats.create_session("qqbot:1:c2c:open-1", "open-1")
    chats.create_session("onebot:1:user:42", "42")
    monkeypatch.setattr(history, "get_history_store", lambda: chats)
    admins = {"open-1"}
    monkeypatch.setattr(platform_policy, "is_admin", lambda _platform, _bot, uid, *_: uid in admins)

    assert chat._private_session_of("onebot", "42") == ("onebot", "42", "onebot:1:user:42")  # 同一个账号就有私聊
    assert chat._private_session_of("qqbot", "member-1") is None  # 不认识
    person = IdentityStore(db).resolve("qqbot", "member-1", "老王")
    db.query(PersonIdentity).filter_by(external_user_id="open-1").delete()
    IdentityStore(db).resolve("qqbot", "open-1", "老王")
    assert chat._private_session_of("qqbot", "member-1") is None  # 只是同名
    db.query(PersonIdentity).filter_by(external_user_id="open-1").update({"person_id": person})
    db.commit()
    assert chat._private_session_of("qqbot", "member-1") == ("qqbot", "open-1", "qqbot:1:c2c:open-1")
    admins.clear()
    assert chat._private_session_of("qqbot", "member-1") is None  # 那个账号不是超管
    admins.add("open-1")
    db.add(PersonMerge(from_person_id="x", into_person_id=person, private_pending='[["qqbot", "open-1"]]'))
    db.commit()
    assert chat._private_session_of("qqbot", "member-1") is None  # 自动合并的，本人还没确认


@pytest.mark.asyncio
async def test_the_code_really_goes_out_through_the_platform(web, chats, monkeypatch):
    """接上宿主真正的发送器：两条都发到私聊，没有发送通道就算没发出去。"""
    from app.outbound import OutboundMessage
    from app.outbound.ports import outbound_ports
    from app.outbound.sender import ConversationSender

    out = []

    class Port:
        def encode(self, session, segments):
            return OutboundMessage(text=segments.plain_text(), payload=None)

        async def deliver(self, session, conversation, message, message_id):
            out.append((conversation.scope, conversation.id, message.text))

    before = outbound_ports.get("onebot")
    chats.private.core.sender = ConversationSender(chats.private.core)
    outbound_ports.unregister_package("tests")
    if before is None:
        assert not (await do(action="start", computer="甲", session_ctx=chats.group)).success and store.list_assists() == []
    outbound_ports.register("onebot", Port(), owner="tests")
    try:
        assert (await do(action="start", computer="甲", session_ctx=chats.group)).success
    finally:
        outbound_ports.unregister_package("tests")
        if before is not None:
            outbound_ports.register("onebot", before, owner="app.adapters.onebot_v11")
    assert [item[:2] for item in out] == [("private", "42")] * 2 and "配对码：" in out[1][2]


# ---- 启用、停用 ----

@pytest.mark.asyncio
async def test_disabling_takes_everything_back_and_enabling_picks_up_again(web, plugin):
    from app.api import debug_tokens
    from app.api.public_paths import is_registered_public_get, is_registered_webhook
    from app.projects import environments
    from app.runtime import session_resources

    def state():
        return (is_registered_webhook(f"{C}/poll"), is_registered_public_get(f"{api.DOWNLOAD}/windows"),
                debug_tokens.required_scope("POST", f"{api.DEBUG}/a/ops") == "exec", bool(environments._registered_places(context(made["session_id"]))),
                plugin.OWNER in session_resources._release_hooks, plugin._sweeping is not None)

    made, auth = await connect(web)
    assert not any(state())
    await plugin.enable()
    assert all(state())
    assert not is_registered_webhook(URL) and not is_registered_webhook(f"{C}/x/y")
    waiting = asyncio.create_task(broker.ask(store.get(made["id"]), "query", {"name": "system"}))
    await asyncio.sleep(0.05)
    await plugin.disable()
    assert not any(state())
    assert (await asyncio.wait_for(waiting, 1))["state"] == "cancelled"
    await plugin.enable()
    try:
        done = asyncio.create_task(broker.ask(store.get(made["id"]), "query", {"name": "disks"}))
        assert (await answer(web, auth, state="done", text="C 盘"))["args"] == {"name": "disks"}  # 原来的令牌接着用，停用前那件不再做
        assert (await done)["text"] == "C 盘"
    finally:
        await plugin.disable()


@pytest.mark.asyncio
async def test_deleting_the_chat_disconnects_but_clearing_it_does_not(web, plugin, monkeypatch):
    from app.conversation import store as history

    made, auth = await connect(web)
    there = {made["session_id"]: {}}
    monkeypatch.setattr(history, "get_history_store", lambda: SimpleNamespace(get_session=there.get))
    await plugin._session_released(made["session_id"])  # 只是清空聊天
    assert store.get(made["id"])["state"] == "connected"
    there.clear()
    await plugin._session_released(made["session_id"])
    kept = store.get(made["id"])
    assert kept["state"] == "ended" and kept["session_id"] == ""
    assert (await web.post(f"{C}/poll", json={}, headers=auth)).status_code == 410
