"""面板登录（main.BasicAuth）。

【为什么要有】面板没有别的鉴权，190 上监听 0.0.0.0：内网里谁打开都能删规则（连同历史数据）、
改推送地址，还能从设置页读出 Slack webhook 原文（password 输入框只是前端遮挡，值照样下发）。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from starlette.applications import Starlette  # noqa: E402
from starlette.responses import PlainTextResponse  # noqa: E402
from starlette.routing import Route  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

import main  # noqa: E402


def _client():
    inner = Starlette(routes=[Route("/", lambda r: PlainTextResponse("面板"))])
    inner.add_middleware(main.BasicAuth, user="u", password="p@ss 日本")
    return TestClient(inner)


def test_没带账号或账号不对_一律401并要求登录():
    c = _client()
    r = c.get("/")
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Basic")
    assert c.get("/", auth=("u", "bad")).status_code == 401
    assert c.get("/", auth=("x", "p@ss 日本")).status_code == 401


def test_账号对了照常放行_密码里有空格和非ASCII也行():
    import base64
    tok = base64.b64encode("u:p@ss 日本".encode()).decode()
    r = _client().get("/", headers={"Authorization": f"Basic {tok}"})
    assert r.status_code == 200 and r.text == "面板"
