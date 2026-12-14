#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
broad_based 统一数据存储层
==========================
本目录所有结构化数据（原 csv / json / 两个 sqlite3）统一存放在
``broad_based.sqlite3`` 单库。三张脚本（index_options_panel /
risk_premium_panel / earnings_distribution_market）通过本模块读写，
不再直接读写 csv/json 文件。

只依赖标准库 sqlite3 + pandas（三个脚本本身都依赖 pandas）。

表清单与字段说明见 readme.txt「统一数据库表说明」一节。
"""
from __future__ import annotations

import math
import sqlite3
from pathlib import Path

import pandas as pd

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "broad_based.sqlite3"

# ============================================================ 建表
SCHEMA = """
-- ---------- 期权原始行情（原 opt_multi.sqlite3 + mo_raw.sqlite3）----------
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

-- ---------- 期权计算结果（原 pcr_daily_*.csv / iv_daily_*.csv）----------
CREATE TABLE IF NOT EXISTS pcr_daily (
    symbol TEXT, trade_date TEXT, pcr_oi REAL, pcr_vol REAL,
    oi_c REAL, oi_p REAL, vol_c REAL, vol_p REAL,
    PRIMARY KEY (symbol, trade_date)
);
CREATE TABLE IF NOT EXISTS iv_daily (
    symbol TEXT, trade_date TEXT, iv_30 REAL, n_expiries REAL,
    index_close REAL, hv20 REAL, rf REAL,
    PRIMARY KEY (symbol, trade_date)
);
CREATE TABLE IF NOT EXISTS atm_iv_by_expiry (
    symbol TEXT, trade_date TEXT, expiry_date TEXT, days REAL,
    spot REAL, forward REAL, rf REAL, atm_iv REAL,
    chosen_contract TEXT, chosen_delta REAL,
    PRIMARY KEY (symbol, trade_date, expiry_date)
);
CREATE TABLE IF NOT EXISTS panel_daily (
    trade_date TEXT PRIMARY KEY, iv_30 REAL, n_expiries REAL,
    index_close REAL, hv20 REAL, rf REAL, pcr_oi REAL, pcr_vol REAL
);

-- ---------- 多指数价格面板（原 multi_index_daily.csv / multi_index_cache.json）----------
CREATE TABLE IF NOT EXISTS multi_index_daily (
    date TEXT, name TEXT, close REAL, norm100 REAL, hv20 REAL,
    PRIMARY KEY (date, name)
);
CREATE TABLE IF NOT EXISTS multi_index_cache (
    name TEXT, date TEXT, close REAL,
    PRIMARY KEY (name, date)
);

-- ---------- 风险溢价（原 rp_daily_*.csv / bond_10y.csv / pe_chinext_cache.csv）----------
CREATE TABLE IF NOT EXISTS rp_daily (
    code TEXT, date TEXT, close REAL, pe REAL, chg_pct REAL,
    bond10 REAL, ey REAL, rp REAL,
    PRIMARY KEY (code, date)
);
CREATE TABLE IF NOT EXISTS bond_10y (date TEXT PRIMARY KEY, bond10 REAL);
CREATE TABLE IF NOT EXISTS pe_chinext_cache (date TEXT PRIMARY KEY, pe REAL);

-- ---------- 盈利分布（原 earnings_cache/*.csv / earnings_distribution_market.csv）----------
CREATE TABLE IF NOT EXISTS earnings_raw (
    period TEXT, security_code TEXT, parent_netprofit REAL, sjltz REAL,
    PRIMARY KEY (period, security_code)
);
CREATE TABLE IF NOT EXISTS earnings_distribution (
    "year" INTEGER PRIMARY KEY,
    "Remain in loss" REAL, "<-30%" REAL, "-30% to -10%" REAL,
    "-10% to 0%" REAL, "0% to 10%" REAL, "10% to 30%" REAL,
    "30% to 50%" REAL, ">=50%" REAL, "Turn profitable" REAL
);

-- ---------- 科创50历史 PE 原始数据（原 _pe_raw/，当前代码未引用，留档）----------
CREATE TABLE IF NOT EXISTS pe_688_idx (
    date TEXT PRIMARY KEY, close REAL, pe REAL, chg_pct REAL
);
CREATE TABLE IF NOT EXISTS pe_688_px_sina (
    day TEXT PRIMARY KEY, open REAL, high REAL, low REAL, close REAL, volume REAL
);
CREATE TABLE IF NOT EXISTS pe_688_pe (date TEXT PRIMARY KEY, pe REAL);
"""


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    return conn


def init_db(conn: sqlite3.Connection | None = None) -> sqlite3.Connection:
    """建表（幂等）。返回连接；传入 conn 时复用之。"""
    own = conn is None
    conn = conn or connect()
    conn.executescript(SCHEMA)
    conn.commit()
    if own:
        conn.close()
    return conn


# ============================================================ 通用读写
def _native(v):
    """pandas/numpy 标量 -> sqlite 可绑定原生值；NaN/inf -> None。"""
    if v is None:
        return None
    if hasattr(v, "item"):
        try:
            v = v.item()
        except Exception:
            pass
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return v


def _q(name: str) -> str:
    """列名加双引号（兼容中文 / 百分号 / 尖括号列名）。"""
    return '"' + str(name).replace('"', '""') + '"'


def upsert_df(conn: sqlite3.Connection, table: str, df: pd.DataFrame,
              columns: list[str] | None = None) -> int:
    """INSERT OR REPLACE 写表；返回写入行数。列名自动加引号，NaN -> NULL。"""
    if df is None or df.empty:
        return 0
    cols = list(columns) if columns else list(df.columns)
    sql = "INSERT OR REPLACE INTO {} ({}) VALUES ({})".format(
        _q(table), ",".join(_q(c) for c in cols), ",".join("?" * len(cols)))
    rows = [tuple(_native(v) for v in row)
            for row in df[cols].itertuples(index=False, name=None)]
    conn.executemany(sql, rows)
    conn.commit()
    return len(rows)


def upsert_rows(conn: sqlite3.Connection, table: str, columns: list[str],
                rows: list[tuple]) -> int:
    """原生 tuple 批量 INSERT OR REPLACE。"""
    if not rows:
        return 0
    sql = "INSERT OR REPLACE INTO {} ({}) VALUES ({})".format(
        _q(table), ",".join(_q(c) for c in columns), ",".join("?" * len(columns)))
    conn.executemany(sql, [tuple(_native(v) for v in r) for r in rows])
    conn.commit()
    return len(rows)


def read_df(conn: sqlite3.Connection, sql: str,
            params: tuple = ()) -> pd.DataFrame:
    return pd.read_sql_query(sql, conn, params=params)


def table_count(conn: sqlite3.Connection, table: str) -> int:
    return int(conn.execute(f"SELECT COUNT(*) FROM {_q(table)}").fetchone()[0])


# ============================================================ 期权面板
def load_pcr(conn, symbol: str) -> pd.DataFrame:
    return read_df(conn, """SELECT trade_date, pcr_oi, pcr_vol, oi_c, oi_p, vol_c, vol_p
                            FROM pcr_daily WHERE symbol=? ORDER BY trade_date""", (symbol,))


def save_pcr(conn, symbol: str, df: pd.DataFrame) -> int:
    if df is None or df.empty:
        return 0
    d = df.copy()
    d.insert(0, "symbol", symbol)
    return upsert_df(conn, "pcr_daily", d)


def load_iv(conn, symbol: str) -> pd.DataFrame:
    return read_df(conn, """SELECT trade_date, iv_30, n_expiries, index_close, hv20, rf
                            FROM iv_daily WHERE symbol=? ORDER BY trade_date""", (symbol,))


def save_iv(conn, symbol: str, df: pd.DataFrame) -> int:
    if df is None or df.empty:
        return 0
    d = df.copy()
    d.insert(0, "symbol", symbol)
    return upsert_df(conn, "iv_daily", d)


def save_atm_iv(conn, symbol: str, df: pd.DataFrame) -> int:
    if df is None or df.empty:
        return 0
    d = df.copy()
    d.insert(0, "symbol", symbol)
    return upsert_df(conn, "atm_iv_by_expiry", d)


# ============================================================ 多指数面板
def load_multi_cache(conn) -> dict:
    """还原为 {name: {'dates': [...], 'closes': [...]}}，与旧 JSON 结构一致。"""
    df = read_df(conn, "SELECT name, date, close FROM multi_index_cache ORDER BY name, date")
    out: dict = {}
    for name, g in df.groupby("name", sort=False):
        out[str(name)] = {
            "dates": [str(x) for x in g["date"].tolist()],
            "closes": [float(x) for x in g["close"].tolist()],
        }
    return out


def save_multi_cache(conn, raw: dict) -> int:
    """覆盖式写缓存（先清后写，保持与旧 JSON 全量替换语义一致）。"""
    if not raw:
        return 0
    rows = []
    for name, obj in raw.items():
        dates = obj.get("dates") or []
        closes = obj.get("closes") or []
        for d, c in zip(dates, closes):
            rows.append((str(name), str(d), float(c)))
    conn.execute("DELETE FROM multi_index_cache")
    n = upsert_rows(conn, "multi_index_cache", ["name", "date", "close"], rows)
    return n


def load_multi_daily(conn) -> pd.DataFrame:
    return read_df(conn, "SELECT date, name, close, norm100, hv20 FROM multi_index_daily")


def save_multi_daily(conn, df: pd.DataFrame) -> int:
    if df is None or df.empty:
        return 0
    return upsert_df(conn, "multi_index_daily", df)


# ============================================================ 风险溢价
def load_rp(conn, code: str) -> pd.DataFrame:
    df = read_df(conn, """SELECT date, close, pe, chg_pct, bond10, ey, rp
                          FROM rp_daily WHERE code=? ORDER BY date""", (str(code),))
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    return df


def save_rp(conn, code: str, df: pd.DataFrame) -> int:
    if df is None or df.empty:
        return 0
    d = df.copy()
    d.insert(0, "code", str(code))
    for c in ("date",):
        if c in d.columns:
            d[c] = pd.to_datetime(d[c], errors="coerce").dt.strftime("%Y-%m-%d")
    return upsert_df(conn, "rp_daily", d)


def load_bond(conn) -> pd.DataFrame:
    return read_df(conn, "SELECT date, bond10 FROM bond_10y ORDER BY date")


def save_bond(conn, df: pd.DataFrame) -> int:
    if df is None or df.empty:
        return 0
    d = df.copy()
    d["date"] = pd.to_datetime(d["date"], errors="coerce").dt.strftime("%Y-%m-%d")
    return upsert_df(conn, "bond_10y", d[["date", "bond10"]])


def load_pe_cache(conn) -> pd.DataFrame:
    df = read_df(conn, "SELECT date, pe FROM pe_chinext_cache ORDER BY date")
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    return df


def save_pe_cache(conn, df: pd.DataFrame) -> int:
    if df is None or df.empty:
        return 0
    d = df[["date", "pe"]].copy()
    d["date"] = pd.to_datetime(d["date"], errors="coerce").dt.strftime("%Y-%m-%d")
    return upsert_df(conn, "pe_chinext_cache", d)


# ============================================================ 盈利分布
def load_earnings_raw(conn, period: str) -> pd.DataFrame:
    df = read_df(conn, """SELECT security_code, parent_netprofit, sjltz
                          FROM earnings_raw WHERE period=?""", (str(period),))
    # 保持与东财 API 原始列名一致，distribution() 依赖大写列名
    return df.rename(columns={"security_code": "SECURITY_CODE",
                              "parent_netprofit": "PARENT_NETPROFIT",
                              "sjltz": "SJLTZ"})


def save_earnings_raw(conn, period: str, df: pd.DataFrame) -> int:
    if df is None or df.empty:
        return 0
    d = df.copy()
    if "SECURITY_CODE" in d.columns:
        d = d.rename(columns={"SECURITY_CODE": "security_code"})
    d["security_code"] = d["security_code"].astype(str)
    d.insert(0, "period", str(period))
    return upsert_df(conn, "earnings_raw", d)


def load_earnings_dist(conn) -> pd.DataFrame:
    return read_df(conn, 'SELECT * FROM earnings_distribution ORDER BY "year"')


def save_earnings_dist(conn, df: pd.DataFrame) -> int:
    if df is None or df.empty:
        return 0
    d = df.rename(columns={"年份": "year"}).copy()
    d["year"] = d["year"].astype(int)
    return upsert_df(conn, "earnings_distribution", d)


TABLES = [
    "opt_daily", "index_daily", "rf_daily", "month_log",
    "pcr_daily", "iv_daily", "atm_iv_by_expiry", "panel_daily",
    "multi_index_daily", "multi_index_cache",
    "rp_daily", "bond_10y", "pe_chinext_cache",
    "earnings_raw", "earnings_distribution",
    "pe_688_idx", "pe_688_px_sina", "pe_688_pe",
]


if __name__ == "__main__":
    init_db()
    conn = connect()
    print("DB:", DB_PATH)
    for t in TABLES:
        print(f"  {t:24s} {table_count(conn, t):>8d}")
    conn.close()
