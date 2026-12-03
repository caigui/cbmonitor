from datetime import datetime, time

# ============ 提醒时间窗口（统一口径） ============
# 用户要求：只在每个交易日的 09:05–15:30 期间推送提醒。
# 之前是 9:00–15:00 且 is_trading_time() 直接 return True（等于全天放行），
# is_notification_time() 只在 10/12/14 点整触发，口径分散且不符合要求。
ALERT_START = time(9, 5)
ALERT_END = time(15, 30)

# 2026 年 A 股休市日（与 etfarb/core/bond_etf_valuation.py 的 _CN_HOLIDAYS_2026 保持一致）
_CN_HOLIDAYS_2026 = {
    "2026-01-01", "2026-01-02", "2026-01-03",
    "2026-02-15", "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19",
    "2026-02-20", "2026-02-21", "2026-02-22", "2026-02-23",
    "2026-04-04", "2026-04-05", "2026-04-06",
    "2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04", "2026-05-05",
    "2026-06-19", "2026-06-20", "2026-06-21",
    "2026-09-25", "2026-09-26", "2026-09-27",
    "2026-10-01", "2026-10-02", "2026-10-03", "2026-10-04",
    "2026-10-05", "2026-10-06", "2026-10-07",
}


def is_trading_day(now=None):
    """是否 A 股交易日：排除周末与法定休市日。"""
    now = now or datetime.now()
    if now.weekday() >= 5:
        return False
    return now.strftime("%Y-%m-%d") not in _CN_HOLIDAYS_2026


def is_alert_window(now=None):
    """是否落在提醒窗口内：交易日 09:05–15:30。"""
    now = now or datetime.now()
    if not is_trading_day(now):
        return False
    return ALERT_START <= now.time() <= ALERT_END


def is_trading_time():
    """交易时段门控（供 qdii / stock_exchange 提醒调用）。

    改为交易日 09:05–15:30，与用户要求的提醒窗口一致。
    """
    return is_alert_window()


def is_notification_time():
    """一天只在指定时间通知。

    保持「整点前后几分钟触发」的语义，只把触发点收进 09:05–15:30 且限定交易日，
    避免改成连续窗口后每 10 分钟重复推送同一批打新公告。
    """
    now = datetime.now()
    if not is_trading_day(now):
        return False
    if not (ALERT_START <= now.time() <= ALERT_END):
        return False
    return now.hour in [10, 12, 14] and now.minute in [0, 1, 2]


def is_past_1500():
    """Function to check if it's past 15:00"""
    return False
    now = datetime.now()
    return now.hour >= 15


# 测试函数
# if __name__ == "__main__":
#     if is_past_1500():
#         print("当前时间是交易日的工作时间（周一到周五的9:30-15:00）。")
#     else:
#         print("当前时间不是交易日的工作时间（周一到周五的9:30-15:00）。")
