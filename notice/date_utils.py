from datetime import datetime, time

# ============ 提醒时间窗口（统一口径） ============
# 用户要求：只在每个交易日的 09:15–15:30 期间推送提醒。
# 起点取 9:15：9:05 集合竞价还没结束，行情仍是上一交易日旧值，容易推错。
ALERT_START = time(9, 15)
ALERT_END = time(15, 30)

# ============ 套利类提醒的起点：09:20 ============
# 2026-12-09 用户要求：QDII T-1 溢价这类"按价格套利"的提醒推迟到 9:20。
# 原因：09:15–09:25 是集合竞价，未撮合标的的现价还是昨收，9:20 前撮合量极少，
#       算出来的溢价率/涨幅不具备可比性，推出去就是噪声甚至假信号。
ARB_ALERT_START = time(9, 20)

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
    """是否落在提醒窗口内：交易日 09:15–15:30。"""
    now = now or datetime.now()
    if not is_trading_day(now):
        return False
    return ALERT_START <= now.time() <= ALERT_END


def is_trading_time():
    """交易时段门控（供 qdii / stock_exchange 提醒调用）。

    改为交易日 09:15–15:30，与用户要求的提醒窗口一致。
    """
    return is_alert_window()


def is_arbitrage_window(now=None):
    """套利类提醒窗口：交易日 **09:20**–15:30。

    QDII T-1 溢价等"比价套利"提醒用它，不用 is_trading_time：
    9:20 前集合竞价尚未有效撮合，价格不代表真实供需，按它算的溢价会误导。
    """
    now = now or datetime.now()
    if not is_trading_day(now):
        return False
    return ARB_ALERT_START <= now.time() <= ALERT_END


def is_notification_time():
    """一天只在指定时间通知。

    保持「整点前后几分钟触发」的语义，只把触发点收进 09:15–15:30 且限定交易日，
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
