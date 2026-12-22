"""规则匹配：给一件商品判「要不要」以及「为什么不要」。

两层设计，对应两种完全不同的处置：

  第 1 层 include_all / include_any 不满足 → keep=False，【不入库】。
      这是「这根本不是我要找的东西」。实测搜 RTX 5090 会返回标题里压根没有 5090 的
      NVIDIA V100（Mercari 的搜索是模糊的），这类噪音入库只会把表撑大。

  第 2 层 其余所有条件不满足 → 入库但 matched=0，并记下 reject_reason。
      这是「是这个东西，但这一件不合适」。必须留痕：价格超区间的明天可能降价，
      而且你按 reject_reason 分组一看就知道自己的规则有没有误杀好货。

reject_reason 的先后顺序是有讲究的：把「永远不会翻身」的原因排在前面。
一件因 excluded_title 被排掉的商品永远不会变合适，而 price_over 的降价后就会。
"""
import re

from core.normalize import norm, word_pairs, words

# 描述没读到时写进 desc_warn 的标记。和真实的警示词区分开，面板和推送上都单独说明。
# 【放在这里不放 poller】推送（core/notify）也要认它，而 poller 已经 import 了 notify。
DESC_UNREAD = "(描述未读到)"


def price_cap(rule: dict) -> int:
    """判定用的价格上限。0＝不限。

    【填了手动捡漏价：上限＝捡漏价 × deal_cap_pct%（默认 200%）】规则里自己填的上限不再起作用。
    原先两个数各填各的：规则 2 上限 ¥50 万、捡漏价 ¥60 万，一张 ¥55 万的 4090 先被上限判成
    「超预算」，根本轮不到和捡漏价比 —— 两周里 8 件 ¥50.7〜55 万的成交了，一条都没推。
    deal_cap_pct 是全局设置（store._with_settings 并进规则字典）；小于 100 按 100 算，
    保证上限永远不低于捡漏价 —— 否则捡漏本身会被挡掉。
    【deal_cap_pct=0（关掉）或没填捡漏价】用规则自己的上限；捡漏价高过它时抬到捡漏价。
    上限 0＝不限。
    【捡漏的范围不受影响】捡漏是「合适且低于捡漏价」，而上限总在捡漏价之上 ——
    动的只是「合适但不算捡漏」那一段，推送一件都不会多、也不会少。
    """
    deal = rule.get("deal_price") or 0
    pct = rule.get("deal_cap_pct") or 0
    if deal and pct:
        return deal * max(pct, 100) // 100
    hi = rule.get("price_max") or 0
    return max(hi, deal) if hi else 0


def judge_snap(rule: dict, snap: dict) -> dict:
    """用搜索结果里的信息做初筛（不含商品描述 —— 那要另发一次详情请求）。

    返回 {'keep', 'matched', 'reject_reason'}。
    """
    title = norm(snap.get("name"))

    inc_all = words(rule.get("include_all"))
    if inc_all and not all(w in title for w in inc_all):
        return {"keep": False, "matched": 0, "reject_reason": "no_keyword"}

    inc_any = words(rule.get("include_any"))
    if inc_any and not any(w in title for w in inc_any):
        return {"keep": False, "matched": 0, "reject_reason": "no_keyword"}

    def reject(reason):
        return {"keep": True, "matched": 0, "reject_reason": reason}

    # 【拉黑列表排在第 2 层最前面】它是你最明确的主动意图，应该盖过别的原因 ——
    # 拉黑之后在「全部」页看到的却是「标题排除词」，你会以为拉黑没生效。
    #
    # 【列表是全局的，不再属于任何一条规则】拉黑一次对所有规则、所有源生效。
    # 它由 db/store._with_settings 从 get_settings 并进每一个规则字典，所以这个
    # 函数仍然是两参纯函数，4 个调用点一个都不用改 —— 这正是选这条路的理由：
    # 改签名就有"某个调用方漏传"的可能，而漏传的表现是静默放行。
    # 【键名不能叫 exclude_sellers】watch_rule 里那一列已废弃但永远删不掉
    # （sync_schema 只增不删），重名的话 SELECT * 带回的空串会把全局列表整个盖掉。
    # 【进来的必须是集合】字符串的 in 是子串匹配，会静默误杀ID里恰好含它的卖家。
    # 类型由 store 出口一处保证，这里不做防御性检查（只在一边加会让判定和面板
    # 按钮态各说各话）。
    seller = (snap.get("seller_id") or "").strip().lower()
    # 【卖家ID未知时不判】和下面品相白名单同一个道理：ヤフオク 有一部分商品不给
    # 卖家ID，メルカリShops 的卖家是店铺不是用户（接口返回哨兵 "0"，已在源那边
    # 归一成 shop.id 或空串）。按"不在列表里"放行是对的 —— 不知道 ≠ 命中。
    if seller and seller in (rule.get("blocked_sellers") or frozenset()):
        return reject("seller")

    if not rule.get("allow_shops") and snap.get("item_type") == "shop":
        return reject("shop_item")

    hit = next((w for w in words(rule.get("exclude_any")) if w in title), None)
    if hit:
        return reject("excluded_title")

    allowed = {int(c) for c in words(rule.get("condition_ids")) if c.isdigit()}
    cond = snap.get("condition_id")
    # 【品相未知时不判】ヤフオク 的搜索结果根本不给品相字段，cond 恒为 None。
    # 若按"不在白名单里"处理，填了 condition_ids 就会把整个 ヤフオク 源静默清零 ——
    # 而你在命中列表里什么都看不到，只会以为那边没货。不知道 ≠ 不符合。
    if allowed and cond is not None and cond not in allowed:
        return reject("condition")

    price = snap.get("price") or 0
    if rule.get("price_min") and price < rule["price_min"]:
        return reject("price_under")
    cap = price_cap(rule)
    if cap and price > cap:
        return reject("price_over")

    return {"keep": True, "matched": 1, "reject_reason": ""}


def flag_desc(rule: dict, description: str | None) -> str:
    """扫描商品描述，返回命中的警示词（逗号分隔）。空串 = 描述干净。

    【只打标签，不否决】商品照样进命中列表，面板上带个黄标写明命中了什么，
    你点开自己判断。这是刻意的取舍：

      误杀是沉默的 —— 被毙掉的商品不会出现在任何列表里，你永远不会知道错过了什么；
      漏筛是可见的 —— 带着黄标进来的坏货，你扫一眼就跳过了。

    【故意不判断否定语境】描述里写「マイニング使用しておらず」（没挖过矿）的，
    照样会挂上「マイニング」标签。曾经为此做过一套日语否定词表 + 逐句切分，
    后来砍了：标签本来就只是「你来看一眼」，误挂一个的代价是你多扫一眼，
    而那套逻辑要额外维护一份否定词表、还要处理句子边界。不值当。

    标签嫌吵的话，直接去面板「规则」页把那个词从 warn_desc 里删掉 ——
    比如「マイニング」在描述里几乎总是以否认形式出现，留着它标签会很密。
    """
    body = norm(description)
    if not body:
        return ""
    hits = [raw for raw, w in word_pairs(rule.get("warn_desc")) if w in body]
    return ",".join(hits)[:128]


def explain(rule: dict, row: dict) -> str:
    """算出「到底是哪个条件把它判成这样的」，给面板「全部」页显示用。

    只负责说明理由，不参与判定 —— 和 judge_snap 读的是同一份词表和同一批阈值，
    所以说出来的原因和实际判定永远一致。调词表时靠它定位：
    看到「excluded_title ← galleria」就知道是哪个词干的，不用去翻代码或跑 replay。
    """
    reason = row.get("reject_reason") or ""

    if reason == "excluded_title":
        title = norm(row.get("name"))
        hits = [raw for raw, w in word_pairs(rule.get("exclude_any")) if w in title]
        return "、".join(hits[:4]) + ("…" if len(hits) > 4 else "")

    if reason == "price_over":
        cap = price_cap(rule)
        follow = bool(rule.get("deal_price")) and cap != (rule.get("price_max") or 0)
        return f"¥{row['price']:,} ＞ 上限 ¥{cap:,}" + ("（跟着手动捡漏价）" if follow else "")

    if reason == "price_under":
        return f"¥{row['price']:,} ＜ 下限 ¥{rule.get('price_min', 0):,}"

    if reason == "condition":
        return f"品相 {row.get('condition_id')}，白名单只有 {rule.get('condition_ids')}"

    if reason == "shop_item":
        return "メルカリShops 商家出品（规则没开「收 Shops」）"

    if reason == "seller":
        return f"卖家 {row.get('seller_id') or '?'} 在拉黑列表里"

    if reason == "no_keyword":
        # 平时不会入库（第一层就丢弃），只有改严必含词之后重判老商品才会出现
        return f"标题里没有「{rule.get('keyword', '')}」（归一化后比；改了搜索词之后重判出来的）"

    if not reason:
        # 合适的商品：这一列改说还有什么值得看一眼的
        bids = row.get("bid_count")
        if bids:
            return f"🔨 竞价中，已 {bids} 次出价（当前价会涨）"
        warn = row.get("desc_warn") or ""
        if warn == DESC_UNREAD:
            return "⚠ 描述没解析出来（页面结构可能变了，警示层对它无效）"
        if warn:
            return f"⚠ 描述含：{warn}"
        if bids == 0:
            buy = row.get("buy_now_price")
            return f"🔨 拍卖，暂无出价" + (f"，一口价 ¥{buy:,}" if buy else "")
        return "✓ 描述已查，干净" if row.get("desc_checked") else "（还没读描述）"

    return ""


def is_deal(price: int, median: int | None, deal_ratio: int,
            deal_price: int = 0) -> tuple[int, int | None]:
    """捡漏判定。返回 (is_deal, deal_pct)。

    【手动价优先，而且不依赖成交样本】deal_price 一旦填了就完全盖过 deal_ratio。
    这正是它存在的理由：百分比那套要先有中位数，而中位数要先攒够成交样本 ——
    规则刚建起来、或者某个型号本来就成交稀少时，百分比整个不工作，
    捡漏徽标永远不亮，而你自己心里其实是有价的。
    pct 照常算（只要有中位数），因为它是给你看的参考，和判定是两件事。

    【判定用未取整的比较，pct 只供显示】原先是先 pct = round(price*100/median)
    再比 pct < deal_ratio，于是「面板宣称的捡漏线」和「真会被判捡漏的价格」差了半个百分点：
    中位数 ¥720,000、deal_ratio=85 时面板写「捡漏线 ¥612,000」，而一件 ¥610,000 的商品
    round(84.72)=85，不小于 85 —— 实际能被判捡漏的最高价是 ¥608,400。
    ¥608,401〜¥612,000 这一段全部卡在「摘要说在线下、后端说不是」的夹缝里。
    改成直接比乘积之后，和 schema.sql 的列注释、规则对话框的 tooltip、面板摘要完全一致。
    """
    # 【用 floor 不用 round】对整数 deal_ratio 有 floor(x) < r ⟺ x < r，
    # 所以显示的百分比和判定结果数学上完全等价 —— 不会出现「写着 85%、
    # 却挂着捡漏徽标」这种看起来自相矛盾的行。round 会。
    pct = int(price * 100 / median) if median else None
    if deal_price:
        return (1 if price < deal_price else 0), pct
    if not median or not deal_ratio:
        return 0, pct          # 没中位数、或关掉百分比判定时仍给 pct，纯做参考
    return (1 if price * 100 < median * deal_ratio else 0), pct


def too_cheap(row: dict, limit: int) -> bool:
    """一口价商品便宜得反常：不到市价中位数的 limit%。

    【只提示人去核实，不参与任何判定】推送和命中页各加一句话，商品照样命中、照样推。
    做成硬过滤的话，哪天真有一件白菜价的正品就被它静默吞掉 —— 违「宁可漏筛不可误杀」。
    【拍卖不算】bid_count 不是 NULL 就是拍卖，当前价本来就低、还会涨。
    """
    pct = row.get("deal_pct")
    return bool(limit) and pct is not None and row.get("bid_count") is None and pct < limit


def reserved_hint(title: str | None, pattern: str | None) -> bool:
    """标题像是给某个买家预留的（「MA様 1/2」「〇〇様専用」「専用 5090Dv2」）。

    【只提示，不参与判定】和 too_cheap 一样：推送和命中页加一句，商品照样命中、照样推。
    pattern 来自设置 reserved_pattern，留空＝关；写错了（不是合法正则）也当关，不让一个
    设置项把推送整个带崩。匹配的是原始标题，不走 norm() —— 归一化会把「*」和空格删掉。
    """
    if not pattern or not title:
        return False
    try:
        return re.search(pattern, title) is not None
    except re.error:
        return False
