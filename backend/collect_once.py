"""
CBMonitor 独立采集脚本（静态档案 + 收盘存档）

两种调用方式：
  A. systemd timer（交易日 4 次，进程独立于 uvicorn）
       pre   (09:05)      建立当天档案，让当日新上市转债可见；当天已有数据则跳过
       close (15:35)      强制重采，覆盖当天快照为收盘数据
       retry (16:30/20:00) 仅当 15:35 未成功时补跑
  B. 进程内调度（intraday，见 backend/intraday_collect.py）
       intraday           盘中每 5 分钟刷新档案；**只写 cb_bond_profile**

intraday 与上面三种模式的本质区别（🔴 改动时必须守住）：
  · 不写 cb_daily_snapshot —— 那是「历史收盘存档」，一天一条。盘中写进去
    会把当天快照改成 14:32 的盘中价，收盘存档被永久污染。
  · 不写 data_status —— should_skip(retry) 用 updated_at.hour >= 15 判断
    「15:35 是否已成功」，盘中 15:02 一写就会让 16:30 的补跑被误跳过。
  · 质量闸门照旧（条数/条款/到期日/退市/赎回价），脏数据绝不进档案。

质量闸门：条数、到期日、条款完整度、退市债，任一不过则不写库、退出码 1、告警，
保留上一日档案，避免把脏数据推给盘中看板。
"""
import os
import sys
import time
import argparse
import logging
import subprocess
from datetime import datetime

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from models.database import db_manager, init_database, PROJ_ROOT
from services.data_collector import collector
from services.calc_engine import is_new_listing

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("CBCollect")

MIN_BONDS = 250
MIN_TERMS = 800
# 条款是低频静态数据：日常只查新上市债，每 7 天全量重建一次校准退市/评级变动。
TERMS_REFRESH_DAYS = 7
# 互斥锁：intraday 与 timer 的 close/retry 可能同时触发（15:35 前后）。
# 并发写档案会互相整表删除/重建，必须串行。超过该秒数视为死锁残留，允许抢占。
LOCK_FILE = os.path.join(PROJ_ROOT, "log", ".collect.lock")
LOCK_STALE_SECONDS = 300



def alert(msg: str):
    logger.error(msg)
    cmd = os.environ.get("CB_ALERT_CMD", "").strip()
    if cmd:
        try:
            subprocess.run([cmd, msg], timeout=20, check=False)
        except Exception as e:
            logger.error("告警发送失败: %s", e)


# ============ 采集互斥锁 ============

def acquire_lock() -> bool:
    """独占采集。intraday 与 timer 的 close/retry 可能撞车（15:35 前后）。

    用 O_CREAT|O_EXCL 建锁文件；锁文件超龄（>LOCK_STALE_SECONDS）视为上次
    进程被 kill 留下的残留，直接抢占，避免永久卡死。
    """
    try:
        d = os.path.dirname(LOCK_FILE)
        if d and not os.path.isdir(d):
            os.makedirs(d)
        try:
            age = time.time() - os.path.getmtime(LOCK_FILE)
            if age > LOCK_STALE_SECONDS:
                logger.warning("发现超龄采集锁（%.0fs），抢占", age)
                os.remove(LOCK_FILE)
        except OSError:
            pass
        fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        return False
    except Exception as e:
        logger.warning("采集锁创建失败（继续执行）: %s", e)
        return True


def release_lock():
    try:
        os.remove(LOCK_FILE)
    except OSError:
        pass



def is_trading_day(today: str) -> bool:
    """法定节假日兜底：新浪行情日期非今天则不采，避免写出 10-01 那种空快照。

    一次轻量请求（约 0.5s）；接口不可用时返回 True，不阻断正常采集。
    """
    try:
        s = requests.Session()
        s.trust_env = False
        s.headers.update({"Referer": "https://finance.sina.com.cn/", "User-Agent": "Mozilla/5.0"})
        r = s.get("http://hq.sinajs.cn/list=sh113050", timeout=8)
        r.encoding = "gbk"
        f = r.text.split('"')[1].split(",") if '"' in r.text else []
        d = f[30] if len(f) > 30 else ""
        return (not d) or d == today
    except Exception as e:
        logger.warning("交易日检查不可用，按交易日继续: %s", e)
        return True


def should_skip(mode: str, today: str) -> bool:
    st = db_manager.get_status()
    if not st or st.data_date != today:
        return False
    if mode == "pre":
        return True
    if mode == "retry":
        # 15:35 那次成功写过（updated_at 在 15 点后）就无需补跑
        return bool(st.updated_at and st.updated_at.hour >= 15)
    return False


def quality_gate(bonds, terms, today: str):
    """返回 (是否通过, 说明)。失败一律不写库。"""
    if len(bonds) < MIN_BONDS:
        return False, f"条数过少: {len(bonds)} < {MIN_BONDS}"
    if len(terms) < MIN_TERMS:
        return False, f"东财条款不完整: {len(terms)} < {MIN_TERMS}（退市债过滤会失灵）"
    no_redeem = []
    for b in bonds:
        code = b.get("bond_code", "")
        name = b.get("bond_name", "")
        maturity = (b.get("maturity_date", "") or "")[:10]
        if "退" in name or code.startswith("40"):
            return False, f"疑似退市债混入: {code} {name}"
        if maturity and maturity < today:
            return False, f"已到期债混入: {code} {name} maturity={maturity}"
        # 到期赎回价来自 REDEEM_CLAUSE 解析，解析不到时 YTM 会跳过计算。
        # 允许个别特殊条款缺失，但大面积缺失说明条款格式变了或缓存回退旧版 ⇒ 拒绝写库。
        if not (b.get("maturity_redeem_price") or 0) > 0:
            no_redeem.append(code)
    if len(no_redeem) > 10:
        return False, f"到期赎回价缺失 {len(no_redeem)} 只 > 10（YTM 会大面积失真）: {no_redeem[:5]}"
    return True, (f"条数 {len(bonds)} / 条款 {len(terms)} / 无到期退市债"
                  f" / 缺赎回价 {len(no_redeem)} 只")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--mode", choices=["pre", "close", "retry", "auto", "intraday"], default="auto",
        help="auto 按当前时间推断：09:xx=pre / 15:xx=close / 其余=retry；"
             "intraday = 盘中刷新档案（不写收盘存档、不写采集状态）",
    )
    parser.add_argument(
        "--full-terms", action="store_true",
        help="强制全量重建东财条款缓存（默认按缓存年龄自动判断）",
    )
    args = parser.parse_args()

    init_database()
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    mode = args.mode
    if mode == "auto":
        hm = now.hour * 100 + now.minute
        mode = "pre" if hm < 1000 else ("close" if hm < 1600 else "retry")

    if not is_trading_day(today):
        logger.info("[%s] 非交易日（%s），跳过", mode, today)
        return 0

    # intraday 每 5 分钟一轮，绝不能幂等跳过（否则只跑第一轮，之后全是空转）
    if mode != "intraday" and should_skip(mode, today):
        logger.info("[%s] 当天已有有效数据，幂等跳过", mode)
        return 0

    if not acquire_lock():
        logger.info("[%s] 另一采集进程正在运行，跳过本轮", mode)
        return 0

    try:
        return _collect(mode, today, args)
    finally:
        release_lock()


def _collect(mode: str, today: str, args) -> int:
    logger.info("[%s] 开始采集 %s", mode, today)
    cached = db_manager.get_terms()
    age = db_manager.terms_refresh_age_days()
    # 条款缓存 schema 自愈：2026-11-14 前缓存里没有 redeem_clause（到期赎回条款原文），
    # maturity_redeem_price 取的是强赎执行价（多为 0），到期赎回价只能靠推算 ⇒ YTM 失真。
    # 检测到旧格式就强制全量重建，避免手工迁移、也避免下次增量继续沿用旧值。
    stale_schema = bool(cached) and not any(
        "redeem_clause" in (t or {}) for t in cached.values()
    )
    need_full = (args.full_terms or not cached or stale_schema
                 or (age is not None and age >= TERMS_REFRESH_DAYS))
    logger.info("[%s] 条款缓存 %d 条 / 最老 %.1f 天 / 旧格式=%s ⇒ %s",
                mode, len(cached), age if age is not None else -1,
                stale_schema,
                "全量重建" if need_full else "只查新债（增量）")
    try:
        bonds, terms, added = collector.collect_with_terms(
            "auto", terms_cache=cached, full_terms=need_full)
    except Exception as e:
        alert(f"CBMonitor 采集异常（{mode} {today}）: {e}")
        return 1

    ok, detail = quality_gate(bonds, terms, today)
    if not ok:
        alert(f"CBMonitor 质量闸门拒绝写库（{mode} {today}）: {detail}")
        return 1

    # 上市首日无昨收，涨跌幅统一归零（与实时层共用 calc_engine 的同一条规则）
    for b in bonds:
        if is_new_listing(b, today):
            b["bond_change_pct"] = 0.0

    try:
        db_manager.save_profile(today, bonds, terms)
        # 🔴 intraday 不写这两处：
        #   cb_daily_snapshot 是历史收盘存档（一天一条，盘中写会污染成 14:32 的价）；
        #   data_status 的 updated_at 被 16:30 retry 用来判断「15:35 是否已成功」，
        #   盘中 15:02 一写就会让补跑被误跳过。
        if mode != "intraday":
            db_manager.save_daily_snapshot(today, bonds, source="auto")
        # 质量闸门通过后才写条款缓存；失败的单代码不在 added 里，下次会自动重试。
        db_manager.save_terms(added)
    except Exception as e:
        alert(f"CBMonitor 写库失败（{mode} {today}）: {e}")
        return 1

    logger.info("[%s] 完成: %s | 条款缓存写回 %d 条", mode, detail, len(added))
    return 0


if __name__ == "__main__":
    sys.exit(main())
