"""Yahoo!フリマ（旧 PayPayフリマ）。

搜索是一个【裸 GET 的 JSON 接口】，不用签名、不用登录，比 Mercari 还省事：
  GET /api/v1/search?query=…&results=100&offset=0&itemStatus=open|sold

详情没有对应的 API（/api/v1/items/{id} 一律 404），描述得从商品网页的
`__NEXT_DATA__` 里挖 —— 页面 ~380KB，比 Mercari 的 JSON 重，所以只对
初筛命中的少数候选拉，和 Mercari 那边的策略一样。

【和メルカリ是两个独立商品池】实测同一关键词两边重叠只有个位数，必须都搜。
"""
import json
import re

from sources.base import Source, pref_of

SEARCH_URL = "https://paypayfleamarket.yahoo.co.jp/api/v1/search"
ITEM_PAGE = "https://paypayfleamarket.yahoo.co.jp/item/{}"
PAGE_SIZE = 100                       # 实测 results=100 有效，一次拿满

# Yahoo 的品相是字符串，Mercari 是 1~6 的数字。统一到 Mercari 那套，
# 这样规则表里的 condition_ids 白名单能跨平台通用，你只填一次。
# 实测取值只有 new/used10/used20/used40/used60（跳号，没有 30/50）。
CONDITION = {"new": 1, "used10": 2, "used20": 3, "used40": 4, "used60": 5, "used80": 6}

_NEXT_DATA = re.compile(r'id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
# 【已售出的商品页没有 __NEXT_DATA__】Yahoo 给 SOLD 的商品套的是另一套模板，
# 数据不再走 Next.js 的注水，但 SEO 用的 schema.org Product 块还在：
#   {"@type":"Product","name":…,"offers":{"price":1280000,"availability":"https://schema.org/OutOfStock"}}
# 实测 2026-09-17 拿 z677504374 验的。这是给搜索引擎的公开契约，比前端注水稳。
# 没有这一层的后果：卖掉的 フリマ 商品详情永远「读不出状态」，对账每 20 分钟重试一次，
# 6 件僵尸就吃掉这个源一半的每日请求，而它们在命中页上一直挂着"在售"。
_LD_JSON = re.compile(r'<script type="application/ld\+json">(.*?)</script>', re.S)
_AVAIL = {"InStock": "on_sale", "OutOfStock": "sold_out", "SoldOut": "sold_out"}


def _from_ld_json(html: str) -> dict | None:
    """从 schema.org 的 Product 块里读状态/价格/标题。没有就 None。"""
    for blob in _LD_JSON.findall(html):
        try:
            d = json.loads(blob)
        except json.JSONDecodeError:
            continue
        # 【块是数组就跳过（不支持，只是不再抛）、价格可能是 "1280000.00"】原先直接 .get /
        # int() 会抛，而这一抛就把这件商品的核实打断（见 poller._one_item_only）
        if not isinstance(d, dict) or d.get("@type") != "Product":
            continue
        offers = d.get("offers") or {}
        if not isinstance(offers, dict):
            offers = {}
        try:
            price = int(float(offers.get("price") or 0))
        except (TypeError, ValueError):
            price = 0
        avail = str(offers.get("availability") or "").rsplit("/", 1)[-1]
        return {
            # 【没有就是 None，不是 ""】""＝读到了、确实是空的；没给这个字段＝我们没读到。
            # 混成 "" 的话面板会显示「✓ 描述已查，干净」
            "description": d.get("description"),
            "price": price,
            "name": d.get("name") or "",
            "status": _AVAIL.get(avail, ""),
            "ship_from": "",                # schema.org 里没有发货地；空串＝未知
            "bid_count": None,
        }
    return None



class YahooFlea(Source):
    key = "yahoo_flea"
    name = "Yahoo!フリマ"
    newest_first = True    # 靠 newest 那组参数；search 的默认排序是推荐顺

    def item_url(self, item_id: str) -> str:
        return ITEM_PAGE.format(item_id)

    def foreign(self, item_id: str) -> bool:
        # ヤフオク 的商品不归这个源管（见 search）。库里 2026-10-29 之前混进来的那些旧行，
        # 对账见到就直接收尾 —— 它们在 ヤフオク 那边有自己的一行
        return _is_auction_id(item_id)

    def can_detail(self, item_id: str) -> bool:
        # 同上：别拿 フリマ 的详情页去核实 ヤフオク 的商品（每个宽限期都会核实成「还在售」）
        return not _is_auction_id(item_id)

    def newest(self, keyword: str, price_min: int = 0) -> dict:
        """【靠的是价格下限把结果缩到一页装得下，不是排序】实测 2026-12-27，「RTX 5090」在售 137 件
        要翻两页（近一半是下面会滤掉的 ヤフオク 拍卖），只看 ¥50 万以上是 31 件，一个请求全在手里。
        sort=openTime 大体是新货在前，中间会插进旧商品，只当超过一页时的保险。
        【order 必须大写】写成 desc 不报错，返回的却是几个月前的旧商品。
        """
        extra = {"sort": "openTime", "order": "DESC"}
        if price_min:
            extra["minPrice"] = price_min
        return self.search(keyword, extra=extra)

    def search(self, keyword: str, *, sold: bool = False, page_token: str = "",
               extra: dict | None = None) -> dict:
        offset = int(page_token or 0)
        params = {"query": keyword, "results": PAGE_SIZE, "offset": offset,
                  "itemStatus": "sold" if sold else "open", **(extra or {})}
        data = self._call("GET", SEARCH_URL, params=params).json()
        raw = data.get("items") or []
        # 【ヤフオク 的拍卖会混进来，这里滤掉】ヤフオク 的商品（勾了「也在フリマ卖」的）在这个
        # 接口里照样出现，ID 和 ヤフオク 那边一模一样 —— 实测「RTX 4090」第一页 100 件里 41 件。
        # 它们以 yahoo_flea 入库，就和 yahoo_auction 那一行成了同一件商品的两行：
        #   卖家 ID 两边不同（这里给 p+数字，ヤフオク 给 29 位），拉黑了 ヤフオク 那边的人，
        #   这一行照样命中、照样推送；这里没有出价数，起拍价被当成一口价算捡漏；
        #   两边各拉一遍详情；同一笔成交还可能以两个 source 各进一次中位数。
        # 接口里没有标明「这是拍卖」的字段，能区分的只有 ID：フリマ 的恒为 z + 数字，
        # ヤフオク 的是别的字母 + 10 位数字或纯数字（库里两个 Yahoo 源近千行无一例外）。
        # 【只滤「明确像 ヤフオク」的，认不出的放行】反过来只收 z 开头的话，哪天平台换了 ID
        # 格式，这个源就一件都收不到，而 raw 照样大于 0、「解析坏了」的判定一声不响。
        # 成交搜索一样滤：ヤフオク 那边会自己跟到成交，这里再收一份就是重复样本。
        items = [self._parse(x) for x in raw if not _is_auction_id(str(x.get("id") or ""))]
        total = int(data.get("totalResultsAvailable") or 0)
        # 【翻页按过滤前的条数】offset 是平台的游标，按过滤后算会把下一页的开头重翻一遍
        nxt = offset + len(raw)
        return {"items": items, "next": str(nxt) if raw and nxt < total else "", "total": total,
                # 过滤前的条数：一页全是 ヤフオク 时 items 为空，别被当成「解析坏了」（见 poller）
                "raw": len(raw)}

    def detail(self, item_id: str) -> dict | None:
        resp = self._call("GET", ITEM_PAGE.format(item_id))
        if resp.status_code == 404:
            return None
        m = _NEXT_DATA.search(resp.text)
        # 【description=None 和 "" 是两件事】None＝我们没读到（页面结构变了），
        # ""＝读到了、确实是空的。混为一谈的话，解析一旦失效，每件商品都会被
        # 当成"描述已查、干净"永久落库（desc_checked=1 之后再也不重试），
        # warn_desc 这一层对整个源静默失效，而面板上还写着「✓ 描述已查，干净」。
        # 返回整个 dict 而不是 None：None 是"商品没了"的语义，会让上层把它标成下架。
        if not m:
            # 没有 __NEXT_DATA__ 多半是已售出的页（见 _LD_JSON 的注释），先退到 schema.org
            ld = _from_ld_json(resp.text)
            if ld is not None:
                return ld
            return {"description": None, "price": 0, "name": "", "status": "", "ship_from": "", "bid_count": None}
        try:
            blob = json.loads(m.group(1))
        except json.JSONDecodeError:
            return {"description": None, "price": 0, "name": "", "status": "", "ship_from": "", "bid_count": None}
        item = _find_item(blob, item_id)
        if item is None:
            return {"description": None, "price": 0, "name": "", "status": "", "ship_from": "", "bid_count": None}
        return {
            "description": item.get("description") or "",
            "price": int(item.get("price") or 0),
            "name": item.get("title") or "",
            # 【详情页叫 status，搜索接口叫 itemStatus】同一个源两套字段名：
            # 搜索结果里是 itemStatus='OPEN'，商品页的 __NEXT_DATA__ 里是 status='SOLD'，
            # 而且两边互相没有对方那个键。这里原先照搬了搜索那套名字，于是
            # detail() 对【每一件】フリマ 商品都返回空状态 —— 售出对账拿到空串就
            # 「保持原状下轮再看」，结果是这个源的商品【永远确认不了卖掉】：
            # 卖掉的货一直挂在命中页上，tracked 成交样本（最准的市价依据）一条都采不到。
            # 实测 z682112666 平台上是 SOLD，我们库里却一直是在售。
            "status": {"OPEN": "on_sale", "SOLD": "sold_out"}.get(
                item.get("status") or item.get("itemStatus"), ""),
            "ship_from": pref_of(item.get("location")),
            "bid_count": None,          # フリマ 是定价销售
        }

    def _parse(self, raw: dict) -> dict:
        cat = raw.get("category") or {}
        brand = raw.get("brand") or {}
        return {
            "source": self.key,
            "item_id": str(raw.get("id") or "")[:32],
            "name": raw.get("title") or "",
            "price": int(raw.get("price") or 0),
            "status": {"OPEN": "on_sale", "SOLD": "sold_out"}.get(raw.get("itemStatus"), "on_sale"),
            "condition_id": CONDITION.get(raw.get("condition")),
            # フリマ 的搜索结果里没有商家/个人的区分标记，一律当个人出品
            "item_type": "user",
            "category_id": int(cat["id"]) if cat.get("id") else None,
            "brand_name": ((brand or {}).get("name") or "")[:64],
            "seller_id": str((raw.get("seller") or {}).get("id") or raw.get("sellerId") or "")[:32],
            "thumb_url": (raw.get("thumbnailImageUrl") or "")[:255],
            "listed_at": self.iso(raw.get("openTime")),
            # 没有单独的成交时间字段。endTime 是出品期限，售出时它就是这件商品
            # 生命周期的终点 —— 和 Mercari 那边用 updated 近似成交时间是同一个思路。
            "updated_at_src": self.iso(raw.get("endTime")),
            # フリマ 的 endTime 是出品期限（到期自动下架或续期），不是拍卖截止
            "end_time": self.iso(raw.get("endTime")),
            "bid_count": None, "buy_now_price": None,
        }


_AUCTION_ID = re.compile(r"[a-y]\d{10}|\d{10}")


def _is_auction_id(item_id: str) -> bool:
    """ヤフオク 的商品 ID：z 以外的字母 + 10 位数字（c1244386335），或 10 位纯数字（1241582519）。
    Yahoo!フリマ 自己的是 z + 9 位数字（z708062698）。"""
    return bool(_AUCTION_ID.fullmatch(item_id))


def _find_item(node, item_id: str, depth: int = 0):
    """在 __NEXT_DATA__ 这坨嵌套里找出目标商品。

    Next.js 的 props 结构会随前端改版变形，所以不写死路径，按【有 id 且等于目标】来认，
    并且要求它同时带 description —— 页面里还有「推荐商品」等同构对象，只认 id 会抓错。
    """
    if depth > 12:
        return None
    if isinstance(node, dict):
        if node.get("id") == item_id and "description" in node:
            return node
        for v in node.values():
            r = _find_item(v, item_id, depth + 1)
            if r:
                return r
    elif isinstance(node, list):
        for v in node:
            r = _find_item(v, item_id, depth + 1)
            if r:
                return r
    return None
