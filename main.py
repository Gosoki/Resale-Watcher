"""入口：一个进程里跑「轮询线程 + NiceGUI 面板」。

    ./run.sh start     后台启动
    ./run.sh fg        前台启动（调试用，日志直接打屏幕）

轮询在后台线程里跑，面板在主线程。两边都通过 db/store.py 的短连接读写数据库，
不共享任何可变状态，所以不需要加锁 —— 唯一共享的是各数据源的客户端实例
（sources.all_sources() 是进程内单例），每个实例自带一把锁保证本源串行发请求。
"""
import asyncio
import base64
import logging
import sys
import threading
import time
from datetime import datetime
from logging.handlers import RotatingFileHandler

from nicegui import app, ui

import config
import sources
from core import poller
from db import store
from web import ui as webui


def setup_logging(console: bool | None = None) -> None:
    """console=None：有终端才往屏幕打（守护进程用）。True：强制打屏幕（前台命令用）。"""
    config.LOG_DIR.mkdir(exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
    # 【日志时间也按 JST 写】默认跟着机器时区走，而 NAS 的容器是 UTC —— 日志比库里、面板上的
    # 时间整整慢 9 小时，对着「10-27 03:00 推了一条」去翻日志，翻到的是 9 小时前的事。
    fmt.converter = lambda t: datetime.fromtimestamp(t, config.JST).timetuple()
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    # 【只在真有终端时才往屏幕打】后台启动时 run.sh 把 stdout/stderr 也重定向进了
    # watch.log，而下面的 FileHandler 写的正是同一个文件 —— 两个 handler 各写一遍，
    # 日志里每条消息都会出现两次。前台跑（./run.sh fg）时 stderr 是 TTY，照常打屏幕。
    # `./run.sh once` 这类前台命令显式传 console=True：它们的输出不会被重定向进
    # watch.log，所以不会重复，而管道里（比如塞进 cron 或 tee）也得看得见结果。
    if console or (console is None and sys.stderr.isatty()):
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)
    fh = RotatingFileHandler(config.LOG_DIR / "watch.log", maxBytes=5_000_000,
                             backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)
    # httpx 每发一个请求打一行 INFO。我们本来就是慢速轮询，这些行只会把真正有用的
    # 「降价」「售出」「描述否决」淹掉。
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


class BasicAuth:
    """面板的 HTTP Basic 登录。纯 ASGI 中间件，挡在 NiceGUI 的所有 HTTP 路由前面。

    【密码在设置页里设，默认没有】读的是设置项 panel_password（库里存加盐哈希）：留空＝谁都能进，
    这也是默认；填了 10 秒内生效（设置走 10 秒缓存），不用重启。浏览器弹框里的用户名随便填，只认密码。
    【只拦 HTTP，不拦 websocket】浏览器在 websocket 握手时带不带缓存的 Basic 凭据，各家不一致，
    拦了可能把自己挡在外面。放过它也不留口子：NiceGUI 的 socket 连接要用页面里下发的
    client_id，而拿到页面本身就得先过这一关。
    【对过的记下来】pbkdf2 故意算得慢（一次约 0.1 秒），而一个页面要拉十几个静态文件，
    每个都带着同一个 Authorization 头。记的是「这串哈希 + 这个头」，改了密码自然全部作废。
    """

    def __init__(self, app, stored=None):
        self.app = app
        self.stored = stored or _stored_password
        self.ok: set[tuple[str, str]] = set()

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            want = self.stored()
            if want is None:
                # 读不到设置：不知道有没有设密码，就别开门（见 _stored_password）
                await _reply(send, 503, "数据库暂时连不上，稍后刷新")
                return
            if want:
                got = dict(scope.get("headers") or []).get(b"authorization", b"").decode("latin-1")
                if (want, got) not in self.ok:
                    # 【没带凭据的直接拒，不去算哈希】pbkdf2 一次几十毫秒，浏览器第一次打开、
                    # 局域网里的扫描器、健康检查都是这种请求，每个都算一遍等于白白卡事件循环。
                    # 【算哈希放进线程】它跑在事件循环上的话，算的那几十毫秒里所有面板会话一起停。
                    if not got.startswith("Basic ") or not await asyncio.to_thread(
                            store.check_password, _basic_password(got), want):
                        await _reply(send, 401, "需要登录", (
                            b"www-authenticate", b'Basic realm="Resale Watcher", charset="UTF-8"'))
                        return
                    if len(self.ok) > 100:
                        self.ok.clear()
                    self.ok.add((want, got))
        await self.app(scope, receive, send)


def _stored_password() -> str | None:
    """设置里的面板密码（哈希）；读设置失败、手上只有默认值时返回 None ——
    默认值里密码是空的，拿它当真就是「库一抖，门就开」。"""
    s = store.get_settings()
    if s.get("_degraded"):
        return None
    return s.get("panel_password") or ""


async def _reply(send, status: int, text: str, *headers) -> None:
    await send({"type": "http.response.start", "status": status, "headers": [
        *headers, (b"content-type", b"text/plain; charset=utf-8")]})
    await send({"type": "http.response.body", "body": text.encode()})


def _basic_password(header: str) -> str:
    """从「Basic base64(用户名:密码)」里取出密码；格式不对就是空串（对不上任何密码）。"""
    if not header.startswith("Basic "):
        return ""
    try:
        raw = base64.b64decode(header[6:], validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return ""
    return raw.partition(":")[2]


STARTUP_RETRY_SEC = (5, 15, 30, 60)


def init_db(log, sleep=time.sleep) -> None:
    """建表 / 同步表结构 / 写默认设置。连接在启动时卡住或连不上，就换新连接重试几次。

    【为什么不直接退出交给 systemd】原先是一出错进程就退、systemd 10 秒后再拉起来。
    2026-10-16 NAS 到数据库的网络（路由器硬件转发的 bug）会把连发十几条查询的连接掐死，
    服务就这么转了 270 多圈，日志里全是同一段 traceback，看不出它在等什么。
    数据库那台机器重启的那几分钟也是一样。这里在进程内重试：每次都是新连接
    （出错的连接已经在 store.conn() 里丢掉了），日志写明第几次、等多久。
    【只重试连接类错误】SQL 写错、表结构冲突这类重试也没用的，照常直接抛出。
    """
    for i, wait in enumerate((*STARTUP_RETRY_SEC, None), 1):
        try:
            store.init_schema()
            return
        except store.CONN_ERRORS as e:
            if wait is None:
                raise
            log.warning("启动时连数据库失败（第 %d 次）：%s —— %d 秒后换新连接重试", i, e, wait)
            sleep(wait)


def main() -> None:
    setup_logging()
    log = logging.getLogger("main")

    init_db(log)
    if not store.get_rules():
        log.warning("一条规则都没有 —— 跑 `./run.sh seed` 写入两条起步规则，或到面板上新建。")

    log.info("数据源：%s", "、".join(f"{v.name}({k})" for k, v in sources.all_sources().items()))
    stop = threading.Event()
    thread = threading.Thread(target=poller.loop, args=(stop,), name="poller", daemon=True)
    # 看门狗：轮询线程卡死时唯一还能出声的东西。理由见 poller.watchdog。
    dog = threading.Thread(target=poller.watchdog, args=(stop,), name="watchdog", daemon=True)

    app.on_startup(thread.start)
    app.on_startup(dog.start)
    app.on_shutdown(stop.set)
    # 【关机时主动放租约】轮询线程可能正卡在一轮扫描中间、来不及走到自己的 release()，
    # 进程一退它就没了。这里在主线程再放一次，两处都放是双保险 —— 少一处就是
    # ./run.sh restart 之后白等 10 分钟。
    app.on_shutdown(poller.release)

    webui.create()
    app.add_middleware(BasicAuth)
    if store.get_settings().get("panel_password"):
        log.info("面板已启用登录（设置页里的 panel_password）")
    elif config.WEB_HOST not in ("127.0.0.1", "localhost", "::1"):
        log.warning("面板监听 %s、没设登录密码 —— 内网里谁打开都能改规则、改推送地址。"
                    "需要的话到设置页「面板显示」里填 panel_password", config.WEB_HOST)
    log.info("面板 http://%s:%d", config.WEB_HOST, config.WEB_PORT)
    ui.run(host=config.WEB_HOST, port=config.WEB_PORT, title="Resale Watcher",
           favicon="🔍", reload=False, show=False)


# NiceGUI 在某些启动方式下会以 __mp_main__ 重新导入本模块，两个名字都要认
if __name__ in {"__main__", "__mp_main__"}:
    main()
