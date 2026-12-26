"""数据源抽象。

每个源自己负责「怎么搜、怎么解析」，这一层统一管住所有源都要守的事：
全局串行、请求间随机间隔、429/403 指数退避、连续失败熔断、每日请求总量保险丝。

【每个源的限速状态是独立的】退避档位、上次请求时间、锁都是实例级，Mercari 的
连续失败不会让 Yahoo 进入退避。但要清楚：轮询只有【一条线程】，串行遍历
规则×源，而退避是在这条线程里真的 sleep 的 —— 所以 Mercari 退避 300 秒期间，
Yahoo 那一轮确实会被顺延。这是"全局串行、绝不并发"这个前提的必然代价，
换来的是任何时刻对外只有一个请求在飞。别把"状态独立"读成"时间上互不影响"。

每日总量上限是【跨源合计】的一个数 —— 那管的是「今天一共对外发了多少请求」。
"""
import logging
import random
import threading
import time
from abc import ABC, abstractmethod
from datetime import datetime

import httpx

import config
from db import store

log = logging.getLogger("source")

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36")


class RateLimited(Exception):
    """被限流/拒绝。调用方应当结束本轮，不要重试。"""


class DailyLimitReached(Exception):
    """当天请求总量到顶。"""


class SourceBroken(Exception):
    """平台正常返回了页面，我们却解析不出东西 —— 多半是对方改版了。

    【为什么要单独一类，不能当成"搜到 0 件"】2026-10 ヤフオク 把搜索页换成了新版，
    旧解析器在新页面上一件都认不出来，却照常返回「0 件、已翻到底」。上层信以为真，
    把库里所有在售商品都当成「失踪」，每轮拉详情去核实：9 小时 1595 个请求，
    占了全部请求的六成，而新上架的商品一件都没抓到。
    抛这个异常的效果：本轮这个源不做售出对账（不会去核实一堆其实还在卖的商品），
    错误写进面板，持续不恢复就推送告警（见 core/poller.py 的源健康检查）。
    """


class Source(ABC):
    key: str = ""          # 落库用的短名，如 mercari / yahoo_flea
    name: str = ""         # 面板上显示的名字
    newest_first = False   # newest() 能不能一个请求就看到新货。能的才做新品检查（见 poller.probe_new）

    def __init__(self) -> None:
        self._client = httpx.Client(http2=True, timeout=20.0, follow_redirects=True)
        # 每个源一把自己的锁：保证本源串行（面板手动试跑不会和轮询线程撞在一起），
        # 同时不牵连别的源。
        self._lock = threading.Lock()
        self._last_at = 0.0
        self._fails = 0

    # ------------------------------------------------------------ 子类实现

    @abstractmethod
    def search(self, keyword: str, *, sold: bool = False, page_token: str = "") -> dict:
        """返回 {'items': [snap…], 'next': str, 'total': int}。

        snap 必须包含：source/item_id/name/price/status/condition_id/item_type/
        category_id/brand_name/seller_id/thumb_url/listed_at/updated_at_src
        """

    def newest(self, keyword: str, price_min: int = 0) -> dict:
        """最新上架的一页，返回形状同 search。只有 newest_first 的源才会被问到。

        price_min 是用这个关键词的几条规则里最低的价格下限，0＝没有。搜索本来就按上架时间
        倒序的源用不着它；排序靠不住的源拿它把结果缩到一页装得下。
        """
        return self.search(keyword)

    @abstractmethod
    def detail(self, item_id: str) -> dict | None:
        """返回 {'description','price','name','status','ship_from','bid_count'}；已删除返回 None。

        bid_count 只有拍卖有（ヤフオク），别的源恒为 None —— None 的意思是
        「这不是拍卖」，0 的意思是「是拍卖但还没人出价」，两者不能混。

        ship_from 是发货地都道府县（如「東京都」），取不到就给空串 ——
        三个源都【只在详情里】给这个字段，搜索结果里一律没有。
        """

    @abstractmethod
    def item_url(self, item_id: str) -> str:
        """商品页地址，面板上点标题跳过去。"""

    def _headers(self, method: str, url: str) -> dict:
        """默认头。需要签名的源（如 Mercari 的 DPoP）覆盖这个方法。"""
        return {"user-agent": UA, "accept": "*/*", "accept-language": "ja,en;q=0.9"}

    # ------------------------------------------------------------ 公共的请求纪律

    @property
    def limited(self) -> bool:
        """上一次请求被限流或拒绝了，之后还没成功过。附加的请求（新品检查）这时候不该再去撞。"""
        return self._fails > 0

    def _pace(self) -> None:
        """本源两次请求之间的随机间隔。以「上次请求结束」为基准，不是固定睡 N 秒。"""
        st = store.get_settings()
        lo, hi = st["req_delay_min"], max(st["req_delay_max"], st["req_delay_min"])
        wait = random.uniform(lo, hi) - (time.time() - self._last_at)
        if wait > 0:
            time.sleep(wait)

    def _check_quota(self) -> None:
        # 上限管的是【全源合计】：三个源各发各的，只看单源的话总量会悄悄翻三倍。
        limit = store.get_settings()["daily_request_limit"]
        total = store.today_stat()["requests"]
        if total >= limit:
            raise DailyLimitReached(f"当天全源已发 {total} 次请求，到上限 {limit}")

    def foreign(self, item_id: str) -> bool:
        """这件商品其实不归这个源管（别的平台混进搜索结果、已经在源里滤掉的那种）。

        对账见到这种旧行就直接收尾，不等 stale_hide_hours：它在别的源下还有自己那一行，
        这一行留着只会冻在旧价上、继续占着在售。默认都归自己管。
        """
        return False

    def can_detail(self, item_id: str) -> bool:
        """这件商品的详情能不能拉。默认都能；メルカリShops 的不能（接口不支持）。

        【为什么要问一句】拉不到详情的商品在对账里照样占一份 detail_budget、
        照样被 touch_seen 成"刚核实过" —— 永远确认不了下架、永远不会失联。
        问一句就跳过：不占预算、不 touch，让它按正常路径失联、撤下。
        """
        return True

    def _call(self, method: str, url: str, *, params=None, json_body=None,
              soft: tuple[int, ...] = ()) -> httpx.Response:
        """发一个请求。soft 里的状态码当作【正常回答】原样返回：不计失败、不退避、不抛。

        【为什么要有 soft】メルカリ 的详情接口对已删除的商品回的是
        HTTP 403 + {"code":"InvisibleItemException","message":"該当する商品は削除されています"}
        ——用 403 报一个 404。原先 403 一律按限流处理：睡 60 秒（还握着锁）、
        计一次失败、抛 RateLimited 让整条规则这一轮作废。一件删掉的商品只要还
        标着在售，就每轮都来一遍，永远不会被标成 gone；排在它后面的失踪商品也
        永远轮不到核实。实测 2026-09-14 一整天 メルカリ 197 次「限流」全是这个。
        哪些码算 soft 由调用方定 —— 只有它知道那个接口的 403 是什么意思。
        """
        with self._lock:
            self._check_quota()
            self._pace()
            try:
                resp = self._client.request(method, url, params=params, json=json_body,
                                            headers=self._headers(method, url))
            except httpx.HTTPError as e:
                # 【不累加 _fails】_fails 是"被限流了几次"的计数，只用来算退避档位。
                # 网络抖动混进来的话，几次超时就能把下一次真限流的退避直接顶到 300 秒上限。
                store.bump_daily(self.key, requests=1, errors=1)
                raise RateLimited(f"{self.name} 网络错误：{e}") from e
            finally:
                self._last_at = time.time()

            if resp.status_code == 200:
                self._fails = 0
                store.bump_daily(self.key, requests=1)
                return resp

            if resp.status_code == 404 or resp.status_code in soft:
                # 商品被删了是【正常事件】，不是错误：既不该计进面板的"失败 N"
                # （那会让这个数字失去诊断价值），也不该推高退避档位。
                store.bump_daily(self.key, requests=1)
                return resp
            store.bump_daily(self.key, requests=1, errors=1)
            self._fails += 1
            if resp.status_code in (429, 403, 503):
                # 退避到 5 分钟封顶。这里是真的睡着不动 —— 被限流时继续发请求只会更糟。
                back = min(60 * 2 ** (self._fails - 1), 300)
                log.warning("%s 被限流 HTTP %s，退避 %d 秒（连续失败 %d 次）",
                            self.name, resp.status_code, back, self._fails)
                time.sleep(back)
                self._last_at = time.time()
                err = RateLimited(f"{self.name} HTTP {resp.status_code}")
                err.status = resp.status_code
                # 【标一下"这是真限流、已经睡过退避"】追踪刷新按它决定要不要把这个源
                # 本轮剩下的件留到下一轮。单件性质的失败（删掉的商品、某件回 500）
                # 不带这个标，照旧只跳过那一件 —— 否则一件长期坏掉的商品会每轮
                # 把整个源 cool 掉，同源别的商品从此再也刷不到。
                err.backed_off = True
                raise err
            err = RateLimited(f"{self.name} HTTP {resp.status_code}: {resp.text[:200]}")
            # 【带上状态码】上层（poller._one_item_only）靠它分「这一件的问题」和「整个源的问题」：
            # 400/410 这类只关这一件；5xx、网络错误（没有状态码）是整个源在出事
            err.status = resp.status_code
            raise err

    # ------------------------------------------------------------ 工具

    @staticmethod
    def ts(v) -> datetime | None:
        """unix 秒 → naive JST，和库里所有时间列的口径一致。"""
        if not v:
            return None
        try:
            return datetime.fromtimestamp(int(v), config.JST).replace(tzinfo=None)
        except (ValueError, OSError, OverflowError):
            return None

    @staticmethod
    def iso(v) -> datetime | None:
        """ISO8601（带时区）→ naive JST。Yahoo 给的是 2026-09-08T17:53:46+09:00 这种。"""
        if not v:
            return None
        try:
            return datetime.fromisoformat(v).astimezone(config.JST).replace(tzinfo=None)
        except (ValueError, TypeError):
            return None

# ---------------------------------------------------------------- 发货地
# 三个源给的形态各不一样，必须在这里就地归一成同一种，否则库里会混着好几种写法，
# 而面板的「東京都」判断得跟着写好几套 —— 漏写一套就是静默失效（已经栽过一次：
# ヤフオク 有的卖家会填「東京都 板橋区」，用 == "東京都" 比就把它漏掉了）。
#   メルカリ      shipping_from_area.name → 「愛知県」，偶尔是「未定」（卖家没设）
#   ヤフオク      seller.location.prefecture → 「香川県」，也可能带市区町村
#   Yahoo!フリマ  item.location → 「KAGAWA」大写罗马字
_ROMAJI = {
    "HOKKAIDO": "北海道", "AOMORI": "青森県", "IWATE": "岩手県", "MIYAGI": "宮城県",
    "AKITA": "秋田県", "YAMAGATA": "山形県", "FUKUSHIMA": "福島県", "IBARAKI": "茨城県",
    "TOCHIGI": "栃木県", "GUNMA": "群馬県", "SAITAMA": "埼玉県", "CHIBA": "千葉県",
    "TOKYO": "東京都", "KANAGAWA": "神奈川県", "NIIGATA": "新潟県", "TOYAMA": "富山県",
    "ISHIKAWA": "石川県", "FUKUI": "福井県", "YAMANASHI": "山梨県", "NAGANO": "長野県",
    "GIFU": "岐阜県", "SHIZUOKA": "静岡県", "AICHI": "愛知県", "MIE": "三重県",
    "SHIGA": "滋賀県", "KYOTO": "京都府", "OSAKA": "大阪府", "HYOGO": "兵庫県",
    "NARA": "奈良県", "WAKAYAMA": "和歌山県", "TOTTORI": "鳥取県", "SHIMANE": "島根県",
    "OKAYAMA": "岡山県", "HIROSHIMA": "広島県", "YAMAGUCHI": "山口県", "TOKUSHIMA": "徳島県",
    "KAGAWA": "香川県", "EHIME": "愛媛県", "KOCHI": "高知県", "FUKUOKA": "福岡県",
    "SAGA": "佐賀県", "NAGASAKI": "長崎県", "KUMAMOTO": "熊本県", "OITA": "大分県",
    "MIYAZAKI": "宮崎県", "KAGOSHIMA": "鹿児島県", "OKINAWA": "沖縄県",
}

# 47 个都道府県的日文名。【不能用"切到第一个 都/道/府/県"这种写法】——
# 「京都府」的「都」在第二个字，那样会被切成「京都」。只能拿已知名做前缀匹配。
_PREF_JA = tuple(_ROMAJI.values())


def pref_of(raw) -> str:
    """把各源的发货地归一成都道府県。

    认不出的原样返回（截断到 16 字）—— 抹成空等于谎报「未知」，
    而未知会让面板既不打标签也不显示小字，你就分不清是「卖家没设」还是「我们没拉到」。
    「未定」就是这么一个必须留住的合法取值。
    """
    v = str(raw or "").strip()
    if not v:
        return ""
    ja = _ROMAJI.get(v.upper())
    if ja:
        return ja
    for p in _PREF_JA:
        if v.startswith(p):          # 「東京都 板橋区」→「東京都」
            return p
    return v[:16]
