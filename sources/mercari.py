"""Mercari（メルカリ）。

用的是网页版自己在调的那套接口，免登录：
  POST /v2/entities:search   搜索（带分页）
  GET  /items/get?id=...     详情（描述只有这里有）
两者都要一个 DPoP 头：用一对 ES256 密钥给「方法+URL」签个 JWT，公钥直接放在 JWT 头里。
"""
import base64
import json
import logging
import time
import uuid

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

from sources.base import RateLimited, UA, Source, pref_of

log = logging.getLogger(__name__)


def _deleted(resp) -> bool:
    """403 的正文是不是「商品已删除」。只认这一个形状，别的 403 不当删除。"""
    try:
        errs = (resp.json() or {}).get("errors") or []
    except ValueError:
        return False
    return any(e.get("code") == "InvisibleItemException" for e in errs)


def _bids(v) -> int | None:
    """出价数 → int。【两个接口都把它写成字符串】搜索给 "9"，详情给 9 或 "9"。

    拿不到就返回 None，不能返回 0 —— None 的意思是「这不是拍卖」，
    0 的意思是「是拍卖但还没人出价」，面板上是两种完全不同的显示。
    """
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None

SEARCH_URL = "https://api.mercari.jp/v2/entities:search"
DETAIL_URL = "https://api.mercari.jp/items/get"

STATUS_MAP = {"ITEM_STATUS_ON_SALE": "on_sale",
              "ITEM_STATUS_TRADING": "trading",
              "ITEM_STATUS_SOLD_OUT": "sold_out"}


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _seller(raw: dict) -> str:
    """卖家标识。个人出品用 sellerId，メルカリShops 用店铺ID。

    【Shops 的 sellerId 是哨兵 "0"，不是卖家】卖家是店铺实体不是用户，
    接口对所有 Shops 商品一律返回 "0" —— 实测库里 41 件商品顶着这个"卖家ID"，
    分属不同店铺。当初直接归一成空串，结果是这些商品在面板上【没法拉黑】，
    而"某个店铺反复挂高价货刷屏"恰恰是黑名单最主要的用途。
    真正的店铺标识在 `shop.id`（形如 YoUQXX6TT8X6C47LxjRZbH），实测不依赖
    withShopname 开关，默认就有。用它当卖家ID，拉黑一次就屏蔽这家店的全部商品。
    （店铺【名字】才需要 withShopname=True，这里没开——拉黑用ID就够了。）
    """
    sid = str(raw.get("sellerId") or "").strip()
    if sid and sid != "0":
        return sid[:32]
    return str((raw.get("shop") or {}).get("id") or "").strip()[:32]



def _is_c2c(item_id: str) -> bool:
    """个人出品的商品 ID：m + 数字（m62064211216）。メルカリShops 的是 22 位 base62。

    【不能只看首字母是不是 m】Shops 的 ID 首字母随机（库里见过 2/A/d/E/i/J/o/t/v），
    哪天来一个 m 开头的，就会被当成个人商品去打 /items/get —— 注定拿不到，还可能被标成下架。
    """
    return item_id[:1] == "m" and item_id[1:].isdigit()

class Mercari(Source):
    key = "mercari"
    name = "メルカリ"
    newest_first = True    # 下面 search 写死了 SORT_CREATED_TIME + DESC，第 1 页就是最新的

    def __init__(self) -> None:
        super().__init__()
        # 密钥对进程内固定：网页版也是一个会话用一对，每次请求换新密钥反而不像正常客户端。
        self._pkey = ec.generate_private_key(ec.SECP256R1())
        n = self._pkey.public_key().public_numbers()
        self._jwk = {"crv": "P-256", "kty": "EC",
                     "x": _b64u(n.x.to_bytes(32, "big")), "y": _b64u(n.y.to_bytes(32, "big"))}

    def _headers(self, method: str, url: str) -> dict:
        hdr = {"typ": "dpop+jwt", "alg": "ES256", "jwk": self._jwk}
        pl = {"iat": int(time.time()), "jti": str(uuid.uuid4()),
              "htu": url, "htm": method, "uuid": str(uuid.uuid4())}
        msg = (f"{_b64u(json.dumps(hdr, separators=(',', ':')).encode())}."
               f"{_b64u(json.dumps(pl, separators=(',', ':')).encode())}")
        r, s = decode_dss_signature(self._pkey.sign(msg.encode(), ec.ECDSA(hashes.SHA256())))
        dpop = f"{msg}.{_b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
        return {"dpop": dpop, "x-platform": "web", "accept": "*/*",
                "content-type": "application/json", "user-agent": UA,
                "origin": "https://jp.mercari.com", "referer": "https://jp.mercari.com/"}

    def item_url(self, item_id: str) -> str:
        # Shops 的商品 ID 不是 mXXXX 格式，商品页路径也不一样
        return (f"https://jp.mercari.com/item/{item_id}" if _is_c2c(item_id)
                else f"https://jp.mercari.com/shops/product/{item_id}")

    def search(self, keyword: str, *, sold: bool = False, page_token: str = "") -> dict:
        body = {
            "userId": "", "pageSize": 120, "pageToken": page_token,
            "searchSessionId": uuid.uuid4().hex,
            "indexRouting": "INDEX_ROUTING_UNSPECIFIED", "thumbnailTypes": [],
            "searchCondition": {
                "keyword": keyword, "excludeKeyword": "", "sort": "SORT_CREATED_TIME",
                "order": "ORDER_DESC",
                "status": ["STATUS_SOLD_OUT"] if sold else ["STATUS_ON_SALE"],
                "sizeId": [], "categoryId": [], "brandId": [], "sellerId": [],
                "priceMin": 0, "priceMax": 0,
                "itemConditionId": [], "shippingPayerId": [], "shippingFromArea": [],
                "shippingMethod": [], "colorId": [], "hasCoupon": False, "attributes": [],
                "itemTypes": [], "skuIds": [], "shopIds": [], "excludeShippingMethodIds": [],
            },
            "defaultDatasets": [], "serviceFrom": "suruga",
            "withItemBrand": True, "withItemSize": False, "withItemPromotions": False,
            "withItemSizes": False, "withShopname": False, "useDynamicAttribute": True,
            "withSuggestedItems": False, "withOfferPricePromotion": False,
            "withProductSuggest": False, "withParentProducts": False,
            "withProductArticles": False, "withSearchConditionId": False,
            # 【不加这个开关，拍卖商品的 auction 字段全是 null】メルカリ 2025-01-29
            # 上线了オークション機能，但搜索接口默认【不返回】拍卖信息 ——
            # 每件商品都带一个 auction 字段，不开这个开关时它恒为 null，
            # 看起来就像"メルカリ 没有拍卖"。实测同一页 RTX 4090 的 119 件里，
            # 不开＝0 件拍卖，开了＝2 件。而它【不额外花请求】，就是 body 里多一个字段。
            "withAuction": True,
        }
        data = self._call("POST", SEARCH_URL, json_body=body).json()
        meta = data.get("meta") or {}
        return {
            "items": [self._parse(raw) for raw in (data.get("items") or [])],
            "next": meta.get("nextPageToken") or "",
            "total": int(meta.get("numFound") or 0),
        }

    def can_detail(self, item_id: str) -> bool:
        # メルカリShops 的商品 ID 不是 m 开头，/items/get 拿不到它们（见下面 detail 的说明）
        return _is_c2c(item_id)

    def detail(self, item_id: str) -> dict | None:
        # メルカリShops 的商品 ID 不是 mXXXX 格式，/items/get 拿不到它们 ——
        # 不先挡掉的话，每个 Shops 商品每轮都要打一次注定失败的请求。
        # 【但绝不能返回 None】None 的语义是「查无此物」，上层会据此把商品标成
        # 已下架：开了 allow_shops 的规则，Shops 商品会命中一轮就从命中页消失。
        # 返回 description=None 表示「我们读不到」，status="" 表示「状态未知」——
        # 上层会保持原状，和详情页解析失败走同一条路。
        if not _is_c2c(item_id):
            return {"description": None, "price": 0, "name": "", "status": "", "ship_from": "", "bid_count": None}
        # include_auction=true 同理：不带的话返回里根本没有 auction_info 这一节。
        # 这个参数是从 メルカリ 网页版自己发的请求里抠出来的（抓了一次网络日志）。
        resp = self._call("GET", DETAIL_URL,
                          params={"id": item_id, "country_code": "", "view": "1",
                                  "include_auction": "true"},
                          soft=(403,))
        if resp.status_code == 404:
            return None
        if resp.status_code == 403:
            # 【メルカリ 用 403 报 404】已删除的商品回的是
            #   403 {"errors":[{"code":"InvisibleItemException",
            #        "message":"該当する商品は削除されています。"}],"meta":{"sub_error_code":"404"}}
            # 实测 2026-09-17 拿库里一件卡了三天的商品验的。按 404 处理＝标 gone。
            # 别的 403（没有这个 code 的）才是真限流，照旧抛出去让上层推迟一个周期；
            # 不睡退避 —— 详情接口的限流从没见过，而睡 60 秒握着锁会挡住所有规则。
            if _deleted(resp):
                return None
            raise RateLimited(f"{self.name} HTTP 403（详情）")
        d = (resp.json() or {}).get("data")
        if not d:
            return None
        return {
            "description": d.get("description") or "",
            "price": int(d.get("price") or 0),
            "name": d.get("name") or "",
            # Mercari 详情接口给的状态字符串和我们库里的取值恰好同名，不用映射
            "status": d.get("status") or "",
            # 形如 {"id": 13, "name": "東京都"}
            "ship_from": pref_of((d.get("shipping_from_area") or {}).get("name")),
            # 拍卖商品才有 auction_info；普通商品这一节不存在，bid_count 就是 None。
            # 【详情用 total_bids，搜索用 totalBid】同一份数据两个接口两套命名，
            # 抄错一个就是静默拿到 None —— 面板上表现为"拍卖标签时有时无"。
            "bid_count": _bids((d.get("auction_info") or {}).get("total_bids")),
        }

    def _parse(self, raw: dict) -> dict:
        # 拍卖商品才有内容，普通商品是 null。实测形状（2026-09-14 真实抓到的）：
        #   {"id":"", "bidDeadline":"2026-09-14T11:33:00Z", "totalBid":"9",
        #    "highestBid":"425200", "initialPrice":"410000"}
        # 【数字是字符串】totalBid / highestBid / initialPrice 都是带引号的，
        # 直接当 int 用会在别处炸；而 bidDeadline 是 UTC 的 Z 格式，不是 JST。
        auc = raw.get("auction") or {}
        return {
            "source": self.key,
            "item_id": raw.get("id") or "",
            "name": raw.get("name") or "",
            "price": int(raw.get("price") or 0),
            "status": STATUS_MAP.get(raw.get("status"), "on_sale"),
            "condition_id": int(raw["itemConditionId"]) if raw.get("itemConditionId") else None,
            # ITEM_TYPE_BEYOND 就是メルカリShops 的商家出品
            "item_type": "user" if raw.get("itemType") == "ITEM_TYPE_MERCARI" else "shop",
            "category_id": int(raw["categoryId"]) if raw.get("categoryId") else None,
            "brand_name": ((raw.get("itemBrand") or {}).get("name") or "")[:64],
            # 个人出品取 sellerId，Shops 取 shop.id —— 见 _seller() 的说明
            "seller_id": _seller(raw),
            "thumb_url": (raw.get("thumbnails") or [""])[0][:255],
            "listed_at": self.ts(raw.get("created")),
            "updated_at_src": self.ts(raw.get("updated")),
            # 【メルカリ 也有拍卖】原先这里写死着「メルカリ 是定价销售，没有拍卖那套」，
            # 那句话在 2025-01-29 メルカリ 上线オークション機能之后就不成立了。
            # 拿不到数据的真正原因是【搜索接口默认不返回】，要靠上面那个
            # withAuction 开关 —— 不是"没有拍卖"。
            # highestBid 就是当前价，和 price 一致，所以不用另外覆盖 price。
            # 【メルカリ 的拍卖没有一口价】只能竞价，所以 buy_now_price 恒为 None。
            "end_time": self.iso(auc.get("bidDeadline")),
            "bid_count": _bids(auc.get("totalBid")),
            "buy_now_price": None,
        }
