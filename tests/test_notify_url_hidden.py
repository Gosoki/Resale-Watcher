"""推送地址（Slack webhook）一个字都不下发给浏览器。

【起因】原先是 password 输入框：只是前端遮挡，值是元素属性，整串经 websocket 发到浏览器，
开发者工具里、点一下「眼睛」都能看到 —— 而面板在 190 上对整个内网开着。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from web import ui as wui  # noqa: E402

URL = "https://hooks.slack.com/services/T000AAAA/B000BBBB/abcdefghijklmnopQRST"


def test_只露主机名和末4位():
    assert wui.mask_url(URL) == "hooks.slack.com/…QRST"
    assert wui.mask_url("") == ""


def test_设置行渲染出来_任何属性里都没有整串地址():
    from nicegui import Client, ui
    from nicegui.page import page as _page

    with Client(_page("/_t_notify_url")):
        host = ui.element("div")
        with host:
            wui._setting_row({"k": "notify_url", "v": URL, "type": "str", "note": "", "default": ""},
                             "推送地址", {})
        dumped = repr([(e.props, getattr(e, "value", None), getattr(e, "text", None))
                       for e in host.descendants()])
    assert "abcdefghijklmnop" not in dumped and "T000AAAA" not in dumped
    assert "hooks.slack.com/…QRST" in dumped, "提示里要露出能认出来的那一点"


def test_登录密码那一行也不回显库里的东西():
    from nicegui import Client, ui
    from nicegui.page import page as _page
    from db import store

    stored = store.hash_password("hunter2")
    with Client(_page("/_t_panel_pw")):
        host = ui.element("div")
        with host:
            wui._setting_row({"k": "panel_password", "v": stored, "type": "str", "note": "", "default": ""},
                             "面板登录密码", {})
        dumped = repr([(e.props, getattr(e, "value", None)) for e in host.descendants()])
    assert stored.split("$")[-1] not in dumped and "已设置" in dumped
