"""面板摘要里的两句话，写错了不会报错，只会让人纳闷。

  捡漏线  手动价一填就盖过百分比（core/matcher.is_deal），但成交页原先只按百分比算 ——
          四条规则都填了手动价，显示的全是不生效的那条线。
  预算    price_max=0 是「不限」，写成「¥500,000〜¥0」看着像配错了。
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from web.ui import budget_text, deal_line  # noqa: E402


def test_手动价盖过百分比():
    assert deal_line({"deal_price": 700_000, "deal_ratio": 90}, 800_000) == "手动捡漏价 ¥700,000"
    assert deal_line({"deal_price": 700_000, "deal_ratio": 90}, None) == "手动捡漏价 ¥700,000"


def test_手动价高过市价中位要说出来():
    """那样一大半在售都算捡漏、都会推到手机上 —— 2026-10 推出去的 87 条里 51 条按现价算不低于市价中位。"""
    assert deal_line({"deal_price": 950_000, "deal_ratio": 90}, 800_000) == \
        "手动捡漏价 ¥950,000（比市价中位还高 19%）"
    # 高一点点也要写出来，不能显示成「高 0%」
    assert deal_line({"deal_price": 600_000, "deal_ratio": 90}, 599_000).endswith("还高 1%）")


def test_没手动价时按中位数百分比():
    assert deal_line({"deal_price": 0, "deal_ratio": 90}, 800_000) == "低于 ¥720,000 算捡漏"


def test_算不出就空():
    assert deal_line({"deal_price": 0, "deal_ratio": 90}, None) == ""
    assert deal_line({"deal_price": 0, "deal_ratio": 0}, 800_000) == ""


def test_预算上限0是不限():
    assert budget_text({"price_min": 500_000, "price_max": 1_200_000}) == "¥500,000〜¥1,200,000"
    assert budget_text({"price_min": 500_000, "price_max": 0}) == "¥500,000 起，不限上限"
    assert budget_text({"price_min": 0, "price_max": 0}) == "不限"


def test_成交页和命中页用同一个捡漏线函数():
    import inspect
    from web import ui
    def real(r):                                  # ui.refreshable 包着真函数在 .func；普通函数原样
        return getattr(r, "func", r)

    for fn in (real(ui.sold_view), real(ui.hits_view)):
        src = inspect.getsource(fn)
        assert "deal_line(rule, med)" in src, f"{fn.__name__} 没走 deal_line，两页会各说各的"


def test_价格上限跟着手动捡漏价走_摘要两处都说清():
    """不说的话「预算」那一栏写着 ¥90 万、规则里填的却是 ¥50 万，会以为保存出了错。"""
    rule = {"deal_price": 600_000, "deal_ratio": 90, "price_min": 250_000, "price_max": 500_000,
            "deal_cap_pct": 150}
    assert deal_line(rule, 474_000) == "手动捡漏价 ¥600,000（比市价中位还高 27%；价格上限取它的 150%）"
    assert budget_text(rule) == "¥250,000〜¥900,000"
    # 关掉 deal_cap_pct：只在捡漏价高过上限时抬到捡漏价
    off = dict(rule, deal_cap_pct=0)
    assert deal_line(off, None) == "手动捡漏价 ¥600,000（高过你填的价格上限 ¥500,000，上限已跟到这个价）"
    assert budget_text(off) == "¥250,000〜¥600,000"
    assert budget_text({"price_min": 0, "price_max": 0, "deal_price": 0}) == "不限"
