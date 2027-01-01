"""对方自己断开以后又连回来。"""

import time

import pytest

from conftest import C, connect, load, told

load()
from remote_assist_plugin_under_test.backend import broker, store  # noqa: E402

URL = "/api/v1/remote-assist"


def set_row(assist_id, **values):
    with store._connect() as db:
        db.execute(f"UPDATE assists SET {','.join(f'{key}=?' for key in values)} WHERE id=?", (*values.values(), assist_id))

ALL = {"folder": "always", "screenshot": "always", "run": "always", "write_file": "always", "control": "always"}


async def back(web, auth, **info):
    return (await web.post(f"{C}/back", json={"info": info, "allow": ALL}, headers=auth)).json()


@pytest.mark.asyncio
async def test_leaving_by_themselves_can_come_back_without_a_code(web):
    made, auth = await connect(web)
    ends = store.get(made["id"])["ends_at"]
    await told(web)
    await web.post(f"{C}/leave", json={}, headers=auth)
    [(_, text)] = await told(web)
    assert "重新连接" in text
    set_row(made["id"], ended_at=time.time() - 3600)  # 过了很久，时间还没到
    assert (await back(web, auth, admin="是"))["seconds_left"] > 0
    now = store.get(made["id"])
    assert now["state"] == "connected" and now["ends_at"] == ends and now["info"]["admin"] == "是" and not now["end_reason"]
    assert broker.allow(made["id"])["run"] == "always"
    [(session_id, text)] = await told(web)
    assert session_id == made["session_id"] and "又连上了" in text
    assert (await web.post(f"{C}/leave", json={}, headers=auth)).status_code == 200 and store.get(made["id"])["state"] == "ended"


@pytest.mark.asyncio
async def test_what_the_helper_ended_or_ran_out_stays_ended(web):
    made, auth = await connect(web)
    await web.post(f"{URL}/{made['id']}/end")
    assert "seconds_left" not in await back(web, auth) and store.get(made["id"])["state"] == "ended"
    made, auth = await connect(web)
    await web.post(f"{C}/leave", json={}, headers=auth)
    set_row(made["id"], ends_at=time.time() - 1)
    assert "seconds_left" not in await back(web, auth) and store.get(made["id"])["state"] == "ended"


@pytest.mark.asyncio
async def test_reopened_as_admin_takes_over_while_still_connected(web):
    made, auth = await connect(web)
    auth.n += 100000
    assert (await back(web, auth, admin="是"))["seconds_left"] > 0
    assert store.get(made["id"])["info"]["admin"] == "是"
