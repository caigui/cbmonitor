# -*- coding: utf-8 -*-
"""
可转债三条经典提醒规则（从 notice/cb 迁入，改用 cbmonitor 全量数据）
======================================================================
迁移说明
--------
原 notice/cb 用 akshare 现价表 + 进程内基线快照，且取数链路被注释，实际从不触发。
这里改用 cbmonitor 已采集的全量转债档案（BondVO），字段现成、口径更稳：

| 规则        | 数据源（BondVO 字段）                      | 判定                                  |
|-------------|-------------------------------------------|---------------------------------------|
| 现价波动    | bond_change_pct（当日涨跌幅）             | abs > 15%                             |
| 溢价率波动  | premium_rate − ma20_premium_rate          | abs > 5 个百分点（偏离20日均值）       |
| 负溢价率    | premium_rate + 强赎状态（akshare 强赎表） | <0；已公告强赎收紧到 < -0.5           |

相比原实现的改进
----------------
1. 溢价率波动基线由「进程启动快照」改为 ma20_premium_rate（20日均值）——
   重启不丢基线、不受启动时点影响；数据库无 20 日均值的老记录会跳过该规则。
2. 强赎状态按需加载并缓存（每日刷新一次），失败不影响另外两条规则。
3. 纯函数判定 + 结构化命中，接入 strategy_c_alert 的推送/去重框架。

约定：溢价率单位是百分数数值（0=0%，-0.5=-0.5%）。
"""
from __future__ import print_function

import datetime
import threading

# ----------------------------- 阈值配置 -----------------------------
PRICE_CHANGE_THRESHOLD = 15.0        # 现价涨跌幅阈值（%）
PREMIUM_DEV_THRESHOLD = 5.0          # 溢价率偏离20日均值的阈值（百分点）
NEGATIVE_PREMIUM_THRESHOLD = 0.0     # 负溢价触发线
REDEEM_NEGATIVE_THRESHOLD = -0.5     # 已公告强赎时的收紧触发线
REDEEMED_STATUS = "已公告强赎"

RULE_PRICE = "price_swing"
RULE_PREMIUM_DEV = "premium_deviation"
RULE_NEGATIVE = "negative_premium"

RULE_TITLES = {
    RULE_PRICE: "现价大幅波动±15%",
    RULE_PREMIUM_DEV: "转股溢价率偏离20日均值±5",
    RULE_NEGATIVE: "转股溢价率为负预警",
}

# ----------------------------- 强赎状态缓存 -----------------------------
_redeem_lock = threading.Lock()
_redeem_cache = {"date": "", "status": {}}


def _redeem_status_map():
    """返回 {转债代码: 强赎状态}，每日刷新一次；失败返回上次的缓存或空字典。"""
    today = datetime.datetime.now().strftime("%Y-%m-%d")
    with _redeem_lock:
        if _redeem_cache["date"] == today:
            return _redeem_cache["status"]
    try:
        import akshare as ak
        df = ak.bond_cb_redeem_jsl()
        status = {}
        if df is not None and "代码" in df.columns and "强赎状态" in df.columns:
            for _, row in df.iterrows():
                status[str(row["代码"]).strip()] = str(row["强赎状态"]).strip()
        with _redeem_lock:
            _redeem_cache["date"] = today
            _redeem_cache["status"] = status
        return status
    except Exception:
        with _redeem_lock:
            return _redeem_cache["status"]   # 取数失败用旧缓存，不阻断


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


# ----------------------------- 三条规则 -----------------------------
def check_price_swing(bond):
    """规则1：当日涨跌幅绝对值 > 15%。

    必须"今日真实成交过"（bond_traded_today）才判定：集合竞价未撮合 / 停牌时
    bond_change_pct 是档案里的旧涨跌幅，拿它判 ±15% 会推假信号。
    """
    if not bool(getattr(bond, "bond_traded_today", True)):
        return None
    cp = _f(getattr(bond, "bond_change_pct", None))
    if cp is None or abs(cp) <= PRICE_CHANGE_THRESHOLD:
        return None
    return {
        "rule": RULE_PRICE,
        "title": RULE_TITLES[RULE_PRICE],
        "code": getattr(bond, "bond_code", ""),
        "name": getattr(bond, "bond_name", ""),
        "metric": "当日涨跌 %+.2f%%" % cp,
        "value": cp,
    }


def check_premium_deviation(bond):
    """规则2：转股溢价率偏离 20 日均值 > 5 个百分点。

    数据库无 ma20_premium_rate 的历史记录（值为0）时跳过，避免误报。
    溢价率当日不可比（premium_stale，见 realtime_service）时跳过。
    """
    if bool(getattr(bond, "premium_stale", False)):
        return None
    pr = _f(getattr(bond, "premium_rate", None))
    ma = _f(getattr(bond, "ma20_premium_rate", None))
    if pr is None or ma is None or ma == 0.0:
        return None
    dev = pr - ma
    if abs(dev) <= PREMIUM_DEV_THRESHOLD:
        return None
    return {
        "rule": RULE_PREMIUM_DEV,
        "title": RULE_TITLES[RULE_PREMIUM_DEV],
        "code": getattr(bond, "bond_code", ""),
        "name": getattr(bond, "bond_name", ""),
        "metric": "溢价 %.2f%% vs 20日均 %.2f%%（偏离 %+.2f pct）" % (pr, ma, dev),
        "value": dev,
    }


def check_negative_premium(bond, redeem_status=None):
    """规则3：转股溢价率为负；已公告强赎时收紧到 < -0.5。

    溢价率当日不可比（premium_stale）时跳过 —— 2026-12-09 事故：
    9:23 集合竞价里转债未撮合（现价=昨收，volume=0），正股已有新价，
    两边不同时点硬算溢价率 ⇒ 集体跌破 0 ⇒ 推出一条假"负溢价"。修复在
    realtime_service._apply_realtime 的配对判定，这里负责不消费不可比值。
    """
    if bool(getattr(bond, "premium_stale", False)):
        return None
    pr = _f(getattr(bond, "premium_rate", None))
    if pr is None:
        return None
    threshold = (REDEEM_NEGATIVE_THRESHOLD
                 if redeem_status == REDEEMED_STATUS
                 else NEGATIVE_PREMIUM_THRESHOLD)
    if pr >= threshold:
        return None
    return {
        "rule": RULE_NEGATIVE,
        "title": RULE_TITLES[RULE_NEGATIVE],
        "code": getattr(bond, "bond_code", ""),
        "name": getattr(bond, "bond_name", ""),
        "metric": "溢价 %.2f%%%s" % (pr, "（已公告强赎，阈值 -0.5%%）"
                                   if redeem_status == REDEEMED_STATUS else ""),
        "value": pr,
    }


def evaluate_all(bonds, with_redeem=True):
    """对全量转债跑三条规则，返回命中列表。

    bonds: List[BondVO]
    with_redeem: 是否加载强赎状态（规则3用）；dry-run/自测可传 False。
    """
    redeem = _redeem_status_map() if with_redeem else {}
    hits = []
    for b in bonds:
        for fn in (check_price_swing, check_premium_deviation):
            h = fn(b)
            if h:
                hits.append(h)
        code = str(getattr(b, "bond_code", "") or "").strip()
        h = check_negative_premium(b, redeem.get(code))
        if h:
            hits.append(h)
    return hits


# ----------------------------- 自测 -----------------------------
def _self_test():
    class B(object):
        def __init__(self, code, cp, pr, ma):
            self.bond_code, self.bond_name = code, "测试债"
            self.bond_change_pct, self.premium_rate, self.ma20_premium_rate = cp, pr, ma

    cases = [
        (B("110001", 16.0, 5.0, 4.0), True, False, False),  # 涨16%；溢价偏离仅1，不触发
        (B("110002", 15.0, 0.0, 0.0), False, False, False),  # 恰15%，无数据基线
        (B("110003", -16.0, 12.0, 5.0), True, True, False),  # 跌16% + 偏离7
        (B("110004", 0.0, -0.3, 2.0), False, False, True),   # 负溢价
        (B("110005", 0.0, 3.0, 0.0), False, False, False),   # 无20日均值
    ]
    for b, e1, e2, e3 in cases:
        r1 = check_price_swing(b)
        r2 = check_premium_deviation(b)
        r3 = check_negative_premium(b)
        assert bool(r1) == e1, (b.bond_code, "price", r1)
        assert bool(r2) == e2, (b.bond_code, "premium", r2)
        assert bool(r3) == e3, (b.bond_code, "negative", r3)
    # 强赎收紧：-0.3 普通触发、已公告强赎不触发
    b = B("110006", 0.0, -0.3, 1.0)
    assert check_negative_premium(b, None) is not None
    assert check_negative_premium(b, REDEEMED_STATUS) is None
    b2 = B("110007", 0.0, -0.6, 1.0)
    assert check_negative_premium(b2, REDEEMED_STATUS) is not None
    print("ALL_PASS (%d cases)" % (len(cases) + 2))


if __name__ == "__main__":
    _self_test()
