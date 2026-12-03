# -*- coding: utf-8 -*-
"""
us_etf_premium_alert.py —— 美股 ETF 折溢价每日提醒
==================================================

按 qdii_notice.csv 的清单，筛出「跟踪美股指数的场内 ETF」：

  * 剔除 LOF（16xxxx / 50xxxx / 名称含 LOF）；
  * 剔除清单里的非美股 ETF（港股/恒生/日经/德国/法国/沙特/黄金/商品等）；
  * 只保留 etf/Arbitrage/info_etf_qdii.json 中有元数据的 QDII ETF；
  * 名称含纳指/纳斯达克/标普/道琼斯/美国50/罗素/费城半导体等关键词。

溢价率优先取 woody 实时估值（woody/realtime_netvalue.get_merged_data），
缺失时依次回落：集思录 T-1 溢价率（crawl/qdii_jsl，三板块合并）
→ 自算（新浪现价 ÷ 东财最新净值）。
给出每个标的的溢价率与**等权平均溢价率**、中位数、折价/溢价只数。

🔴 2026-11-24 取数链路修复
--------------------------
原实现只调 `qdii_e_index_jsl()` 且 cookie 传不进去（`crawl_utils` 顶层 import
selenium，本机没装 → 模块导入即失败 → 全程匿名），而匿名态集思录 GET 接口
封顶 20 条，25 只美股 ETF 只能命中 2 只、覆盖率 8%，触发降级保护、日报被跳过。

修复后：
  1. `crawl/qdii_jsl.py` 改 POST + body rp，并接受 cookie → 三板块 55/13/226 条；
  2. 本模块合并 E/C/A 三板块，不再只看欧美指数；
  3. 集思录仍缺的标的，用新浪现价 ÷ 东财 `pingzhongdata` 最新净值自算兜底
     （实测 25/25 可覆盖，口径与集思录 T-1 溢价率一致）。

推送频率：每交易日 14:40 之后首次成功推送一次，状态落盘
`state/us_etf_premium_state.json`，发送失败则下一轮重试。

用法
----
    python us_etf_premium_alert.py --once            # 立即跑一次（真实推送）
    python us_etf_premium_alert.py --once --dry-run  # 只打印，不推送/不落状态
    python us_etf_premium_alert.py --once --force    # 绕过"每日一次"限制
"""

from __future__ import print_function

import argparse
import csv
import datetime
import json
import os
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from dingtalk_utils import DingTalkNotifier
import date_utils

CSV_PATH = os.path.join(HERE, "qdii_notice.csv")
META_PATH = os.path.join(HERE, "etf", "Arbitrage", "info_etf_qdii.json")
STATE_DIR = os.path.join(HERE, "state")
STATE_FILE = os.path.join(STATE_DIR, "us_etf_premium_state.json")

TITLE = "美股ETF折溢价日报"
TRIGGER_HM = (14, 40)          # 14:40 之后首个成功轮次推送
RETRY_SECONDS = 300            # 发送失败时最短重试间隔

# 美股相关关键词：跟踪美国市场/美国行业指数的 QDII ETF
US_KEYWORDS = (
    "纳指", "纳斯达克", "标普500", "标普", "道琼斯", "美国50", "美国",
    "罗素", "费城半导体", "纳指100", "纳指科技",
)
# 明确排除：这些虽然也在 QDII 清单里，但不是"美股 ETF"
EXCLUDE_KEYWORDS = (
    "中概", "中国", "港股", "恒生", "香港", "H股", "国企",
    "日经", "日本", "东证", "德国", "法国", "亚太", "东南亚",
    "沙特", "印度", "巴西", "中韩", "新兴亚洲", "新经济",
    "美元债", "债券", "黄金", "豆粕", "有色", "原油",
)


# ---------------------------------------------------------------------------
# 清单与分类
# ---------------------------------------------------------------------------
def _read_text(path):
    """qdii_notice.csv 可能是 UTF-8 或 GBK，逐个尝试。"""
    for enc in ("utf-8-sig", "gb18030", "gbk"):
        try:
            with open(path, "r", encoding=enc, newline="") as f:
                return f.read()
        except UnicodeDecodeError:
            continue
    return ""


def load_target_codes():
    text = _read_text(CSV_PATH)
    if not text:
        return []
    codes = []
    for i, row in enumerate(csv.reader(text.splitlines())):
        if not row:
            continue
        code = row[0].strip().lstrip("\ufeff")
        if i == 0 and not code.isdigit():
            continue                      # 表头 fund_code
        if code.isdigit():
            codes.append(code.zfill(6))
    return list(dict.fromkeys(codes))


def load_meta():
    try:
        with open(META_PATH, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except Exception:
        return {}


def is_lof(code, name):
    return code.startswith(("16", "50", "18")) or "LOF" in name.upper()


def is_us_etf(code, name):
    if not name or is_lof(code, name):
        return False
    if any(k in name for k in EXCLUDE_KEYWORDS):
        return False
    return any(k in name for k in US_KEYWORDS)


def classify_us_etfs():
    """返回 [(code, name)]，附带被剔除的原因统计。"""
    meta = load_meta()
    pairs, skipped = [], {"no_meta": 0, "lof": 0, "non_us": 0}
    for code in load_target_codes():
        info = meta.get(code) or {}
        name = info.get("InstrumentName") or ""
        if not name:
            skipped["no_meta"] += 1
            continue
        if is_lof(code, name):
            skipped["lof"] += 1
            continue
        if not is_us_etf(code, name):
            skipped["non_us"] += 1
            continue
        pairs.append((code, name))
    return pairs, skipped


# ---------------------------------------------------------------------------
# 溢价率取数
# ---------------------------------------------------------------------------
def _parse_pct(value, is_percent=True):
    """把溢价率字符串解析为小数。

    🔴 2026-11-24 修复：原来用 `abs(v) > 1.5` 启发式判断单位，把集思录的
    `-0.64`（含义 −0.64%）当成小数直接返回 → 放大 100 倍成 −64%，
    与 2 只残缺样本叠加算出「平均溢价 −66.875%」的错误日报。

    集思录 T-1溢价率字段永远是百分数（-0.64 / 1.23% / 25.5），统一除以 100。
    调用方必须显式传 is_percent；只有已知是小数的值（如 woody）才传 False。
    """
    try:
        if isinstance(value, str):
            v = float(value.strip().rstrip("%"))
        else:
            v = float(value)
    except (TypeError, ValueError):
        return None
    return v / 100.0 if is_percent else v


def fetch_jsl_premiums():
    """集思录 T-1 溢价率，合并欧美指数/欧美商品/亚洲指数三板块。

    🔴 原实现只取欧美指数一个板块，且匿名态封顶 20 条 → 25 只美股 ETF 只命中 2 只。
    现改为三板块全量合并（qdii_jsl 已改 POST + cookie），并带上 cookie。
    """
    out = {}
    try:
        from crawl.crawl_utils import get_jsl_cookie
        cookie = get_jsl_cookie()
    except Exception as e:
        _log_warn("集思录 cookie 获取失败（降级匿名取数，封顶 20 条）：%s" % e)
        cookie = None

    try:
        from crawl.qdii_jsl import (
            qdii_e_index_jsl, qdii_e_comm_jsl, qdii_a_index_jsl,
        )
    except Exception as e:
        _log_warn("aqdi_jsl 模块导入失败：%s" % e)
        return out

    boards = (
        ("欧美指数", qdii_e_index_jsl, "T-1溢价率"),
        ("欧美商品", qdii_e_comm_jsl, "T-1溢价率"),
        ("亚洲指数", qdii_a_index_jsl, "溢价率"),
    )
    for label, fn, prem_col in boards:
        try:
            df = fn(cookie)
        except Exception as e:
            _log_warn("集思录 %s 取数失败：%s" % (label, e))
            continue
        if df is None or df.empty:
            _log_warn("集思录 %s 返回空表" % label)
            continue
        if prem_col not in df.columns:
            _log_warn("集思录 %s 缺少列 %s，实际列 %s"
                      % (label, prem_col, list(df.columns)[:8]))
            continue
        for _, row in df.iterrows():
            code = str(row.get("代码") or "").strip().zfill(6)
            # 集思录 T-1溢价率是百分数（如 -0.64 表示 -0.64%），必须除以 100
            val = _parse_pct(row.get(prem_col), is_percent=True)
            if code and val is not None and code not in out:
                out[code] = (val, "集思录T-1")
        print("[us_etf_premium] 集思录 %s：%d 条" % (label, len(df)))
    return out


# ---------------------------------------------------------------------------
# 兜底：新浪现价 ÷ 东财最新净值，自算溢价率
# ---------------------------------------------------------------------------
SINA_URL = "http://hq.sinajs.cn/list="
SINA_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
    "Referer": "https://finance.sina.com.cn/",
}
EM_NAV_URL = "https://fund.eastmoney.com/pingzhongdata/%s.js"


def _sina_prefix(code):
    """场内代码 → 新浪前缀：5/6 开头沪市，其余深市。"""
    return ("sh" if code[:1] in ("5", "6") else "sz") + code


def fetch_sina_prices(codes):
    """新浪批量现价，返回 {code: (price, 名称)}；单批 60 只，失败只跳过该批。"""
    import re
    import requests

    out = {}
    if not codes:
        return out
    session = requests.Session()
    session.trust_env = False
    session.headers.update(SINA_HEADERS)
    symbols = [_sina_prefix(c) for c in codes]
    for i in range(0, len(symbols), 60):
        batch = symbols[i:i + 60]
        try:
            resp = session.get(SINA_URL + ",".join(batch), timeout=15)
            resp.encoding = "gbk"
            for line in resp.text.split("\n"):
                m = re.match(r'var hq_str_(\w+)="(.*)"', line.strip())
                if not m:
                    continue
                fields = m.group(2).split(",")
                if len(fields) < 4:
                    continue
                try:
                    price = float(fields[3] or 0)
                except (TypeError, ValueError):
                    continue
                if price > 0:
                    out[m.group(1)[2:]] = (price, fields[0])
        except Exception as e:
            _log_warn("新浪行情批次 %d 失败：%s" % (i // 60, e))
    return out


def fetch_em_navs(codes):
    """东财最新单位净值，返回 {code: nav}；单只失败只跳过该只。"""
    import json
    import re
    import requests

    out = {}
    if not codes:
        return out
    session = requests.Session()
    session.trust_env = False
    session.headers.update({
        "User-Agent": SINA_HEADERS["User-Agent"],
        "Referer": "https://fund.eastmoney.com/",
    })
    for code in codes:
        try:
            resp = session.get(EM_NAV_URL % code, timeout=15)
            resp.raise_for_status()
            m = re.search(r"Data_netWorthTrend\s*=\s*\[(.*?)\];", resp.text, re.S)
            if not m:
                continue
            arr = json.loads("[" + m.group(1) + "]")
            if not arr or not arr[-1].get("y"):
                continue
            out[code] = float(arr[-1]["y"])
        except Exception:
            continue
    return out


def compute_premiums(codes):
    """自算溢价率：现价 / 净值 − 1，返回 {code: (溢价率小数, "自算")}。"""
    prices = fetch_sina_prices(codes)
    navs = fetch_em_navs([c for c in codes if c in prices])
    out = {}
    for code, (price, _name) in prices.items():
        nav = navs.get(code)
        if nav and nav > 0:
            out[code] = (price / nav - 1.0, "自算")
    return out


def fetch_premiums(need_codes=None):
    """返回 {code: (溢价率小数, 来源)}；三路数据源互不阻断，按优先级覆盖。

    优先级：woody 实时 > 集思录 T-1 > 自算（新浪现价 ÷ 东财净值）。
    need_codes 有值时，只对仍缺数据的标的跑自算兜底，避免无谓请求。
    """
    out = {}
    try:
        from woody.realtime_netvalue import get_merged_data
        data = get_merged_data(cache_duration=600) or {}
        for code, val in data.items():
            try:
                out[str(code).zfill(6)] = (float(val), "woody实时")
            except (TypeError, ValueError):
                continue
    except Exception as e:
        _log_warn("woody 实时溢价取数失败：%s" % e)

    # 集思录：三板块合并（不再只看欧美指数）
    for code, hit in fetch_jsl_premiums().items():
        if code not in out:
            out[code] = hit

    # 自算兜底：只补仍缺的标的
    if need_codes:
        missing = [c for c in need_codes if c not in out]
        if missing:
            try:
                computed = compute_premiums(missing)
                for code, hit in computed.items():
                    if code not in out:
                        out[code] = hit
                print("[us_etf_premium] 自算兜底：补上 %d/%d 只"
                      % (len(computed), len(missing)))
            except Exception as e:
                _log_warn("自算溢价兜底失败：%s" % e)
    return out


# 覆盖度保护：有效样本低于清单的该比例时，视为「数据源降级/样本不足」，
# 不把残缺样本当全量日报推送（dry-run 仍展示，便于诊断）。
MIN_COVERAGE = 0.60


def analyze():
    pairs, skipped = classify_us_etfs()
    # 把清单里全部代码传进去，让自算兜底只补真正缺数据的标的
    premiums = fetch_premiums(need_codes=[c for c, _ in pairs])
    rows, missing = [], []
    for code, name in pairs:
        hit = premiums.get(code)
        if not hit:
            missing.append(code)
            continue
        rows.append({"code": code, "name": name, "premium": hit[0], "source": hit[1]})
    rows.sort(key=lambda x: x["premium"], reverse=True)
    vals = [r["premium"] for r in rows]

    total = len(pairs)
    coverage = (len(rows) / float(total)) if total else 0.0
    sources = sorted(set(r["source"] for r in rows))
    # 🔴 2026-11-24：原来 degraded 还要求 woody_ok，导致 woody 驱动版本错配时
    # 即使集思录/自算把 25 只全覆盖也判定降级、干脆不推。
    # 现在只要覆盖率达标就算可用；woody 只作为「实时性更好」的信息在消息里标注。
    degraded = bool(total) and coverage < MIN_COVERAGE

    return {
        "at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "rows": rows,
        "missing": missing,
        "skipped": skipped,
        "count": len(rows),
        "total": total,
        "coverage": coverage,
        "sources": sources,
        "woody_ok": any(r["source"] == "woody实时" for r in rows),
        "degraded": degraded,
        "avg": sum(vals) / len(vals) if vals else None,
        "median": statistics.median(vals) if vals else None,
        "n_premium": sum(1 for v in vals if v > 0),
        "n_discount": sum(1 for v in vals if v < 0),
    }


# ---------------------------------------------------------------------------
# 消息与状态
# ---------------------------------------------------------------------------
def _pct(v):
    return "—" if v is None else "%+.2f%%" % (v * 100.0)


def build_message(res):
    lines = ["### %s" % TITLE, ""]
    sk = res["skipped"]

    # 🔴 数据源降级/样本不足：醒目警告，平均溢价率标为不可信
    if res.get("degraded"):
        lines.append("> ⚠️ **数据源降级，本轮不作为正式日报** ⚠️")
        lines.append("> 有效样本 %d / 清单 %d 只（覆盖 %.0f%%），低于 %.0f%% 门槛；"
                     "woody 实时源%s。"
                     % (res["count"], res.get("total", 0), res.get("coverage", 0) * 100,
                        MIN_COVERAGE * 100,
                        "在线" if res.get("woody_ok") else "不可用"))
        lines.append("> 下方平均溢价率**不可信**，仅供诊断，请勿据此决策。")
        lines.append("")

    avg_label = "平均溢价率" + ("（不可信）" if res.get("degraded") else "")
    lines.append("> %s · 样本 **%d/%d** 只（美股 ETF，已剔除 LOF/非美股）· "
                 "%s **%s** · 中位数 %s · 溢价 %d / 折价 %d"
                 % (res["at"], res["count"], res.get("total", 0), avg_label,
                    _pct(res["avg"]), _pct(res["median"]),
                    res["n_premium"], res["n_discount"]))
    lines.append("> 数据源：%s（woody 实时%s）；清单过滤：无 ETF 元数据 %d / LOF %d / 非美股 %d；"
                 "无溢价数据 %d 只（不参与平均）"
                 % ("、".join(res.get("sources") or ["—"]),
                    "在线" if res.get("woody_ok") else "离线",
                    sk["no_meta"], sk["lof"], sk["non_us"], len(res["missing"])))
    lines.append("")
    if res["rows"]:
        lines.append("| 代码 | 名称 | 溢价率 | 数据源 |")
        lines.append("|---|---|---|---|")
        for r in res["rows"]:
            lines.append("| %s | %s | %s | %s |"
                         % (r["code"], r["name"], _pct(r["premium"]), r["source"]))
    else:
        lines.append("> 本轮没有取到有效溢价数据。")
    lines.append("")
    lines.append("> 规则：清单来自 `qdii_notice.csv`；溢价率优先 Woody 实时估值，"
                 "缺失回落集思录 T-1（欧美指数/商品/亚洲三板块合并），"
                 "再缺失用新浪现价÷东财最新净值自算；平均为等权平均，不含无数据标的。"
                 "每交易日 14:40 后首次成功推送一次。")
    return "\n".join(lines)


def _log_warn(msg):
    line = "[%s] [us_etf_premium] %s" % (
        datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg)
    print(line)
    try:
        if not os.path.isdir(STATE_DIR):
            os.makedirs(STATE_DIR)
        with open(os.path.join(HERE, "us_etf_premium.log"), "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _read_sent_date():
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return (json.load(f) or {}).get("sent_date")
    except Exception:
        return None


def _write_state(res):
    try:
        if not os.path.isdir(STATE_DIR):
            os.makedirs(STATE_DIR)
        payload = {
            "sent_date": datetime.date.today().isoformat(),
            "sent_at": res["at"],
            "count": res["count"],
            "avg_pct": None if res["avg"] is None else round(res["avg"] * 100, 3),
        }
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, STATE_FILE)
    except Exception as e:
        print("[warn] 状态落盘失败：%s" % e)


def run_once(dry_run=False, force=False, send=True):
    res = analyze()
    msg = build_message(res)
    if dry_run:
        print("\n" + "=" * 70 + "\n" + msg + "\n" + "=" * 70 + "\n")
        return {"ok": True, "sent": False, "reason": "dry-run", "result": res}

    if not force and _read_sent_date() == datetime.date.today().isoformat():
        return {"ok": True, "sent": False, "reason": "今日已推送", "result": res}
    if not res["rows"]:
        return {"ok": False, "sent": False, "reason": "无有效溢价数据", "result": res}
    if not send:
        return {"ok": True, "sent": False, "reason": "send=False", "result": res}
    # 🔴 数据源降级/样本不足时不发正式日报（避免残缺样本算出荒谬均值），
    # 也不落"今日已推送"标记，等 woody 恢复后正常轮次照常推送。
    if res.get("degraded") and not force:
        _log_warn("样本不足（%d/%d，覆盖 %.0f%%），跳过日报推送"
                  % (res["count"], res.get("total", 0), res.get("coverage", 0) * 100))
        return {"ok": False, "sent": False, "reason": "数据源降级/样本不足", "result": res}

    try:
        ok = DingTalkNotifier().send_markdown(TITLE, msg, at_all=False)
    except Exception as e:
        return {"ok": False, "sent": False, "reason": "发送异常: %s" % e, "result": res}
    if ok:
        _write_state(res)
    return {"ok": bool(ok), "sent": bool(ok),
            "reason": "已发送" if ok else "钉钉未发送", "result": res}


# ---------------------------------------------------------------------------
# 常驻任务（被 main.py 挂起）
# ---------------------------------------------------------------------------
class CancellableTask(object):
    def __init__(self):
        self._is_cancelled = False

    async def loop(self):
        while not self._is_cancelled:
            try:
                await self.run_task()
                import asyncio
                await asyncio.sleep(1)
            except Exception as e:
                print("[error] %s: %s" % (self.__class__.__name__, e))
                import traceback
                traceback.print_exc()

    async def run_task(self):
        raise NotImplementedError()

    def cancel(self):
        self._is_cancelled = True


class UsEtfPremiumMonitor(CancellableTask):
    """每交易日 14:40 后首次运行推送；失败则每 RETRY_SECONDS 重试。"""

    def __init__(self):
        CancellableTask.__init__(self)
        self._last_try = 0.0

    async def run_task(self):
        now = datetime.datetime.now()
        if now.weekday() >= 5:
            return
        if not date_utils.is_trading_day(now):
            return
        # 提醒窗口：交易日 09:05–15:30；本报告在 14:40 之后首个成功轮次推送
        if (now.hour, now.minute) < TRIGGER_HM or now.time() > datetime.time(15, 30):
            return
        if time.time() - self._last_try < RETRY_SECONDS:
            return
        self._last_try = time.time()
        r = run_once()
        print("[us_etf_premium] %s · 样本 %d · 平均 %s"
              % (r["reason"], r["result"]["count"], _pct(r["result"]["avg"])))


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="美股 ETF 折溢价每日提醒")
    ap.add_argument("--once", action="store_true", help="只跑一轮后退出")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不推送不落状态")
    ap.add_argument("--force", action="store_true", help="忽略每日一次限制")
    a = ap.parse_args()
    r = run_once(dry_run=a.dry_run, force=a.force)
    print("结果：%s" % {k: v for k, v in r.items() if k != "result"})
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
