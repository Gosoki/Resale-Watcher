"""新品检查（probe_new）：每分钟看一眼最新一页。

起因：2026-12-23 一件 ¥88 万的 RTX 5090 在 14:33:06 和 14:38:36 两轮扫描之间上架又被买走，
库里连影子都没有。

【锁的方向】该快的要快（到点就查、有新货当场推）；不该做的绝不能做：
重复花请求、把整轮扫描的配额吃光、限流时每分钟去撞、拿一页结果去做售出对账、
把缓存里的旧价格写回来、让推送的「整批消音」失效。
"""
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
import sources  # noqa: E402
from core import poller  # noqa: E402

T0 = datetime(2026, 12, 26, 12, 0)
BASE = {"max_pages": 5, "quick_min": 5, "sold_scan_hours": 24, "updated_at": "v1"}
R1 = {**BASE, "id": 1, "name": "单卡", "keyword": "RTX 5090"}
R4 = {**BASE, "id": 4, "name": "整机", "keyword": "RTX 5090 "}     # 多个空格，仍是同一个词
R2 = {**BASE, "id": 2, "name": "4090", "keyword": "RTX 4090"}


def item(iid, price, name="RTX 5090"):
    return {"item_id": iid, "price": price, "name": name}


class Src:
    key, name, newest_first, limited = "mercari", "メルカリ", True, False

    def __init__(self, items=(), err=None):
        self.items, self.err, self.calls, self.floors = list(items), err, [], []

    def newest(self, kw, price_min=0):
        self.floors.append(price_min)
        return self.search(kw)

    def search(self, kw, *, sold=False, page_token=""):
        self.calls.append(kw)
        if self.err:
            raise self.err
        return {"items": list(self.items), "next": "", "total": len(self.items)}


class Env:
    """假的库和时钟。db: (规则, 商品) → 价格。"""

    def __init__(self, mp, src):
        self.now, self.used, self.db = T0, 0, {}
        self.settings = {"new_check_min": 1, "daily_request_limit": 8000, "search_reuse_min": 5}
        self.finalized, self.detailed = [], []
        mp.setattr(config, "now", lambda: self.now)
        mp.setattr(sources, "for_rule", lambda r: [src])
        st = poller.store
        mp.setattr(st, "get_settings", lambda force=False: self.settings)
        mp.setattr(st, "today_stat", lambda: {"requests": self.used, "errors": 0})
        mp.setattr(st, "known_prices", lambda rid, k, ids: {
            i: self.db[(rid, i)] for i in ids if (rid, i) in self.db})
        mp.setattr(st, "upsert_item", self.upsert)
        mp.setattr(poller, "judge_snap", lambda rule, s: {"keep": "5090" in s["name"], "matched": 1,
                                                          "reject_reason": ""})
        mp.setattr(poller, "fetch_details", lambda s, r: self.detailed.append(r["id"]))
        mp.setattr(poller, "finalize", lambda rid: self.finalized.append(rid))
        for name, empty in (("_first_page_at", {}), ("_probe_off", set()), ("_page_cache", {}),
                            ("_probe_slow", {"day": None}),
                            ("_full_done", {("mercari", i): (T0, "v1") for i in (1, 2, 4)})):
            mp.setattr(poller, name, empty)

    def upsert(self, rid, snap, verdict):
        old = self.db.get((rid, snap["item_id"]))
        self.db[(rid, snap["item_id"])] = snap["price"]
        return {"new": old is None, "price_changed": old not in (None, snap["price"]), "old_price": old}

    def later(self, sec):
        self.now += timedelta(seconds=sec)


def test_新货当场入库并收尾推送(monkeypatch):
    src = Src([item("m1", 880000)])
    env = Env(monkeypatch, src)
    assert poller.probe_new([R1]) is False
    assert env.db == {(1, "m1"): 880000}
    assert env.detailed == [1] and env.finalized == [1]


def test_每分钟一次_没到点不发请求(monkeypatch):
    src = Src()
    env = Env(monkeypatch, src)
    poller.probe_new([R1])
    env.later(59)
    poller.probe_new([R1])
    assert len(src.calls) == 1
    env.later(1)
    poller.probe_new([R1])
    assert len(src.calls) == 2


def test_同关键词的规则只花一个请求_各判各的(monkeypatch):
    src = Src([item("m1", 880000)])
    env = Env(monkeypatch, src)
    poller.probe_new([R1, R4])
    assert len(src.calls) == 1
    assert set(env.db) == {(1, "m1"), (4, "m1")} and env.finalized == [1, 4]


def test_价格下限取同关键词里最低的那个(monkeypatch):
    """按价格缩小范围的源（Yahoo!フリマ）只看这个价以上的。取高了，下限低的那条规则就永远看不到新货。"""
    src = Src()
    env = Env(monkeypatch, src)
    poller.probe_new([{**R1, "price_min": 500000}, {**R4, "price_min": 700000}])
    env.later(60)
    poller.probe_new([{**R1, "price_min": 500000}, R4])
    assert src.floors == [500000, 0], "有一条没设下限，就不能按价格筛"


def test_两个源的同一个关键词各查各的(monkeypatch):
    a, b = Src([item("m1", 1)]), Src([item("z1", 2)])
    b.key = "yahoo_flea"
    env = Env(monkeypatch, a)
    monkeypatch.setattr(sources, "for_rule", lambda r: [a, b])
    poller._full_done[("yahoo_flea", 1)] = (T0, "v1")
    for _ in range(3):
        poller.probe_new([R1])
    assert (len(a.calls), len(b.calls)) == (1, 1)
    assert env.db == {(1, "m1"): 1, (1, "z1"): 2}


def test_一次只查一个关键词_最久没查的先来(monkeypatch):
    src = Src()
    env = Env(monkeypatch, src)
    poller.probe_new([R1, R2])
    assert src.calls == ["RTX 5090"]
    poller.probe_new([R1, R2])
    assert src.calls == ["RTX 5090", "RTX 4090"]
    env.later(120)
    poller.probe_new([R2, R1])
    assert len(src.calls) == 3


def test_整轮扫描刚翻过就不重复拿(monkeypatch):
    src = Src()
    Env(monkeypatch, src)
    poller._pages(src, R1, sold=False)
    poller.probe_new([R1, R4])
    assert len(src.calls) == 1


def test_成交搜索的第1页不算看过新货(monkeypatch):
    src = Src()
    Env(monkeypatch, src)
    poller._pages(src, R1, sold=True)
    poller.probe_new([R1])
    assert len(src.calls) == 2


def test_没变化就什么都不写(monkeypatch):
    src = Src([item("m1", 880000), item("m9", 3000, "无关商品")])
    env = Env(monkeypatch, src)
    env.db[(1, "m1")] = 880000
    monkeypatch.setattr(poller.store, "upsert_item", lambda *a: pytest.fail("不该写库"))
    poller.probe_new([R1])
    assert env.finalized == []


@pytest.mark.parametrize("old", [1200000, 800000])
def test_价格变了要作废缓存页_不然旧价会被写回来(monkeypatch, old):
    src = Src([item("m1", old)])
    env = Env(monkeypatch, src)
    env.db[(1, "m1")] = old
    poller._pages(src, R1, sold=False)              # 单卡规则翻的旧页进了缓存
    src.items = [item("m1", 880000)]
    env.later(61)
    poller.probe_new([R1])
    pages, _ = poller._pages(src, R4, sold=False)   # 整机规则不能再拿到旧价
    assert pages[0]["items"][0]["price"] == 880000
    assert env.finalized == [1], "涨价也要收尾：可能已经不是捡漏了"


@pytest.mark.parametrize("done", [None, (T0, "v0"), (T0 - timedelta(minutes=61), "v1")],
                         ids=["刚重启或刚建", "规则改过", "停了很久"])
def test_还没完整走过一轮的规则先等整轮扫描(monkeypatch, done):
    """否则一大批老商品被拆成几份推送，notify_max_per_round 的整批消音就失效了。"""
    src = Src([item("m1", 880000)])
    env = Env(monkeypatch, src)
    poller._full_done.clear()
    if done:
        poller._full_done[("mercari", 1)] = done
    poller.probe_new([R1])
    assert src.calls == [] and env.db == {}


class Ev:
    def is_set(self):
        return False

    def wait(self, _):
        return False


def round_env(monkeypatch, src, scan):
    env = Env(monkeypatch, src)
    poller._full_done.clear()
    st = poller.store
    monkeypatch.setattr(st, "get_source_state", lambda rid, k: {
        "last_sold_at": env.now, "last_scan_at": None, "last_total": 150})
    monkeypatch.setattr(st, "update_source_state", lambda *a, **k: None)
    monkeypatch.setattr(poller, "_renew", lambda: None)
    monkeypatch.setattr(poller, "scan_on_sale", scan)
    return env


def test_整轮收尾做完才放行(monkeypatch):
    def scan(src, rule, prev_total=None):
        assert not poller._probe_ready(src, rule), "这一轮还没收尾就放行了"
        return {"total": 1, "pages": 1, "new": 0, "price_down": 0, "parsed": True}
    src = Src()
    env = round_env(monkeypatch, src, scan)
    poller._run_round([R1], Ev())
    assert env.finalized == [1] and poller._probe_ready(src, R1)


def test_整轮扫描失败不放行(monkeypatch):
    def scan(src, rule, prev_total=None):
        raise sources.RateLimited("HTTP 429")
    src = Src()
    round_env(monkeypatch, src, scan)
    poller._run_round([R1], Ev())
    assert not poller._probe_ready(src, R1)


def test_一条规则读描述失败_同关键词的另一条照样收(monkeypatch):
    src = Src([item("m1", 880000)])
    env = Env(monkeypatch, src)

    def boom(s, r):
        env.detailed.append(r["id"])
        raise sources.RateLimited("HTTP 429")
    monkeypatch.setattr(poller, "fetch_details", boom)
    poller.probe_new([R1, R4])
    assert set(env.db) == {(1, "m1"), (4, "m1")} and env.finalized == [1, 4]
    assert env.detailed == [1], "已经被限流了就别再发详情请求"
    assert poller._probe_off == {"mercari"}


def test_写到一半出错_写进去的也要收尾(monkeypatch):
    src = Src([item("m1", 880000), item("m2", 1)])
    env = Env(monkeypatch, src)

    def flaky(rid, snap, v):
        if snap["item_id"] == "m2":
            raise ValueError("坏数据")
        return env.upsert(rid, snap, v)
    monkeypatch.setattr(poller.store, "upsert_item", flaky)
    poller.probe_new([R1])
    assert env.finalized == [1]


def test_库出错不算源的错_下一分钟接着查(monkeypatch):
    import pymysql
    src = Src([item("m1", 880000)])
    env = Env(monkeypatch, src)

    def down(*a):
        raise pymysql.err.OperationalError(2013, "Lost connection")
    monkeypatch.setattr(poller.store, "known_prices", down)
    assert poller.probe_new([R1]) is False
    assert poller._probe_off == set()
    env.later(61)
    poller.probe_new([R1])
    assert len(src.calls) == 2


def test_整轮扫描或追踪刚被限流_新品检查也不去撞(monkeypatch):
    src = Src()
    src.limited = True
    Env(monkeypatch, src)
    poller.probe_new([R1])
    assert src.calls == []
    real = sources.get("mercari")
    monkeypatch.setattr(real, "_fails", 2)
    assert real.limited
    monkeypatch.setattr(real, "_fails", 0)
    assert not real.limited


def test_被限流就停_等整轮扫描成功才恢复(monkeypatch):
    src = Src(err=sources.RateLimited("HTTP 429"))
    env = Env(monkeypatch, src)
    assert poller.probe_new([R1, R2]) is False
    for _ in range(5):
        env.later(61)
        poller.probe_new([R1, R2])
    assert len(src.calls) == 1, "限流后还在每分钟去撞"
    src.err = None
    poller._pages(src, R2, sold=False)
    env.later(61)
    poller.probe_new([R1, R2])
    assert len(src.calls) == 3


def test_配额用完要告诉主循环(monkeypatch):
    Env(monkeypatch, src := Src(err=sources.DailyLimitReached("满了")))
    assert poller.probe_new([R1]) is True
    assert src.calls


def test_描述没拉成也照推(monkeypatch):
    src = Src([item("m1", 880000)])
    env = Env(monkeypatch, src)

    def boom(s, r):
        raise sources.RateLimited("HTTP 429")
    monkeypatch.setattr(poller, "fetch_details", boom)
    assert poller.probe_new([R1]) is False
    assert env.finalized == [1]


def test_用量超过进度就让路_回到进度内再恢复(monkeypatch):
    src = Src()
    env = Env(monkeypatch, src)                     # 正午：头尾各留一小时，正好一半 = 4000
    env.used = 4000
    poller.probe_new([R1])
    assert src.calls == []
    env.used = 3999
    poller.probe_new([R1])
    assert len(src.calls) == 1


def test_一整天下来不会撞线(monkeypatch):
    """整轮扫描每分钟 2.4 次照发，新品检查能发就发：到 24 点总量不超过上限，且零点就能开始。"""
    env = Env(monkeypatch, Src())
    env.now, used, probes = T0.replace(hour=0), 0.0, 0
    for _ in range(24 * 60):
        used += 2.4
        for _ in range(10):                         # 故意远超正常频率
            env.used = used
            if poller._on_budget(8000):
                used += 1
                probes += 1
        env.now += timedelta(minutes=1)
    assert used <= 8000 * 23 / 24 + 10, "最后要给整轮扫描剩下约一小时的量"
    assert probes > 4000


def test_关掉就一个请求都不发(monkeypatch):
    src = Src()
    env = Env(monkeypatch, src)
    env.settings["new_check_min"] = 0
    poller.probe_new([R1])
    assert src.calls == []


def test_不按上架时间排的源不查(monkeypatch):
    src = Src()
    src.newest_first = False
    Env(monkeypatch, src)
    poller.probe_new([R1])
    assert src.calls == []
    assert {k for k, s in sources.all_sources().items() if s.newest_first} == {"mercari", "yahoo_flea"}


def test_歇着的时候也在查_面板占着闸就让开(monkeypatch):
    seen = []
    monkeypatch.setattr(poller, "probe_new", lambda rules: seen.append(1))
    monkeypatch.setattr(poller, "_claim", lambda: True)
    poller._idle([R1], Ev())
    assert len(seen) == 6 and not poller.SCAN_LOCK.locked()
    with poller.SCAN_LOCK:
        poller._idle([R1], Ev())
    assert len(seen) == 6


def test_歇着时租约被别人拿走就不查了(monkeypatch):
    monkeypatch.setattr(poller, "probe_new", lambda rules: pytest.fail("没有租约还在抓"))
    monkeypatch.setattr(poller, "_claim", lambda: False)
    poller._idle([R1], Ev())
    assert not poller.SCAN_LOCK.locked()
