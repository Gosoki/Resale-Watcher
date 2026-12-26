"""推送。

【为什么这条路径值得测】它的两种失败都很难在日志里看出来：
  发不出去 —— JSON 模板被商品标题里的引号撑破，对方回 400，
              日志里只有一个没头没尾的状态码
  发太多了 —— 刚填上 notify_url 那一刻库里几十件老命中一起轰出去，
              人被淹一次就再也不开推送了
下面这几条锁的就是这两件事，外加「推送坏了不能拖垮抓取」。
"""
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config  # noqa: E402
from core import notify  # noqa: E402

RULE = {"id": 1, "name": "RTX 5090 单卡"}


def item(**kw):
    base = {"source": "mercari", "item_id": "m1", "rule_id": 1, "name": "RTX 5090",
            "price": 700000, "is_deal": 1, "deal_pct": 85, "bid_count": None,
            "thumb_url": "https://cdn/thumb.jpg"}
    return {**base, **kw}


class FakeStore:
    """只实现 notify 真正用到的那几个方法。"""

    def __init__(self, settings, rows, final=()):
        self.settings, self.rows, self.final = settings, rows, list(final)
        self.marked = []
        self.marked_final = []
        self.final_asked = []            # pending_final 被问过几次、用的什么窗口

    def get_settings(self):
        return self.settings

    def pending_notify(self, rule_id, only_deal, redrop_pct=0, fresh_hours=0):
        self.redrop_asked = redrop_pct
        self.fresh_asked = fresh_hours
        return [r for r in self.rows if r["is_deal"]] if only_deal else list(self.rows)

    def pending_final(self, rule_id, minutes, fresh_hours=0):
        self.final_asked.append(minutes)
        return list(self.final)

    def mark_notified(self, rows):
        self.marked.extend(rows)

    def mark_final_notified(self, rows):
        self.marked_final.extend(rows)

    def get_state(self, rule_id):
        return {"median_price": 820000}


# 【每次 run() 都把真 sleep 换掉】push_new 两条之间要等 1.2 秒（Slack 限 1 条/秒）。
# 不换的话光"推 5 条"那个用例就要跑 5 秒 —— 实测整套测试从 0.56s 涨到 9.02s，
# 而慢测试的下场是被人加 skip。换成记录器，顺便拿它断言间隔够不够。
SLEPT: list[float] = []


class _NoSleep:
    @staticmethod
    def sleep(seconds):
        SLEPT.append(seconds)


def run(monkeypatch_target, settings, rows, sender=None, final=()):
    """装好假的 store 和假的 post，跑一次 push_new，返回 (发出去的内容, FakeStore)。"""
    sent = []
    fake = FakeStore(settings, rows, final)
    SLEPT.clear()
    monkeypatch_target["store"], monkeypatch_target["post"] = notify.store, notify.post
    saved_time = notify.time
    notify.store = fake
    notify.post = sender or (lambda url, tpl, text, thumb="", parts=None: sent.append((url, tpl, text)))
    notify.time = _NoSleep
    try:
        n = notify.push_new(RULE)
    finally:
        notify.store, notify.post = monkeypatch_target["store"], monkeypatch_target["post"]
        notify.time = saved_time
    return sent, fake, n


# ---------------------------------------------------------------- JSON 转义

def test_标题里的双引号不会撑破_JSON_模板():
    """日文商品名里带引号并不罕见。直接字符串替换的话对方回 400，
    而日志里只看得到一个状态码，排查方向完全没有线索。"""
    out = notify.render('{"content": "{text}"}', '新品 "未開封" RTX5090')
    import json
    assert json.loads(out)["content"] == '新品 "未開封" RTX5090'


def test_反斜杠和换行也要转义():
    import json
    out = notify.render('{"content": "{text}"}', "第一行\n带反斜杠 C:\\temp")
    assert json.loads(out)["content"] == "第一行\n带反斜杠 C:\\temp"


# ---------------------------------------------------------------- 正文

def test_正文把最要紧的信息放前两行():
    """手机通知栏只看得见前两行：哪条规则、多少钱、为什么算捡漏都得在里面。"""
    lines = notify.compose(RULE, item(), 820000).splitlines()
    assert lines[0] == "📌【RTX 5090 单卡】"
    assert lines[1] == "🟢 捡漏 ¥700,000 · 市价的 85%"
    assert lines[2] == "RTX 5090"
    assert "中位 ¥820,000" in lines[3]
    assert lines[-1].startswith("https://jp.mercari.com/item/")


def test_手动价判出的捡漏不写市价百分比当理由():
    """市价的 114% 和「捡漏」并排，手机上读起来自相矛盾。理由写手动线，百分比放标题下面。"""
    rule = {**RULE, "deal_price": 950_000}
    lines = notify.compose(rule, item(price=900_000, deal_pct=114), 790_000).splitlines()
    assert lines[1] == "🟢 捡漏 ¥900,000 · 低于手动线 ¥950,000"
    assert "市价的 114%" in lines[3] and "中位 ¥790,000" in lines[3]


def test_再跌重推的头一个词是再降():
    lines = notify.compose(RULE, item(price=650_000, deal_pct=79, notified_price=700_000),
                           820000).splitlines()
    assert lines[1].startswith("📉 再降 ¥650,000 · 比上次推送低 ¥50,000")
    assert "市价的 79%" in lines[3]


def test_推过之后涨价的不算再降():
    lines = notify.compose(RULE, item(price=720_000, notified_price=700_000), 820000).splitlines()
    assert lines[1].startswith("🟢 捡漏 ¥720,000")


def test_push_new把再跌阈值传给了查询():
    _, fake, _ = run({}, {"notify_url": "u", "notify_on": "deal", "notify_max_per_round": 5,
                          "notify_redrop_pct": 7}, [item()])
    assert fake.redrop_asked == 7


def test_待推查询要排除剔除的_并带再跌条件():
    """剔掉一件的意思就是"别再拿它烦我"；命中页不显示了、手机上却还在响，会被当成 bug。"""
    from db import store

    sql, params = capture(store.pending_notify, 7, True, 5)
    assert "hidden_item" in sql and "NOT EXISTS" in sql
    assert "notified_price" in sql and "price * 100 <= notified_price * (100 - %s)" in sql
    assert params == (7, 5, 5)
    sql2, _ = capture(store.pending_final, 7, 60)
    assert "hidden_item" in sql2, "快结束提醒也不该推剔除的"


def test_标已推时顺手记下价格():
    from db import store

    sql, _ = capture(store.mark_notified, [{"source": "s", "item_id": "i", "rule_id": 1}])
    assert "notified_price = price" in sql, "不记下推送时的价格，「再跌 N%」就没有基线"
    sql2, _ = capture(store.mark_final_notified, [{"source": "s", "item_id": "i", "rule_id": 1}])
    assert "notified_price" not in sql2, "快结束提醒不是价格基线"

def test_拍卖必须带竞价提示():
    """拍卖的「当前价」只在此刻成立。不写这句，推送就是在误导人。"""
    text = notify.compose(RULE, item(source="yahoo_auction", item_id="z1", bid_count=7), None)
    assert "已 7 次出价" in text and "还会涨" in text


def test_拍卖要同时给剩余时间和绝对截止时间():
    """【两个都得有】推送是躺在通知栏里的静止消息，面板是打开就重算的。
    只写"剩 3 小时"的话，你半夜翻到这条时它可能早就结束了，而消息还写着剩 3 小时；
    只写绝对时间又得自己心算 —— 而拍卖要的就是扫一眼的紧迫感。
    """
    end = config.now() + timedelta(hours=3, minutes=5)
    text = notify.compose(
        RULE, item(source="yahoo_auction", item_id="z1", bid_count=7, end_time=end), None)
    assert "剩 3 小时" in text
    assert f"{end:%m-%d %H:%M} 截止" in text


def test_拍卖没给截止时间时不留半截括号():
    """【源不给 end_time 是会发生的】ヤフオク 的搜索结果就不一定带。
    直接往正文里拼的话会推出一句「（ 截止）」，看着像程序坏了。
    """
    text = notify.compose(
        RULE, item(source="yahoo_auction", item_id="z1", bid_count=7, end_time=None), None)
    assert "截止" not in text and "剩" not in text
    assert "已 7 次出价" in text


def test_非拍卖商品不写截止时间():
    """普通商品没有"到点就没了"这回事，多一行只会稀释前两行。"""
    assert "截止" not in notify.compose(RULE, item(), 820000)


# ---------------------------------------------------------------- 要人核实的提示

def test_描述警示词紧跟在标题后面():
    """面板上是黄色徽标，推送原先一个字都不带 —— 2026-10 推出去的 87 条里 27 条有这个。"""
    lines = notify.compose(RULE, item(desc_warn="マイニング,異音"), 820000).splitlines()
    assert lines[3] == "⚠ 描述含：マイニング,異音"


def test_描述没读到要说清楚警示没生效():
    """不能和「描述干净」混为一谈：没读到＝警示层对这件商品整个失效。"""
    text = notify.compose(RULE, item(desc_warn="(描述未读到)"), 820000)
    assert "描述没读到" in text and "描述含" not in text


def test_低得反常的一口价要提示先核实():
    """2026-10 低于市价 75% 的一口价「捡漏」全是别的东西：外接显卡坞、5080、5090D、游戏本。"""
    lines = notify.compose(RULE, item(price=666_666, deal_pct=61), 1_078_000,
                           suspect_pct=75).splitlines()
    assert lines[3].startswith("⚠ 只有市价的 61%，低得反常")
    # 只是多一句话：照样是捡漏
    assert lines[1].startswith("🟢 捡漏 ¥666,666")


def test_低价提示_拍卖不算_关掉不算_没过线不算():
    auction = item(price=500_000, deal_pct=46, bid_count=3, source="yahoo_auction", item_id="z1")
    assert "低得反常" not in notify.compose(RULE, auction, 1_078_000, suspect_pct=75), \
        "拍卖的当前价本来就低、还会涨"
    assert "低得反常" not in notify.compose(RULE, item(deal_pct=61), 1_078_000, suspect_pct=0)
    assert "低得反常" not in notify.compose(RULE, item(deal_pct=75), 1_078_000, suspect_pct=75)
    assert "低得反常" not in notify.compose(RULE, item(deal_pct=None), None, suspect_pct=75), \
        "没有中位数就无从比较"


def test_push_new把低价提示阈值传进了正文():
    sent, _, _ = run({}, {"notify_url": "u", "notify_on": "deal", "notify_max_per_round": 5,
                          "suspect_low_pct": 75}, [item(deal_pct=61)])
    assert "低得反常" in sent[0][2]


def test_描述还没读要说出来_不能读起来像干净():
    """读描述的预算用完、或者那个源的详情这轮出错时推送照样会发；不写这句就和「查过、没问题」一样。"""
    rule = {**RULE, "check_desc": 1}
    assert "描述还没读" in notify.compose(rule, item(desc_checked=0), 820000)
    assert "描述还没读" not in notify.compose(rule, item(desc_checked=1, desc_warn=""), 820000)
    assert "描述还没读" not in notify.compose({**RULE, "check_desc": 0}, item(desc_checked=0), 820000), \
        "规则关了读描述，就没有「还没读」一说"


def test_待推查询带上了描述警示列():
    from db import store

    assert "desc_warn" in store.NOTIFY_COLS, "少了它推送里就永远没有描述警示"
    assert "desc_checked" in store.NOTIFY_COLS, "少了它分不出「描述还没读」和「描述干净」"


# ---------------------------------------------------------------- 开关与阈值

def test_URL_留空时一个请求都不发():
    sent, fake, n = run({}, {"notify_url": "", "notify_on": "deal"}, [item()])
    assert (sent, fake.marked, n) == ([], [], 0)


def test_只推捡漏时命中但不是捡漏的不推():
    sent, _, n = run({}, {"notify_url": "u", "notify_on": "deal", "notify_max_per_round": 5},
                     [item(item_id="m1", is_deal=0), item(item_id="m2", is_deal=1)])
    assert n == 1 and len(sent) == 1
    assert "m2" in sent[0][2]


def test_notify_on_填_matched_时所有命中都推():
    sent, _, n = run({}, {"notify_url": "u", "notify_on": "matched", "notify_max_per_round": 5},
                     [item(item_id="m1", is_deal=0), item(item_id="m2", is_deal=1)])
    assert n == 2 and len(sent) == 2


def test_积压超过上限时一条都不推但全部标为已推():
    """挡的是"刚填上 URL / 刚重启 / 刚放宽规则"这三种一次性井喷。
    标已推是关键 —— 不标的话下一轮又是同样一堆，永远推不出去也永远刷日志。"""
    rows = [item(item_id=f"m{i}") for i in range(9)]
    sent, fake, n = run({}, {"notify_url": "u", "notify_on": "deal",
                             "notify_max_per_round": 5}, rows)
    assert n == 0 and sent == []
    assert len(fake.marked) == 9


def test_恰好等于上限时正常推():
    rows = [item(item_id=f"m{i}") for i in range(5)]
    sent, fake, n = run({}, {"notify_url": "u", "notify_on": "deal",
                             "notify_max_per_round": 5}, rows)
    assert n == 5 and len(fake.marked) == 5


# ---------------------------------------------------------------- 故障

def test_发送失败也标为已推_不无限重试():
    """一条迟到一小时的提醒没有意义，而对着挂掉的地址每轮重试会一直拖慢抓取。"""
    def boom(url, tpl, text, thumb="", parts=None):
        raise RuntimeError("connection refused")

    sent, fake, n = run({}, {"notify_url": "u", "notify_on": "deal",
                             "notify_max_per_round": 5}, [item()], sender=boom)
    assert n == 0                      # 一条都没发成功
    assert len(fake.marked) == 1       # 但已经标掉了，下轮不会再试


def test_单条发送失败不影响后面几条():
    calls = []

    def flaky(url, tpl, text, thumb="", parts=None):
        calls.append(text)
        if len(calls) == 1:
            raise RuntimeError("第一条挂了")

    rows = [item(item_id=f"m{i}") for i in range(3)]
    _, fake, n = run({}, {"notify_url": "u", "notify_on": "deal",
                          "notify_max_per_round": 5}, rows, sender=flaky)
    assert len(calls) == 3 and n == 2


# ---------------------------------------------------------------- 接线

def test_推送必须接在常驻轮询的路径上():
    """【这条是踩出来的】推送一开始只挂在 run_once 上，而 run_once 只被面板的
    「立即跑一次」和 ./run.sh once 调用 —— 常驻轮询走的是 loop → _run_round。
    于是正常部署方式（./run.sh start / systemd）下推送一条都发不出去，
    而日志、面板、rule_source_state.last_error 全都正常，没有任何线索。

    更坏的一层：后台轮询期间待推的商品一直堆着，等哪天手点一次「立即跑一次」，
    条数几乎必然超过 notify_max_per_round，被整批标成已推、永久丢掉。
    """
    import inspect
    from core import poller

    assert "push_new" in inspect.getsource(poller.finalize), \
        "finalize 里没有推送 —— 两条路径就都推不出去了"
    for fn, name in [(poller.run_once, "run_once"), (poller._run_round, "_run_round")]:
        assert "finalize(" in inspect.getsource(fn), \
            f"{name} 没有调 finalize —— 这条路径上的重判/捡漏/推送全都不会发生"


# ---------------------------------------------------------------- Slack

SLACK_TPL = '{"text": "{text}"}'
# 真正在用的那个（带图）
SLACK_IMG_TPL = ('{"text": "{text}", "blocks": [{"type": "section", "text": '
                 '{"type": "mrkdwn", "text": "{text}"}, "accessory": {"type": "image", '
                 '"image_url": "{thumb}", "alt_text": "商品图"}}]}')


def test_slack模板产出合法JSON():
    """Slack 的 incoming webhook 只认 {"text": "..."}。
    正文里有换行（我们的提醒本来就是 4 行）和日文引号，转义错一个 Slack 就回 400，
    而 post() 的失败是静默的 —— 你只会觉得"最近没捡漏"。"""
    import json

    text = ('🟢 捡漏 | RTX 5090 单卡\n新品"未開封" \\ 特価\n'
            '¥850,000（市价的 106%）\nhttps://jp.mercari.com/item/m1')
    body = notify.render(SLACK_TPL, text)
    assert json.loads(body)["text"] == text, "转义之后必须还原成一模一样的正文"


def test_slack模板不会被标题里的引号撑破():
    """这是 render() 存在的全部理由：日文商品名里「"未開封"」很常见。"""
    import json

    body = notify.render(SLACK_TPL, '【新品】"未開封" RTX5090')
    json.loads(body)          # 解析不了就会抛，测试直接红


def test_商品链接留在正文最后一行():
    """Slack 靠它自动展开带图的预览卡片。挪到中间就不展开了。"""
    row = item(name="RTX 5090")
    text = notify.compose(RULE, row, 820000)
    assert text.rstrip().splitlines()[-1].startswith("http"), \
        "链接必须是最后一行，否则 Slack 不展开预览"


def test_多条推送之间要留够间隔():
    """【Slack 对每个 webhook 限 1 条/秒】超了回 429，而本模块【失败不重试】——
    一轮推 5 条、不停顿连发的话，后面几条直接丢，日志里只有一行 warning，
    而你丢掉的正是"该立刻去看"的那几件。这两条规矩撞在一起才是真问题，
    单看任何一条都不像 bug。"""
    rows = [item(item_id=f"m{i}") for i in range(4)]
    sent, _, n = run({}, {"notify_url": "u", "notify_on": "deal",
                          "notify_max_per_round": 5}, rows)
    assert n == 4
    assert len(SLEPT) == 3, f"4 条之间该等 3 次（第一条不用等），实际等了 {len(SLEPT)} 次"
    assert all(x >= 1.0 for x in SLEPT), f"间隔不能低于 1 秒，实际 {SLEPT}"


def test_只推一条时不白等():
    """只有一条时多睡 1.2 秒纯属浪费 —— 稳态下一轮多半就 0〜1 条。"""
    sent, _, n = run({}, {"notify_url": "u", "notify_on": "deal",
                          "notify_max_per_round": 5}, [item()])
    assert n == 1 and SLEPT == []


# ---------------------------------------------------------------- 缩略图

def test_带图模板把缩略图地址填进去():
    import json

    body = notify.render(SLACK_IMG_TPL, "标题", "https://cdn/x.jpg")
    d = json.loads(body)
    assert d["blocks"][0]["accessory"]["image_url"] == "https://cdn/x.jpg"
    assert d["text"] == "标题", "顶层 text 不能丢 —— 它是手机通知栏显示的内容"


def test_没有缩略图时整个换成纯文本模板():
    """【Slack 对空 image_url 回 400 invalid_blocks】只把 {thumb} 填成空串的话，
    发出去的是 "image_url": ""，整条消息失败 —— 而本模块失败不重试，那件捡漏就丢了。
    实测过：空串确实是 400，正常地址是 200。"""
    import json

    body = notify.render(SLACK_IMG_TPL, "标题", "")
    d = json.loads(body)
    assert "blocks" not in d, "没图时必须退回纯文本，不能发一个空 image_url 出去"
    assert d["text"] == "标题"


def test_缩略图地址也要转义():
    """地址里可能带引号或反斜杠（源站的 URL 什么都有），不转义会把 JSON 撑破。"""
    import json

    json.loads(notify.render(SLACK_IMG_TPL, "t", 'https://cdn/a"b\\c.jpg'))


def test_不带thumb的模板照旧工作():
    """ntfy/Bark/Discord 那些模板里没有 {thumb}，不能因为加了这个功能就退回兜底。"""
    import json

    body = notify.render(SLACK_TPL, "标题", "")
    assert json.loads(body)["text"] == "标题"


def test_推送时把商品的缩略图传下去():
    """pending_notify 取了 thumb_url，push_new 必须真的把它交给 post ——
    漏传的话每条都会走兜底，图永远出不来，而且不报错。"""
    got = []
    rows = [item(thumb_url="https://cdn/y.jpg")]
    run({}, {"notify_url": "u", "notify_on": "deal", "notify_max_per_round": 5}, rows,
        sender=lambda url, tpl, text, thumb="", parts=None: got.append(thumb))
    assert got == ["https://cdn/y.jpg"]


def capture(fn, *args):
    """把 store 真正发给驱动的 (SQL, 参数) 截下来。不连库。

    【为什么不用扫源码那一套】原先这几条守卫是 inspect.getsource + 查子串。
    那种守卫对【参数顺序写反】和【timedelta 单位写错】天生看不见 ——
    源码里每个字符串都还在，守卫全绿，而功能已经死透了。
    而且剥注释只剥得掉 # 开头的行，剥不掉 docstring：pending_final 的
    docstring 里原样写着好几个待查的条件名，哪天有人在那段话里提一句 SELECT，
    切点就落进 docstring，守卫立刻变成它自己警告过的那种恒真断言。
    截真 SQL 没有这两个问题：注释和 docstring 根本不在里面。
    """
    from db import store

    got = {}
    saved_q, saved_e = store.query, store.execute
    store.query = lambda sql, params=None: got.update(sql=sql, params=params) or []
    store.execute = lambda sql, params=None: got.update(sql=sql, params=params)
    try:
        fn(*args)
    finally:
        store.query, store.execute = saved_q, saved_e
    return got["sql"], got["params"]


def test_两条待推查询都要带上正文要用的列():
    """【上面那些用例是假 store，盯不住真 SQL】少 SELECT 一列，push_new 拿到的
    row 里就没有那个键，正文悄悄少一块 —— 不报错、不进日志：
      thumb_url 缺 → 每条都走兜底，图永远出不来
      end_time  缺 → 拍卖推送里没有截止时间，而那是拍卖最要紧的一个数
    同类的坑栽过一次：revalidate 漏了 seller_id，导致拉黑在同一轮里被自己撤销。

    【两条查询都要查】它们喂的是同一个 compose。只在一边加列的话，另一批推送
    静默少一块 —— 而两条消息长得几乎一样，你只会觉得"有时候有图有时候没有"。
    """
    from db import store

    for fn, args in [(store.pending_notify, (7, True)), (store.pending_final, (7, 60))]:
        sql, _ = capture(fn, *args)
        assert "thumb_url" in sql, f"{fn.__name__} 少了 thumb_url，推送里的图会永远缺席"
        assert "end_time" in sql, f"{fn.__name__} 少了 end_time，拍卖推送里没有截止时间"


def test_快结束提醒的SQL必须挡住这些():
    """这条查询的每个条件都对应一种"发错了"，而推出去了是撤不回来的。"""
    from db import store

    sql, _ = capture(store.pending_final, 7, 60)
    for cond, why in [
        ("matched = 1", "会推已经被规则判掉的旧货"),
        ("status = 'on_sale'", "卖掉的也会提醒"),
        ("is_deal = 1", "会提醒已经被抬出捡漏线的拍卖，等于催你冲动出价"),
        ("bid_count IS NOT NULL", "会把没有截止时间的普通商品也算进来"),
        ("end_time > %s", "已经结束的也会提醒"),
        ("end_time <= %s", "窗口没有上界，还剩三天的也会立刻收到「快结束」，"
                           "而且顺手把 final_notified_at 烧掉，真到点时反而不推"),
        ("final_notified_at IS NULL", "同一件会每轮提醒一次，直到它结束"),
        ("notified_at IS NOT NULL", "没推过第一条的会直接收到「快结束」"),
        ("DATE_SUB(end_time", "最后半小时才变成捡漏的会被连推两条，只隔几分钟"),
    ]:
        assert cond in sql, f"pending_final 少了 {cond} —— {why}"


def test_快结束窗口的三个时间量必须算对():
    """【这是假 store 最大的一块盲区】上面那些用例里 pending_final 是手喂的
    假数据，minutes 传下去之后从不参与任何计算 —— 而这个功能的全部语义就是
    now / end_time / minutes 三者的关系。它们写错时源码里每个字符串都还在：

      两个边界写反      → end_time > 未来 AND end_time <= 现在，恒空。
                          一条都发不出去，不报错、不进日志，和"最近没有快结束
                          的捡漏"长得一模一样，你永远不会发现。
      单位写成 hours    → 窗口大 60 倍，两天半内结束的全被当成快结束推掉，
                          还顺手把 final_notified_at 烧掉，真到点时反而不推。
    """
    from db import store

    before = config.now()
    sql, params = capture(store.pending_final, 7, 60)
    after = config.now()

    rid, lo, hi, mins, since, since2 = params
    assert since is None and since2 is None, "没传 fresh_hours 就不该限新鲜度"
    assert rid == 7
    assert before <= lo <= after, "窗口下界不是「现在」—— 多半是两个边界传反了"
    assert hi - lo == timedelta(minutes=60), f"窗口不是 60 分钟，是 {hi - lo}"
    assert mins == 60, "DATE_SUB 用的分钟数和窗口对不上"
    # 参数是按位置填进去的：SQL 里下界必须排在上界前面，否则上面那两个值会填反
    assert sql.index("end_time > %s") < sql.index("end_time <= %s")


def test_太久没见到的不推_和命中页撤下同一个口径():
    """10-16 改完规则那一轮，两件 09-22 之后再没出现过的 Shops 商品被当场推到手机上，晚了 24 天。"""
    from db import store

    before = config.now()
    sql, params = capture(store.pending_notify, 7, True, 5, 24)
    assert "last_seen_at >= %s" in sql
    assert params[:3] == (7, 5, 5)
    assert before - timedelta(hours=24) - timedelta(seconds=5) <= params[3] <= before - timedelta(hours=23)
    sql2, params2 = capture(store.pending_final, 7, 60, 24)
    assert "last_seen_at >= %s" in sql2 and params2[4] == params2[5] is not None


def test_push_new把撤下时间传给了两条待推查询():
    _, fake, _ = run({}, {"notify_url": "u", "notify_on": "deal", "notify_max_per_round": 5,
                          "stale_hide_hours": 24}, [item()])
    assert fake.fresh_asked == 24


def test_两个推送时间戳各自写各自的列():
    """【这两行是全项目最容易复制粘贴写反的形状】上下紧挨着、只差一个字符串
    字面量，而且 _mark_pushed 是把列名拼进 SQL 的，写反了照样跑得通。
      标反成 notified_at       → final_notified_at 永远是 NULL，同一件拍卖
                                 每一轮都被提醒一次，直到它结束，一小时几十条
      标反成 final_notified_at → 第一条永远标不上，每轮重推同一批，很快撞上
                                 notify_max_per_round 被整批烧掉
    上面那条行为用例只看得到 notify 调了哪个方法名，看不到这里传了哪个列。
    """
    from db import store

    rows = [{"source": "s", "item_id": "i", "rule_id": 1}]
    assert "SET notified_at = %s" in capture(store.mark_notified, rows)[0]
    assert "SET final_notified_at = %s" in capture(store.mark_final_notified, rows)[0]


# ------------------------------------------------------- 拍卖快结束的第二条

def auction(**kw):
    """一件已经推过第一条、现在只剩不到一小时的捡漏拍卖。"""
    return item(source="yahoo_auction", item_id="z9", bid_count=12,
                end_time=config.now() + timedelta(minutes=40), **kw)


ON = {"notify_url": "u", "notify_on": "deal", "notify_max_per_round": 5,
      "notify_final_min": 60}


def test_快结束的捡漏拍卖会再推一条():
    sent, fake, n = run({}, ON, [], final=[auction()])
    assert n == 1 and len(sent) == 1
    assert fake.final_asked == [60]


def test_第二条的头一个词必须和第一条不一样():
    """【不换词就白推了】两条正文其余部分几乎一模一样 —— 商品名、价格、链接
    全都一致。你在通知栏里看到的是"又是它"，顺手就划掉了，而这一条恰恰是
    唯一一条"现在不点就真没了"。
    """
    first = notify.compose(RULE, auction(), 820000).splitlines()
    second = notify.compose(RULE, auction(), 820000, final=True).splitlines()
    assert first[1] != second[1]
    assert second[1].startswith("⏰"), "通知栏看得见前两行，区别必须在第二行里"


def test_第二条标的是另一个时间戳():
    """【标错列就只剩一种结果】标回 notified_at 的话 final_notified_at 永远是
    NULL，这件商品会每一轮都被提醒一次，直到它结束 —— 一小时几十条。
    """
    a = auction()
    _, fake, _ = run({}, ON, [], final=[a])
    assert fake.marked_final == [a] and fake.marked == []


def test_提醒关掉时一次都不查():
    """0＝关闭。查了不发也不行：那是每轮每条规则一次白跑的查询。"""
    _, fake, n = run({}, {**ON, "notify_final_min": 0}, [item()])
    assert fake.final_asked == [] and n == 1


def test_新命中井喷不能把快结束提醒一起吞掉():
    """【这是分开判上限的全部理由】放宽一次规则就有几十件新命中，
    而同一轮里那条「还剩 20 分钟」恰恰是最不能丢的。
    """
    flood = [item(item_id=f"m{i}") for i in range(9)]
    a = auction()
    sent, fake, n = run({}, ON, flood, final=[a])
    assert n == 1, "新命中撞了上限，快结束提醒也跟着被跳过了"
    assert "⏰" in sent[0][2]
    assert fake.marked == flood and fake.marked_final == [a]


def test_两批之间也要留够间隔():
    """【GAP 按"上一条发出去多久"算】分两个循环发的话，第二批的头一条不等，
    会和第一批的末条挤在同一秒里出去 —— 正好撞上 Slack 的 1 条/秒。
    """
    sent, _, n = run({}, ON, [item()], final=[auction()])
    assert n == 2
    assert SLEPT == [notify.GAP], f"两批之间没等：{SLEPT}"


# ---------------------------------------------------------------- 瞬时失败不标已推

def _sender_raising(exc):
    def send(url, tpl, text, thumb="", parts=None):
        raise exc
    return send


def test_瞬时失败的不标已推_下一轮再试():
    """Slack 抽风五分钟就把那件捡漏永久丢掉，太亏。"""
    rows = [item(item_id="m1"), item(item_id="m2")]
    exc = notify.PushFailed("HTTP 503", transient=True)
    _, fake, n = run({}, {"notify_url": "u", "notify_on": "deal", "notify_max_per_round": 5},
                     rows, sender=_sender_raising(exc))
    assert n == 0 and fake.marked == [], "瞬时失败不该标已推"


def test_地址坏了的照旧标已推不重试():
    rows = [item(item_id="m1")]
    exc = notify.PushFailed("HTTP 404", transient=False)
    _, fake, _ = run({}, {"notify_url": "u", "notify_on": "deal", "notify_max_per_round": 5},
                     rows, sender=_sender_raising(exc))
    assert fake.marked == rows


def test_post把状态码分成瞬时和永久():
    import httpx

    class R:
        def __init__(self, code): self.status_code, self.text = code, "x"
    saved = notify.httpx.post
    try:
        for code, transient in ((429, True), (503, True), (500, True), (404, False), (400, False), (401, False)):
            notify.httpx.post = lambda *a, **k: R(code)
            try:
                notify.post("u", "", "t")
            except notify.PushFailed as e:
                assert e.transient is transient, f"HTTP {code} 应该 transient={transient}"
            else:
                raise AssertionError(f"HTTP {code} 应该抛")
        def boom(*a, **k): raise httpx.ConnectError("boom")
        notify.httpx.post = boom
        try:
            notify.post("u", "", "t")
        except notify.PushFailed as e:
            assert e.transient is True, "网络错误是瞬时的"
    finally:
        notify.httpx.post = saved


def test_疑似预留的要在标题后面说出来():
    lines = notify.compose(RULE, item(name="MA様 1/2 124万円 ASUS ROG ASTRAL RTX 5090"), 820000,
                           reserved_pattern=r"^.{0,15}?様").splitlines()
    assert lines[3].startswith("⚠ 标题像是给某个买家预留的")
    assert "预留" not in notify.compose(RULE, item(name="MA様 1/2"), 820000), "没给规则就不提示"


def test_push_new把预留规则传进了正文():
    sent, _, _ = run({}, {"notify_url": "u", "notify_on": "deal", "notify_max_per_round": 5,
                          "reserved_pattern": "様"}, [item(name="MA様 RTX 5090")])
    assert "预留" in sent[0][2]


def test_同一件商品在别的规则下推过就不再推():
    """「5090 单卡」和「5090 整机」会同时命中同一张卡，原先两条规则各推一遍（实测 3 件）。"""
    from db import store

    sql, _ = capture(store.pending_notify, 7, True, 0)
    assert "o.rule_id <> item.rule_id" in sql and "o.notified_at IS NOT NULL" in sql
    assert "o.source = item.source" in sql and "o.item_id = item.item_id" in sql


# ---------------------------------------------------------------- 按关键词排版

def slack(row, rule=RULE, thumb="https://cdn/x.jpg", median=820000, **kw):
    import json

    f = notify.fields(rule, row, median, **kw)
    return json.loads(notify.render(config.SLACK_BODY, notify.plain(f), thumb, f))


def test_设置说明里的_Slack_模板_填出来就是要的样子():
    row = item(source="yahoo_auction", item_id="1257785850", price=478_000, deal_pct=93, bid_count=0,
               name="【正常稼働確認済み】PNY RTX 4090")
    d = slack(row, {"name": "RTX 4090 单卡", "deal_price": 600_000}, median=510_000)
    top, card = d["blocks"]
    els = top["elements"][0]["elements"]
    assert "".join(e["text"] for e in els) == "📌【RTX 4090 单卡】\n🟢 捡漏 ¥478,000 · 低于手动线 ¥600,000"
    assert els[0]["style"] == {"bold": True}
    assert [e["text"] for e in els if e.get("style", {}).get("underline")] == ["¥478,000"]
    assert card["text"]["text"].splitlines() == [
        "【正常稼働確認済み】PNY RTX 4090", "市价的 93% · 中位 ¥510,000", "🔨 拍卖 · 已 0 次出价 · 还会涨",
        "🔗 <https://page.auctions.yahoo.co.jp/jp/auction/1257785850"
        "|page.auctions.yahoo.co.jp/jp/auction/1257785850>"]
    assert card["accessory"]["image_url"] == "https://cdn/x.jpg"
    assert d["text"].startswith("📌【RTX 4090 单卡】\n🟢 捡漏 ¥478,000"), "手机通知栏显示的是顶层 text"
    assert config.SLACK_BODY in config.SETTINGS_SPEC["notify_body"][2], "说明里要能照抄到"


def test_没有理由可说时_不会发出空的文字块():
    """Slack 的 text 元素不收空串，整条会回 400；没有中位数、又不是捡漏时 {why} 正好是空的。"""
    d = slack(item(is_deal=0, deal_pct=None), median=None)
    els = d["blocks"][0]["elements"][0]["elements"]
    assert all(e["text"] for e in els)
    assert d["text"].splitlines()[1] == "命中 ¥700,000", "纯文本那份不留尾巴空格"


def test_告警不是商品_自动只发正文():
    """「轮询已停」「某个源抓不到」走同一个模板，但没有价格、链接这些：不能把 {price} 原样发出去。"""
    import json

    assert json.loads(notify.render(config.SLACK_BODY, "⚠ 轮询已停")) == {"text": "⚠ 轮询已停"}
    assert json.loads(notify.render('{"content": "{rule} {why}"}', "⚠ 轮询已停")) == {"text": "⚠ 轮询已停"}


def test_标题里带着关键词的样子_不会被再替换一次():
    d = slack(item(name='{price} "未開封" {url}'))
    assert d["blocks"][1]["text"]["text"].startswith('{price} "未開封" {url}\n')


def test_push_new把拆开的几块传给了post():
    got = []
    run({}, {"notify_url": "u", "notify_on": "deal", "notify_max_per_round": 5}, [item()],
        sender=lambda url, tpl, text, thumb="", parts=None: got.append((text, parts)))
    text, parts = got[0]
    assert parts["price"] == "¥700,000" and text == notify.plain(parts)


def test_真正发出去的那一步也带着拆开的几块(monkeypatch):
    """post 漏传给 render 的话不报错，每条都悄悄退回纯文本，加粗、下划线、商品图全没了。"""
    import json

    sent = []
    monkeypatch.setattr(notify.httpx, "post", lambda url, content, **k: sent.append(json.loads(content))
                        or type("R", (), {"status_code": 200})())
    f = notify.fields(RULE, item(), 820000)
    notify.post("u", config.SLACK_BODY, notify.plain(f), "https://cdn/x.jpg", f)
    assert sent[0]["blocks"][0]["elements"][0]["elements"][2]["text"] == "¥700,000"
