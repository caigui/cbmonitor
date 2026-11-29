#!/usr/bin/env python
# -*- coding:utf-8 -*-
"""
Date: 2024/10/6 17:00
Desc: 集思录-T+0 QDII
集思录：https://www.jisilu.cn/data/qdii/#qdiie

🔴 2026-11-24 取数方式修正（原来只能拿到 20 条）
--------------------------------------------------
原实现三个函数都用 akshare 的 `make_request_with_retry_json`（GET），把 `rp` 放在
**query string**。实测集思录只认 **POST body** 里的 `rp`：

    · GET  + query rp=22/100/500  → 恒 20 条
      warn = "共有 55 条记录，游客仅显示前 20 条，请登录查看完整列表数据"
    · POST + body  rp=500（有效 cookie）→ 欧美指数 55 条 / 欧美商品 13 条 / 亚洲指数 226 条

这正是 `us_etf_premium_alert.py` 25 只美股 ETF 只命中 2 只、覆盖率 8% 的根因。
现改为：POST + body rp，并支持传入 cookie（`crawl_utils.get_jsl_cookie()`）。
无 cookie 时仍降级匿名取数（会拿到 20 条 + warn），不抛异常、不阻断调用方。
"""

import logging
import time

import pandas as pd
import requests

logger = logging.getLogger(__name__)

QDII_URL = "https://www.jisilu.cn/data/qdii/qdii_list/%s"
PAGE_SIZE = "500"          # 放进 POST body；集思录不认 query 里的 rp
TIMEOUT = 25
MAX_RETRIES = 3

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    "Origin": "https://www.jisilu.cn",
    "Referer": "https://www.jisilu.cn/data/qdii/",
}


def fetch_jsl_rows(url, cookie=None, page_size=PAGE_SIZE):
    """POST + body rp 取集思录列表接口，返回 rows 里的 cell dict 列表。

    cookie 有效时返回全量；无效/缺失时匿名返回前 20 条（`warn` 里会说明）。
    失败重试 MAX_RETRIES 次后抛异常，由调用方决定是否降级。
    """
    headers = dict(_HEADERS)
    if cookie:
        headers["Cookie"] = cookie
    session = requests.Session()
    session.trust_env = False          # 与 backend/realtime_service 一致，忽略系统代理
    session.headers.update(headers)

    last_err = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = session.post(
                url,
                params={"___jsl": "LST___t=%d" % int(time.time() * 1000)},
                data={"rp": str(page_size)},
                timeout=TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json() or {}
            rows = data.get("rows") or []
            if data.get("warn"):
                # 游客态封顶 20 条：告警但照常返回，让上层按覆盖度保护处理
                logger.warning("[jsl] %s 返回 %d 条（%s）", url, len(rows), data["warn"])
            return [item["cell"] for item in rows]
        except Exception as e:            # noqa: BLE001 - 统一按失败重试
            last_err = e
            if attempt < MAX_RETRIES:
                logger.warning("[jsl] %s 第 %d 次取数失败，重试：%s",
                               url, attempt, type(e).__name__)
    raise last_err


def _build_df(rows, rename_map, columns):
    """rows → DataFrame，重命名 + 裁剪列 + 常用数值列转 numeric（三板块共用）。"""
    df = pd.DataFrame(rows)
    if df.empty:
        return pd.DataFrame(columns=columns)
    df = df.rename(columns=rename_map)
    keep = [c for c in columns if c in df.columns]
    df = df[keep].copy()
    for col in ("净值日期", "估值日期"):
        if col in df.columns:
            df[col] = pd.to_datetime(df[col], errors="coerce").dt.date
    for col in ("现价", "成交", "场内份额", "场内新增", "T-2净值", "T-1估值",
                "托管费", "净值", "估值"):
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


_QDII_E_RENAME = {
    "fund_id": "代码",
    "fund_nm": "名称",
    "price": "现价",
    "increase_rt": "涨幅",
    "volume": "成交",
    "amount": "场内份额",
    "amount_incr": "场内新增",
    "fund_nav": "T-2净值",
    "nav_dt": "净值日期",
    "estimate_value": "T-1估值",
    "last_est_dt": "估值日期",
    "nav_discount_rt": "T-1溢价率",
    "index_nm": "相关标的",
    "ref_increase_rt": "T-1指数涨幅",
    "apply_fee": "申购费",
    "redeem_fee": "赎回费",
    "mt_fee": "托管费",
    "issuer_nm": "基金公司",
    "apply_status": "申购状态",
}

_QDII_E_COLUMNS = [
    "代码", "名称", "现价", "涨幅", "成交", "场内份额", "场内新增",
    "T-2净值", "净值日期", "T-1估值", "估值日期", "T-1溢价率",
    "相关标的", "T-1指数涨幅", "申购费", "赎回费", "托管费", "基金公司", "申购状态",
]


def qdii_e_index_jsl(cookie: str = None) -> pd.DataFrame:
    """
    集思录-T+0 QDII-欧美市场-欧美指数
    https://www.jisilu.cn/data/qdii/#qdiia
    :param cookie: 集思录登录 cookie，传 None 则匿名取数（封顶 20 条）
    :return: 欧美指数
    :rtype: pandas.DataFrame
    """
    rows = fetch_jsl_rows(QDII_URL % "E", cookie)
    return _build_df(rows, _QDII_E_RENAME, _QDII_E_COLUMNS)


def qdii_e_comm_jsl(cookie: str = None) -> pd.DataFrame:
    """
    集思录-T+0 QDII-欧美市场-商品
    https://www.jisilu.cn/data/qdii/#qdiia
    :param cookie: 集思录登录 cookie，传 None 则匿名取数（封顶 20 条）
    :return: 欧美商品
    :rtype: pandas.DataFrame
    """
    rows = fetch_jsl_rows(QDII_URL % "C", cookie)
    return _build_df(rows, _QDII_E_RENAME, _QDII_E_COLUMNS)


_QDII_A_RENAME = {
    "fund_id": "代码",
    "fund_nm": "名称",
    "price": "现价",
    "increase_rt": "涨幅",
    "volume": "成交",
    "amount": "场内份额",
    "amount_incr": "场内新增",
    "fund_nav": "净值",
    "nav_dt": "净值日期",
    "estimate_value": "估值",
    "nav_discount_rt": "溢价率",
    "index_nm": "相关标的",
    "ref_increase_rt": "指数涨幅",
    "apply_fee": "申购费",
    "redeem_fee": "赎回费",
    "mt_fee": "托管费",
    "issuer_nm": "基金公司",
    "apply_status": "申购状态",
}

_QDII_A_COLUMNS = [
    "代码", "名称", "现价", "涨幅", "成交", "场内份额", "场内新增",
    "净值", "净值日期", "估值", "溢价率",
    "相关标的", "指数涨幅", "申购费", "赎回费", "托管费", "基金公司", "申购状态",
]


def qdii_a_index_jsl(cookie: str = None) -> pd.DataFrame:
    """
    集思录-T+0 QDII-亚洲市场-亚洲指数
    https://www.jisilu.cn/data/qdii/#qdiia
    :param cookie: 集思录登录 cookie，传 None 则匿名取数（封顶 20 条）
    :return: 亚洲指数
    :rtype: pandas.DataFrame
    """
    rows = fetch_jsl_rows(QDII_URL % "A", cookie)
    return _build_df(rows, _QDII_A_RENAME, _QDII_A_COLUMNS)


if __name__ == "__main__":
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from crawl.crawl_utils import get_jsl_cookie

    ck = get_jsl_cookie()
    print("cookie:", "有" if ck else "无（匿名，封顶 20 条）")
    for name, fn in (("欧美指数", qdii_e_index_jsl),
                     ("欧美商品", qdii_e_comm_jsl),
                     ("亚洲指数", qdii_a_index_jsl)):
        df = fn(ck)
        print("=" * 40)
        print("%s：%d 条" % (name, len(df)))
        print(df.head(3).to_string())