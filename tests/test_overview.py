"""命中页顶上那排概览数字里的「抓取」：哪些「规则 × 源」好一阵没扫了。"""
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from web import ui as wui  # noqa: E402

NOW = datetime(2026, 12, 23, 12, 0)
FAST = {"id": 1, "name": "5090 单卡", "enabled": 1, "quick_min": 5, "sources": "mercari"}
SLOW = {"id": 4, "name": "5090 整机", "enabled": 1, "quick_min": 30, "sources": "mercari"}


def test_按各自的节奏判滞后_至少30分钟():
    ss = {(1, "mercari"): {"last_scan_at": NOW - timedelta(minutes=40)},
          (4, "mercari"): {"last_scan_at": NOW - timedelta(minutes=40)}}
    lag, latest = wui.scan_lag([FAST, SLOW], ss, NOW)
    # 5 分钟一轮的规则 40 分钟没扫就不对了；30 分钟一轮的整机规则 40 分钟没扫还正常（3 个周期＝90 分钟）
    assert lag == ["5090 单卡 · メルカリ"]
    assert latest == NOW - timedelta(minutes=40)


def test_停用的规则和从没扫过的不算():
    ss = {(1, "mercari"): {"last_scan_at": NOW - timedelta(days=3)}}
    lag, latest = wui.scan_lag([dict(FAST, enabled=0), SLOW], ss, NOW)
    assert lag == [] and latest is None
