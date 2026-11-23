# -*- coding: utf-8 -*-
"""
backend/intraday_collect.py —— 盘中全量档案定时刷新（2026-11-23）
=====================================================================
背景
----
原来「全量数据」（cb_bond_profile 静态档案）只在交易日由 systemd timer 拉 4 次：
    09:05 pre / 15:35 close / 16:30 retry / 20:00 retry
盘中档案一直停留在开盘前的快照上，导致：
  · 档案里的东财静态字段（转股价调整、评级、剩余规模）当天不更新；
  · 新上市转债要等 15:35 才出现在档案里；
  · 提醒线程虽然有 refresh_now() 抓实时行情，但那是**叠加在旧档案之上**的。

本模块做的事
------------
  交易时段（9:15-11:30 / 13:00-15:05）：每 5 分钟拉一次全量档案。
  非交易时段：**只在进程启动时拉一次**，之后不再拉（用户明确要求）。

为什么用子进程而不是直接 import
--------------------------------
  collect_once 要 import akshare + pandas，并跑几十秒的网络采集。
  放进 uvicorn 进程会与事件循环争 GIL，把看板卡住。
  子进程方式与既有 systemd timer 完全同构（同一个脚本、同一个质量闸门），
  崩溃/超时都不会影响主服务，也天然复用了 collect_once 的采集锁。

与 timer 的分工（互不冲突）
--------------------------
  · 本模块 mode=intraday：**只写 cb_bond_profile**，不写 cb_daily_snapshot、
    不写 data_status（否则 16:30 的 retry 会被误判为「15:35 已成功」而跳过）。
  · timer 的 close/retry 仍负责收盘存档，行为完全不变。
  · 两者同时触发时由 collect_once 的采集锁串行化，后来者本轮直接跳过。

用法
----
  随 backend/main.py 的 startup 事件自动挂 daemon 线程，无需单独启动。
  手工自测：
      python backend/intraday_collect.py --once            # 立即拉一次后退出
      python backend/intraday_collect.py --once --dry-run  # 只看会不会拉，不真拉
"""
from __future__ import print_function

import argparse
import datetime
import os
import subprocess
import sys
import threading
import traceback

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

PROJ_ROOT = os.path.dirname(_HERE)
LOG_DIR = os.path.join(PROJ_ROOT, "log")
LOG_FILE = os.path.join(LOG_DIR, "intraday_collect.log")
COLLECT_SCRIPT = os.path.join(_HERE, "collect_once.py")

# 交易时段每 5 分钟一轮；可用环境变量覆盖（秒）
INTERVAL = int(os.environ.get("CB_INTRADAY_INTERVAL", "300") or 300)
# 单次采集子进程超时（秒）。akshare 一览表 + 新浪 + 增量条款，正常 15~40s。
SUBPROCESS_TIMEOUT = int(os.environ.get("CB_INTRADAY_TIMEOUT", "180") or 180)
# 非交易时段「哨兵」轮询间隔（秒）：只为及时发现开盘，不发请求，空转代价极低。
# 60s 意味着 13:00 开盘最晚 13:01 恢复采集，相对 5 分钟周期可忽略。
IDLE_POLL = int(os.environ.get("CB_INTRADAY_IDLE_POLL", "60") or 60)
ENABLED = os.environ.get("CB_INTRADAY_COLLECT", "1").strip() not in ("0", "false", "False")


def _logf(msg):
    line = "[%s] %s" % (datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    try:
        if not os.path.isdir(LOG_DIR):
            os.makedirs(LOG_DIR)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line)
    except Exception:
        pass


def _is_trading_now() -> bool:
    """复用实时层的交易时段判定，避免两处口径分叉。"""
    try:
        from services.realtime_service import is_trading_now
        return is_trading_now()
    except Exception:
        now = datetime.datetime.now()
        if now.weekday() >= 5:
            return False
        t = now.time()
        return (datetime.time(9, 15) <= t <= datetime.time(11, 30)) or \
               (datetime.time(13, 0) <= t <= datetime.time(15, 5))


def collect_once_now(dry_run: bool = False) -> dict:
    """跑一次全量采集（子进程）。返回 {ok, code, elapsed, reason}。"""
    if dry_run:
        return {"ok": True, "code": 0, "elapsed": 0.0,
                "reason": "dry-run：未实际采集"}

    py = sys.executable
    cmd = [py, COLLECT_SCRIPT, "--mode", "intraday"]
    t0 = datetime.datetime.now()
    try:
        p = subprocess.run(cmd, cwd=_HERE, timeout=SUBPROCESS_TIMEOUT,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = (p.stdout or b"").decode("utf-8", "replace")
        elapsed = (datetime.datetime.now() - t0).total_seconds()
        if p.returncode != 0:
            tail = "\n".join(out.strip().splitlines()[-6:])
            _logf("采集失败(code=%d, %.1fs)：\n%s" % (p.returncode, elapsed, tail))
            return {"ok": False, "code": p.returncode, "elapsed": elapsed,
                    "reason": "子进程退出码 %d" % p.returncode}
        # 成功只记一行摘要，避免每 5 分钟往日志里灌几十行
        last = ""
        for ln in reversed(out.strip().splitlines()):
            if "完成:" in ln or "跳过" in ln:
                last = ln.strip()
                break
        _logf("采集完成 %.1fs%s" % (elapsed, ("：%s" % last) if last else ""))
        return {"ok": True, "code": 0, "elapsed": elapsed, "reason": "ok"}

    except subprocess.TimeoutExpired:
        elapsed = (datetime.datetime.now() - t0).total_seconds()
        _logf("采集超时（>%ds），已放弃本轮" % SUBPROCESS_TIMEOUT)
        return {"ok": False, "code": -1, "elapsed": elapsed, "reason": "超时"}
    except Exception as e:
        _logf("采集异常：%s\n%s" % (e, traceback.format_exc()))
        return {"ok": False, "code": -1, "elapsed": 0.0, "reason": str(e)}


def run_forever(interval: int = INTERVAL):
    """主循环：启动即拉一次；之后仅在交易时段每 interval 秒拉一次。"""
    _logf("盘中采集调度启动：交易时段每 %d 秒一次；非交易时段仅启动时一次"
          % interval)

    # ① 启动即拉一次（覆盖「非交易时段只需要启动获取一次」）
    if _is_trading_now():
        _logf("启动时处于交易时段，先拉一次")
    else:
        _logf("启动时非交易时段，按需拉一次（本轮后不再重复）")
    collect_once_now()
    non_trading_done = not _is_trading_now()

    # ② 之后只在交易时段内循环
    while True:
        try:
            trading = _is_trading_now()
            if not trading:
                if not non_trading_done:
                    _logf("收盘/午休，暂停盘中采集（等待下一个交易时段）")
                    non_trading_done = True
                threading.Event().wait(IDLE_POLL)   # 哨兵轮询，只为发现开盘
                continue
            non_trading_done = False
            threading.Event().wait(interval)
            # 醒来后再确认一次仍在交易时段，避免睡过收盘点又白拉一次
            if not _is_trading_now():
                continue
            collect_once_now()
        except Exception:
            _logf("调度循环异常（继续）:\n%s" % traceback.format_exc())
            threading.Event().wait(60)


def start_background(interval: int = INTERVAL):
    """给 backend/main.py 用：挂 daemon 线程。"""
    if not ENABLED:
        _logf("盘中采集已关闭（CB_INTRADAY_COLLECT=0）")
        return None
    th = threading.Thread(target=_bg_guard, args=(interval,),
                          name="intraday_collect", daemon=True)
    th.start()
    return th


def _bg_guard(interval):
    try:
        run_forever(interval=interval)
    except Exception:
        _logf("盘中采集线程退出:\n%s" % traceback.format_exc())


def main():
    try:
        sys.stdout = open(sys.stdout.fileno(), mode="w", encoding="utf-8", buffering=1)
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="CBMonitor 盘中全量档案刷新")
    ap.add_argument("--once", action="store_true", help="立即拉一次后退出")
    ap.add_argument("--dry-run", action="store_true", help="不实际采集，只打印判定")
    ap.add_argument("--interval", type=int, default=INTERVAL, help="交易时段间隔秒（默认 300）")
    a = ap.parse_args()

    if a.once:
        trading = _is_trading_now()
        print("当前交易时段: %s" % ("是" if trading else "否"))
        r = collect_once_now(dry_run=a.dry_run)
        print("结果: %s" % r)
        return 0 if r.get("ok") else 1

    try:
        run_forever(interval=a.interval)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
