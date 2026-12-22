"""面板登录（main.BasicAuth + 设置项 panel_password）。

【默认没有密码】设置页里填了才要登录，10 秒内生效、不用重启；库里只存加盐哈希，设置页不回显。
【为什么要有】190 上面板监听 0.0.0.0，没登录的话内网里谁打开都能删规则（连同历史数据）、改推送地址。
"""
import base64
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from starlette.applications import Starlette  # noqa: E402
from starlette.responses import PlainTextResponse  # noqa: E402
from starlette.routing import Route  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

import main  # noqa: E402
from db import store  # noqa: E402

HASH = store.hash_password("p@ss 日本")


def _client(stored):
    inner = Starlette(routes=[Route("/", lambda r: PlainTextResponse("面板"))])
    inner.add_middleware(main.BasicAuth, stored=lambda: stored)
    return TestClient(inner)


def _basic(user, pw):
    return {"Authorization": "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode()}


def test_默认没设密码_谁都能进():
    assert _client("").get("/").status_code == 200


def test_设了密码_没带或不对一律401():
    c = _client(HASH)
    r = c.get("/")
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Basic")
    assert c.get("/", headers=_basic("x", "bad")).status_code == 401
    assert c.get("/", headers={"Authorization": "Basic !!!"}).status_code == 401


def test_密码对了就放行_用户名随便填_空格和非ASCII也行():
    c = _client(HASH)
    for user in ("gosoki", "", "任意"):
        r = c.get("/", headers=_basic(user, "p@ss 日本"))
        assert r.status_code == 200 and r.text == "面板"


def test_库里只存哈希_每次加盐不同_坏格式一律不放行():
    assert "p@ss" not in HASH and HASH.startswith("pbkdf2$")
    assert store.hash_password("p@ss 日本") != HASH, "要加盐"
    assert store.check_password("p@ss 日本", HASH) and not store.check_password("p@ss", HASH)
    assert not store.check_password("x", "明文密码") and not store.check_password("x", "")


def test_保存设置时明文从不落库(monkeypatch):
    got = []
    monkeypatch.setattr(store, "execute", lambda sql, args=(): got.append(args))
    store.save_setting("panel_password", "hunter2")
    assert "hunter2" not in repr(got) and "pbkdf2$" in repr(got)
    got.clear()
    store.save_setting("panel_password", "")
    assert got[0][1] == "", "清空＝取消登录，存空串"


def test_没带凭据的请求不去算哈希(monkeypatch):
    """pbkdf2 一次几十毫秒；浏览器首次打开、扫描器、健康检查都不带凭据，每个都算一遍等于白卡事件循环。"""
    called = []
    monkeypatch.setattr(store, "check_password", lambda *a: called.append(a) or False)
    c = _client(HASH)
    assert c.get("/").status_code == 401
    assert c.get("/", headers={"Authorization": "Bearer x"}).status_code == 401
    assert called == []


def test_读不到设置时不开门():
    """默认值里密码是空的：拿它当真就是「库一抖，门就开」。"""
    r = _client(None).get("/")
    assert r.status_code == 503


def test_库里的哈希被改坏也只是拒绝_不会让请求500():
    assert not store.check_password("x", "pbkdf2$1$00$日本")


def test_第一次读设置就失败_默认值不进缓存_还打上标记(monkeypatch):
    saved_q, saved_cache = store.query, dict(store._settings_cache)
    try:
        store._settings_cache.update(at=0.0, data={})

        def boom(sql, args=()):
            raise RuntimeError("Can't connect to MySQL server")

        store.query = boom
        s = store.get_settings(force=True)
        assert s["_degraded"] and s["panel_password"] == ""
        assert store._settings_cache["data"] == {}, "进了缓存的话接下来 10 秒谁拿到的都是空密码"
        assert main._stored_password() is None
    finally:
        store.query = saved_q
        store._settings_cache.clear()
        store._settings_cache.update(saved_cache)
