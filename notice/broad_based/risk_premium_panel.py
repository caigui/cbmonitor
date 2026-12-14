#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
六大宽基指数「风险溢价(%)」图
================================================================
  中证1000 / 沪深300 / 中证500  +  创业板指 / 科创50
  (沪深300 为原有标的, 本次新增: 创业板指 399006、科创50 000688)

复现截图中 Wind 风格图:
    风险溢价(%) = 1 / 市盈率(TTM, %) - 中国10年国债收益率(%)
    (危险值 / 中位数 / 机会值 = 全样本 20% / 50% / 80% 分位数)

数据源 (免费、无需 token)
-------------------------
  指数收盘点位 + 滚动市盈率(TTM):
    · 中证系 (000852 / 000300 / 000905 / 000688 科创50):
        中证指数官网 https://www.csindex.com.cn/csindex-home/perf/index-perf
        2017-01-01 起日频, 字段 peg = 滚动市盈率 (历史全量, 一次约 800KB)
    · 创业板指 (399006, 深证/国证系列 —— 中证官网无 PE 数据):
        点位: 新浪财经日频K线 (money.finance.sina.com.cn, symbol=sz399006, 白名单可直连)
        PE(TTM): 乐咕乐股 index-basic-pe 的 addTtmPe (月频整体法滚动PE, 口径对齐中证 peg)
                 https://legulegu.com/api/stockdata/index-basic-pe?token=md5(today)&indexCode=399006.SZ
              回退链: 东财日频点位 + akshare funddb / 库表 pe_chinext_cache
        日频点位与月频PE 按日期 backward 对齐(容忍45天空隙), 涨跌幅为日环比,
        与中证系列图口径一致。任一源失败会逐级回退并用库表 rp_daily(code=399006) 兜底。
  中国10年国债收益率:
      中国债券信息网 https://yield.chinabond.com.cn/cbweb-pbc-web/pbc/historyQuery
      按年抓「中债国债收益率曲线」的 10 年期, 落库表 bond_10y

口径说明
--------
  * 风险溢价 = 100 / PE(TTM) - 中债10年期国债到期收益率, 单位 %.
  * 分位点 = 全样本中 <= 当前值的样本占比; 危险/中位/机会 = 20/50/80 分位数.
  * 标准差(+1/-1) = 均值 ± 1 倍样本标准差; z 分数 = (当前值 - 均值) / 标准差.
  * 中证指数官网的滚动市盈率剔除亏损样本, 与 Wind「整体法(含亏损)」口径不同,
    因此绝对数值会与截图略有差异, 但走势/分位高度一致.
    若需贴近截图当前值, 可用 --wind-scale 启用按截图校准的盈利收益率系数.
  * 创业板指 PE 用乐咕乐股 addTtmPe(整体法滚动PE), 与 akshare.stock_index_pe_lg
    同源; 该 akshare 函数的映射表未收录创业板指, 故此处直接调底层 API 并映射
    399006.SZ。乐咕乐为月频数据, 已与日频点位对齐, 点位/涨跌幅仍是日频。

快速开始
--------
  pip install pandas numpy matplotlib requests lxml
  python risk_premium_panel.py            # 全量抓数 + 计算 + 出图 (首次)
  python risk_premium_panel.py --update   # 增量: 只刷新当年国债收益率
  python risk_premium_panel.py --plot     # 断网重画 (读本地 CSV)
  python risk_premium_panel.py --wind-scale   # 用截图校准系数

存储 / 产物（2026-12-14 统一入库）
----------------------------------
  broad_based.sqlite3 —— 本目录唯一数据文件（表结构见 bb_store.py / readme.txt）：
    bond_10y            10年期国债收益率缓存（原 bond_10y.csv）
    rp_daily            各指数风险溢价日度序列，按 code 区分
                        （原 rp_daily_*.csv，code=000852/000300/000905/000688/399006）
    pe_chinext_cache    创业板指 PE(TTM) 兜底缓存（原 pe_chinext_cache.csv）
  PNG 为展示产物，仍落本目录：
    plot_rp_000852.png / plot_rp_000300.png / plot_rp_000905.png
    plot_rp_000688.png / plot_rp_399006.png
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from datetime import datetime
from io import StringIO
from pathlib import Path

import numpy as np
import pandas as pd
import requests

# ============================================================ 配置
BASE_DIR = Path(__file__).resolve().parent
import bb_store as store              # 统一 sqlite3 存储层（唯一数据文件）
START_DATE = "20170101"  # 截图横轴从 2017-01 开始
CSINDEX_URL = "https://www.csindex.com.cn/csindex-home/perf/index-perf"
CHINABOND_URL = "https://yield.chinabond.com.cn/cbweb-pbc-web/pbc/historyQuery"
HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
MAX_RETRY = 3

# 创业板指(399006)点位: 东方财富 K 线 (secid=0.399006)
EM_KLINE_URL = ("https://push2his.eastmoney.com/api/qt/stock/kline/get"
                "?secid=0.399006&fields1=f1,f2,f3,f4,f5,f6"
                "&fields2=f51,f52,f53,f54,f55,f56,f57,f58"
                "&klt=101&fqt=0&beg={beg}&end={end}")
# 创业板指 PE(TTM) 缓存已并入统一库表 pe_chinext_cache（原 pe_chinext_cache.csv）

# 乐咕乐股指数估值: 点位 + PE(TTM) 一次拿全, 本机可直连
# token = md5(今天日期); 字段 addTtmPe = 整体法滚动市盈率, 口径对齐中证 peg
LEGULEGU_PE_URL = "https://legulegu.com/api/stockdata/index-basic-pe"
LEGULEGU_REF_URL = "https://legulegu.com/stockdata/sz50-ttm-lyr"
LEGULEGU_INDEX_MAP = {
    "000852": "000852.SH", "000300": "000300.SH", "000905": "000905.SH",
    "000688": "000688.SH", "399006": "399006.SZ",
}

# 中证官网数据源覆盖的指数; 创业板指走独立取数通道
CSINDEX_CODES = {"000852", "000300", "000905", "000688"}

INDICES = {
    "000852": {"name": "中证1000", "suffix": "000852.SH"},
    "000300": {"name": "沪深300", "suffix": "000300.SH"},
    "000905": {"name": "中证500", "suffix": "000905.SH"},
    "000688": {"name": "科创50", "suffix": "000688.SH"},     # 新增
    "399006": {"name": "创业板指", "suffix": "399006.SZ"},     # 新增
}

# 按截图 2026-11-20 的「1/市盈率(%)」校准的系数 (仅 --wind-scale 时启用)
# 科创50/创业板指无截图基准, 用 1.0 (不缩放)
WIND_EY_SCALE = {"000852": 0.643, "000300": 0.971, "000905": 0.762,
                 "000688": 1.0, "399006": 1.0}

Q_DANGER, Q_MEDIAN, Q_OPPORTUNITY = 0.20, 0.50, 0.80


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)


def retry(fn, *args, **kwargs):
    last = None
    for i in range(MAX_RETRY):
        try:
            return fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(1.0 * (i + 1))
    raise RuntimeError(f"重试 {MAX_RETRY} 次仍失败: {last}")


def http_get(url: str, *, params: dict | None = None, timeout: int = 60,
             tries: int = 2) -> "requests.Response":
    """多连接方式依次尝试的 GET，专门对抗本机代理对金融站点的重置/SSL 错误。

    优先级：直连(绕代理) → 系统代理 → 直连(短连接) → 代理(忽略证书)。
    任一方式成功即返回；每种方式内部仅重试 ``tries`` 次，避免 10054 时空等。

    返回 requests.Response（调用方自行 .json()/.text）。全部失败抛 RuntimeError。
    """
    modes = [
        ("直连", False, True, False),
        ("代理", True, True, False),
        ("直连-短连接", False, True, True),
        ("代理-忽略证书", True, False, False),
    ]
    last = None
    for name, use_env, verify, close_conn in modes:
        sess = requests.Session()
        sess.trust_env = use_env
        if not use_env:
            sess.proxies = {"http": None, "https": None}
        hdrs = dict(HTTP_HEADERS)
        if close_conn:
            hdrs["Connection"] = "close"
        for attempt in range(tries):
            try:
                resp = sess.get(url, params=params, headers=hdrs,
                                timeout=timeout, verify=verify)
                resp.raise_for_status()
                return resp
            except Exception as exc:  # noqa: BLE001
                last = exc
                if attempt + 1 < tries:
                    time.sleep(0.5 * (attempt + 1))
        sess.close()
    raise RuntimeError(f"所有连接方式均失败({url.split('?')[0]}): {last}")


def load_index_cache(code: str) -> pd.DataFrame:
    """从统一库 rp_daily 表恢复 date/close/pe/chg_pct（原 rp_daily_{code}.csv）。

    库内历史序列即 build_panel 的输入，网络不可达时用它兜底出图。
    """
    conn = store.connect()
    try:
        df = store.load_rp(conn, code)
    finally:
        conn.close()
    if df.empty:
        raise RuntimeError(f"无本地缓存 rp_daily(code={code})")
    cols = [c for c in ("date", "close", "pe", "chg_pct") if c in df.columns]
    df = df[cols].copy()
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    for c in ("close", "pe", "chg_pct"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    return (df.dropna(subset=["date", "close", "pe"])
              .query("pe > 0")
              .drop_duplicates("date")
              .sort_values("date")
              .reset_index(drop=True))


# ============================================================ 取数
def fetch_index(code: str, start: str, end: str) -> pd.DataFrame:
    """中证指数官网: 日频收盘点位 + 滚动市盈率(peg)。"""
    params = {"indexCode": code, "startDate": start, "endDate": end}
    resp = http_get(CSINDEX_URL, params=params, timeout=60)
    payload = resp.json()
    if str(payload.get("code")) != "200" or not payload.get("data"):
        raise RuntimeError(f"中证指数接口返回异常: {str(payload)[:200]}")
    df = pd.DataFrame(payload["data"])
    df = df.rename(columns={
        "tradeDate": "date", "close": "close", "peg": "pe", "changePct": "chg_pct",
    })
    keep = [c for c in ("date", "close", "pe", "chg_pct") if c in df.columns]
    df = df[keep].copy()
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    for c in ("close", "pe", "chg_pct"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    return (df.dropna(subset=["date", "close"])
              .query("pe > 0")
              .drop_duplicates("date")
              .sort_values("date")
              .reset_index(drop=True))


def fetch_index_eastmoney(code: str, start: str, end: str) -> pd.DataFrame:
    """东方财富 K 线: 日频收盘点位 (secid 前缀按交易所推断)。

    返回 DataFrame(date, close, chg_pct); 无 PE。用于创业板指等深证系列指数。
    """
    market = "0" if code.startswith("3") else "1"   # 0=深市, 1=沪市
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get"
           "?secid={m}.{code}&fields1=f1,f2,f3,f4,f5,f6"
           "&fields2=f51,f52,f53,f54,f55,f56,f57,f58"
           "&klt=101&fqt=0&beg={beg}&end={end}").format(
               m=market, code=code, beg=start, end=end)
    resp = http_get(url, timeout=60)
    payload = resp.json()
    data = payload.get("data") or {}
    klines = data.get("klines") or []
    if not klines:
        raise RuntimeError(f"东方财富 {code} K线为空: {str(payload)[:160]}")
    rows = []
    prev = None
    for kl in klines:
        parts = kl.split(",")
        d = pd.to_datetime(parts[0], errors="coerce")
        close = pd.to_numeric(parts[2], errors="coerce")
        if pd.isna(d) or pd.isna(close):
            continue
        chg = float((close / prev - 1) * 100) if prev else np.nan
        rows.append({"date": d, "close": close, "chg_pct": chg})
        prev = close
    return pd.DataFrame(rows).drop_duplicates("date").sort_values("date").reset_index(drop=True)


def _legulegu_session() -> "requests.Session":
    """构造乐咕乐股 API 会话: token=md5(today) + 首次访问拿 cookie/csrf。

    与 akshare.stock_index_pe_lg 完全同源, 但用标准库复现以免依赖 akshare
    内部结构(新版 akshare 的函数映射表未收录创业板指, 而底层 API 实际支持)。
    """
    sess = requests.Session()
    sess.trust_env = False  # 本机直连可达, 绕开被过滤的代理
    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/114.0.0.0 Safari/537.36")
    sess.headers.update({"User-Agent": ua})
    # 先取页面拿 acw_tc / JSESSIONID 等 cookie 与 X-CSRF-Token
    warm = sess.get(LEGULEGU_REF_URL, timeout=30)
    warm.raise_for_status()
    csrf = None
    # akshare 内部从响应头/页面提取 csrf; 常见为 Set-Cookie 里的 csrf 或 meta 标签
    import re
    m = re.search(r'name=["\']csrf-token["\']\s+content=["\']([^"\']+)', warm.text)
    if m:
        csrf = m.group(1)
    if not csrf:
        for c in sess.cookies:
            if "csrf" in c.name.lower():
                csrf = c.value
                break
    # 兼容 akshare: 它用 get_cookie_csrf 里的 X-CSRF-Token; 无则从 cookie 里取
    token = hashlib.md5(datetime.now().date().isoformat().encode()).hexdigest()
    sess.headers.update({"token": token})
    if csrf:
        sess.headers.update({"X-CSRF-Token": csrf})
    return sess


def fetch_index_sina(code: str, start: str, end: str) -> pd.DataFrame:
    """新浪财经日频K线: 收盘点位 (创业板指等深证系列, 白名单可直连)。

    返回 DataFrame(date, close, chg_pct); 无 PE。
    """
    # 000xxx / 6xxxxx 在上交所(sh), 399xxx 在深交所(sz)
    prefix = "sh" if code.startswith(("000", "6")) else "sz"
    url = ("https://money.finance.sina.com.cn/quotes_service/api/json_v2.php/"
           "CN_MarketData.getKLineData")
    sess = requests.Session()
    sess.trust_env = False
    resp = sess.get(url, params={"symbol": f"{prefix}{code}", "scale": 240,
                                 "ma": "no", "datalen": 3000},
                    headers={"User-Agent": "Mozilla/5.0",
                             "Referer": "https://finance.sina.com.cn"},
                    timeout=60)
    resp.raise_for_status()
    data = json.loads(resp.text)
    if not data:
        raise RuntimeError(f"新浪 {code} K线为空")
    df = pd.DataFrame(data)
    out = pd.DataFrame({
        "date": pd.to_datetime(df["day"], errors="coerce"),
        "close": pd.to_numeric(df["close"], errors="coerce"),
    }).dropna().drop_duplicates("date").sort_values("date").reset_index(drop=True)
    out["chg_pct"] = out["close"].pct_change() * 100
    start_d, end_d = pd.to_datetime(start), pd.to_datetime(end)
    out = out.query("date >= @start_d and date <= @end_d").reset_index(drop=True)
    if out.empty:
        raise RuntimeError(f"新浪 {code} 在 {start}~{end} 区间无数据")
    return out[["date", "close", "chg_pct"]]


def fetch_index_legulegu(code: str, start: str, end: str) -> pd.DataFrame:
    """乐咕乐股指数估值: 点位 + 整体法滚动PE(月频), 一次取全。

    返回与 fetch_index 同构的 DataFrame(date, close, pe, chg_pct)。
    字段 addTtmPe 为整体法(加权)滚动市盈率, 口径与中证 peg 一致。
    """
    index_code = LEGULEGU_INDEX_MAP.get(code)
    if index_code is None:
        raise RuntimeError(f"乐咕乐股不支持指数 {code}")
    sess = _legulegu_session()
    resp = sess.get(LEGULEGU_PE_URL,
                    params={"token": hashlib.md5(
                        datetime.now().date().isoformat().encode()).hexdigest(),
                            "indexCode": index_code},
                    timeout=60)
    resp.raise_for_status()
    payload = resp.json()
    data = payload.get("data") or []
    if not data:
        raise RuntimeError(f"乐咕乐股 {code} 返回空: {str(payload)[:160]}")

    start_d, end_d = pd.to_datetime(start), pd.to_datetime(end)
    df = pd.DataFrame(data)
    # 优先用整体法滚动PE(addTtmPe), 缺失时退回 ttmPe
    pe_col = "addTtmPe" if "addTtmPe" in df.columns else "ttmPe"
    out = pd.DataFrame({
        "date": pd.to_datetime(df["date"], errors="coerce"),
        "close": pd.to_numeric(df["close"], errors="coerce"),
        "pe": pd.to_numeric(df[pe_col], errors="coerce"),
    })
    out = out.dropna(subset=["date", "close", "pe"])
    out = out[out["pe"] > 0]
    out["chg_pct"] = out["close"].pct_change() * 100
    out = (out.query("date >= @start_d and date <= @end_d")
              .drop_duplicates("date").sort_values("date").reset_index(drop=True))
    if out.empty:
        raise RuntimeError(f"乐咕乐股 {code} 在 {start}~{end} 区间无数据")
    return out[["date", "close", "pe", "chg_pct"]]


def _load_pe_cache(conn=None) -> pd.DataFrame:
    """读取创业板指 PE(TTM) 缓存（统一库 pe_chinext_cache 表）-> DataFrame(date, pe)。"""
    own = conn is None
    conn = conn or store.connect()
    try:
        df = store.load_pe_cache(conn)
    except Exception:
        return pd.DataFrame(columns=["date", "pe"])
    finally:
        if own:
            conn.close()
    df["pe"] = pd.to_numeric(df["pe"], errors="coerce")
    return df.dropna().sort_values("date")


def _save_pe_cache(df: pd.DataFrame, conn=None) -> None:
    """把取到的 PE(TTM) 合并进库表 (INSERT OR REPLACE 幂等, 保留历史)。"""
    if df is None or df.empty:
        return
    own = conn is None
    conn = conn or store.connect()
    try:
        old = _load_pe_cache(conn)
        merged = pd.concat([old, df[["date", "pe"]]], ignore_index=True)
        merged = (merged.dropna().drop_duplicates("date", keep="last")
                        .sort_values("date").reset_index(drop=True))
        store.save_pe_cache(conn, merged)
    finally:
        if own:
            conn.close()


def fetch_pe_chinext(start: str, end: str) -> pd.DataFrame:
    """创业板指 PE(TTM) 历史, 多级回退 -> DataFrame(date, pe)。

    优先级:
      1) akshare index_value_hist_funddb("创业板指", "市盈率")  <- 主源
      2) akshare index_value_hist_em / 其它可用估值接口         <- 备源
      3) 库表 pe_chinext_cache (原 pe_chinext_cache.csv)          <- 兜底
    取到即写缓存; 全失败则抛错提示手动补数。
    """
    start_d, end_d = pd.to_datetime(start), pd.to_datetime(end)

    # --- 源1: akshare 估值接口 (不同版本函数名不同, 逐个尝试) ---
    # index_value_hist_funddb 覆盖「创业板指」; 老版本可能在 stock_zh_index_value_csindex 等
    ak_candidates = [
        ("index_value_hist_funddb", {"symbol": "创业板指", "indicator": "市盈率"}),
        ("index_value_hist_funddb", {"symbol": "创业板指", "indicator": "PE"}),
    ]
    try:
        import akshare as ak  # akshare 是本脚本既有依赖 (im1000_panel.py 使用)
    except Exception:  # noqa: BLE001
        ak = None
    for fn_name, kwargs in ak_candidates:
        try:
            fn = getattr(ak, fn_name, None) if ak is not None else None
            if fn is None:
                continue
            raw = fn(**kwargs)
            df = pd.DataFrame(raw)
            if df.empty:
                continue
            col = next((c for c in df.columns if "市盈率" in str(c) or str(c).upper() == "PE"), None)
            if col is None:
                continue
            out = pd.DataFrame({
                "date": pd.to_datetime(df.iloc[:, 0], errors="coerce"),
                "pe": pd.to_numeric(df[col], errors="coerce"),
            }).dropna()
            out = out[out["pe"] > 0]
            out = out[(out["date"] >= start_d) & (out["date"] <= end_d)]
            if not out.empty:
                _save_pe_cache(out)
                log(f"  创业板PE: akshare.{fn_name} 取到 {len(out)} 行")
                return out
        except Exception as exc:  # noqa: BLE001
            log(f"  创业板PE: akshare.{fn_name} 不可用 ({type(exc).__name__}: {str(exc)[:70]})")

    # --- 源2: 本地缓存 ---
    cached = _load_pe_cache()
    if not cached.empty:
        start_d = pd.to_datetime(start)
        end_d = pd.to_datetime(end)
        hit = cached[(cached["date"] >= start_d) & (cached["date"] <= end_d)]
        if not hit.empty:
            log(f"  创业板PE: 使用本地缓存 {len(hit)} 行 (最新 {hit['date'].max():%Y-%m-%d})")
            return hit
        log(f"  创业板PE: 本地缓存仅到 {cached['date'].max():%Y-%m-%d}, 不覆盖请求区间")

    raise RuntimeError(
        "创业板指 PE(TTM) 取数失败: funddb 源不可用且无本地缓存。\n"
        "  请手动向统一库 pe_chinext_cache 表导入 (date,pe; 日期 YYYY-MM-DD, PE 为 TTM 倍数),\n"
        "  例如从 wind/choice/东财终端导出创业板指(399006)的历史市盈率后, 再运行本脚本。"
    )


def _merge_daily_px_monthly_pe(px: pd.DataFrame, pe: pd.DataFrame,
                               max_age_days: int = 45) -> pd.DataFrame:
    """日频点位 + 低频(月频)PE 按日期 backward 对齐, 剔除过时 PE。"""
    pe = pe.dropna(subset=["date", "pe"])
    pe = pe[pe["pe"] > 0].sort_values("date")
    df = pd.merge_asof(px.sort_values("date"), pe, on="date",
                       direction="backward").reset_index(drop=True)
    pe_dates = pe["date"].to_numpy()
    idxs = np.searchsorted(pe_dates, df["date"].to_numpy(), side="right") - 1
    last_pe = pd.Series(
        pd.to_datetime([pe_dates[i] if i >= 0 else None for i in idxs]),
        index=df.index,
    )
    df["pe_age"] = (df["date"] - last_pe).dt.days
    df = df[(df["pe"].notna()) & (df["pe_age"] <= max_age_days)]
    return df[["date", "close", "pe", "chg_pct"]].reset_index(drop=True)


def fetch_index_chinext(code: str, start: str, end: str) -> pd.DataFrame:
    """创业板指取数, 输出与 fetch_index 同构(date, close, pe, chg_pct)。

    点位用新浪日频K线(白名单可直连), PE 用乐咕乐股月频整体法滚动PE(addTtmPe),
    按日期 backward 对齐 —— 这样点位/涨跌幅是日频, 与其他指数图口径一致。
    中证官网对 399006 返回空, 东财 K 线被本机网络过滤, 故采用此组合。
    """
    # --- 点位: 新浪日频K线 ---
    try:
        px = fetch_index_sina(code, start, end)
        log(f"  创业板指: 新浪日频点位 {len(px)} 行 (最新 {px['date'].iloc[-1]:%Y-%m-%d})")
    except Exception as exc:  # noqa: BLE001
        log(f"  创业板指: 新浪点位不可用 ({type(exc).__name__}: {str(exc)[:80]}), 改用东财")
        px = fetch_index_eastmoney(code, start, end)

    # --- PE: 乐咕乐股月频(主) -> 多级回退(备) ---
    pe = None
    try:
        lg = fetch_index_legulegu(code, start, end)
        pe = lg[["date", "pe"]]
        log(f"  创业板指: 乐咕乐PE(TTM) {len(pe)} 行 (最新 {lg['date'].iloc[-1]:%Y-%m-%d})")
    except Exception as exc:  # noqa: BLE001
        log(f"  创业板指: 乐咕乐PE不可用 ({type(exc).__name__}: {str(exc)[:80]}), 尝试备源")
        pe = fetch_pe_chinext(start, end)

    df = _merge_daily_px_monthly_pe(px, pe)
    if df.empty:
        raise RuntimeError("创业板指: 点位与PE对齐后无有效样本")
    return df


def fetch_bond_year(year: int) -> pd.DataFrame:
    """中国债券信息网: 某一年「中债国债收益率曲线」10 年期到期收益率。"""
    params = {
        "startDate": f"{year}-01-01", "endDate": f"{year}-12-31",
        "gjqx": "0", "qxId": "ycqx", "locale": "cn_ZH",
    }
    resp = http_get(CHINABOND_URL, params=params, timeout=60)
    text = resp.text.replace("&nbsp", "")
    tables = pd.read_html(StringIO(text), header=None)
    # 页面首表是查询表单(也含"曲线名称"), 数据表行数远多于表单, 取最大的一张
    candidates = []
    for t in tables:
        flat = t.astype(str).apply(lambda col: col.str.contains("曲线名称", na=False).any()).any()
        if flat and len(t) > 5:
            candidates.append(t)
    if not candidates:
        raise RuntimeError(f"{year} 年中债页面未找到收益率表")
    tab = max(candidates, key=len)
    hdr = tab.index[tab[0].astype(str).str.strip() == "曲线名称"]
    if len(hdr) == 0:
        raise RuntimeError(f"{year} 年中债表头解析失败")
    tab = tab.loc[hdr[0]:].copy()
    tab.columns = [str(c).strip() for c in tab.iloc[0]]
    tab = tab.iloc[1:]
    tab = tab[tab["曲线名称"].astype(str).str.strip() == "中债国债收益率曲线"]
    date_col = next((c for c in tab.columns if "日期" in str(c)), None)
    yield_col = next((c for c in tab.columns if str(c).strip() in ("10年", "10年期")), None)
    if date_col is None or yield_col is None:
        raise RuntimeError(f"{year} 年中债表缺少日期/10年列: {list(tab.columns)}")
    out = pd.DataFrame({
        "date": pd.to_datetime(tab[date_col], errors="coerce"),
        "bond10": pd.to_numeric(tab[yield_col], errors="coerce"),
    })
    return out.dropna().drop_duplicates("date").sort_values("date")


def load_bond_cache(conn=None) -> pd.DataFrame:
    own = conn is None
    conn = conn or store.connect()
    try:
        df = store.load_bond(conn)
    finally:
        if own:
            conn.close()
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df["bond10"] = pd.to_numeric(df["bond10"], errors="coerce")
    return df.dropna().sort_values("date")


def update_bond_cache(first_run: bool) -> pd.DataFrame:
    conn = store.connect()
    try:
        cache = load_bond_cache(conn)
        this_year = datetime.now().year
        start_year = int(START_DATE[:4]) if first_run or cache.empty else max(
            int(START_DATE[:4]), int(cache["date"].max().year) - 1)
        years = list(range(start_year, this_year + 1))
        frames = []
        for y in years:
            try:
                part = fetch_bond_year(y)
                frames.append(part)
                log(f"  中债 10Y {y}: {len(part)} 行")
            except Exception as exc:  # noqa: BLE001
                log(f"  中债 10Y {y} 抓取失败: {exc}; 使用本地缓存")
        if frames:
            cache = pd.concat([cache] + frames, ignore_index=True)
            cache = (cache.drop_duplicates("date", keep="last")
                           .sort_values("date").reset_index(drop=True))
            n = store.save_bond(conn, cache)
            log(f"  国债收益率入库 bond_10y: {n} 行")
        return cache
    finally:
        conn.close()


# ============================================================ 计算
def build_panel(code: str, idx: pd.DataFrame, bond: pd.DataFrame,
                ey_scale: float = 1.0) -> pd.DataFrame:
    """按交易日对齐指数与国债收益率，计算风险溢价。国债用前向填充。"""
    df = pd.merge_asof(
        idx.sort_values("date"), bond.sort_values("date"),
        on="date", direction="backward",
    )
    df = df.dropna(subset=["bond10", "pe"]).copy()
    df["ey"] = 100.0 / df["pe"] * ey_scale
    df["rp"] = df["ey"] - df["bond10"]
    return df.reset_index(drop=True)


def risk_stats(s: pd.Series) -> dict:
    s = pd.Series(s).dropna()
    if len(s) < 30:
        raise ValueError("有效样本不足 30 个, 无法计算分位统计")
    current = float(s.iloc[-1])
    q = s.quantile([Q_DANGER, Q_MEDIAN, Q_OPPORTUNITY])
    mean, std = float(s.mean()), float(s.std(ddof=1))
    return {
        "current": current,
        "pct": float((s <= current).mean() * 100.0),
        "danger": float(q[Q_DANGER]),
        "median": float(q[Q_MEDIAN]),
        "opportunity": float(q[Q_OPPORTUNITY]),
        "maximum": float(s.max()),
        "mean": mean,
        "minimum": float(s.min()),
        "std_up": mean + std,
        "std_dn": mean - std,
        "z": (current - mean) / std if std > 0 else float("nan"),
        "std": std,
        "n": len(s),
    }


# ============================================================ 画图
def setup_chinese_font() -> None:
    import matplotlib.pyplot as plt

    plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei",
                                       "Arial Unicode MS", "DejaVu Sans"]
    plt.rcParams["axes.unicode_minus"] = False
    plt.rcParams["figure.facecolor"] = "white"
    plt.rcParams["axes.facecolor"] = "white"


def info_text(ax, x: float, y: float, text: str, **kwargs):
    """左侧信息面板文字：统一使用 axes 归一化坐标。"""
    kwargs.setdefault("transform", ax.transAxes)
    return ax.text(x, y, text, **kwargs)


def plot_risk_premium(code: str, df: pd.DataFrame) -> Path:
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch
    from matplotlib.ticker import FuncFormatter

    setup_chinese_font()
    st = risk_stats(df["rp"])
    s = df.dropna(subset=["rp"]).copy()
    x = s["date"]
    y = s["rp"].to_numpy()
    meta = INDICES[code]
    last = s.iloc[-1]
    chg = float(last["chg_pct"]) if pd.notna(last.get("chg_pct")) else float(
        (last["close"] / s.iloc[-2]["close"] - 1) * 100)

    fig = plt.figure(figsize=(14.2, 5.9), dpi=130)
    gs = fig.add_gridspec(1, 2, width_ratios=[1.8, 8.4],
                          left=0.045, right=0.975, top=0.90,
                          bottom=0.165, wspace=0.04)
    ax_info = fig.add_subplot(gs[0, 0])
    ax_info.axis("off")
    ax = fig.add_subplot(gs[0, 1])
    ax2 = ax.twinx()

    # ---- 顶部标题栏
    up_color = "#c62828" if chg >= 0 else "#2e7d32"
    fig.text(0.045, 0.958, f"{meta['name']}  {meta['suffix']}",
             fontsize=13.5, fontweight="bold", color="#222")
    fig.text(0.205, 0.960, f"{last['close']:,.2f}", fontsize=13,
             fontweight="bold", color="#333")
    fig.text(0.283, 0.960, f"{chg:+.2f}%", fontsize=12.5,
             fontweight="bold", color=up_color)
    fig.text(0.355, 0.960, "历史PE/PB", fontsize=11.5, color="#444")

    # ---- 左侧统计面板
    info_text(ax_info,0, 1.00, "风险溢价(%)", fontsize=11, fontweight="bold",
                 color="#176b7a", va="top",
                 bbox=dict(boxstyle="round,pad=0.28", fc="#e7f5f7", ec="#7fb8c4"))
    info_text(ax_info,0, 0.935, "计算式:", fontsize=9.5, color="#444", va="top")
    info_text(ax_info,0, 0.893, "1/市盈率(%) - 中国10年国债收益率",
                 fontsize=8.3, color="#4b5563", va="top")

    row_y = 0.835
    gap = 0.055
    panel1 = [
        ("当前值", f"{st['current']:.2f}"),
        ("1/市盈率(%)", f"{last['ey']:.2f}"),
        ("中国10年国债收益率", f"{last['bond10']:.2f}"),
        ("分位点", f"{st['pct']:.1f}%"),
        ("危险值", f"{st['danger']:.2f}"),
        ("中位数", f"{st['median']:.2f}"),
        ("机会值", f"{st['opportunity']:.2f}"),
        ("指数点位", f"{last['close']:,.2f}"),
    ]
    for label, value in panel1:
        info_text(ax_info,0, row_y, label, fontsize=8.8, color="#374151", va="top")
        info_text(ax_info,1.0, row_y, value, fontsize=8.8, color="#111827",
                     va="top", ha="right", fontweight="bold")
        row_y -= gap
    ax_info.plot([0, 1], [row_y + 0.012, row_y + 0.012],
                 color="#d7dbe0", lw=0.8, transform=ax_info.transAxes)
    row_y -= 0.035
    panel2 = [
        ("最大值", f"{st['maximum']:.2f}"),
        ("平均值", f"{st['mean']:.2f}"),
        ("最小值", f"{st['minimum']:.2f}"),
        ("标准差(+1)", f"{st['std_up']:.2f}"),
        ("标准差(-1)", f"{st['std_dn']:.2f}"),
        ("z 分数", f"{st['z']:.2f}"),
    ]
    for label, value in panel2:
        info_text(ax_info,0, row_y, label, fontsize=8.8, color="#374151", va="top")
        info_text(ax_info,1.0, row_y, value, fontsize=8.8, color="#111827",
                     va="top", ha="right", fontweight="bold")
        row_y -= gap

    # ---- 主图: 风险溢价面积 + 三条分位线
    lo = min(float(np.nanmin(y)), st["danger"], st["std_dn"]) - 0.30
    hi = max(float(np.nanmax(y)), st["opportunity"], st["std_up"]) + 0.30
    if hi - lo < 1.0:
        lo, hi = lo - 0.5, hi + 0.5
    ax.set_ylim(lo, hi)
    ax.fill_between(x, lo, y, color="#a9d8df", alpha=0.72, linewidth=0, zorder=1)
    ax.plot(x, y, color="#69b9c4", lw=0.7, alpha=0.7, zorder=2)
    for value, color in ((st["opportunity"], "#2fa173"),
                         (st["median"], "#6b7280"),
                         (st["danger"], "#d04545")):
        ax.axhline(value, color=color, ls="--", lw=1.15, alpha=0.9, zorder=3)
    ax.set_ylabel("风险溢价(%)", fontsize=9.5, color="#333")
    ax.grid(axis="y", color="#9ca3af", alpha=0.16, lw=0.7)
    ax.tick_params(axis="y", labelsize=8.5, colors="#555")
    ax.tick_params(axis="x", labelsize=8.5, colors="#555")
    ax.xaxis.set_major_locator(mdates.YearLocator())
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%y-01-01"))
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)

    # ---- 右轴: 指数点位 (浅色细线)
    close = s["close"].astype(float)
    ax2.plot(x, close, color="#94a3b8", lw=0.9, alpha=0.55, zorder=0)
    cmin, cmax = float(close.min()), float(close.max())
    pad = max((cmax - cmin) * 0.06, 1.0)
    ax2.set_ylim(cmin - pad, cmax + pad)
    ax2.set_ylabel("指数点位", fontsize=9.5, color="#7b8794")
    ax2.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:,.0f}"))
    ax2.tick_params(axis="y", labelsize=8.5, colors="#7b8794")
    ax2.grid(False)
    ax2.spines["top"].set_visible(False)

    handles = [
        Patch(facecolor="#a9d8df", edgecolor="#a9d8df", label="风险溢价(%)"),
        Line2D([0], [0], color="#94a3b8", lw=1, label="指数点位"),
        Line2D([0], [0], marker="^", ls="", markerfacecolor="none",
               markeredgecolor="#8b929b", label="调仓标志"),
        Line2D([0], [0], marker="o", ls="", markerfacecolor="#b6bdc7",
               markeredgecolor="none", label="分位点"),
        Line2D([0], [0], color="#d04545", ls="--", lw=1.1, label="危险值"),
        Line2D([0], [0], color="#6b7280", ls="--", lw=1.1, label="中位数"),
        Line2D([0], [0], color="#2fa173", ls="--", lw=1.1, label="机会值"),
        Line2D([0], [0], color="#b9c0ca", ls="--", lw=1.0, label="平均值"),
        Line2D([0], [0], color="#b9c0ca", ls=":", lw=1.0, label="标准差(-1)"),
    ]
    fig.legend(handles=handles, loc="lower center", ncol=9,
               bbox_to_anchor=(0.5, 0.012), frameon=False, fontsize=8.2)

    path = BASE_DIR / f"plot_rp_{code}.png"
    fig.savefig(path)
    plt.close(fig)
    return path


# ============================================================ 主流程
def main() -> None:
    ap = argparse.ArgumentParser(description="六大宽基指数风险溢价图 (中证1000/沪深300/中证500/科创50/创业板指)")
    ap.add_argument("--all", action="store_true", help="全量抓数 (默认)")
    ap.add_argument("--update", action="store_true", help="增量更新 (国债只刷近两年)")
    ap.add_argument("--plot", action="store_true", help="只用本地 CSV 重画图")
    ap.add_argument("--start", default=START_DATE, help="起始日 YYYYMMDD")
    ap.add_argument("--end", default=datetime.now().strftime("%Y%m%d"), help="结束日")
    ap.add_argument("--wind-scale", action="store_true",
                    help="用截图校准的盈利收益率系数, 使当前值与截图接近")
    args = ap.parse_args()
    if not (args.all or args.update or args.plot):
        args.all = True

    bond = load_bond_cache()
    if args.all or args.update:
        log("更新中债10年期国债收益率缓存 ...")
        bond = update_bond_cache(first_run=bool(args.all) or bond.empty)
        if bond.empty:
            sys.exit("国债收益率缓存为空, 请检查网络。")

    store.init_db()
    db = store.connect()
    outputs = []
    for code, meta in INDICES.items():
        if args.plot:
            panel = store.load_rp(db, code)
            if panel.empty:
                log(f"  跳过 {meta['name']}: 库内无 rp_daily(code={code})")
                continue
        else:
            log(f"抓取 {meta['name']} ({code}) 指数估值 ...")
            idx = None
            try:
                if code in CSINDEX_CODES:
                    idx = fetch_index(code, args.start, args.end)
                else:
                    idx = fetch_index_chinext(code, args.start, args.end)
            except Exception as exc:  # noqa: BLE001
                log(f"  在线取数失败 ({type(exc).__name__}: {str(exc)[:120]})")
            if idx is None or idx.empty:
                # 网络不可达时用本地缓存兜底，保证仍能出图
                try:
                    idx = load_index_cache(code)
                    log(f"  改用本地缓存 {len(idx)} 行 "
                        f"(最新 {idx['date'].iloc[-1]:%Y-%m-%d})")
                except Exception as cache_exc:  # noqa: BLE001
                    log(f"  跳过 {meta['name']}: 在线取数失败且无本地缓存 "
                        f"({cache_exc})")
                    if code == "399006":
                        log("     提示: 创业板PE需手动导入统一库 pe_chinext_cache 表 "
                            "(date,pe；从Wind/Choice导出)")
                    elif code == "000688":
                        log("     提示: 科创50走中证官网, 网络恢复后重跑 --all 即可")
                    continue
            scale = WIND_EY_SCALE.get(code, 1.0) if args.wind_scale else 1.0
            panel = build_panel(code, idx, bond, scale)
            if panel.empty:
                log(f"  跳过 {meta['name']}: 与国债对齐后无有效样本")
                continue
            n = store.save_rp(db, code, panel)
            log(f"  入库 rp_daily({code}): {n} 行, 最新 {panel['date'].iloc[-1]:%Y-%m-%d}")
        if panel.empty:
            continue
        st = risk_stats(panel["rp"])
        log(f"  {meta['name']} 风险溢价 {st['current']:.2f}%  分位 {st['pct']:.1f}%  "
            f"危险/中位/机会 {st['danger']:.2f}/{st['median']:.2f}/{st['opportunity']:.2f}")
        outputs.append(plot_risk_premium(code, panel))
    db.close()
    if outputs:
        log("图片输出: " + ", ".join(p.name for p in outputs))
    log("完成。")


if __name__ == "__main__":
    main()
