"""成交页：跟到成交的商品先画最近 SOLD_FIRST 件，其余点了再画；每条规则一张价格分布图。

【起因】规则 1 一条就有 196 件跟到成交，原先全部画出来：成交页 6700 多个元素、渲染 0.7 秒，
而且一天天变长。
"""
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from web import ui as wui  # noqa: E402

T = datetime(2026, 12, 20, 12, 0)
RULE = {"id": 1, "name": "RTX 5090 单卡", "median_window_days": 15, "median_min_samples": 5,
        "sold_scan_hours": 24, "deal_price": 1_100_000, "deal_ratio": 90}


def _sold(i):
    return {"source": "mercari", "item_id": f"m{i}", "rule_id": 1, "name": f"RTX 5090 #{i}",
            "price": 1_000_000 + i, "first_price": 1_000_000 + i, "sold_at": T - timedelta(hours=i),
            "ship_from": "", "is_deal": 0, "thumb_url": "", "tracked_at": None}


def _render(monkeypatch, n):
    from nicegui import Client, ui
    from nicegui.page import page as _page

    data = {"rules": [RULE], "marks": set(), "states": {1: {"median_price": 1_050_000}},
            "tracked": {1: [_sold(i) for i in range(n)]},
            "samples": {1: [{"rule_id": 1, "source": "mercari", "price": 1_050_000,
                             "sold_at": T, "sample_kind": "scan"}]},
            "live": []}
    monkeypatch.setattr(wui, "_load_sold", lambda: data)
    monkeypatch.setattr(wui.store, "get_settings", lambda force=False: {"stale_hide_hours": 24})
    ctx = Client(_page(f"/_t_sold_{n}"))
    with ctx:
        host = ui.element("div")
        with host:
            wui.sold_view.func()
    return ctx, host


def _rows(host):
    return [e for e in host.descendants() if "rw-item" in e.classes]


def test_先画最近10件_点了再画其余的(monkeypatch):
    from nicegui import ui
    ctx, host = _render(monkeypatch, 25)
    with ctx:
        assert len(_rows(host)) == wui.SOLD_FIRST
        btn = next(e for e in host.descendants() if isinstance(e, ui.button) and "更早" in e.text)
        assert btn.text == "显示更早的 15 件"
        for lid, lst in list(btn._event_listeners.items()):
            if lst.type == "click":
                btn._handle_event({"listener_id": lid, "args": {}})
        assert len(_rows(host)) == 25
        assert not any(isinstance(e, ui.button) and "更早" in e.text for e in host.descendants()), \
            "画完了按钮就该没了"


def test_不到10件就没有那个按钮_每条规则有一张分布图(monkeypatch):
    from nicegui import ui
    ctx, host = _render(monkeypatch, 3)
    with ctx:
        assert len(_rows(host)) == 3
        assert not any(isinstance(e, ui.button) and "更早" in e.text for e in host.descendants())
        charts = [e for e in host.descendants() if isinstance(e, ui.echart)]
        assert len(charts) == 1
        names = [s["name"] for s in charts[0].options["series"]]
        assert names == ["メルカリ 成交"]
        lines = charts[0].options["series"][0]["markLine"]["data"]
        assert [x["name"] for x in lines] == ["中位", "捡漏线"]
