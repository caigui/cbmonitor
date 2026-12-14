import os

from log import Log

# [2026-12-14] 日志目录改为相对本文件的项目根目录下 log/，与其他模块保持一致：
#   backend/intraday_collect.py、backend/strategy_c_alert.py 均用
#   _HERE = dirname(abspath(__file__)) -> PROJ_ROOT = dirname(_HERE) -> join(PROJ_ROOT, "log")。
# 本文件位于 cbmonitor/notice/，故 PROJ_ROOT 即 cbmonitor/，日志落到 cbmonitor/log/。
# 注意 Log 类内部用字符串拼接（directory + name + ".log"），目录必须以分隔符结尾。
_HERE = os.path.dirname(os.path.abspath(__file__))
PROJ_ROOT = os.path.dirname(_HERE)
LOG_DIR = os.path.join(PROJ_ROOT, "log") + os.sep

log = Log(LOG_DIR, "StockExchangeAlert")
log.log_initialize()
