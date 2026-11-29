#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
多品种股指期权面板 (MO / IO / HO) + 中证1000指数价格面板 —— 合并版
====================================================================
由 im1000_panel.py 与 index_options_panel.py 合并而来：
  * 期权部分统一为 MO/IO/HO 三个品种，输出 plot_{sym}_pcr.png / plot_{sym}_iv.png
  * im1000 原有的多指数价格面板只保留中证1000 (sh000852)；
    沪深300 / 中证500 / 科创50 / 创业板指 的相关数据拉取与出图代码已删除
  * 算法 (BS/IV/PCR/分位统计) 全部内联，不再依赖 import im1000_panel

用法
----
  python index_options_panel.py --all              # 全量抓取 (默认)
  python index_options_panel.py --update           # 每日增量
  python index_options_panel.py --calc             # 只用本地库重算指标+出图
  python index_options_panel.py --plot             # 只用本地 CSV 重画
  python index_options_panel.py --symbol MO        # 只处理某个品种
  python index_options_panel.py --multi            # 只跑中证1000价格面板
  python index_options_panel.py --no-multi         # 跳过中证1000价格面板

产物
----
  opt_multi.sqlite3, pcr_daily_{sym}.csv, iv_daily_{sym}.csv
  plot_{sym}_pcr.png, plot_{sym}_iv.png
  multi_index_cache.json, multi_index_daily.csv
  plot_multi_normalized.png, plot_multi_hv.png, plot_multi_detail.png
  plot_sh000852_hv.png, plot_sh000852_norm.png
"""
from __future__ import annotations

import argparse
import io
import json
import math
import re
import sqlite3
import statistics
import sys
import time
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import requests


# ============================================================ 配置区
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "opt_multi.sqlite3"
START_DATE = "20200101"
END_DATE = None
TARGET_TENOR_DAYS = 30
TRADING_DAYS = 250
HV_WINDOW = 20
MIN_TENOR_DAYS = 3
MAX_TENOR_DAYS = 400
PRICE_FIELD = "settle"
PREFER_EXCHANGE_DELTA = True
DIV_Q = 0.0
FIXED_RF = 0.020
RF_DAYS = 90
CFFEX_URL = "http://www.cffex.com.cn/sj/historysj/{ym}/zip/{ym}.zip"
HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
    "Referer": "http://www.cffex.com.cn/lssjxz",
}
MAX_RETRY = 3
SLEEP_BETWEEN_MONTHS = 0.2
Q_LEVELS = [0.02, 0.05, 0.10, 0.20, 0.50, 0.80, 0.90, 0.95, 0.98]
NEAR_MONTH_ONLY = False
INVERSE_PCR = False
CSV_RENAME = {
    "今开盘": "open", "最高价": "high", "最低价": "low", "今收盘": "close",
    "今结算": "settle", "前结算": "pre_settle", "成交量": "vol",
    "成交金额": "amount", "持仓量": "oi", "持仓变化": "oi_chg", "Delta": "delta",
}
FILE_DATE_RE = re.compile(r"(\d{8})")

SINA_KLINE_URL = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
                  "CN_MarketData.getKLineData")
SINA_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
                "Referer": "https://finance.sina.com.cn"}

VARIETIES = {
    "MO": {"prefix": "MO", "index_sym": "sh000852", "name": "中证1000", "index_code": "000852.SH"},
    "IO": {"prefix": "IO", "index_sym": "sh000300", "name": "沪深300", "index_code": "000300.SH"},
    "HO": {"prefix": "HO", "index_sym": "sh000016", "name": "上证50",  "index_code": "000016.SH"},
}
OPT_PATTERN = re.compile(r"^(MO|IO|HO)(\d{4})-([CP])-(\d+(?:\.\d+)?)$")

MULTI_INDEXES = [("中证1000", "sh000852")]
MULTI_DATALEN = 500
MULTI_PLOT_DAYS = 250
MULTI_CACHE_JSON = "multi_index_cache.json"
MULTI_DAILY_CSV = "multi_index_daily.csv"


# ============================================================ 基础工具与算法 (内联自 im1000)
# ============================================================ 小工具
def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def retry(fn, *args, **kwargs):
    last = None
    for i in range(MAX_RETRY):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(1.2 * (i + 1))
    raise RuntimeError(f"重试 {MAX_RETRY} 次仍失败: {last}")


def _native(v):
    if v is None or (not isinstance(v, (str, bytes)) and pd.isna(v)):
        return None
    return v.item() if hasattr(v, "item") else v


def upsert(conn: sqlite3.Connection, table: str, df: pd.DataFrame) -> None:
    if df is None or df.empty:
        return
    cols = list(df.columns)
    sql = f"INSERT OR REPLACE INTO {table} ({','.join(cols)}) VALUES ({','.join(['?'] * len(cols))})"
    rows = [tuple(_native(v) for v in row) for row in df[cols].itertuples(index=False, name=None)]
    conn.executemany(sql, rows)
    conn.commit()

def month_list(start: str, end: str) -> list[str]:
    y, m = int(start[:4]), int(start[4:6])
    ey, em = int(end[:4]), int(end[4:6])
    out = []
    while (y, m) <= (ey, em):
        out.append(f"{y:04d}{m:02d}")
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def third_friday(year: int, month: int) -> datetime:
    d = datetime(year, month, 1)
    return d + timedelta(days=(4 - d.weekday()) % 7 + 14)

def expiry_date_of(ym: str, calendar: set[str]) -> str:
    ym = str(ym).strip()
    if len(ym) == 4 and ym.isdigit():      # 合约代码中的 YYMM -> 20YYMM
        ym = "20" + ym
    base = third_friday(int(ym[:4]), int(ym[4:6]))
    if not calendar:
        return base.strftime("%Y%m%d")
    d = base
    for _ in range(10):
        key = d.strftime("%Y%m%d")
        if key in calendar:
            return key
        d += timedelta(days=1)
    return base.strftime("%Y%m%d")

def shibor_to_cont(pct: float) -> float:
    if not np.isfinite(pct):
        return FIXED_RF
    return math.log1p((pct / 100.0) * RF_DAYS / 360.0) * (365.0 / RF_DAYS)

# ============================================================ BS / IV
def _N(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def bs_price(F: float, K: float, T: float, r: float, sigma: float, cp: str) -> float:
    v = sigma * math.sqrt(T)
    d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / v
    d2 = d1 - v
    disc = math.exp(-r * T)
    if cp == "C":
        return disc * (F * _N(d1) - K * _N(d2))
    return disc * (K * _N(-d2) - F * _N(-d1))


def implied_vol(price: float, F: float, K: float, T: float, r: float, cp: str) -> float:
    if not all(np.isfinite(x) for x in (price, F, K, T, r)) or price <= 0 or T <= 0 or K <= 0:
        return float("nan")
    disc = math.exp(-r * T)
    intrinsic = disc * max(F - K, 0.0) if cp == "C" else disc * max(K - F, 0.0)
    if price <= intrinsic + 1e-9:
        return float("nan")
    sigma = 0.25
    for _ in range(60):
        p = bs_price(F, K, T, r, sigma, cp)
        v = disc * F * _pdf((math.log(F / K) + 0.5 * sigma * sigma * T)
                            / (sigma * math.sqrt(T))) * math.sqrt(T)
        if abs(p - price) < 1e-9:
            return sigma
        if v < 1e-12:
            break
        nxt = sigma - (p - price) / v
        if not (1e-4 < nxt < 5.0):
            break
        sigma = nxt
    lo, hi = 1e-4, 5.0
    for _ in range(120):
        mid = (lo + hi) / 2.0
        if bs_price(F, K, T, r, mid, cp) > price:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2.0


def infer_forward(g: pd.DataFrame, S: float, r: float, T: float) -> float:
    piv = g.pivot_table(index="strike", columns="call_put", values=PRICE_FIELD, aggfunc="last")
    if {"C", "P"}.issubset(piv.columns):
        valid = piv.dropna(subset=["C", "P"])
        fs = [float(k) + (float(row["C"]) - float(row["P"])) * math.exp(r * T)
              for k, row in valid.iterrows() if float(k) > 0]
        fs = [f for f in fs if 0.75 * S <= f <= 1.25 * S]
        if len(fs) >= 3:
            return statistics.median(fs)
    return S * math.exp((r - DIV_Q) * T)


def atm_iv(g: pd.DataFrame, F: float, T: float, r: float) -> tuple[float, str, float]:
    """返回 (IV, 选中合约, 该合约Delta)。优先用中金所 Delta 挑平值合约。"""
    px_col = PRICE_FIELD
    if PREFER_EXCHANGE_DELTA and "delta" in g.columns:
        c = g[(g["call_put"] == "C") & g["delta"].notna() & g[px_col].gt(0)].copy()
        if not c.empty:
            row = c.loc[(c["delta"] - 0.5).abs().idxmin()]
            iv = implied_vol(float(row[px_col]), F, float(row["strike"]), T, r, "C")
            if np.isfinite(iv):
                return iv, str(row["ts_code"]), float(row["delta"])
        p = g[(g["call_put"] == "P") & g["delta"].notna() & g[px_col].gt(0)].copy()
        if not p.empty:
            row = p.loc[(p["delta"] + 0.5).abs().idxmin()]
            iv = implied_vol(float(row[px_col]), F, float(row["strike"]), T, r, "P")
            if np.isfinite(iv):
                return iv, str(row["ts_code"]), float(row["delta"])

    # 回退: OTM 期权 IV 在行权价上插值到 K=F
    calls = g.loc[g["call_put"] == "C"].groupby("strike")[px_col].last().dropna()
    puts = g.loc[g["call_put"] == "P"].groupby("strike")[px_col].last().dropna()
    strikes = sorted(set(calls.index) | set(puts.index))
    if not strikes:
        return float("nan"), "", float("nan")

    def iv_at(k: float) -> float:
        if k >= F and k in calls.index:
            cp, px = "C", float(calls.loc[k])
        elif k <= F and k in puts.index:
            cp, px = "P", float(puts.loc[k])
        elif k in calls.index and k in puts.index:
            a = implied_vol(float(calls.loc[k]), F, k, T, r, "C")
            b = implied_vol(float(puts.loc[k]), F, k, T, r, "P")
            return float(np.nanmean([a, b]))
        else:
            return float("nan")
        return implied_vol(px, F, k, T, r, cp)

    below = [k for k in strikes if k < F]
    above = [k for k in strikes if k > F]
    k1 = max(below) if below else None
    k2 = min(above) if above else None
    iv1 = iv_at(k1) if k1 is not None else float("nan")
    iv2 = iv_at(k2) if k2 is not None else float("nan")
    if np.isfinite(iv1) and np.isfinite(iv2) and k2 > k1:
        val = iv1 * (k2 - F) / (k2 - k1) + iv2 * (F - k1) / (k2 - k1)
    elif np.isfinite(iv2):
        val = iv2
    elif np.isfinite(iv1):
        val = iv1
    else:
        val = float("nan")
    return (val if 0.005 < val < 3.0 else float("nan")), "(插值)", float("nan")


def interp_constant_maturity(points: list[tuple[float, float]]) -> tuple[float, int]:
    target = TARGET_TENOR_DAYS / 365.0
    valid = [(t, s) for t, s in points if np.isfinite(s) and t > 0]
    if not valid:
        return float("nan"), 0
    valid.sort()
    if len(valid) == 1:
        return valid[0][1], 1
    lo = [p for p in valid if p[0] <= target]
    hi = [p for p in valid if p[0] >= target]
    if lo and hi:
        t1, s1 = lo[-1]
        t2, s2 = hi[0]
    else:
        (t1, s1), (t2, s2) = sorted(sorted(valid, key=lambda p: abs(p[0] - target))[:2])
    if abs(t2 - t1) < 1e-12:
        return s1, len(valid)
    w1, w2 = s1 * s1 * t1, s2 * s2 * t2
    w = w1 + (w2 - w1) * (target - t1) / (t2 - t1)
    return math.sqrt(max(w, 0.0) / target), len(valid)

# ============================================================ 指标计算
def normalize_cp(s: pd.Series) -> pd.Series:
    return (s.astype(str).str.strip().str.upper()
            .map({"C": "C", "CALL": "C", "认购": "C", "P": "P", "PUT": "P", "认沽": "P"}))


def load_raw(conn):
    return (pd.read_sql("SELECT * FROM opt_daily", conn),
            pd.read_sql("SELECT * FROM index_daily", conn),
            pd.read_sql("SELECT * FROM rf_daily", conn))


def calc_pcr(daily: pd.DataFrame) -> pd.DataFrame:
    df = daily.copy()
    df["call_put"] = normalize_cp(df["call_put"])
    df = df[df["call_put"].isin(["C", "P"])].copy()
    if NEAR_MONTH_ONLY:
        near = df[df["expiry_date"] > df["trade_date"]].groupby("trade_date")["expiry_date"].min()
        df = df.join(near.rename("near"), on="trade_date")
        df = df[df["expiry_date"] == df["near"]]
    for c in ("vol", "oi"):
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0.0)
    g = df.groupby(["trade_date", "call_put"])[["oi", "vol"]].sum().reset_index()
    piv = g.pivot(index="trade_date", columns="call_put", values=["oi", "vol"]).fillna(0.0)
    piv.columns = [f"{a}_{b.lower()}" for a, b in piv.columns]
    for c in ("oi_c", "oi_p", "vol_c", "vol_p"):
        if c not in piv.columns:
            piv[c] = 0.0
    out = piv.reset_index()
    out["pcr_oi"] = out["oi_p"] / out["oi_c"].replace(0, np.nan)
    out["pcr_vol"] = out["vol_p"] / out["vol_c"].replace(0, np.nan)
    if INVERSE_PCR:
        out["pcr_oi"] = 1.0 / out["pcr_oi"]
        out["pcr_vol"] = 1.0 / out["pcr_vol"]
    return out[["trade_date", "pcr_oi", "pcr_vol", "oi_c", "oi_p", "vol_c", "vol_p"]]


def calc_iv(daily: pd.DataFrame, index: pd.DataFrame, rf: pd.DataFrame):
    idx = index.set_index("trade_date")["close"].astype(float)
    rate = rf.set_index("trade_date")["rate"].astype(float)
    df = daily.copy()
    df["call_put"] = normalize_cp(df["call_put"])
    df["strike"] = pd.to_numeric(df["strike"], errors="coerce")
    df = df[df["call_put"].isin(["C", "P"]) & df["strike"].gt(0)
            & df["expiry_date"].notna()].copy()

    iv_rows, detail_rows = [], []
    for trade_date, gday in df.groupby("trade_date", sort=True):
        if trade_date not in idx.index or trade_date not in rate.index:
            continue
        S, r = float(idx.loc[trade_date]), float(rate.loc[trade_date])
        if not (np.isfinite(S) and S > 0 and np.isfinite(r)):
            continue
        pts = []
        for expiry, gmat in gday.groupby("expiry_date"):
            try:
                days = (datetime.strptime(str(expiry), "%Y%m%d")
                        - datetime.strptime(str(trade_date), "%Y%m%d")).days
            except ValueError:
                continue
            if not (MIN_TENOR_DAYS <= days <= MAX_TENOR_DAYS):
                continue
            T = days / 365.0
            F = infer_forward(gmat, S, r, T)
            sig, chosen, delta = atm_iv(gmat, F, T, r)
            pts.append((T, sig))
            detail_rows.append({
                "trade_date": trade_date, "expiry_date": expiry, "days": days,
                "spot": S, "forward": F, "rf": r, "atm_iv": sig * 100.0,
                "chosen_contract": chosen, "chosen_delta": delta,
            })
        if not pts:
            continue
        iv30, n_exp = interp_constant_maturity(pts)
        iv_rows.append({"trade_date": trade_date, "iv_30": iv30 * 100.0, "n_expiries": n_exp})

    iv = pd.DataFrame(iv_rows)
    det = pd.DataFrame(detail_rows)
    if iv.empty:
        return iv, det
    hs = pd.DataFrame({"trade_date": idx.index, "index_close": idx.values})
    hs["hv20"] = (np.log(hs["index_close"] / hs["index_close"].shift(1))
                  .rolling(HV_WINDOW, min_periods=HV_WINDOW).std()
                  * math.sqrt(TRADING_DAYS) * 100.0)
    rf_df = pd.DataFrame({"trade_date": rate.index, "rf": rate.values})
    iv = (iv.merge(hs, on="trade_date", how="left")
            .merge(rf_df, on="trade_date", how="left")
            .sort_values("trade_date").reset_index(drop=True))
    return iv, det

def add_stats_info(df: pd.DataFrame, col: str) -> str:
    s = df[col].dropna()
    if s.empty:
        return "(无有效数据)"
    q = s.quantile(Q_LEVELS)
    latest = float(s.iloc[-1])
    rank = float((s <= latest).mean()) * 100
    parts = " ".join(f"{int(p*100)}%:{q[p]:.3f}" for p in Q_LEVELS)
    return (f"分位线 {parts}\n"
            f"区间统计 最新:{latest:.3f}  均值:{s.mean():.3f}  分位:{rank:.1f}%  样本:{len(s)}")

# ============================================================ 画图
def setup_chinese_font() -> None:
    import matplotlib.pyplot as plt

    plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "Arial Unicode MS", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False
    plt.rcParams["figure.facecolor"] = "white"
    plt.rcParams["axes.facecolor"] = "white"

# ============================================================ 中证1000价格面板 (已删除其余四个宽基)
# ============================================================ 多标的指数面板 (新增, 纯价格数据)
def _multi_session() -> "requests.Session":
    """独立 Session 且 trust_env=False, 绕过公司失效代理 (与 start_dashboard 一致)。"""
    sess = requests.Session()
    sess.trust_env = False
    return sess


def fetch_sina_index(name: str, sym: str, sess) -> pd.DataFrame:
    """新浪历史K线 -> DataFrame(date, close, name)。失败抛异常, 由上层回退缓存。"""
    url = f"{SINA_KLINE_URL}?symbol={sym}&scale=240&ma=no&datalen={MULTI_DATALEN}"
    resp = sess.get(url, timeout=30, headers=SINA_HEADERS)
    txt = resp.text.strip()
    if resp.status_code != 200 or not txt.startswith("["):
        raise RuntimeError(f"新浪 {name}/{sym} 异常 status={resp.status_code} body={txt[:80]}")
    import json as _json
    data = _json.loads(txt)
    df = pd.DataFrame(data)
    if df.empty or "close" not in df.columns or "day" not in df.columns:
        raise RuntimeError(f"新浪 {name}/{sym} 数据列异常: {list(df.columns)}")
    df["date"] = pd.to_datetime(df["day"], errors="coerce")
    df["close"] = pd.to_numeric(df["close"], errors="coerce")
    df = (df[["date", "close"]].dropna().drop_duplicates("date")
            .sort_values("date").reset_index(drop=True))
    if df.empty:
        raise RuntimeError(f"新浪 {name}/{sym} 解析后为空")
    df["name"] = name
    return df


def _load_multi_cache() -> dict:
    p = BASE_DIR / MULTI_CACHE_JSON
    if not p.exists():
        return {}
    try:
        import json as _json
        return _json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_multi_cache(raw: dict) -> None:
    import json as _json
    (BASE_DIR / MULTI_CACHE_JSON).write_text(
        _json.dumps(raw, ensure_ascii=False), encoding="utf-8")


def build_multi_long() -> pd.DataFrame:
    """取数并合并为长表 (date, close, name); 单标的失败自动回退本地缓存。"""
    sess = _multi_session()
    cache = _load_multi_cache()
    fresh, frames, used_cache = {}, [], []
    for name, sym in MULTI_INDEXES:
        try:
            df = fetch_sina_index(name, sym, sess)
            fresh[name] = {
                "dates": df["date"].dt.strftime("%Y-%m-%d").tolist(),
                "closes": [float(v) for v in df["close"].tolist()],
            }
            frames.append(df)
            log(f"[multi] {name}/{sym} 取数 {len(df)} 行 -> {df['date'].iloc[-1]:%Y-%m-%d}")
        except Exception as exc:  # noqa: BLE001
            log(f"[multi] {name}/{sym} 取数失败({exc}), 尝试本地缓存")
            c = cache.get(name)
            if c and c.get("dates"):
                d = pd.DataFrame({"date": pd.to_datetime(c["dates"], errors="coerce"),
                                  "close": pd.to_numeric(c["closes"], errors="coerce")}).dropna()
                if not d.empty:
                    d["name"] = name
                    frames.append(d)
                    used_cache.append(name)
                    fresh[name] = c
    if fresh:
        merged = dict(cache)
        merged.update(fresh)
        _save_multi_cache(merged)
    if used_cache:
        log(f"[multi] 使用本地缓存: {', '.join(used_cache)}")
    if not frames:
        return pd.DataFrame()
    return pd.concat(frames, ignore_index=True)


def calc_multi_metrics(long: pd.DataFrame) -> pd.DataFrame:
    """按标的计算 归一化净值(以各序列首日=100) 与 20日年化 HV。"""
    out = []
    for name, g in long.groupby("name", sort=False):
        g = g.sort_values("date").reset_index(drop=True).copy()
        g["ret"] = np.log(g["close"] / g["close"].shift(1))
        g["hv20"] = (g["ret"].rolling(HV_WINDOW, min_periods=HV_WINDOW).std()
                     * math.sqrt(TRADING_DAYS) * 100.0)
        g["norm100"] = g["close"] / g["close"].iloc[0] * 100.0
        out.append(g)
    res = pd.concat(out, ignore_index=True)
    return res[["date", "name", "close", "norm100", "hv20"]]


_MULTI_COLORS = {
    "中证1000": "#2ca02c",
}


def _multi_window(df: pd.DataFrame) -> pd.DataFrame:
    """取近 MULTI_PLOT_DAYS 个交易日窗口, 并在窗口内重新归一化 (首日=100)。"""
    dates = sorted(df["date"].unique())
    if len(dates) > MULTI_PLOT_DAYS:
        cutoff = dates[-MULTI_PLOT_DAYS]
    else:
        cutoff = dates[0]
    sub = df[df["date"] >= cutoff].copy()
    sub["norm100"] = sub["close"] / sub.groupby("name")["close"].transform("first") * 100.0
    return sub


def plot_multi_normalized(df: pd.DataFrame) -> Path:
    """图1: 中证1000指数近一年归一化走势。"""
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    setup_chinese_font()
    sub = _multi_window(df)
    fig, ax = plt.subplots(figsize=(12, 6))
    for name, g in sub.groupby("name", sort=False):
        latest = float(g["norm100"].iloc[-1])
        ax.plot(g["date"], g["norm100"], label=f"{name} {latest:.1f}", lw=1.35,
                color=_MULTI_COLORS.get(name), alpha=0.92)
    ax.axhline(100, color="#999", lw=0.8, ls="--", alpha=0.7)
    ax.set_title(f"中证1000指数走势 近{MULTI_PLOT_DAYS}交易日归一化 (首日=100)", fontsize=12)
    ax.set_ylabel("归一化净值")
    ax.grid(alpha=0.3)
    ax.legend(loc="upper left", fontsize=9, ncol=1, frameon=False, title="最新净值")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    fig.autofmt_xdate()
    fig.tight_layout()
    path = BASE_DIR / "plot_multi_normalized.png"
    fig.savefig(path, bbox_inches="tight", dpi=120)
    plt.close(fig)
    return path


def plot_multi_hv(df: pd.DataFrame) -> Path:
    """图2: 中证1000指数 20 日历史波动率。"""
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    setup_chinese_font()
    sub = _multi_window(df)
    fig, ax = plt.subplots(figsize=(12, 6))
    for name, g in sub.groupby("name", sort=False):
        g2 = g[g["hv20"].notna()]
        if g2.empty:
            continue
        latest = float(g2["hv20"].iloc[-1])
        ax.plot(g2["date"], g2["hv20"], label=f"{name} {latest:.1f}%", lw=1.35,
                color=_MULTI_COLORS.get(name), alpha=0.92)
    ax.set_title(f"中证1000指数 20日历史波动率 HV (年化%)  近{MULTI_PLOT_DAYS}交易日", fontsize=12)
    ax.set_ylabel("HV20 (%)")
    ax.grid(alpha=0.3)
    ax.legend(loc="upper left", fontsize=9, ncol=1, frameon=False, title="最新HV")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    fig.autofmt_xdate()
    fig.tight_layout()
    path = BASE_DIR / "plot_multi_hv.png"
    fig.savefig(path, bbox_inches="tight", dpi=120)
    plt.close(fig)
    return path


def plot_multi_detail(df: pd.DataFrame) -> Path:
    """图3: 中证1000子图 (收盘价左轴 + HV20 右轴)。"""
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates
    setup_chinese_font()
    sub = _multi_window(df)
    names = [n for n, _ in MULTI_INDEXES]
    fig, axes = plt.subplots(len(names), 1, figsize=(12, 2.1 * len(names)), sharex=True)
    if len(names) == 1:
        axes = [axes]
    for ax, name in zip(axes, names):
        g = sub[sub["name"] == name].sort_values("date")
        if g.empty:
            ax.set_ylabel(name)
            continue
        c = _MULTI_COLORS.get(name)
        ax.plot(g["date"], g["close"], color=c, lw=1.3, label="收盘")
        ax.set_ylabel(f"{name}\n收盘", fontsize=9)
        ax.grid(alpha=0.3)
        ax2 = ax.twinx()
        g2 = g[g["hv20"].notna()]
        if not g2.empty:
            ax2.plot(g2["date"], g2["hv20"], color="#888", lw=1.0, ls="--", alpha=0.8)
        ax2.set_ylabel("HV%", fontsize=8, color="#888")
        ax2.tick_params(axis="y", labelsize=7, colors="#888")
    axes[0].set_title(f"中证1000指数 收盘价 + 20日HV  近{MULTI_PLOT_DAYS}交易日", fontsize=12)
    axes[-1].xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
    fig.autofmt_xdate()
    fig.tight_layout()
    path = BASE_DIR / "plot_multi_detail.png"
    fig.savefig(path, bbox_inches="tight", dpi=110)
    plt.close(fig)
    return path


def plot_index_pair(df: pd.DataFrame, name: str, sym: str) -> tuple:
    """参照 plot_iv.png / plot_pcr.png 样式, 为单个指数出两张独立图。

    图1 *_hv.png   仿 plot_iv: HV20 绿主线 + 分位线 + 极端值圆圈 + 收盘价右轴蓝线 + 底部统计
    图2 *_norm.png 仿 plot_pcr: 归一化净值绿主线 + 分位线 + 极端值圆圈 + 底部统计
    """
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates

    setup_chinese_font()
    g = df[df["name"] == name].sort_values("date").reset_index(drop=True)
    if g.empty:
        return ()
    x = g["date"]
    paths = []

    # ---------- 图1: 20日历史波动率 (完全仿 plot_iv 的双轴结构) ----------
    h = g.dropna(subset=["hv20"]).copy()
    if not h.empty:
        y = h["hv20"].to_numpy()
        q = h["hv20"].quantile(Q_LEVELS)
        fig, ax = plt.subplots(figsize=(14, 5.6), dpi=130)
        ax.plot(x.loc[h.index], y, color="#1f9e6e", lw=1.3)
        for p, c in [(0.02, "#b23a48"), (0.05, "#cf5b43"), (0.10, "#d99b3d"),
                     (0.50, "#6b7280"), (0.90, "#2f6fb0"), (0.98, "#7a4fa3")]:
            ax.axhline(q[p], color=c, ls="--", lw=1.0, alpha=0.85)
            ax.text(x.max(), q[p], f"  {int(p*100)}% {q[p]:.1f}", color=c, fontsize=8, va="center")
        ext = (y <= q[0.02]) | (y >= q[0.98])
        ax.scatter(x.loc[h.index][ext], y[ext], s=34, facecolors="white",
                   edgecolors="#1f9e6e", linewidths=1.1, zorder=5)
        ax.set_ylabel("HV20 (%)", color="#1f9e6e")
        ax.set_ylim(max(0, np.nanmin(y) - 4), np.nanmax(y) + 6)
        ax.grid(alpha=0.18)
        ax.xaxis.set_major_locator(mdates.YearLocator())
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
        ax2 = ax.twinx()
        ax2.plot(x, g["close"], color="#2f6fb0", lw=1.0, alpha=0.8)
        ax2.set_ylabel(f"{name} 收盘", color="#2f6fb0")
        ax2.grid(False)
        ax.set_title(f"{name}  20日历史波动率 HV (%)    收盘价 (右轴) √", fontsize=11)
        fig.text(0.06, 0.015, add_stats_info(h, "hv20"), fontsize=8.5, color="#444")
        fig.tight_layout(rect=(0, 0.12, 1, 1))
        p1 = BASE_DIR / f"plot_{sym}_hv.png"
        fig.savefig(p1, bbox_inches="tight")
        plt.close(fig)
        paths.append(p1)

    # ---------- 图2: 归一化净值 (完全仿 plot_pcr 的单轴结构) ----------
    v = g.dropna(subset=["norm100"]).copy()
    if not v.empty:
        y = v["norm100"].to_numpy()
        q = v["norm100"].quantile(Q_LEVELS)
        fig, ax = plt.subplots(figsize=(14, 5.6), dpi=130)
        ax.plot(x.loc[v.index], y, color="#1f9e6e", lw=1.3)
        for p, c in [(0.02, "#b23a48"), (0.05, "#cf5b43"), (0.10, "#d99b3d"),
                     (0.50, "#6b7280"), (0.98, "#7a4fa3")]:
            ax.axhline(q[p], color=c, ls="--", lw=1.0, alpha=0.85)
            ax.text(x.max(), q[p], f"  {int(p*100)}% {q[p]:.1f}", color=c, fontsize=8, va="center")
        ext = (y <= q[0.02]) | (y >= q[0.98])
        ax.scatter(x.loc[v.index][ext], y[ext], s=34, facecolors="white",
                   edgecolors="#1f9e6e", linewidths=1.1, zorder=5)
        ax.axhline(100, color="#999", ls=":", lw=0.9, alpha=0.7)
        ax.set_ylabel("归一化净值 (首日=100)")
        ax.grid(alpha=0.18)
        ax.xaxis.set_major_locator(mdates.YearLocator())
        ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
        ax.set_title(f"{name}  归一化净值走势  首日=100 (右端标注分位%)", fontsize=11)
        fig.text(0.06, 0.015, add_stats_info(v, "norm100"), fontsize=8.5, color="#444")
        fig.tight_layout(rect=(0, 0.12, 1, 1))
        p2 = BASE_DIR / f"plot_{sym}_norm.png"
        fig.savefig(p2, bbox_inches="tight")
        plt.close(fig)
        paths.append(p2)
    return tuple(paths)


def run_multi_panel() -> None:
    """多标的面板主编排: 取数 -> 指标 -> CSV -> 3 张图。异常由调用方兜底。"""
    long = build_multi_long()
    if long.empty:
        log("[multi] 无指数数据可取且无缓存, 跳过多标的面板。")
        return
    m = calc_multi_metrics(long)
    m.to_csv(BASE_DIR / MULTI_DAILY_CSV, index=False, encoding="utf-8-sig")
    p1 = plot_multi_normalized(m)
    p2 = plot_multi_hv(m)
    p3 = plot_multi_detail(m)
    log(f"[multi] 对比图: {p1.name}, {p2.name}, {p3.name}")
    # 每个指数单独出两张独立图 (仿 plot_iv / plot_pcr 样式)
    made = []
    for name, sym in MULTI_INDEXES:
        try:
            paths = plot_index_pair(m, name, sym)
            made.extend(p.name for p in paths)
        except Exception as exc:  # noqa: BLE001
            log(f"[multi] {name} 独立图生成失败: {type(exc).__name__}: {exc}")
    log(f"[multi] 完成: {MULTI_DAILY_CSV} + {len(made)} 张独立图 ({', '.join(made)})")
    for name, g in m.groupby("name", sort=False):
        g2 = g[g["hv20"].notna()]
        if not g2.empty:
            log(f"[multi] {name}: 收盘 {float(g['close'].iloc[-1]):.1f} "
                f"HV20 {float(g2['hv20'].iloc[-1]):.1f}% 样本 {len(g)}")

# ============================================================ 多品种期权面板 (MO/IO/HO)
def get_trade_calendar() -> set[str]:
    """交易日历, 兼容 akshare 新旧接口名; 失败返回空集(到期日用第三个周五)。"""
    try:
        import akshare as ak
        fn = (getattr(ak, "calendar_trade_date_hist_sina", None)
              or getattr(ak, "tool_trade_date_hist_sina", None))
        if fn is None:
            raise AttributeError("akshare 无交易日历接口")
        df = fn()
        return {pd.Timestamp(x).strftime("%Y%m%d") for x in df["trade_date"]}
    except Exception as exc:  # noqa: BLE001
        log(f"交易日历不可用 ({exc}), 到期日按第三个周五")
        return set()


# ============================================================ 数据库
def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS opt_daily (
            symbol TEXT, trade_date TEXT, ts_code TEXT, call_put TEXT, strike REAL,
            expiry_ym TEXT, expiry_date TEXT, open REAL, high REAL, low REAL,
            close REAL, settle REAL, pre_settle REAL, vol REAL, amount REAL,
            oi REAL, oi_chg REAL, delta REAL,
            PRIMARY KEY (symbol, trade_date, ts_code)
        );
        CREATE TABLE IF NOT EXISTS index_daily (
            symbol TEXT, trade_date TEXT, close REAL,
            PRIMARY KEY (symbol, trade_date)
        );
        CREATE TABLE IF NOT EXISTS rf_daily (trade_date TEXT PRIMARY KEY, rate REAL);
        CREATE TABLE IF NOT EXISTS month_log (
            ym TEXT PRIMARY KEY, n_rows INTEGER, n_days INTEGER, fetched_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_opt_daily_sym_date ON opt_daily(symbol, trade_date);
        """
    )
    return conn


# ============================================================ 取数: 中金所 ZIP (一次解析三个品种)
def fetch_cffex_months(conn, months: list[str], force=False) -> None:
    done = {r[0] for r in conn.execute("SELECT ym FROM month_log")}
    current_ym = datetime.now().strftime("%Y%m")
    calendar = get_trade_calendar()
    for ym in months:
        if ym in done and ym != current_ym and not force:
            continue
        url = CFFEX_URL.format(ym=ym)
        try:
            resp = retry(requests.get, url, headers=HTTP_HEADERS, timeout=40)
            resp.raise_for_status()
            zf = zipfile.ZipFile(io.BytesIO(resp.content))
        except Exception as exc:  # noqa: BLE001
            log(f"  {ym} 下载失败: {exc}")
            continue

        frames, n_days, expiry_cache = [], 0, {}

        def exp_date(x: str) -> str:
            if x not in expiry_cache:
                expiry_cache[x] = expiry_date_of(x, calendar)
            return expiry_cache[x]

        for name in zf.namelist():
            m = FILE_DATE_RE.search(name)
            if not m:
                continue
            trade_date = m.group(1)
            try:
                raw = zf.read(name)
            except Exception:  # noqa: BLE001
                continue
            df = None
            for enc in ("gbk", "gb18030", "utf-8"):
                try:
                    df = pd.read_csv(io.BytesIO(raw), encoding=enc, skipinitialspace=True)
                    break
                except (UnicodeDecodeError, pd.errors.ParserError):
                    continue
            if df is None or df.empty or "合约代码" not in df.columns:
                continue
            df.columns = [str(c).strip() for c in df.columns]
            df["合约代码"] = df["合约代码"].astype(str).str.strip()
            parsed = df["合约代码"].str.extract(OPT_PATTERN)
            df["symbol"] = parsed[0]
            df["expiry_ym"] = parsed[1]
            df["call_put"] = parsed[2]
            df["strike"] = pd.to_numeric(parsed[3], errors="coerce")
            df = df.dropna(subset=["symbol", "expiry_ym", "call_put", "strike"])
            if df.empty:
                continue
            df["ts_code"] = df["合约代码"]
            df["trade_date"] = trade_date
            df = df.rename(columns=CSV_RENAME)
            for c in ("open", "high", "low", "close", "settle", "pre_settle",
                      "vol", "amount", "oi", "oi_chg", "delta"):
                if c not in df.columns:
                    df[c] = np.nan
                df[c] = pd.to_numeric(df[c].astype(str).str.replace(",", "", regex=False)
                                      .str.strip(), errors="coerce")
            df["expiry_date"] = df["expiry_ym"].map(exp_date)
            keep = ["symbol", "trade_date", "ts_code", "call_put", "strike",
                    "expiry_ym", "expiry_date", "open", "high", "low", "close",
                    "settle", "pre_settle", "vol", "amount", "oi", "oi_chg", "delta"]
            frames.append(df[keep])
            n_days += 1

        stamp = datetime.now().isoformat(timespec="seconds")
        if not frames:
            log(f"  {ym} 包内无 MO/IO/HO 期权数据 (上市前月份属正常)")
            upsert(conn, "month_log", pd.DataFrame([{
                "ym": ym, "n_rows": 0, "n_days": 0, "fetched_at": stamp,
            }]))
            continue
        all_df = (pd.concat(frames, ignore_index=True)
                    .drop_duplicates(["symbol", "trade_date", "ts_code"]))
        upsert(conn, "opt_daily", all_df)
        upsert(conn, "month_log", pd.DataFrame([{
            "ym": ym, "n_rows": len(all_df), "n_days": n_days, "fetched_at": stamp,
        }]))
        counts = all_df["symbol"].value_counts().to_dict()
        log(f"  {ym}  {n_days} 交易日 / {len(all_df)} 条期权行情  {counts}")
        time.sleep(SLEEP_BETWEEN_MONTHS)


# ============================================================ 取数: 现货指数 (新浪)
def fetch_index(conn, start: str, end: str) -> None:
    """三个品种的现货指数收盘, 用新浪日K线 (白名单可直连)。"""
    sess = requests.Session()
    sess.trust_env = False
    for sym, cfg in VARIETIES.items():
        code = cfg["index_sym"]
        url = (f"{SINA_KLINE_URL}?symbol={code}&scale=240&ma=no&datalen=3000")
        try:
            resp = sess.get(url, headers=SINA_HEADERS, timeout=60)
            resp.raise_for_status()
            data = json.loads(resp.text)
            df = pd.DataFrame({
                "date": pd.to_datetime([r["day"] for r in data], errors="coerce"),
                "close": pd.to_numeric([r["close"] for r in data], errors="coerce"),
            }).dropna()
            df["trade_date"] = df["date"].dt.strftime("%Y%m%d")
            df = df.drop_duplicates("trade_date").sort_values("trade_date")
            df["symbol"] = sym
            df = df[(df["trade_date"] >= start) & (df["trade_date"] <= end)]
            upsert(conn, "index_daily", df[["symbol", "trade_date", "close"]])
            log(f"  现货指数 {cfg['name']} ({code}) 落库 {len(df)} 行, 最新 {df['trade_date'].iloc[-1]}")
        except Exception as exc:  # noqa: BLE001
            log(f"  现货指数 {cfg['name']} ({code}) 取数失败: {type(exc).__name__}: {exc}")


# ============================================================ 取数: 利率 (新旧接口兼容)
def fetch_rf(conn, trade_dates: list[str]) -> None:
    have = {r[0] for r in conn.execute("SELECT trade_date FROM rf_daily")}
    need = [d for d in trade_dates if d not in have]
    if not need:
        log("利率数据已缓存")
        return
    rate_map = {}
    try:
        import akshare as ak
        fn = getattr(ak, "interest_rate_shibor_js", None) or getattr(ak, "macro_china_shibor_all", None)
        if fn is None:
            raise AttributeError("akshare 无 shibor 接口")
        df = retry(fn)
        df.columns = [str(c).strip() for c in df.columns]
        col = next((c for c in df.columns if "3M" in c or "3个月" in c or "3月" in c), None)
        if col is None:
            raise KeyError(f"未找到 3M 列: {list(df.columns)}")
        date_col = next((c for c in df.columns if "date" in c.lower() or "日期" in c), df.columns[0])
        for _, row in df.iterrows():
            d = pd.to_datetime(row[date_col], errors="coerce")
            if pd.isna(d):
                continue
            rate_map[d.strftime("%Y%m%d")] = shibor_to_cont(float(row[col]))
    except Exception as exc:  # noqa: BLE001
        log(f"  Shibor 拉取失败 ({exc}), 回退 FIXED_RF={FIXED_RF}")
    out = pd.DataFrame([{"trade_date": d, "rate": rate_map.get(d, FIXED_RF)} for d in need])
    upsert(conn, "rf_daily", out)
    n_real = sum(d in rate_map for d in need)
    log(f"  利率落库 {len(out)} 行 (Shibor {n_real} / 固定值 {len(need)-n_real})")


# ============================================================ 画图 (风格完全仿 im1000)
def plot_pcr(df: pd.DataFrame, sym: str) -> Path:
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates

    setup_chinese_font()
    s = df.dropna(subset=["pcr_oi"]).copy()
    path = BASE_DIR / f"plot_{sym}_pcr.png"
    if s.empty:
        return path
    x = pd.to_datetime(s["trade_date"], format="%Y%m%d")
    y = s["pcr_oi"].to_numpy()
    q = s["pcr_oi"].quantile(Q_LEVELS)
    fig, ax = plt.subplots(figsize=(14, 5.6), dpi=130)
    ax.plot(x, y, color="#1f9e6e", lw=1.3)
    for p, c in [(0.02, "#b23a48"), (0.05, "#cf5b43"), (0.10, "#d99b3d"),
                 (0.50, "#6b7280"), (0.98, "#7a4fa3")]:
        ax.axhline(q[p], color=c, ls="--", lw=1.0, alpha=0.85)
        ax.text(x.max(), q[p], f"  {int(p*100)}% {q[p]:.3f}", color=c, fontsize=8, va="center")
    ext = (y <= q[0.02]) | (y >= q[0.98])
    ax.scatter(x[ext], y[ext], s=34, facecolors="white", edgecolors="#1f9e6e",
               linewidths=1.1, zorder=5)
    name = VARIETIES[sym]["name"]
    ax.set_title(f"{name}股指期权 {sym}  认沽认购比  认沽÷认购，>1 偏空    持仓量 √ 成交量 □ 仅近月 □ 取倒数 □", fontsize=11)
    ax.set_ylabel("认沽÷认购")
    ax.grid(alpha=0.18)
    ax.xaxis.set_major_locator(mdates.YearLocator())
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    fig.text(0.06, 0.015, add_stats_info(s, "pcr_oi"), fontsize=8.5, color="#444")
    fig.tight_layout(rect=(0, 0.12, 1, 1))
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)
    return path


def plot_iv(df: pd.DataFrame, sym: str) -> Path:
    import matplotlib.pyplot as plt
    import matplotlib.dates as mdates

    setup_chinese_font()
    s = df.dropna(subset=["iv_30"]).copy()
    path = BASE_DIR / f"plot_{sym}_iv.png"
    if s.empty:
        return path
    x = pd.to_datetime(s["trade_date"], format="%Y%m%d")
    y = s["iv_30"].to_numpy()
    q = s["iv_30"].quantile(Q_LEVELS)
    fig, ax = plt.subplots(figsize=(14, 5.6), dpi=130)
    ax.plot(x, y, color="#1f9e6e", lw=1.3)
    for p, c in [(0.02, "#b23a48"), (0.05, "#cf5b43"), (0.10, "#d99b3d"),
                 (0.50, "#6b7280"), (0.90, "#2f6fb0"), (0.98, "#7a4fa3")]:
        ax.axhline(q[p], color=c, ls="--", lw=1.0, alpha=0.85)
        ax.text(x.max(), q[p], f"  {int(p*100)}% {q[p]:.1f}", color=c, fontsize=8, va="center")
    ext = (y <= q[0.02]) | (y >= q[0.98])
    ax.scatter(x[ext], y[ext], s=34, facecolors="white", edgecolors="#1f9e6e",
               linewidths=1.1, zorder=5)
    ax.set_ylabel("IV (%)", color="#1f9e6e")
    ax.set_ylim(max(0, np.nanmin(y) - 4), min(90, np.nanmax(y) + 6))
    ax.grid(alpha=0.18)
    ax.xaxis.set_major_locator(mdates.YearLocator())
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y"))
    ax2 = ax.twinx()
    if s["index_close"].notna().any():
        ax2.plot(x, s["index_close"], color="#2f6fb0", lw=1.0, alpha=0.8)
        ax2.set_ylabel(VARIETIES[sym]["name"], color="#2f6fb0")
        ax2.grid(False)
    name = VARIETIES[sym]["name"]
    ax.set_title(f"{name}股指期权 {sym}  波动率指数 30天恒定到期平值IV (%)     20日HV □  {name} (右轴) √", fontsize=11)
    fig.text(0.06, 0.015, add_stats_info(s, "iv_30"), fontsize=8.5, color="#444")
    fig.tight_layout(rect=(0, 0.12, 1, 1))
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)
    return path


# ============================================================ 单品种计算+出图
def process_symbol(conn, sym: str, plot_only: bool = False):
    """对一个品种: 读三个表 -> calc_pcr/calc_iv -> 落 CSV -> 出两张图。"""
    pcr_csv = BASE_DIR / f"pcr_daily_{sym}.csv"
    iv_csv = BASE_DIR / f"iv_daily_{sym}.csv"
    if plot_only:
        if not pcr_csv.exists() or not iv_csv.exists():
            log(f"  {sym}: 缺少 CSV, 跳过 (pcr_daily_{sym}.csv / iv_daily_{sym}.csv)")
            return None
        pcr = pd.read_csv(pcr_csv, dtype={"trade_date": str})
        iv = pd.read_csv(iv_csv, dtype={"trade_date": str})
    else:
        daily = pd.read_sql(
            "SELECT * FROM opt_daily WHERE symbol = ?", conn, params=(sym,))
        idx = pd.read_sql(
            "SELECT trade_date, close FROM index_daily WHERE symbol = ?", conn, params=(sym,))
        rf = pd.read_sql("SELECT trade_date, rate FROM rf_daily", conn)
        if daily.empty or idx.empty or rf.empty:
            log(f"  {sym}: 数据不足 (期权 {len(daily)} / 指数 {len(idx)} / 利率 {len(rf)})")
            return None
        pcr = calc_pcr(daily)
        iv, det = calc_iv(daily, idx, rf)
        if pcr.empty or iv.empty:
            log(f"  {sym}: 指标为空")
            return None
        pcr.to_csv(pcr_csv, index=False, encoding="utf-8-sig")
        iv.to_csv(iv_csv, index=False, encoding="utf-8-sig")

    p1 = plot_pcr(pcr, sym)
    p2 = plot_iv(iv, sym)
    st = add_stats_info(iv, "iv_30").replace("\n", " | ")
    log(f"  {sym} ({VARIETIES[sym]['name']}): {len(iv)} 行, {p1.name} + {p2.name}")
    log(f"      IV: {st}")
    return p1, p2

# ============================================================ 主流程
def main() -> None:
    ap = argparse.ArgumentParser(
        description="多品种股指期权面板 (MO/IO/HO) + 中证1000指数价格面板（合并版）")
    ap.add_argument("--all", action="store_true", help="全量抓取 (默认)")
    ap.add_argument("--update", action="store_true", help="增量 (只重下当月)")
    ap.add_argument("--fetch", action="store_true", help="只取数")
    ap.add_argument("--calc", action="store_true", help="只算指标 (用本地库)")
    ap.add_argument("--plot", action="store_true", help="只用本地 CSV 重画")
    ap.add_argument("--symbol", default="ALL", help="品种 MO/IO/HO 或 ALL (默认 ALL)")
    ap.add_argument("--start", default=START_DATE, help="起始日 YYYYMMDD")
    ap.add_argument("--end", default=END_DATE or datetime.now().strftime("%Y%m%d"), help="结束日")
    ap.add_argument("--force", action="store_true", help="强制重下所有月份")
    ap.add_argument("--multi", action="store_true", help="只跑中证1000指数价格面板")
    ap.add_argument("--no-multi", action="store_true", help="跳过中证1000指数价格面板")
    args = ap.parse_args()
    if not (args.all or args.update or args.fetch or args.calc or args.plot or args.multi):
        args.all = True

    # ---- 中证1000价格面板: 独立于期权源, 异常隔离 ----
    if not args.no_multi:
        try:
            run_multi_panel()
        except Exception as exc:  # noqa: BLE001
            log(f"[multi] 面板执行异常 (不影响期权流程): {type(exc).__name__}: {exc}")
    if args.multi:
        log("--multi 模式完成。")
        return

    sym_arg = args.symbol.upper()
    syms = (list(VARIETIES) if sym_arg == "ALL" else
            [s for s in sym_arg.split(",") if s in VARIETIES])
    if not syms:
        sys.exit(f"无效品种: {args.symbol} (可选 MO/IO/HO 或 ALL)")
    log(f"处理品种: {', '.join(syms)}")

    conn = init_db()
    if args.fetch or args.all or args.update:
        months = month_list(args.start, args.end)
        log(f"中金所月度包: {months[0]} ~ {months[-1]} 共 {len(months)} 个月")
        fetch_cffex_months(conn, months, force=args.force)
        fetch_index(conn, args.start, args.end)
        days = [r[0] for r in conn.execute("SELECT DISTINCT trade_date FROM opt_daily")]
        fetch_rf(conn, sorted(days))

    if args.fetch and not (args.all or args.update or args.calc or args.plot):
        log("取数完成。")
        return

    made = []
    for sym in syms:
        try:
            result = process_symbol(conn, sym, plot_only=args.plot)
            if result:
                made.extend(p.name for p in result)
        except Exception as exc:  # noqa: BLE001
            log(f"  {sym} 处理失败: {type(exc).__name__}: {exc}")
    log(f"图片输出 ({len(made)} 张): {', '.join(made)}")
    log("完成。")


if __name__ == "__main__":
    main()
