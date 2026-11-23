# -*- coding: utf-8 -*-
"""
backend/strategy_c_alert.py —— C策略集「跌幅」钉钉提醒
=====================================================================
每 5 分钟一轮：**先刷新到最新行情**，再对三个 C 策略的池子做跌幅判断，
有命中即推送钉钉到既有群。

监控口径（2026-11-23 改版：由「命中即提醒」改为「按跌幅提醒」）
---------------------------------------------------------------
| 策略       | key            | 池子条件                                  | 提醒条件                     |
|------------|----------------|-------------------------------------------|------------------------------|
| 临期债     | near_maturity  | 剩余年限<0.5年 且 现价-到期赎回价<1元     | 当日跌幅 > 0.1%（当日一次）  |
| 面值债     | par_bond       | 现价<104元 且 评级AA-及以上               | 每跌 1% 一档，跌一档提醒一次 |
| 收益率为正 | positive_yield | 税前收益率>1% 且 评级AA-及以上            | 每跌 1% 一档，跌一档提醒一次 |

「跌幅」= 相对昨收的当日涨跌幅（bond_change_pct 取负）。三档说明：
  - 临期债对价格极敏感（现价已贴着到期赎回价），0.1% 的下跌就足以吃掉到期收益，
    所以阈值细、但每只当日只提醒一次，避免每 5 分钟刷屏。
  - 面值债/收益率为正做**阶梯**：跌到 -1% 提醒一次，继续跌到 -2% 再提醒一次……
    首轮扫到已经 -3% 的，只发一条并记为第 3 档，不补发前两档。

数据来源
--------
扫描前先调 services.realtime_service.realtime.refresh_now() 同步抓一次新浪实时行情
（非交易时段不发请求，直接用档案收盘价），保证提醒基于**最新价**而不是库里旧快照。
取不到实时档案时回退本地 SQLite 最新快照，并在日志里明确标注「快照兜底」。
策略计算直接复用 services.strategy_engine.run_strategy —— 与前端页面同一口径。

去重
----
状态落盘 log/strategy_c_alert_state.json（按自然日），服务重启不会重复刷屏；
发送失败（含 12:30-13:00 静默窗口）不落状态，下一轮自动重试。

用法
----
    python backend/strategy_c_alert.py                    # 常驻，每 5 分钟一轮
    python backend/strategy_c_alert.py --once --dry-run    # 只跑一轮，打印不发送
    python backend/strategy_c_alert.py --once --ignore-session   # 非交易时段强制扫
    python backend/strategy_c_alert.py --interval 60       # 自定义间隔秒

被 backend/main.py 启动时走 start_background()，作为 daemon 线程随服务一起跑。
"""
from __future__ import print_function

import argparse
import datetime
import json
import math
import os
import sys
import threading
import time
import traceback

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

def _env_float(name, default):
    try:
        v = float(os.environ.get(name, "") or default)
        return v if v > 0 else default
    except (TypeError, ValueError):
        return default


INTERVAL = int(_env_float("CB_ALERT_INTERVAL", 300))   # 5 分钟
TITLE = "C策略集可转债跌幅提醒（临期债/面值债/收益率为正）"
LOG_DIR = os.path.join(os.path.dirname(_HERE), "log")
LOG_FILE = os.path.join(LOG_DIR, "strategy_c_alert.log")
STATE_FILE = os.path.join(LOG_DIR, "strategy_c_alert_state.json")

# 阈值可经环境变量调整，无需改代码：CB_ALERT_NEAR_DROP / CB_ALERT_STEP
NEAR_MATURITY_DROP = _env_float("CB_ALERT_NEAR_DROP", 0.1)   # 临期债：跌幅 > 0.1%
STEP_DROP = _env_float("CB_ALERT_STEP", 1.0)                 # 面值债 / 收益率为正：每 1% 一档

# (key, 中文名, 提醒模式) —— once=当日一次；step=每 STEP_DROP 一档
POOLS = [
    ("near_maturity", "临期债", "once"),
    ("positive_yield", "收益率为正", "step"),
    ("par_bond", "面值债", "step"),
]

_LOCK = threading.Lock()
_NOTIFIER = None
# {"date": "YYYY-MM-DD", "levels": {"near_maturity:123080": 1, "par_bond:110043": 2}}
_STATE = {"date": "", "levels": {}}


# ========== 日志 / 通知器 ==========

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


def _notifier():
    global _NOTIFIER
    if _NOTIFIER is None:
        try:
            from dingtalk_utils import DingTalkNotifier
            _NOTIFIER = DingTalkNotifier()
        except Exception as e:
            _logf("钉钉通知器初始化失败: %s" % e)
            _NOTIFIER = False
    return _NOTIFIER or None


def _fmt(v, nd=2, suffix=""):
    try:
        return ("%." + str(nd) + "f") % float(v) + suffix
    except (TypeError, ValueError):
        return "—"


def _today():
    return datetime.datetime.now().strftime("%Y-%m-%d")


# ========== 去重状态（落盘） ==========

def _load_state():
    """读当日状态；跨日或文件损坏则重置（跨日重置是每日首次提醒的前提）。"""
    global _STATE
    today = _today()
    data = {}
    try:
        if os.path.isfile(STATE_FILE):
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f) or {}
    except Exception as e:
        _logf("状态文件读取失败（按空处理）: %s" % e)
        data = {}
    if data.get("date") != today:
        _STATE = {"date": today, "levels": {}}
    else:
        _STATE = {"date": today, "levels": dict(data.get("levels") or {})}
    return _STATE["levels"]


def _save_state():
    """发送成功后才调用：只落已完成提醒的档位，失败/静默窗口不落，便于下轮重试。"""
    try:
        if not os.path.isdir(LOG_DIR):
            os.makedirs(LOG_DIR)
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"date": _STATE["date"], "levels": _STATE["levels"]},
                      f, ensure_ascii=False, indent=1)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        _logf("状态文件写入失败（下轮可能重复提醒）: %s" % e)


# ========== 取数：扫描前先更新到最新 ==========

def _record_to_vo(rec):
    """ORM 记录转 VO（不 import main，避免提醒脚本反向依赖 FastAPI 应用）。"""
    from models.schemas import BondVO
    fields = getattr(BondVO, "model_fields", None) or BondVO.__fields__
    cols = {c.name for c in rec.__table__.columns}
    data = {}
    for k in cols & set(fields):
        v = getattr(rec, k, None)
        if v is not None:
            data[k] = v
    return BondVO(**data)


def load_bonds(ignore_session=False):
    """返回 (bonds, 数据说明, 行情时间, 是否当日数据)。

    优先走实时层 refresh_now（同步抓一次新浪，再叠加到静态档案）；
    实时档案为空（尚未采集）时回退 DB 最新快照，并如实标注数据来源。
    第四项 is_fresh 用于兜底判断：跌幅是「相对昨收」的当日口径，拿非当日快照算出来
    的跌幅是错的，宁可本轮不提醒也不能发错信号。
    """
    from models.schemas import BondVO

    from models.database import db_manager
    from services.realtime_service import realtime

    merged = []
    try:
        merged = realtime.refresh_now(force=ignore_session)
    except Exception as e:
        _logf("刷新实时行情失败（继续用缓存/快照）: %s" % e)

    if merged:
        state = realtime.get_state()
        bonds = [BondVO(**b) for b in merged]
        quote_time = state.get("quote_time") or ""
        quote_date = state.get("quote_date") or ""
        trading = state.get("is_trading")
        note = "实时行情%s %s" % ("(盘中)" if trading else "(收盘/非交易时段)",
                                 quote_time or "—")
        return bonds, note, quote_time, (quote_date == _today())

    recs = db_manager.get_latest_bonds()
    if not recs:
        return [], "", "", False
    data_date = recs[0].data_date or ""
    return ([_record_to_vo(r) for r in recs],
            "快照兜底 %s（实时档案为空，请先采集）" % data_date,
            "", data_date == _today())


# ========== 判定 ==========

def pool_members(bonds):
    """跑三个 C 策略，返回 [(key, 名称, 模式, [BondVO...]), ...]。"""
    from services.strategy_engine import run_strategy
    out = []
    for key, name, mode in POOLS:
        try:
            res = run_strategy(key, bonds)
            out.append((key, name, mode, list(res.bonds)))
        except Exception as e:
            _logf("策略 %s 计算失败: %s" % (key, e))
            out.append((key, name, mode, []))
    return out


def _level_of(drop, mode):
    """按模式算当前应提醒的档位；None = 未达门槛。"""
    if mode == "once":
        return 1 if drop > NEAR_MATURITY_DROP else None
    # +1e-9 防止 1.0 被浮点算成 0 档
    lv = int(math.floor(drop / STEP_DROP + 1e-9))
    return lv if lv >= 1 else None


def detect(members, levels):
    """纯判定：返回本轮需要提醒的命中列表（不看发送结果）。"""
    hits = []
    for key, name, mode, bonds in members:
        for b in bonds:
            try:
                drop = -float(b.bond_change_pct or 0.0)
            except (TypeError, ValueError):
                continue
            if drop <= 0:
                continue
            lv = _level_of(drop, mode)
            if lv is None:
                continue
            sid = "%s:%s" % (key, b.bond_code)
            prev = levels.get(sid)
            if prev is not None and lv <= prev:
                continue          # 该档已提醒过
            hits.append({
                "key": key, "strategy": name, "mode": mode, "sid": sid,
                "level": lv, "prev_level": prev,
                "code": b.bond_code, "name": b.bond_name,
                "price": b.bond_price, "change_pct": b.bond_change_pct,
                "drop": drop,
                "ytm": b.pre_tax_yield, "years": b.remaining_years,
                "redeem": b.maturity_redeem_price, "rating": b.credit_rating,
            })
    # 跌得最狠的排前面
    hits.sort(key=lambda h: -h["drop"])
    return hits


def _trigger_text(h):
    if h["mode"] == "once":
        return "跌幅>%.1f%%" % NEAR_MATURITY_DROP
    if h["prev_level"] is None and h["level"] > 1:
        return "首报·已在第%d档" % h["level"]
    return "第%d档(-%d%%)" % (h["level"], h["level"])


def _metric_text(h):
    if h["key"] == "near_maturity":
        gap = (h["price"] or 0) - (h["redeem"] or 0)
        return "剩余%s年 / 现价-赎回价 %s" % (_fmt(h["years"], 2), _fmt(gap, 2))
    if h["key"] == "positive_yield":
        return "税前收益率 %s" % _fmt(h["ytm"], 2, "%")
    return "评级 %s" % (h["rating"] or "—")


def build_markdown(hits, members, data_note, refreshed_at):
    """拼钉钉 markdown。"""
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    pool_stat = " · ".join("%s %d 只" % (name, len(bonds)) for _, name, _, bonds in members)
    head = ("### %s\n\n> %s · 数据：%s%s · 本轮触发 **%d** 只\n\n> 池子：%s\n"
            % (TITLE, now, data_note or "—",
               (" · 行情 " + refreshed_at) if refreshed_at else "",
               len(hits), pool_stat))

    body = ""
    for key, name, mode, bonds in members:
        group = [h for h in hits if h["key"] == key]
        if not group:
            continue
        cond = ("跌幅 > %.1f%%" % NEAR_MATURITY_DROP) if mode == "once" \
            else "每跌 %.0f%% 提醒一次" % STEP_DROP
        body += "\n#### %s（%s）\n\n" % (name, cond)
        body += "| 代码 | 名称 | 现价 | 今日跌幅 | 触发 | 关键指标 |\n"
        body += "|---|---|---|---|---|---|\n"
        for h in group[:30]:
            body += ("| %s | %s | %s | **%s** | %s | %s |\n" % (
                h["code"], h["name"], _fmt(h["price"], 3),
                _fmt(h["change_pct"], 2, "%"), _trigger_text(h), _metric_text(h)))
        if len(group) > 30:
            body += "\n> ...另有 %d 只未列出\n" % (len(group) - 30)

    empty = [name for key, name, _, _ in members if not any(h["key"] == key for h in hits)]
    if empty:
        body += "\n> 本轮无跌幅触发：%s\n" % "、".join(empty)

    cond = ("\n\n#### 提醒口径\n\n"
            "- **临期债**：剩余年限<0.5年且现价-到期赎回价<1元；当日跌幅 > 0.1% 提醒（每只当日一次）\n"
            "- **面值债**：现价<104元且评级AA-及以上；每跌 1% 一档，跌一档提醒一次\n"
            "- **收益率为正**：税前收益率>1%且评级AA-及以上；每跌 1% 一档，跌一档提醒一次\n"
            "- 跌幅 = 相对昨收的当日涨跌幅；每 5 分钟刷新最新行情后扫描\n")
    return head + body + cond


# ========== 单轮 ==========

def run_once(dry_run=False, ignore_session=False):
    from services.realtime_service import is_trading_now

    if not ignore_session and not is_trading_now():
        _logf("非交易时段，跳过本轮（--ignore-session 可强制扫描）")
        return {"ok": True, "sent": False, "hits": 0, "reason": "非交易时段"}

    bonds, data_note, quote_time, fresh = load_bonds(ignore_session=ignore_session)
    if not bonds:
        msg = "无可用数据（实时档案为空且无快照），请先跑 collect_once.py 采集"
        _logf(msg)
        return {"ok": False, "sent": False, "hits": 0, "reason": msg}

    if not fresh:
        # 跌幅口径是「相对昨收的当日涨跌」，非当日数据算出来的跌幅没有意义。
        _logf("数据非当日（%s），本轮不提醒以免误报" % data_note)
        return {"ok": True, "sent": False, "hits": 0,
                "reason": "数据非当日：%s" % data_note}

    members = pool_members(bonds)
    with _LOCK:
        levels = _load_state()
        hits = detect(members, levels)

    pool_stat = "/".join("%s%d" % (name, len(b)) for _, name, _, b in members)
    if not hits:
        _logf("无跌幅触发（扫描 %d 只，池子 %s，数据 %s）" % (len(bonds), pool_stat, data_note))
        return {"ok": True, "sent": False, "hits": 0, "reason": "无跌幅触发"}

    msg = build_markdown(hits, members, data_note, quote_time)

    if dry_run:
        print("\n" + "=" * 70 + "\n" + msg + "=" * 70 + "\n")
        _logf("dry-run：触发 %d 只，消息已打印未发送" % len(hits))
        return {"ok": True, "sent": False, "hits": len(hits), "reason": "dry-run",
                "items": hits}

    bot = _notifier()
    if not bot:
        _logf("钉钉通知器不可用，未发送（触发 %d 只）" % len(hits))
        return {"ok": False, "sent": False, "hits": len(hits), "reason": "通知器不可用"}

    ok = bot.send_alert(msg, TITLE)
    if ok:
        with _LOCK:
            for h in hits:
                prev = _STATE["levels"].get(h["sid"])
                _STATE["levels"][h["sid"]] = max(h["level"], prev or 0)
            _save_state()
        _logf("已发送钉钉：触发 %d 只（%s）" % (
            len(hits), "、".join("%s-%s%s" % (h["strategy"], h["code"],
                                             "跌%.2f%%" % h["drop"]) for h in hits[:10])))
    else:
        _logf("钉钉未发送（静默窗口或失败），触发 %d 只，下轮重试" % len(hits))
    return {"ok": True, "sent": bool(ok), "hits": len(hits),
            "reason": "已发送" if ok else "静默窗口/未发送"}


# ========== 常驻 ==========

def run_forever(interval=INTERVAL, **kw):
    _logf("C策略跌幅提醒启动：间隔 %d 秒，扫描前刷新实时行情；"
          "临期债跌幅>%.1f%% / 面值债·收益率为正 每 %.0f%% 一档"
          % (interval, NEAR_MATURITY_DROP, STEP_DROP))
    while True:
        t0 = time.time()
        try:
            run_once(**kw)
        except KeyboardInterrupt:
            _logf("C策略跌幅提醒已停止")
            raise
        except Exception:
            _logf("本轮异常（继续下一轮）:\n%s" % traceback.format_exc())
        time.sleep(max(1.0, interval - (time.time() - t0)))


def start_background(interval=INTERVAL, **kw):
    """给 backend/main.py 用：挂 daemon 线程，随服务启动一起跑。"""
    th = threading.Thread(target=_bg_guard, args=(interval, kw),
                          name="strategy_c_alert", daemon=True)
    th.start()
    return th


def _bg_guard(interval, kw):
    try:
        run_forever(interval=interval, **kw)
    except Exception:
        _logf("C策略跌幅提醒线程退出:\n%s" % traceback.format_exc())


def main():
    try:
        sys.stdout = open(sys.stdout.fileno(), mode="w", encoding="utf-8", buffering=1)
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="C策略集可转债跌幅钉钉提醒（每 5 分钟）")
    ap.add_argument("--once", action="store_true", help="只跑一轮后退出")
    ap.add_argument("--dry-run", action="store_true", help="只打印消息，不发钉钉")
    ap.add_argument("--interval", type=int, default=INTERVAL, help="轮询间隔秒（默认 300）")
    ap.add_argument("--ignore-session", action="store_true",
                    help="忽略交易时段门控，强制刷新并扫描（手工自测用）")
    a = ap.parse_args()
    kw = dict(dry_run=a.dry_run, ignore_session=a.ignore_session)
    if a.once:
        r = run_once(**kw)
        print("结果: %s" % r)
        return 0 if r.get("ok") else 1
    try:
        run_forever(interval=a.interval, **kw)
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())