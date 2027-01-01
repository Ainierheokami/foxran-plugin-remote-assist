"""一次协助和里面每一步操作的记录。重启不丢：客户端拿着原来的令牌接着问就行。"""

from __future__ import annotations

import hashlib
import json
import secrets
import shutil
import sqlite3
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any, Collection, Dict, List, Optional, Set, Tuple

from app.runtime import paths

from . import seal

CODE_LETTERS = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"  # 去掉容易看错的 0 O 1 I L
CODE_LENGTH = 12
CODE_SECONDS = 10 * 60
LEFT = "对方断开了"  # 这样结束的，对方到时间之前能自己连回来
ENDED_SECONDS = 10 * 60  # 结束后钥匙再留一会儿，好让对方收到加密的“已经结束”
KEEP_SECONDS = 30 * 86400
OPEN = ("queued", "sent")
Account = Tuple[str, str]  # 平台、账号
_lock = threading.Lock()
# 每个库里还有效的配对编号和连接编号的哈希。不在里面的不用开库：乱试的请求再多也只是查一次内存
_alive: Dict[Path, Set[str]] = {}
_SCHEMA = """
CREATE TABLE IF NOT EXISTS assists (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, operator TEXT NOT NULL, scope TEXT NOT NULL DEFAULT '', minutes INTEGER NOT NULL, session_id TEXT NOT NULL,
  state TEXT NOT NULL, created_at REAL NOT NULL, code_hash TEXT, code_expires REAL NOT NULL, token_hash TEXT, info TEXT NOT NULL DEFAULT '{}',
  connected_at REAL, ends_at REAL, ended_at REAL, end_reason TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS ops (
  id TEXT PRIMARY KEY, assist_id TEXT NOT NULL, kind TEXT NOT NULL, title TEXT NOT NULL, reason TEXT NOT NULL, impact TEXT NOT NULL,
  args TEXT NOT NULL, state TEXT NOT NULL, created_at REAL NOT NULL, done_at REAL, text TEXT NOT NULL DEFAULT '', image TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS devices (
  id TEXT PRIMARY KEY, key_hash TEXT NOT NULL UNIQUE, name TEXT NOT NULL, info TEXT NOT NULL DEFAULT '{}', created_at REAL NOT NULL, last_seen REAL NOT NULL);
CREATE TABLE IF NOT EXISTS shares (
  id INTEGER PRIMARY KEY AUTOINCREMENT, assist_id TEXT NOT NULL, kind TEXT NOT NULL, platform TEXT NOT NULL, target TEXT NOT NULL,
  name TEXT NOT NULL DEFAULT '', level TEXT NOT NULL, by TEXT NOT NULL DEFAULT '', created_at REAL NOT NULL, UNIQUE(assist_id, kind, platform, target));
CREATE TABLE IF NOT EXISTS shown (assist_id TEXT NOT NULL, session_id TEXT NOT NULL, share_id INTEGER NOT NULL, PRIMARY KEY(assist_id, session_id, share_id));
CREATE INDEX IF NOT EXISTS ops_assist ON ops(assist_id, created_at);
CREATE INDEX IF NOT EXISTS assists_session ON assists(session_id);
"""
# 后来加的列：哪台电脑；谁在哪发起的（JSON，叫醒时用）；上次为断开叫醒她的时间；到时间了、还没告诉她
_ADDED = {"device_id": "TEXT NOT NULL DEFAULT ''", "starter": "TEXT NOT NULL DEFAULT ''", "dropped_at": "REAL NOT NULL DEFAULT 0",
          "timed_out": "INTEGER NOT NULL DEFAULT 0",
          # 配对码算出来的钥匙，连上就删；这次连接的钥匙；对方请求编到第几个了
          "code_key": "TEXT NOT NULL DEFAULT ''", "link": "TEXT NOT NULL DEFAULT ''", "link_n": "INTEGER NOT NULL DEFAULT 0"}
_ADDED_OPS = {"who": "TEXT NOT NULL DEFAULT ''"}  # 分享来的是谁让做的；主人自己的是空的
MAX_SHARES = 50
# 不往外给的列：两个哈希，第 1 版留在库里的权限（现在只由对方的程序决定），和叫醒她用的几项
_HIDDEN = ("code_hash", "token_hash", "scope", "auto", "starter", "dropped_at", "timed_out", "code_key", "link", "link_n")


class Full(Exception):
    """配对码是对的，但连着的电脑到上限了。"""


class Taken(Exception):
    """这时候不能再发起。内容可以直接给她看。"""


def account(starter: Dict[str, Any]) -> Account:
    """发起人的平台和账号。网页里的没有平台。"""
    return str((starter.get("conversation") or {}).get("platform") or ""), str(starter.get("user_id") or "")


def by_admin(starter: Dict[str, Any]) -> bool:
    """网页新建的、超管发起的。没记 admin 的是以前的，那时只有超管能发起。"""
    return bool(starter.get("admin", True))


def _starter(row: sqlite3.Row) -> Dict[str, Any]:
    return json.loads(row["starter"]) if row["starter"] else {}


def folder(assist_id: str) -> Path:
    return paths.DATA_DIR / "remote_assist" / assist_id


def images_size() -> int:
    """所有截图一共多少字节。"""
    return sum(path.stat().st_size for path in (paths.DATA_DIR / "remote_assist").glob("*/*") if path.is_file())


def _file() -> Path:
    return paths.DATA_DIR / "remote_assist.db"


def _connect() -> sqlite3.Connection:
    path = _file()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.executescript(_SCHEMA)
    for table, added in (("assists", _ADDED), ("ops", _ADDED_OPS)):
        have = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
        for column, kind in added.items():
            if column not in have:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {kind}")
    return db


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()


def could_be(secret: str) -> bool:
    """这个编号有没有可能是对的。不碰数据库，还没读过库时一律说可能。"""
    alive = _alive.get(_file())
    return alive is None or _hash(secret) in alive


def _remember(db: sqlite3.Connection, *hashes: str) -> None:
    """拿着 _lock 时调。"""
    if _file() not in _alive:
        _alive[_file()] = {value for row in db.execute("SELECT code_hash, token_hash FROM assists") for value in row if value}
    _alive[_file()].update(hashes)


def _assist(row: Optional[sqlite3.Row]) -> Optional[Dict[str, Any]]:
    if row is None:
        return None
    item = {key: row[key] for key in row.keys() if key not in _HIDDEN}
    # 网页新建的不记 starter，聊天里发起的一定记。加这一列以前的记录也是空的，但那时的程序现在连不上，不会被当成网页的来用
    return {**item, "info": json.loads(item["info"]), "from_chat": bool(row["starter"])}


def _op(row: sqlite3.Row) -> Dict[str, Any]:
    return {**dict(row), "args": json.loads(row["args"])}


def _expire(db: sqlite3.Connection) -> None:
    now = time.time()
    db.execute("UPDATE assists SET timed_out=1 WHERE state='connected' AND ends_at<=?", (now,))
    for assist_id, reason in [
        *((row[0], "到时间了") for row in db.execute("SELECT id FROM assists WHERE state='connected' AND ends_at<=?", (now,))),
        *((row[0], "配对码过期，没有人连接") for row in db.execute("SELECT id FROM assists WHERE state='waiting' AND code_expires<=?", (now,))),
    ]:
        _end(db, assist_id, reason)


    db.execute("UPDATE assists SET token_hash=NULL, link='' WHERE token_hash IS NOT NULL AND state='ended' AND ended_at<=? "
               "AND (end_reason!=? OR ends_at<=?)", (now - ENDED_SECONDS, LEFT, now))


def _end(db: sqlite3.Connection, assist_id: str, reason: str) -> None:
    now = time.time()
    db.execute("UPDATE assists SET state='ended', ended_at=?, end_reason=?, code_hash=NULL, code_key='' WHERE id=? AND state!='ended'", (now, reason, assist_id))
    _codes.pop(assist_id, None)
    _unshare(db, assist_id)
    db.execute("UPDATE ops SET state='cancelled', done_at=?, text='协助已经结束' WHERE assist_id=? AND state IN ('queued','sent')", (now, assist_id))


def _unshare(db: sqlite3.Connection, assist_id: str) -> None:
    for table in ("shares", "shown"):
        db.execute(f"DELETE FROM {table} WHERE assist_id=?", (assist_id,))


_codes: Dict[str, str] = {}  # 等着连接的配对码，给网页一直显示。只在内存里，不落盘，重启就没了


def waiting_code(assist: Dict[str, Any]) -> str:
    """还没连上、没过期的给配对码，别的都是空的。"""
    if assist["state"] != "waiting":
        _codes.pop(assist["id"], None)
    return _codes.get(assist["id"], "")


def create(name: str, operator: str, minutes: int, session_id: str, device_id: str = "",
           starter: Optional[Dict[str, Any]] = None, most: Optional[int] = None, only_one: Collection[Account] = ()) -> tuple[Dict[str, Any], str]:
    """返回这次协助和配对码。库里只有从配对码算出来的钥匙。

    most、only_one 是聊天里发起时的上限：一共最多几次没结束的；这些账号（同一个人的几个号）合起来只能有一次。
    同一个聊天也只能有一次。都和新建放在一个事务里，两边同时发起不会都成。"""
    code, now, assist_id = "".join(secrets.choice(CODE_LETTERS) for _ in range(CODE_LENGTH)), time.time(), uuid.uuid4().hex[:12]
    key = seal.stretch(code)
    tag = _hash(seal.tag(key))
    with _lock, closing(_connect()) as db, db:
        _expire(db)
        if starter:
            still_open = db.execute("SELECT session_id, starter FROM assists WHERE state!='ended'").fetchall()
            if any(row["session_id"] == session_id for row in still_open):
                raise Taken("这个聊天里刚发起过一次，还没结束。")
            if any(account(_starter(row)) in only_one for row in still_open):
                raise Taken("发起人已经有一次没结束的协助，同时只能有一次。先到那边结束它，或者等它到时间。")
            if most is not None and len(still_open) >= most:
                raise Taken("没结束的协助已经到上限了，先结束几次。")
        db.execute("INSERT INTO assists(id,name,operator,scope,minutes,session_id,state,created_at,code_hash,code_expires,device_id,starter,code_key) VALUES (?,?,?,'',?,?,'waiting',?,?,?,?,?,?)",
                   (assist_id, name, operator, minutes, session_id, now, tag, now + CODE_SECONDS, device_id,
                    "" if starter is None else json.dumps(starter, ensure_ascii=False), key.hex()))
        _remember(db, tag)
        still = {row[0] for row in db.execute("SELECT id FROM assists WHERE state='waiting'")}
        for gone in _codes.keys() - still:
            _codes.pop(gone, None)
        _codes[assist_id] = code
    found = get(assist_id)
    assert found is not None
    return found, code


def _one(where: str, *values: Any) -> Optional[Dict[str, Any]]:
    with _lock, closing(_connect()) as db, db:
        _expire(db)
        _remember(db)
        return _assist(db.execute(f"SELECT * FROM assists WHERE {where}", values).fetchone())


def get(assist_id: str) -> Optional[Dict[str, Any]]:
    return _one("id=?", assist_id)


def for_session(session_id: str) -> Optional[Dict[str, Any]]:
    return _one("session_id=? ORDER BY created_at DESC LIMIT 1", session_id) if session_id else None


def _keyed(column: str, where: str, *values: Any) -> Optional[tuple[Dict[str, Any], bytes, int]]:
    with _lock, closing(_connect()) as db, db:
        _expire(db)
        _remember(db)
        row = db.execute(f"SELECT * FROM assists WHERE {where} AND {column}!=''", values).fetchone()
    found = _assist(row)
    return (found, bytes.fromhex(row[column]), row["link_n"]) if found else None


def by_tag(tag: str) -> Optional[tuple[Dict[str, Any], bytes, int]]:
    """按配对码算出来的编号找等着连接的，带上配对码的钥匙。"""
    return _keyed("code_key", "state='waiting' AND code_hash=?", _hash(tag))


def by_sid(sid: str) -> Optional[tuple[Dict[str, Any], bytes, int]]:
    """按连接编号找，带上这次连接的钥匙和收过的最大请求编号。刚结束的也给。编号只用来找，不是凭据。"""
    return _keyed("link", "token_hash=?", _hash(sid)) if sid else None


def heard(assist_id: str, number: int) -> None:
    """记下请求编到第几个了，重启后不认更早的。"""
    with _lock, closing(_connect()) as db, db:
        db.execute("UPDATE assists SET link_n=? WHERE id=? AND link_n<?", (number, assist_id, number))


def open_count() -> int:
    """等着连接的和连着的有几次。"""
    with _lock, closing(_connect()) as db, db:
        _expire(db)
        return int(db.execute("SELECT COUNT(*) FROM assists WHERE state!='ended'").fetchone()[0])


def list_assists() -> List[Dict[str, Any]]:
    with _lock, closing(_connect()) as db, db:
        _expire(db)
        rows = db.execute("SELECT * FROM assists ORDER BY created_at DESC LIMIT 200").fetchall()
    return [item for row in rows if (item := _assist(row))]


def starter(assist_id: str) -> Dict[str, Any]:
    """在聊天里发起时记下的 user_id、user_name、conversation；网页上新建的没有。"""
    with _lock, closing(_connect()) as db:
        row = db.execute("SELECT starter FROM assists WHERE id=?", (assist_id,)).fetchone()
    return json.loads(row["starter"]) if row and row["starter"] else {}


def connected() -> List[Dict[str, Any]]:
    with _lock, closing(_connect()) as db, db:
        _expire(db)
        rows = db.execute("SELECT * FROM assists WHERE state='connected'").fetchall()
    return [item for row in rows if (item := _assist(row))]


def take_timed_out() -> List[Dict[str, Any]]:
    """连着的时候到时间的，每个只给一次。谁读库都可能顺带把它判成结束，所以记在库里。"""
    with _lock, closing(_connect()) as db, db:
        _expire(db)
        rows = db.execute("UPDATE assists SET timed_out=0 WHERE timed_out=1 RETURNING *").fetchall()
    return [item for row in rows if (item := _assist(row))]


def claim_drop(assist_id: str, seen: float, quiet: float) -> bool:
    """这次断开要不要叫醒她；要的话顺手记下。说过之后对方没再连上过，或者离上次不到 quiet 秒，就不再叫。"""
    now = time.time()
    with _lock, closing(_connect()) as db, db:
        return bool(db.execute("UPDATE assists SET dropped_at=? WHERE id=? AND (dropped_at=0 OR (dropped_at<? AND dropped_at<=?))",
                               (now, assist_id, seen, now - quiet)).rowcount)


def join(tag: str, link: bytes, info: Dict[str, Any], device_key: str = "", *, most: int) -> Optional[tuple[Dict[str, Any], str]]:
    """客户点了同意。配对码用一次就作废，换成只属于这次连接的钥匙和编号。

    已经连着 most 台就 Full，配对码留着。断线重连用的是原来的编号，不经过这里。"""
    token, now = secrets.token_urlsafe(32), time.time()
    with _lock, closing(_connect()) as db, db:
        _expire(db)
        if (db.execute("SELECT COUNT(*) FROM assists WHERE state='connected'").fetchone()[0] >= most
                and db.execute("SELECT 1 FROM assists WHERE state='waiting' AND code_hash=?", (_hash(tag),)).fetchone()):
            raise Full
        row = db.execute("UPDATE assists SET state='connected', code_hash=NULL, code_key='', token_hash=?, link=?, link_n=0, info=?, connected_at=?, ends_at=?+minutes*60 "
                         "WHERE state='waiting' AND code_hash=? RETURNING *",
                         (_hash(token), link.hex(), json.dumps(info, ensure_ascii=False), now, now, _hash(tag))).fetchone()
        if row is not None:
            _codes.pop(row["id"], None)
            row = _recognise(db, row, info, device_key, now)
            _remember(db, _hash(token))
    found = _assist(row)
    return (found, token) if found else None


def back(assist_id: str, info: Dict[str, Any], *, most: int) -> Optional[Dict[str, Any]]:
    """对方自己断开以后又连回来，或者换了管理员身份重新打开：还是原来那次，到原来说好的时间为止。协助人结束的、到时间的返回 None。"""
    with _lock, closing(_connect()) as db, db:
        _expire(db)
        row = db.execute("SELECT * FROM assists WHERE id=? AND link!='' AND (state='connected' OR (state='ended' AND end_reason=? AND ends_at>?))",
                         (assist_id, LEFT, time.time())).fetchone()
        if row is None:
            return None
        if row["state"] != "connected" and db.execute("SELECT COUNT(*) FROM assists WHERE state='connected'").fetchone()[0] >= most:
            raise Full
        info = {**info, **{key: value for key, value in json.loads(row["info"]).items() if key == "notice"}}
        row = db.execute("UPDATE assists SET state='connected', ended_at=NULL, end_reason='', info=? WHERE id=? RETURNING *",
                         (json.dumps(info, ensure_ascii=False), assist_id)).fetchone()
    return _assist(row)


def _named(info: Dict[str, Any], known: Optional[sqlite3.Row]) -> str:
    """新建时没写是谁的电脑：用以前起过的名字，没有就用对方报来的电脑名。是别人报来的，压成一行、去掉看不见的字符。"""
    if known:
        return str(known["name"])
    name = "".join(char if char.isprintable() else " " for char in str(info.get("computer") or ""))
    return " ".join(name.split())[:40] or "对方的电脑"


def _recognise(db: sqlite3.Connection, row: sqlite3.Row, info: Dict[str, Any], key: str, now: float) -> sqlite3.Row:
    """按客户端带来的编号认电脑；没见过的记成新的一台。以真正连上来的为准，不管新建时选的是哪台。"""
    device_id = ""
    known = db.execute("SELECT id, name FROM devices WHERE key_hash=?", (_hash(key),)).fetchone() if key else None
    trusted = by_admin(_starter(row))  # 别人给这台电脑起的名字，不给不是超管的发起人看，他起的也不进电脑名单
    name = row["name"] or _named(info, known if trusted else None)
    if key:
        device_id = known["id"] if known else uuid.uuid4().hex[:12]
        db.execute("INSERT INTO devices(id,key_hash,name,info,created_at,last_seen) VALUES (?,?,?,?,?,?) "
                   "ON CONFLICT(id) DO UPDATE SET info=excluded.info, last_seen=excluded.last_seen",
                   (device_id, _hash(key), name if trusted else _named(info, None), json.dumps(info, ensure_ascii=False), now, now))
    if row["device_id"] and row["device_id"] != device_id:
        info = {**info, "notice": "和新建时选的不是同一台电脑"}
    return db.execute("UPDATE assists SET name=?, device_id=?, info=? WHERE id=? RETURNING *", (name, device_id, json.dumps(info, ensure_ascii=False), row["id"])).fetchone()


def list_devices() -> List[Dict[str, Any]]:
    with _lock, closing(_connect()) as db:
        rows = db.execute("SELECT id,name,info,created_at,last_seen,(SELECT COUNT(*) FROM assists WHERE device_id=devices.id AND connected_at IS NOT NULL) AS assists "
                          "FROM devices ORDER BY last_seen DESC").fetchall()
    return [{**dict(row), "info": json.loads(row["info"])} for row in rows]


def rename_device(device_id: str, name: str) -> bool:
    with _lock, closing(_connect()) as db, db:
        return bool(db.execute("UPDATE devices SET name=? WHERE id=?", (name, device_id)).rowcount)


def device_assists(device_id: str) -> List[str]:
    with _lock, closing(_connect()) as db:
        return [row[0] for row in db.execute("SELECT id FROM assists WHERE device_id=?", (device_id,))] if device_id else []


def forget_device(device_id: str) -> None:
    with _lock, closing(_connect()) as db, db:
        db.execute("DELETE FROM devices WHERE id=?", (device_id,))


def earlier(assist: Dict[str, Any], limit: int = 3) -> List[Dict[str, Any]]:
    """同一台电脑以前的几次协助，新的在前，带着每一步。这次的发起人不是超管的话，只有他自己发起过的。"""
    if not assist["device_id"]:
        return []
    mine = starter(assist["id"])
    with _lock, closing(_connect()) as db:
        rows = db.execute("SELECT * FROM assists WHERE device_id=? AND id!=? AND connected_at IS NOT NULL ORDER BY connected_at DESC",
                          (assist["device_id"], assist["id"])).fetchall()
    rows = [row for row in rows if by_admin(mine) or account(_starter(row)) == account(mine)][:limit]
    return [{**item, "ops": ops(item["id"])} for row in rows if (item := _assist(row))]


# ---- 分享给谁了 ----

def share(assist_id: str, kind: str, platform: str, target: str, name: str, level: str, by: str) -> Optional[Dict[str, Any]]:
    """加一个，或者改能做到哪一步。协助已经结束返回 None。"""
    with _lock, closing(_connect()) as db, db:
        _expire(db)
        others = db.execute("SELECT COUNT(*) FROM shares WHERE assist_id=? AND NOT (kind=? AND platform=? AND target=?)", (assist_id, kind, platform, target)).fetchone()[0]
        if others >= MAX_SHARES:
            raise Taken(f"一次协助最多分享给 {MAX_SHARES} 个")
        row = db.execute("INSERT INTO shares(assist_id,kind,platform,target,name,level,by,created_at) SELECT id,?,?,?,?,?,?,? FROM assists WHERE id=? AND state!='ended' "
                         "ON CONFLICT(assist_id,kind,platform,target) DO UPDATE SET level=excluded.level, by=excluded.by, "
                         "name=CASE excluded.name WHEN '' THEN name ELSE excluded.name END RETURNING *",
                         (kind, platform, target, name, level, by, time.time(), assist_id)).fetchone()
    return dict(row) if row else None


def unshare(assist_id: str, share_id: int) -> Optional[tuple[Dict[str, Any], List[str]]]:
    """收回一个，返回它和看过内容的会话。"""
    with _lock, closing(_connect()) as db, db:
        row = db.execute("DELETE FROM shares WHERE id=? AND assist_id=? RETURNING *", (share_id, assist_id)).fetchone()
        seen = [item[0] for item in db.execute("DELETE FROM shown WHERE share_id=? AND assist_id=? RETURNING session_id", (share_id, assist_id)).fetchall()]
    return (dict(row), seen) if row else None


def share_level(share_id: int) -> str:
    """现在能做到哪一步；已经收回的是空的。"""
    with _lock, closing(_connect()) as db:
        row = db.execute("SELECT level FROM shares WHERE id=?", (share_id,)).fetchone()
    return str(row["level"]) if row else ""


def shares(assist_id: str) -> List[Dict[str, Any]]:
    with _lock, closing(_connect()) as db:
        return [dict(row) for row in db.execute("SELECT * FROM shares WHERE assist_id=? ORDER BY id", (assist_id,))]


def overview() -> List[Dict[str, Any]]:
    """没结束的每一次：协助、谁在哪发起的、分享给了谁、正排着和正在做的。"""
    with _lock, closing(_connect()) as db, db:
        _expire(db)
        rows = db.execute("SELECT * FROM assists WHERE state!='ended' ORDER BY state, created_at DESC").fetchall()
        given = [dict(row) for row in db.execute("SELECT * FROM shares ORDER BY id")]
        doing = [dict(row) for row in db.execute("SELECT assist_id, who, title FROM ops WHERE state IN ('queued','sent') ORDER BY created_at, rowid")]
    return [{"assist": _assist(row), "starter": _starter(row), "shares": [item for item in given if item["assist_id"] == row["id"]],
             "doing": [item for item in doing if item["assist_id"] == row["id"]]} for row in rows]


def live_shares() -> List[tuple[Dict[str, Any], Dict[str, Any]]]:
    """连着的协助里所有的分享：(分享, 协助)。"""
    with _lock, closing(_connect()) as db, db:
        if db.execute("SELECT 1 FROM shares LIMIT 1").fetchone() is None:  # 每轮都要问，多半没有
            return []
        _expire(db)
        rows = db.execute("SELECT shares.* FROM shares JOIN assists ON assists.id=assist_id WHERE state='connected' ORDER BY shares.id").fetchall()
        assists = {row["id"]: _assist(row) for row in db.execute("SELECT * FROM assists WHERE state='connected'")}
    return [(dict(row), found) for row in rows if (found := assists[row["assist_id"]])]


def show_to(assist_id: str, session_id: str, share_id: int) -> None:
    """记下这个会话要看到对方的内容了。"""
    with _lock, closing(_connect()) as db, db:
        if db.execute("SELECT 1 FROM shown WHERE assist_id=? AND session_id=? AND share_id=?", (assist_id, session_id, share_id)).fetchone() is None:
            if share_id:
                db.execute("INSERT INTO shown(assist_id,session_id,share_id) SELECT assist_id,?,id FROM shares WHERE id=? AND assist_id=?", (session_id, share_id, assist_id))
            else:  # 主人自己在别的聊天里接着用
                db.execute("INSERT INTO shown(assist_id,session_id,share_id) VALUES (?,?,0)", (assist_id, session_id))


def shown() -> Set[tuple[str, str]]:
    """(协助, 会话)：靠分享看着对方内容的会话。"""
    with _lock, closing(_connect()) as db:
        return {(row["assist_id"], row["session_id"]) for row in db.execute("SELECT assist_id, session_id FROM shown")}


def leave_session(session_id: str) -> None:
    """聊天删了，操作记录照样留到期满，只是没有对话可打开了。"""
    with _lock, closing(_connect()) as db, db:
        db.execute("UPDATE assists SET session_id='' WHERE session_id=?", (session_id,))
        db.execute("DELETE FROM shown WHERE session_id=?", (session_id,))


def purge() -> int:
    """删掉结束满 30 天的记录和截图；从没连上过的只留一天。"""
    with _lock, closing(_connect()) as db, db:
        _expire(db)
        old = [row[0] for row in db.execute("SELECT id FROM assists WHERE state='ended' AND ended_at<CASE WHEN connected_at IS NULL THEN ? ELSE ? END",
                                               (time.time() - 86400, time.time() - KEEP_SECONDS))]
        _alive.pop(_file(), None)  # 顺便丢掉已经结束的，下次用到再读
    for item in old:
        delete(item)
    return len(old)


def end(assist_id: str, reason: str) -> None:
    with _lock, closing(_connect()) as db, db:
        _end(db, assist_id, reason)


def delete(assist_id: str) -> None:
    with _lock, closing(_connect()) as db, db:
        db.execute("DELETE FROM ops WHERE assist_id=?", (assist_id,))
        _unshare(db, assist_id)
        db.execute("DELETE FROM assists WHERE id=?", (assist_id,))
    shutil.rmtree(folder(assist_id), ignore_errors=True)


def add_op(assist_id: str, kind: str, args: Dict[str, Any], title: str, reason: str, impact: str, who: str = "") -> str:
    op_id = uuid.uuid4().hex[:12]
    with _lock, closing(_connect()) as db, db:
        _expire(db)
        added = db.execute("INSERT INTO ops(id,assist_id,kind,title,reason,impact,args,state,created_at,who) "
                           "SELECT ?,id,?,?,?,?,?,'queued',?,? FROM assists WHERE id=? AND state='connected'",
                           (op_id, kind, title, reason, impact, json.dumps(args, ensure_ascii=False), time.time(), who, assist_id)).rowcount
    if not added:
        raise ValueError("协助已经结束，或者对方还没连上")
    return op_id


def record(assist_id: str, kind: str, title: str, args: Dict[str, Any], state: str, text: str = "", who: str = "") -> str:
    """直接记一件已经有结果的（实时操控里做的），不经过排队，不会被 poll 当成要做的事取走。"""
    if state not in ("done", "failed", "refused"):
        raise ValueError("state 只能是 done、failed、refused")
    op_id, now = uuid.uuid4().hex[:12], time.time()
    with _lock, closing(_connect()) as db, db:
        db.execute("INSERT INTO ops(id,assist_id,kind,title,reason,impact,args,state,created_at,done_at,text,who) SELECT ?,id,?,?,'','',?,?,?,?,?,? FROM assists WHERE id=?",
                   (op_id, kind, title[:80], json.dumps(args, ensure_ascii=False), state, now, now, text, who, assist_id))
    return op_id


def cancel_open(reason: str) -> None:
    """插件要停了：还没结果的都算取消，免得重新启用后又被取走去做。"""
    with _lock, closing(_connect()) as db, db:
        db.execute("UPDATE ops SET state='cancelled', done_at=?, text=? WHERE state IN ('queued','sent')", (time.time(), reason))


def ops(assist_id: str, limit: int = 200) -> List[Dict[str, Any]]:
    with _lock, closing(_connect()) as db:
        rows = db.execute("SELECT * FROM ops WHERE assist_id=? ORDER BY created_at DESC, rowid DESC LIMIT ?", (assist_id, limit)).fetchall()
    return [_op(row) for row in reversed(rows)]


def op(op_id: str) -> Optional[Dict[str, Any]]:
    with _lock, closing(_connect()) as db:
        row = db.execute("SELECT * FROM ops WHERE id=?", (op_id,)).fetchone()
    return _op(row) if row else None


def next_op(assist_id: str, have: List[str]) -> Optional[Dict[str, Any]]:
    """下一件要做的。发过但对方没收到（回应丢在路上）的会再发一次，对方按编号去重。"""
    with _lock, closing(_connect()) as db, db:
        rows = db.execute("SELECT * FROM ops WHERE assist_id=? AND state IN ('queued','sent') ORDER BY created_at, rowid", (assist_id,)).fetchall()
        row = next((item for item in rows if item["id"] not in have), None)
        if row is None:
            return None
        db.execute("UPDATE ops SET state='sent' WHERE id=?", (row["id"],))
    return _op(row)


def finish_op(op_id: str, assist_id: str, state: str, text: str = "", image: str = "") -> bool:
    """只有还没结束的那一件能写结果，重复送来的不算。"""
    with _lock, closing(_connect()) as db, db:
        return bool(db.execute("UPDATE ops SET state=?, done_at=?, text=?, image=? WHERE id=? AND assist_id=? AND state IN ('queued','sent')",
                               (state, time.time(), text, image, op_id, assist_id)).rowcount)
