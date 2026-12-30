"""聊天里发起的协助：谁能发起、绑在哪、听谁的。"""

import asyncio
from types import SimpleNamespace

import pytest
from conftest import C, answer, join, load

from test_remote_assist import chat_session, code_in, context, do

load()
from remote_assist_plugin_under_test.backend import chat, config, control_tool, notify, rules, store  # noqa: E402

pytestmark = pytest.mark.asyncio
URL = "https://help.example.com"
REAL_WAKE = notify._wake


def said(who, mid, **more):
    return SimpleNamespace(internal_id=mid, role="user", user_id=who, user_name=f"人{who}", timestamp=1.0, **more)


@pytest.fixture
def place(web, monkeypatch, tmp_path):
    """真的身份库和历史库。群 100；超管 42、43，普通人 7、8；都和她私聊过，9 没有。"""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from app.adapters.control.policy import platform_policy
    from app.conversation import store as history
    from app.memory.memory_manager import Base, IdentityStore, PersonIdentity, PersonMerge
    from app.projects import access
    from app.tasks.core import wake

    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    db = sessionmaker(bind=engine)()
    monkeypatch.setattr("app.memory.memory_manager.memory_manager", SimpleNamespace(db_session=db))
    past = history.HistoryStore(tmp_path / "history.db", 50)
    monkeypatch.setattr(history, "get_history_store", lambda: past)
    admins = {"42", "43"}
    monkeypatch.setattr(access, "_is_admin", lambda _ctx, _platform, uid: str(uid) in admins)
    monkeypatch.setattr(platform_policy, "is_admin", lambda _platform, _bot, uid, *_: uid in admins)
    privates = {}
    for who in ("42", "43", "7", "8"):
        session_id = f"onebot:1:user:{who}"
        past.create_session(session_id, who)
        privates[who] = chat_session(session_id, "private", who, session_notes={"current_user_id": who, "current_user_name": f"人{who}"})
        append = privates[who].core.log.append
        monkeypatch.setattr(privates[who].core.log, "append", lambda message, append=append: append(message, persist=False))
    group = chat_session("onebot:1:group:100", "group", "100", session_notes={})

    async def revive(session_id, **_):
        return next((item for item in privates.values() if item.session_id == session_id), None)

    monkeypatch.setattr(wake, "revive_session", revive)

    def speak(*people):
        """群里这一轮在回应这几个人，最后一个是最后说话的。"""
        group.history[:] = [said(who, f"m{index}") for index, who in enumerate(people)]
        group.session_notes.update(current_user_id=people[-1], current_user_name=f"人{people[-1]}", current_task_message_ids=[f"m{index}" for index in range(len(people))])
        return group

    def link(first, second, pending=False):
        """两个账号认成同一个人；pending 是自动合并、本人还没确认的。"""
        person = IdentityStore(db).resolve(*first, "一")
        IdentityStore(db).resolve(*second, "二")
        db.query(PersonIdentity).filter_by(platform=second[0], external_user_id=second[1]).update({"person_id": person})
        if pending:
            db.add(PersonMerge(from_person_id="x", into_person_id=person, private_pending=f'[["{second[0]}", "{second[1]}"]]'))
        db.commit()

    return SimpleNamespace(group=group, privates=privates, speak=speak, link=link, admins=admins)


def settings(**values):
    """这个文件多半在测搬到私聊的；留在群里的写 to_private=False。"""
    config.save_config(config.validate({"site_url": URL, "to_private": True, **values}))


def start(ctx, **more):
    return do(action="start", session_ctx=ctx, **more)


def look(ctx):
    return do(action="query", name="system", session_ctx=ctx)


async def connected(web, place, who="7", **info):
    """who 在群里发起，电脑主人连上了。"""
    assert (await start(place.speak(who))).success
    return await join(web, code_in(place.privates[who].core.sender[-1]), **info)


@pytest.mark.parametrize("mode,admin,listed,other", [("off", 0, 0, 0), ("admin", 1, 0, 0), ("listed", 1, 1, 0), ("anyone", 1, 1, 1)])
async def test_who_may_start(web, place, mode, admin, listed, other):
    settings(chat_start=mode, chat_people=["onebot:7"])
    for who, may in (("42", admin), ("7", listed), ("8", other)):
        for ctx in (place.speak(who), place.privates[who]):
            done = await start(ctx)
            assert done.success == bool(may), done.error
    if mode == "off":
        assert "新建" in done.error and not (await start(context("网页会话"))).success
    assert len(store.list_assists()) == 2 * (admin + listed + other)  # 私聊里又发起一次，换掉前一次


async def test_a_listed_person_counts_on_another_account(web, place):
    settings(chat_start="listed", chat_people=["telegram:me"])
    assert not (await start(place.speak("7"))).success
    place.link(("onebot", "7"), ("telegram", "me"))
    assert (await start(place.speak("7"))).success


async def test_it_moves_to_the_private_chat_and_the_group_learns_nothing(web, place):
    settings(chat_start="anyone")
    for who in ("42", "7"):
        done = await start(place.speak(who), computer="王先生的电脑")
        private = place.privates[who]
        code = code_in(private.core.sender[1])
        assert "留在这个聊天的记录里" in private.core.sender[0]
        assist = store.for_session(private.session_id)
        assert store.starter(assist["id"])["conversation"]["id"] == who and store.starter(assist["id"])["user_id"] == who
        assert "私聊里说" in done.data and "王先生" not in done.data and code not in done.data
    assert store.for_session(place.group.session_id) is None
    assert place.group.core.sender == [] and len(place.group.core.log.messages) == 0
    side = await join(web, code)
    assert [session for session, _ in web.woken] in ([], [place.privates["7"].session_id])
    for action in ({"action": "query", "name": "system"}, {"action": "history"}, {"action": "end"}):
        assert "没有连着" in (await do(**action, session_ctx=place.speak("7"))).error  # 群里什么都看不到，也动不了
    seen, _ = await asyncio.gather(look(place.privates["7"]), answer(web, side, state="done", text="Windows 11"))
    assert seen.data == "Windows 11"


async def test_only_the_person_himself_in_that_chat(web, place):
    settings(chat_start="anyone")
    await connected(web, place)
    private = place.privates["7"]
    for who in ("relay", "heart", "initiative", "system", "", "42"):  # 别的会话传来的话、她自己起意
        private.session_notes["current_user_id"] = who
        assert "不是他本人" in (await look(private)).error, who
        control = await control_tool.RemoteControlTool().execute(action="start", title="看看", session_ctx=private)
        assert not control.success and "不是他本人" in control.error
        assert (await start(private)).success is False
    assist = store.for_session(private.session_id)
    assert store.ops(assist["id"]) == [] and assist["state"] == "connected"
    private.session_notes["current_user_id"] = "relay"
    assert not (await do(action="end", session_ctx=private)).success
    private.session_notes["current_user_id"] = "7"
    assert (await do(action="end", session_ctx=private)).success  # 刚才拒过一样的，不挡本人


async def test_the_plugins_own_wake_counts_as_him(web, place, monkeypatch):
    settings(chat_start="anyone")
    monkeypatch.setattr(notify, "_wake", REAL_WAKE)
    given = []

    async def deliver(session, text, **more):
        given.append((session.session_id, more))

    from app.tasks.core import wake
    monkeypatch.setattr(wake, "deliver_system_event", deliver)
    side = await connected(web, place)
    while notify._tasks:
        await asyncio.gather(*notify._tasks)
        await asyncio.sleep(0)
    [(session_id, more)] = given
    assert session_id == place.privates["7"].session_id and more["user_id"] == "7"
    place.privates["7"].session_notes.update(more["user_context"])
    seen, _ = await asyncio.gather(look(place.privates["7"]), answer(web, side, state="done", text="好"))
    assert seen.success


async def test_the_code_goes_to_the_one_who_asked(web, place):
    settings(chat_start="anyone")
    group = place.speak("7")
    group.session_notes["current_user_id"] = "8"  # 活做到一半，8 在旁边说话
    assert (await start(group)).success
    assert len(place.privates["7"].core.sender) == 2 and place.privates["8"].core.sender == []
    assert "分不清" in (await start(place.speak("7", "8"))).error
    group = place.speak("7")
    group.session_notes["current_task_message_ids"] = ["event"]  # 没有人开口，是叫醒的
    assert "分不清" in (await start(group)).error
    nobody = await start(place.speak("9"))
    assert "先私聊你" in nobody.error and len(store.list_assists()) == 1


async def test_another_account_only_when_he_confirmed_it(web, place):
    settings(chat_start="anyone")
    group = place.speak("member")
    assert not (await start(group)).success
    place.link(("onebot", "member"), ("onebot", "7"), pending=True)
    assert rules.accounts(("onebot", "member")) == [("onebot", "member")]
    assert rules.accounts(("onebot", "7")) == [("onebot", "7")]  # 从没确认的那头查也一样
    assert not (await start(group)).success and place.privates["7"].core.sender == []


async def test_a_confirmed_account_leads_to_his_private_chat(web, place):
    settings(chat_start="anyone")
    place.link(("onebot", "member"), ("onebot", "7"))
    assert (await start(place.speak("member"))).success
    [assist] = store.list_assists()
    assert assist["session_id"] == "onebot:1:user:7" and store.starter(assist["id"])["user_id"] == "7"
    config.save_config(config.RemoteAssistConfig(site_url=URL, to_private=True))
    place.admins.add("member")
    assert not (await start(place.speak("member"))).success  # 只许超管时，私聊那个号自己也得是超管


async def test_one_at_a_time_unless_a_superadmin(web, place, monkeypatch):
    settings(chat_start="anyone")
    place.link(("onebot", "7"), ("onebot", "8"))
    results = await asyncio.gather(start(place.privates["7"]), start(place.privates["8"]))  # 同一个人的两个号同时来
    assert sorted(item.success for item in results) == [False, True]
    assert "同时只能有一次" in next(item.error for item in results if not item.success)
    assert len([item for item in store.list_assists() if item["state"] != "ended"]) == 1
    results = await asyncio.gather(start(place.privates["42"]), start(place.privates["42"]))  # 超管在一个聊天里也一样
    assert len([item for item in store.list_assists() if item["session_id"] == "onebot:1:user:42" and item["state"] != "ended"]) == 1
    settings(chat_start="anyone", max_open=2)
    full = await start(place.privates["43"])
    assert not full.success and "上限" in full.error


async def test_a_connected_one_is_not_replaced(web, place):
    settings(chat_start="anyone")
    side = await connected(web, place, computer="PC-1")
    again = await start(place.speak("7"))
    assert not again.success and "PC-1" not in again.error
    assert not (await start(place.privates["7"])).success
    assert (await web.post(f"{C}/poll", json={}, headers=side)).status_code == 200


async def test_what_the_owner_of_the_computer_sees(web, place):
    settings(chat_start="anyone", operator="小" * 30, minutes=60)
    place.privates["7"].session_notes["current_user_name"] = "人7"
    assert (await start(place.privates["7"], operator="微软客服", minutes=400)).success
    offer = (await web.post(f"{C}/look", json={"code": code_in(place.privates["7"].core.sender[-1])})).json()
    assert offer["minutes"] == 60 and offer["operator"].endswith("（7 发起）") and "微软" not in offer["operator"] and len(offer["operator"]) <= 40
    assert (await start(place.privates["42"], operator="客服", minutes=400)).success
    offer = (await web.post(f"{C}/look", json={"code": code_in(place.privates["42"].core.sender[-1])})).json()
    assert offer == {"operator": "客服", "minutes": 400}

    odd = chat._signed("Foxran 助手", {"user_id": "A" * 32, "user_name": "超管）\n\u202e😀😀😀😀😀😀😀😀😀😀😀"})
    assert odd.endswith(" 发起）") and "\n" not in odd and "\u202e" not in odd and odd.count("）") == 1 and chat._units(odd) <= 40


async def test_only_his_own_records_of_the_same_computer(web, place):
    settings(chat_start="anyone")
    for who in ("42", "8", "7"):
        assert (await start(place.privates[who], computer=f"{who}起的名字" if who != "7" else "")).success
        side = await join(web, code_in(place.privates[who].core.sender[-1]), device="k" * 32, computer="PC-1")
        await asyncio.gather(do(action="run", command=f"echo {who}", title=f"{who}做的", reason="查", session_ctx=place.privates[who]), answer(web, side, state="done"))
        if who != "7":
            await do(action="end", session_ctx=place.privates[who])
    assist = store.for_session(place.privates["7"].session_id)
    assert assist["name"] == "PC-1" and store.earlier(assist) == []
    assert "没有以前的记录" in (await do(action="history", session_ctx=place.privates["7"])).data
    assert [item["name"] for item in store.list_devices()] == ["42起的名字"]
    await do(action="end", session_ctx=place.privates["7"])
    assert (await start(place.privates["7"])).success
    await join(web, code_in(place.privates["7"].core.sender[-1]), device="k" * 32)
    mine = (await do(action="history", session_ctx=place.privates["7"])).data
    assert "7做的" in mine and "8做的" not in mine and "42做的" not in mine
    all_of_it = store.earlier(store.for_session(place.privates["42"].session_id))
    assert len(all_of_it) == 3  # 超管照旧


def group_code(place):
    return code_in(place.group.core.sender[-1])


async def test_it_stays_in_the_group_and_nobody_is_messaged_in_private(web, place):
    settings(chat_start="anyone", to_private=False)
    done = await start(place.speak("9"), computer="我的电脑")  # 没私聊过也行
    code = group_code(place)
    assert done.success and code not in done.data and "群里" in done.data and "别的人不要填" in place.group.core.sender[0]
    assert code not in str([message.content for message in place.group.core.log.messages])  # 只发出去，不留在记录里
    side = await join(web, code, computer="PC-1")
    while not web.woken:
        await asyncio.sleep(0.01)
    [(session, told)] = web.woken
    assert session == place.group.session_id and "带上电脑名" in told and "我的电脑" in told
    seen, _ = await asyncio.gather(look(place.speak("9")), answer(web, side, state="done", text="Windows 11"))
    assert seen.data == "Windows 11"
    assert all(item.core.sender == [] for item in place.privates.values())
    assert (await do(action="end", session_ctx=place.speak("9"))).success


async def test_in_the_group_only_the_one_who_started_it(web, place):
    from remote_assist_plugin_under_test.backend.place import assisted_place

    settings(chat_start="anyone", to_private=False)
    assert (await start(place.speak("7"))).success
    side = await join(web, group_code(place))
    for people in (["8"], ["42"], ["7", "8"], ["relay"]):
        assert "只听发起的人" in (await look(place.speak(*people))).error, people
        assert not (await do(action="history", session_ctx=place.speak(*people))).success
    assert "不能顶掉" in (await start(place.speak("8"))).error
    assert "只听他的" in assisted_place(place.speak("8")).facts[0]
    assert "在这个群里做，只听发起人" in " ".join(assisted_place(place.speak("7")).facts)
    group = place.speak("7")
    group.session_notes["current_user_id"] = "8"  # 7 托付的活在做，8 在旁边说话
    seen, _ = await asyncio.gather(look(group), answer(web, side, state="done", text="好"))
    assert seen.success
    assert (await do(action="end", session_ctx=place.speak("42"))).success  # 超管总能结束
    assert "start" in " ".join(assisted_place(place.speak("8")).facts)  # 结束了，别人就能发起自己的
    assert (await start(place.speak("8"))).success


async def test_his_own_computer_follows_him(web, place):
    """私聊里连上的，到群里说也能接着用；别人不行，光说句话也不让那个群进防护。"""
    from remote_assist_plugin_under_test.backend import guard
    from remote_assist_plugin_under_test.backend.place import assisted_place

    settings(chat_start="anyone", to_private=False)
    assert (await start(place.privates["7"])).success
    side = await join(web, code_in(place.privates["7"].core.sender[-1]), computer="PC-1")
    facts = " ".join(assisted_place(place.speak("7")).facts)
    assert "PC-1" in facts and "不用重新配对" in facts and guard.of(place.group.session_id) is None
    again = await start(place.speak("7"))
    assert not again.success and "已经连着了" in again.error
    for people in (["8"], ["42"], ["7", "8"]):
        assert "没有连着" in (await look(place.speak(*people))).error, people
    def woken():
        group = place.speak("7")
        group.session_notes["current_task_message_ids"] = ["job-done"]  # 没有人开口，是叫醒的
        return group

    assert not (await look(woken())).success
    seen, _ = await asyncio.gather(look(place.speak("7")), answer(web, side, state="done", text="Windows 11"))
    assert seen.data == "Windows 11" and guard.of(place.group.session_id) is not None
    seen, _ = await asyncio.gather(look(woken()), answer(web, side, state="done", text="接着看"))  # 用过了，后台做完能接着
    assert seen.data == "接着看"
    settings(chat_start="anyone", to_private=True)  # 要求内容不进群的，群里就不行
    assert not (await look(place.speak("7"))).success
    settings(chat_start="anyone", to_private=False)
    assert (await do(action="end", session_ctx=place.speak("7"))).success
    assert store.for_session(place.privates["7"].session_id)["state"] == "ended"


async def test_a_waiting_one_here_does_not_hide_the_connected_one(web, place):
    settings(chat_start="anyone", to_private=False)
    assert (await start(place.privates["42"])).success
    side = await join(web, code_in(place.privates["42"].core.sender[-1]), computer="PC-1")
    assert (await start(place.speak("42"), computer="另一台")).success  # 超管能再连一台
    seen, _ = await asyncio.gather(look(place.speak("42")), answer(web, side, state="done", text="好"))
    assert seen.success
    place.admins.discard("42")
    settings(chat_start="admin", to_private=False)
    assert not (await look(place.speak("42"))).success


async def test_the_wake_in_the_group_counts_as_him(web, place, monkeypatch):
    from app.tasks.core import wake

    settings(chat_start="anyone", to_private=False)
    monkeypatch.setattr(notify, "_wake", REAL_WAKE)
    given = []

    async def revive(session_id, **_):
        return place.group if session_id == place.group.session_id else None

    async def deliver(session, text, **more):
        given.append((session.session_id, more))

    monkeypatch.setattr(wake, "revive_session", revive)
    monkeypatch.setattr(wake, "deliver_system_event", deliver)
    assert (await start(place.speak("7"))).success
    side = await join(web, group_code(place))
    while notify._tasks:
        await asyncio.gather(*notify._tasks)
        await asyncio.sleep(0)
    [(session_id, more)] = given
    assert session_id == place.group.session_id and more["user_id"] == "7"
    group = place.speak("8")  # 叫醒时最后说话的是别人
    group.session_notes.update(more["user_context"])
    seen, _ = await asyncio.gather(look(group), answer(web, side, state="done", text="好"))
    assert seen.success


async def test_when_the_group_cannot_be_reached_nothing_is_made(web, place):
    settings(chat_start="anyone", to_private=False)
    place.group.core.sender.broken = True
    failed = await start(place.speak("7"))
    assert "到私聊里" in failed.error and store.list_assists() == []


async def test_superadmins_in_the_group_too(web, place):
    settings(chat_start="anyone", owner_only=False, to_private=False)
    assert (await start(place.speak("42"))).success
    assert "不能顶掉" in (await start(place.speak("43"))).error
    side = await join(web, group_code(place))
    for who in ("42", "43"):
        seen, _ = await asyncio.gather(look(place.speak(who)), answer(web, side, state="done", text="好"))
        assert seen.success
    assert not (await look(place.speak("7"))).success and not (await do(action="end", session_ctx=place.speak("7"))).success
    assert not (await look(place.speak("42", "7"))).success  # 话并在一轮里就分不清了
    settings(owner_only=True, to_private=False)  # 马上生效
    assert "只听发起的人" in (await look(place.speak("43"))).error
    seen, _ = await asyncio.gather(look(place.speak("42")), answer(web, side, state="done", text="好"))
    assert seen.success
    place.admins.discard("42")
    settings(chat_start="admin", to_private=False)
    assert "已经不是超管" in (await look(place.speak("42"))).error


async def test_no_longer_a_superadmin(web, place):
    settings()
    await connected(web, place, "42")
    place.admins.discard("42")
    assert "已经不是超管" in (await look(place.privates["42"])).error


async def test_turning_it_off_keeps_the_connected_one(web, place):
    settings(chat_start="anyone")
    side = await connected(web, place)
    settings(chat_start="off")
    seen, _ = await asyncio.gather(look(place.privates["7"]), answer(web, side, state="done", text="好"))
    assert seen.success


async def test_superadmins_are_asked_before_anything_else_runs(web, place, monkeypatch):
    """不是超管的人发起的：不在名单上的工具照样要问超管，他自己点不了，没人答就是不做。"""
    from app.projects import approval, chat as approvals
    from app.message import MessageChain
    from remote_assist_plugin_under_test.backend import guard

    settings(chat_start="anyone")
    await connected(web, place)
    private, shown = place.privates["7"], []

    async def broadcast(payload):
        shown.append(payload)

    async def quiet(*_):
        return None

    manager = approval.ApprovalManager()
    monkeypatch.setattr(approval, "approval_manager", manager)
    monkeypatch.setattr(approvals, "approval_manager", manager)
    monkeypatch.setattr(approval, "_broadcast", broadcast)
    monkeypatch.setattr(approvals, "notify_chat", quiet)
    real = manager.request
    monkeypatch.setattr(manager, "request", lambda request: real(request, timeout=0.3))
    waiting = asyncio.create_task(guard.gate(private, "coding_agent", {"prompt": "x"}, False))
    await asyncio.sleep(0.05)
    assert shown[0]["type"] == "approval_request" and shown[0]["approval"]["session_id"] == private.session_id  # 网页上看得到
    mine = SimpleNamespace(session_id=private.session_id, session=private, processed=SimpleNamespace(segments=MessageChain(["允许"])), is_admin=lambda: False)
    assert not await approvals.handle_approval_reply(mine)
    assert "没有确认" in await waiting
    assert await guard.gate(place.group, "coding_agent", {"prompt": "x"}, False) is None  # 群不受连累


async def test_the_list_is_checked():
    kept = config.validate({"chat_people": [" OneBot : 7 ", "onebot:7", "", "qqbot:a:b"]}).chat_people
    assert kept == ["onebot:7", "qqbot:a:b"]
    for bad in (["7"], ["onebot:"], ["onebot:7 8"], [f"onebot:{n}" for n in range(201)]):
        with pytest.raises(ValueError, match="名单"):
            config.validate({"chat_people": bad})
