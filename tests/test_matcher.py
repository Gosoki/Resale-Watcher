"""匹配逻辑回归测试。用例全部是实测从 Mercari 搜 "RTX 5090" 真实返回的商品。

这套测试守的是这个项目唯一的核心指标：精准度。改了 normalize 或 matcher 必须先跑它。
    ./run.sh test
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.matcher import flag_desc, is_deal, judge_snap  # noqa: E402
from core.normalize import norm, words  # noqa: E402

# 一条典型的 5090 单卡规则，和 tools/seed.py 里写进库的种子值保持一致
RULE = {
    "include_all": "5090",
    "include_any": "",
    "exclude_any": "ゲーミングPC,ノート,laptop,一体型,ジャンク,部品取り,故障,不動,"
                   "箱のみ,空箱,クーラー,ヒートシンク,ブラケット,ライザー,電源ユニット,"
                   "水枕,水冷ヘッド",
    "warn_desc": "ジャンク,部品取り,動作未確認,不動,マイニング,採掘",
    "price_min": 250000,
    "price_max": 450000,
    "condition_ids": "",
    "allow_shops": 0,
    "check_desc": 1,
}


def snap(name, price, item_type="user", condition_id=3):
    return {"name": name, "price": price, "item_type": item_type, "condition_id": condition_id}


# ---------------------------------------------------------------- 归一化

def test_全角半角空格连字符都归一到同一个串():
    assert norm("RTX 5090") == norm("RTX5090") == norm("ＲＴＸ５０９０") == norm("rtx-5090")


def test_半角片假名转全角():
    assert norm("ｼﾞｬﾝｸ") == norm("ジャンク")


def test_长音符不被当成符号删掉():
    # 「ー」是 Unicode 类别 Lm，isalnum() 为 True。删掉的话 ゲーミング 就匹配不上了
    assert norm("ゲーミングPC") == "ゲーミングpc"


def test_词表分隔符认半角全角逗号顿号换行():
    assert words("ジャンク,部品取り、故障；不動\n空箱") == \
           ["ジャンク", "部品取り", "故障", "不動", "空箱"]


# ---------------------------------------------------------------- 第 1 层：不入库

def test_标题里根本没有型号的直接丢弃():
    # 实测：搜 RTX 5090 返回了这条，Mercari 的搜索是模糊的
    v = judge_snap(RULE, snap("NVIDIA V100 32GB ファン付き qwen27b/動画生成", 153000))
    assert v["keep"] is False and v["reject_reason"] == "no_keyword"


def test_型号写成全角也算命中不被丢弃():
    v = judge_snap(RULE, snap("ＲＴＸ５０９０ 32GB 美品", 380000))
    assert v["keep"] is True and v["matched"] == 1


# ---------------------------------------------------------------- 第 2 层：入库标 matched=0

def test_整机被标题排除词拦下但仍然入库():
    v = judge_snap(RULE, snap("ゲーミングPC Ultra 9 285K RTX 5090 メモリ64GB", 1498000))
    assert v["keep"] is True and v["matched"] == 0
    assert v["reject_reason"] == "excluded_title"


def test_散热器被排除词拦下():
    v = judge_snap(RULE, snap("未使用5個 INNO3D RTX 5090 X3 OC 32GB GPUクーラー", 18000))
    assert v["matched"] == 0 and v["reject_reason"] == "excluded_title"


def test_ジャンク品被排除():
    v = judge_snap(RULE, snap("Palit GeForce RTX 5090 GPUコア，メモリ無しジャンク品", 12800))
    assert v["matched"] == 0 and v["reject_reason"] == "excluded_title"


def test_笔记本靠价格上限兜住():
    # 标题里没有「ノート」，排除词抓不到；620000 超出单卡区间，由 price_over 挡下
    v = judge_snap(RULE, snap("ROG Strix SCAR 16 G635LX RTX5090 64GB 3T", 620000))
    assert v["matched"] == 0 and v["reject_reason"] == "price_over"


def test_Shops商家品默认不收():
    v = judge_snap(RULE, snap("【新品】グラフィックボード GeForce RTX 5090", 939800, item_type="shop"))
    assert v["matched"] == 0 and v["reject_reason"] == "shop_item"


def test_低于价格下限的配件():
    v = judge_snap(RULE, snap("RTX5090 用 サポートステー", 3000))
    assert v["matched"] == 0 and v["reject_reason"] == "price_under"


def test_排除原因优先级_永久性原因排在价格前面():
    # 同时触发 excluded_title 和 price_over，应记更有信息量的那个：
    # 它永远不会翻身，而 price_over 的降价后会重新命中
    v = judge_snap(RULE, snap("ゲーミングPC RTX 5090 搭載", 1498000))
    assert v["reject_reason"] == "excluded_title"


def test_品相白名单():
    r = dict(RULE, condition_ids="1,2")
    assert judge_snap(r, snap("RTX 5090 32GB", 380000, condition_id=4))["reject_reason"] == "condition"
    assert judge_snap(r, snap("RTX 5090 32GB", 380000, condition_id=2))["matched"] == 1


def test_排除词不能误杀ASUS_DUAL():
    # 词表里曾经有「5090D」（中国特供 D 版）。归一化会把「RTX 5090 DUAL」变成
    # rtx5090dual，里面正好含 5090d —— ASUS DUAL 这个主流型号会被当成 D 版杀掉。
    # D 版在日本实测 0 件，为防一个不存在的东西误杀主流型号不划算，所以词表里不放。
    assert judge_snap(RULE, snap("RTX 5090 DUAL 32GB", 380000))["matched"] == 1
    assert judge_snap(RULE, snap("ASUS DUAL GeForce RTX 5090 OC", 400000))["matched"] == 1


# ---------------------------------------------------------------- 合格品

def test_一块正常的单卡应该命中():
    v = judge_snap(RULE, snap("MSI GeForce RTX 5090 GAMING TRIO OC 32GB", 380000))
    assert v == {"keep": True, "matched": 1, "reject_reason": ""}


# ------------------------------------------------- 描述警示标签（只提示，不否决）

def test_描述命中只打标签_绝不影响是否合适():
    # 整个设计的核心取舍：误杀是沉默的（商品不会出现在任何列表里），
    # 漏筛是可见的（带黄标进来的坏货你扫一眼就跳过）。所以宁可漏筛。
    row = dict(snap("MSI GeForce RTX 5090 GAMING TRIO OC 32GB", 380000),
               desc_checked=1, description="ファンから異音あり、ジャンク扱いでお願いします。")
    assert judge_snap(RULE, row)["matched"] == 1          # 仍然算合适
    assert flag_desc(RULE, row["description"]) == "ジャンク"   # 只是挂个标签


def test_描述里的ジャンク会被标出来():
    assert flag_desc(RULE, "動作品ですが、ファンから異音。ジャンク扱いでお願いします。") == "ジャンク"


def test_描述干净则没有标签():
    assert flag_desc(RULE, "使用期間3ヶ月、動作確認済み。保証書あります。") == ""


def test_描述为空时没有标签():
    assert flag_desc(RULE, "") == ""


def test_不判断否定语境_卖家否认时照样挂标签():
    # 【这是有意为之，不是 bug】曾经为此做过一套日语否定词表 + 逐句切分，后来砍了：
    # 标签本来就只是「你来看一眼」，误挂一个的代价是多扫一眼，
    # 而那套逻辑要额外维护一份否定词表、还要处理句子边界，不值当。
    # 嫌标签吵就把那个词从 warn_desc 里删掉 —— 词表是面板上可编辑的。
    assert flag_desc(RULE, "マイニング等の負荷が高い用途では使用しておらず。") == "マイニング"
    assert flag_desc(RULE, "ジャンク品ではありません。動作確認済みです。") == "ジャンク"


def test_标签回显你填的原词而不是归一化结果():
    # 面板上看到「ジャンク」比看到归一化后的串更容易发现自己词表哪里写错了
    assert flag_desc(dict(RULE, warn_desc="ジャンク"), "これはジャンクです。") == "ジャンク"


def test_多个警示词命中时一起列出():
    assert flag_desc(RULE, "ジャンク品です。部品取りにどうぞ。") == "ジャンク,部品取り"


def test_警示词表归一化_全角半角写法都认():
    assert flag_desc(dict(RULE, warn_desc="ジャンク"), "これは ｼﾞｬﾝｸ 品です。") == "ジャンク"


def test_描述警示词和标题排除词是分开的():
    # 「ゲーミングPC」只在 exclude_any 里，不在 warn_desc 里 ——
    # 描述里的一句「ゲーミングPCにも使えます」不该给一块单卡挂标签
    assert flag_desc(RULE, "ゲーミングPCにも使えます。動作確認済み。") == ""


# ---------------------------------------------------------------- 捡漏判定

def test_低于中位数85pct算捡漏():
    assert is_deal(300000, 400000, 85) == (1, 75)


def test_接近中位数不算捡漏但仍给出百分比():
    assert is_deal(380000, 400000, 85) == (0, 95)


def test_样本不足时不判也不出百分比():
    assert is_deal(300000, None, 85) == (0, None)


def test_关掉捡漏判定仍然给百分比做参考():
    assert is_deal(300000, 400000, 0) == (0, 75)


# ---------------------------------------------------------------- 手动捡漏价

def test_手动捡漏价盖过百分比():
    """填了手动价，deal_ratio 就不生效 —— 面板摘要也必须跟着改口径，
    否则你会对着「低于 ¥706,500 算捡漏」纳闷为什么 ¥70 万的没标。"""
    # 中位 78.5万、百分比 90%（线在 70.65万）；手动价压到 70万
    assert is_deal(700_000, 785_000, 90, 700_000) == (0, 89)   # 不低于手动价 → 不是捡漏
    assert is_deal(650_000, 785_000, 90, 700_000) == (1, 82)   # 低于手动价 → 是
    # 同样的价，不填手动价时按百分比判就是捡漏 —— 证明确实是手动价在起作用
    assert is_deal(700_000, 785_000, 90, 0) == (1, 89)


def test_手动价不依赖成交样本():
    """【这才是手动价存在的理由】百分比那套要先有中位数，中位数要先攒够成交样本。
    规则刚建、或某个型号本来就成交稀少时，百分比整个不工作、捡漏徽标永远不亮，
    而你心里其实是有价的。"""
    assert is_deal(650_000, None, 90, 700_000) == (1, None)
    assert is_deal(720_000, None, 90, 700_000) == (0, None)
    # 对照：没有手动价时，没中位数就完全判不了
    assert is_deal(650_000, None, 90, 0) == (0, None)


def test_手动价填0等于没填():
    """0 是「不用手动价」，不是「低于 0 才算捡漏」（那会让捡漏永远不亮）。"""
    assert is_deal(300_000, 400_000, 85, 0) == is_deal(300_000, 400_000, 85)


def test_百分比照常给出_pct_供参考():
    """pct 是给人看的参考，和判定是两件事：手动价生效时它照样按中位数算。"""
    assert is_deal(650_000, 785_000, 0, 700_000)[1] == 82


# ---------------------------------------------------------------- 追踪的终态

def test_成交了也要留在追踪里():
    """卖掉/下架的商品【不摘追踪】—— 你盯了几天的东西，最该看的就是它最后卖了多少，
    一成交就从列表里消失等于把结果藏起来。

    写 status 的路径有两条：set_status（poller 里 6 个调用点都走它）和
    update_tracked（追踪刷新自己写）。任何一条偷偷清了 tracked_at，表现都是
    「追着追着东西不见了」，而且只在商品刚好成交的那一刻发生，很难复现。
    """
    import inspect

    from db import store

    for fn in (store.set_status, store.update_tracked):
        src = inspect.getsource(fn)
        assert "tracked_at = NULL" not in src, (
            f"{fn.__name__} 把 tracked_at 清了 —— 成交的商品会从追踪页消失")


def test_终态的不再发请求刷新():
    """留在页面上和继续刷新是两回事：状态到了终态就不会再变，再拉详情纯属烧配额。
    tracked_due 必须只挑还在动的那两种状态。
    """
    import inspect

    from db import store

    assert store.LIVE == ("on_sale", "trading")
    assert "LIVE" in inspect.getsource(store.tracked_due), (
        "tracked_due 要按 LIVE 过滤，否则卖掉的商品每轮还会各花一个请求")


def test_疑似预留_命中卖家给人留的货_不误中仕様同様専用配件():
    """2026-12 库里 1842 个标题，默认正则命中 41 个、全是预留，其中 21 件被当捡漏推过。"""
    import config
    from core.matcher import reserved_hint
    pat = config.SETTINGS_SPEC["reserved_pattern"][1]
    for t in ("MA様 1/2 124万円　ASUS ROG ASTRAL RTX 5090", "優*愛様 GIGABYTE GeForce RTX5090",
              "【レイ様専用】OMEN RTX 4090", "田中様ご専用 INNO3D RTX 5090", "渡辺さん専用5090",
              "専用　5090Dv2 美品", "MSI GeForce RTX 5090 bnlm0816様", "RTX 4080s 専用"):
        assert reserved_hint(t, pat), t
    for t in ("MSI RTX5090 32G VENTUS 3X OC VD9001（新品同様）", "オリジナル水冷仕様 GeForce RTX 4090",
              "Gainward RTX4090専用クーラー 部品交換や飾り物用", "EZDIY-FAB 12VHPWR 電源専用 PSUケーブル",
              "RTX 5090 Founders Edition 本体 専用箱付き", "超絶OC仕様の限定生産モデル"):
        assert not reserved_hint(t, pat), t
    assert not reserved_hint("MA様", ""), "留空＝关"
    assert not reserved_hint("MA様", "("), "正则写错当关，不能把推送带崩"



def test_价格上限是手动捡漏价的_deal_cap_pct():
    """规则 2 上限 ¥50 万、捡漏价 ¥60 万：一张 ¥55 万的 4090 原先先被判「超预算」，
    根本轮不到和捡漏价比 —— 两周里 8 件 ¥50.7〜55 万的成交了，一条都没推。
    现在填了捡漏价，上限就是它的 deal_cap_pct%（默认 200%），规则自己填的上限不再起作用。"""
    import config
    assert config.SETTINGS_SPEC["deal_cap_pct"][1] == 200
    from core.matcher import explain, price_cap
    rule = {"include_all": "4090", "price_min": 250_000, "price_max": 500_000,
            "deal_price": 600_000, "deal_cap_pct": 150}
    assert price_cap(rule) == 900_000
    assert judge_snap(rule, {"name": "RTX 4090", "price": 880_000})["matched"] == 1
    assert judge_snap(rule, {"name": "RTX 4090", "price": 950_000})["reject_reason"] == "price_over"
    assert "上限 ¥900,000（跟着手动捡漏价）" in explain(rule, {"reject_reason": "price_over",
                                                               "price": 950_000})
    # 上限比规则自己填的低也照样用它：整机规则上限 ¥250 万、捡漏价 ¥130 万 → ¥195 万
    assert price_cap({"price_max": 2_500_000, "deal_price": 1_300_000, "deal_cap_pct": 150}) == 1_950_000
    # 小于 100 按 100 算：上限永远不低于捡漏价，否则捡漏本身会被挡掉
    assert price_cap(dict(rule, deal_cap_pct=50)) == 600_000
    # 没填捡漏价：用规则自己的上限
    assert price_cap(dict(rule, deal_price=0)) == 500_000


def test_关掉_deal_cap_pct_时_捡漏价高过上限才把上限抬上去():
    from core.matcher import price_cap
    rule = {"price_max": 500_000, "deal_price": 600_000, "deal_cap_pct": 0}
    assert price_cap(rule) == 600_000
    assert price_cap(dict(rule, deal_price=400_000)) == 500_000
    assert price_cap(dict(rule, price_max=0)) == 0, "上限 0＝不限，不会被捡漏价反过来限住"


def test_成交轮不受任何上限限制():
    """市价中位数要看真实成交，不能被预算或捡漏价的 150% 截掉高价那一头。"""
    import inspect
    from core import poller
    src = inspect.getsource(poller.scan_sold)
    assert "dict(rule, price_max=0, deal_price=0)" in src
