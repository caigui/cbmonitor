# -*- coding: utf-8 -*-
"""更新 all_a_code.csv（全 A 股代码清单）。

规则（按用户要求：只在工作日获取最新的）：
- 交易日：当天尚未更新过才拉取 akshare 最新清单；已更新则沿用缓存。
- 非交易日：直接沿用本地缓存，不发无效请求。
- 路径基于脚本所在目录，不依赖启动时的工作目录。

用法：
    python get_all_code.py            # 交易日且当天未更新才拉取
    python get_all_code.py --force    # 忽略交易日/缓存判断，强制拉取
"""
import os
import sys
from datetime import date

import pandas as pd
import akshare as ak

HERE = os.path.dirname(os.path.abspath(__file__))
CSV_PATH = os.path.join(HERE, "all_a_code.csv")


def is_trading_day(day: date) -> bool:
    """判断是否交易日：优先 akshare 上交所交易日历，失败降级为周一至周五。"""
    try:
        cal = ak.tool_trade_date_hist_sina()
        trading_days = set(pd.to_datetime(cal["trade_date"]).dt.date)
        return day in trading_days
    except Exception as e:
        print(f"[warn] 交易日历获取失败({e})，降级为 weekday 判断")
        return day.weekday() < 5


def updated_today(path: str, day: date) -> bool:
    """文件修改日期是否为今天。"""
    if not os.path.exists(path):
        return False
    return date.fromtimestamp(os.path.getmtime(path)) == day


def get_all_stock_code(force: bool = False) -> bool:
    today = date.today()
    if not force:
        if not is_trading_day(today):
            print(f"[skip] {today} 非交易日，沿用缓存 {CSV_PATH}")
            return False
        if updated_today(CSV_PATH, today):
            print(f"[skip] {CSV_PATH} 今日已更新，沿用缓存")
            return False

    print(f"[update] 从 akshare 拉取全 A 股代码清单 ({today}) ...")
    try:
        df = ak.stock_info_a_code_name()
    except Exception as e:
        print(f"[error] akshare 拉取失败: {e}，保留原文件")
        return False
    if df is None or df.empty:
        print("[error] akshare 返回空清单，保留原文件")
        return False

    df.to_csv(CSV_PATH, index=False, encoding="utf-8-sig")
    print(f"[done] 已保存 {len(df)} 只股票 -> {CSV_PATH}")
    return True


if __name__ == "__main__":
    get_all_stock_code(force="--force" in sys.argv)
