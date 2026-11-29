# -*- coding: utf-8 -*-
"""
A 股「牛市/市场热度」关键指标采集器
=====================================

一次采集全 A 行情后，本地算出估值、情绪、资金、杠杆四类指标并打印成表。

数据来源（全部通过 akshare，不依赖付费 API）
--------------------------------------------
| 指标组 | 接口 | 说明 |
|---|---|---|
| 全A PB/PE/成交额/换手率/总市值 | `stock_zh_a_spot_em` | 东财一览表，一次拿全市场 |
| 融资余额/融资买入额 | `stock_margin_account_info` | 沪深两融汇总，单位亿元 |
| 大盘拥挤度 | `stock_a_congestion_lg` | 乐咕，>50% 视为过热 |
| 10年期国债收益率 | `bond_china_yield` | 中债国债收益率曲线 |
| VIX 恐慌指数 | `index_us_stock_sina` | 新浪美股指数 |

2026-11-24 修复
---------------
1. **日换手率口径错**：原来算 `valid_pe["换手率"].mean()`，只统计了 PE>0 的股票
   （亏损股全被排除），换成 `valid_turnover`。
2. **巴菲特指标的 GDP 常量少两个零**：原值 `1416500000000`（1.4165 万亿元）比真实
   GDP（141.65 万亿元 = 1.4165e14 元）小 100 倍。之所以过去显示的数字「看起来对」，
   是因为少 100 倍后结果被放大 100 倍，正好从「小数比例」变成「百分数」，
   两个错误互相抵消。一旦总市值单位或 GDP 口径变动就会立刻失真。
   现改为 GDP=1.4165e14 元并显式 ×100，结果与原来一致但逻辑正确。
3. **MA20 反转判断门槛差 1**：`rolling(20)` 要到第 22 根 K 线才能让 `iloc[-3]` 有值，
   原判据 `len < 21` 会让 21 根时取到 NaN，而 `NaN > x` 恒为 False，
   于是静默返回「无明显反转」而非「数据不足」。门槛改 22 并显式校验 NaN。
4. **`all_stocks_data is None` 永不成立**：异常分支赋值的是 `[]` 而非 `None`，
   改为 `.empty` 判定。
5. **两融接口被调 3 次**：原来在 `calculate_margin_financing_indicators()` 和主流程里
   各调一次，实测单次约 3~7 秒，一天白等十几秒。现统一取一次后传递。
6. **拥挤度取到 NaN 且单位没换**：`stock_a_congestion_lg()` 末两行 `congestion` 为 NaN，
   原 `iloc[-1]` 直接返回 NaN；且该字段是 0~1 小数（实测 min 0.2183 / max 0.5728），
   而标签写的是「>50 过热」，不 ×100 会显示成 0.47% 这种无意义数字。
   现改为 dropna 取末值并 ×100。
7. **`calculate_ma20_reversal(stock_data)` 参数名存实亡**：函数内部根本不用传入的
   全市场行情表，而是单独拉茅台历史 K 线，参数改成 `code` 并显式化。
8. 新增**格雷厄姆市场估值指标**（盈利收益率 ÷ 10 年期国债收益率），
   合并原 `bull/test.py` 的唯一独有功能；`test.py` 已删除（它的 PE 列名写成 `pe`、
   且 `bond_cn_yield` 在新版 akshare 已移除，三个函数全废）。
9. **融资占比只改了展示**：原 `round(融资买入额/成交额, 2)` 两个操作数同为亿元，
   比值本身正确，只是没 ×100 也没带 %，显示成 0.07 易被误读为 0.07 个百分点。
   现显式 ×100 并在指标名里标注 %。**这不是单位 bug，只是可读性问题。**
"""

from __future__ import print_function

import datetime

import akshare as ak
import pandas as pd

# --- 配置 ---
# 核心股票代码（用于比价）
MAOTAI_CODE = "600519"
SECOND_CODE = "688256"

# rolling 窗口
MA20_WINDOW = 20
# rolling(20) 从第 20 根开始有值，要让 iloc[-1]/-2/-3 都不为 NaN，至少需要 22 根
MA20_MIN_ROWS = MA20_WINDOW + 2

# 巴菲特指标用的 GDP（元）。2025 年预估 = 2024 年 134.9 万亿 × 1.05 ≈ 141.65 万亿元
GDP_FIXED_VALUE = 141650000000000.0


# ---------------------------------------------------------------------------
# 行情与两融
# ---------------------------------------------------------------------------
def get_all_a_stock_basic_info():
    """获取全A股实时行情（含 PE/PB/换手率/成交额/总市值）。失败返回空表。"""
    try:
        df = ak.stock_zh_a_spot_em()
    except Exception as e:
        print("获取全A行情失败：%s: %s" % (type(e).__name__, str(e)[:140]))
        return pd.DataFrame()
    if df is None or df.empty:
        print("未能获取到任何股票的交易数据。请检查网络连接。")
        return pd.DataFrame()
    return df


def get_margin_data():
    """两融汇总（单位：亿元）。只取一次，供多个指标复用。返回 (df, 错误信息)。"""
    try:
        df = ak.stock_margin_account_info()
        if df is None or df.empty:
            return None, "两融数据为空"
        return df, ""
    except Exception as e:
        return None, "%s: %s" % (type(e).__name__, str(e)[:140])


# ---------------------------------------------------------------------------
# 个股/指数类指标
# ---------------------------------------------------------------------------
def get_second_highest_stock_ratio(stock_data, maotai_code=MAOTAI_CODE,
                                   second_code=SECOND_CODE):
    """第二高价股（默认寒武纪）与茅台的价格比。"""
    if stock_data is None or stock_data.empty:
        return None
    if "代码" not in stock_data.columns or "最新价" not in stock_data.columns:
        return None
    try:
        maotai = stock_data.loc[stock_data["代码"] == maotai_code, "最新价"]
        second = stock_data.loc[stock_data["代码"] == second_code, "最新价"]
        if maotai.empty or second.empty:
            return None
        maotai_price = float(maotai.iloc[0])
        second_price = float(second.iloc[0])
        if maotai_price <= 0:
            return None
        return round(second_price / maotai_price, 2)
    except Exception as e:
        print("计算比价出错：%s" % e)
        return None


def calculate_ma20_reversal(code=MAOTAI_CODE):
    """判断 MA20 是否刚出现拐点。

    返回：反转向上 / 反转向下 / 无明显反转 / 数据不足 / 计算失败。
    ⚠️ 原实现参数是 `stock_data` 却从不使用（内部另拉历史 K 线），
    现改为 `code`，语义与实际行为一致。
    """
    try:
        hist = ak.stock_zh_a_hist(symbol=code, period="daily", adjust="qfq")
        if hist is None or len(hist) < MA20_MIN_ROWS:
            # 原判据是 < 21，21 根时 iloc[-3] 为 NaN，会让下面的比较全部静默变 False
            return "数据不足"
        ma20 = pd.to_numeric(hist["收盘"], errors="coerce").rolling(
            window=MA20_WINDOW).mean()
        latest, prev, prev2 = ma20.iloc[-1], ma20.iloc[-2], ma20.iloc[-3]
        if pd.isna(latest) or pd.isna(prev) or pd.isna(prev2):
            return "数据不足"
        if latest > prev and prev < prev2:
            return "反转向上"
        if latest < prev and prev > prev2:
            return "反转向下"
        return "无明显反转"
    except Exception as e:
        print("计算MA20反转时出错：%s" % e)
        return "计算失败"


def get_panic_index():
    """VIX 恐慌指数。接口偶尔返回空，失败返回 None。"""
    try:
        vix = ak.index_us_stock_sina(symbol="inx")
        if vix is None or vix.empty or "close" not in vix.columns:
            return None
        series = pd.to_numeric(vix["close"], errors="coerce").dropna()
        if series.empty:
            return None
        return round(float(series.iloc[-1]), 2)
    except Exception as e:
        print("获取恐慌指数时出错：%s: %s" % (type(e).__name__, str(e)[:100]))
        return None


# ---------------------------------------------------------------------------
# 估值类指标
# ---------------------------------------------------------------------------
def get_ten_year_treasury_yield():
    """中债国债收益率曲线 10 年期，返回百分数数值（1.5853 表示 1.5853%）。

    原 `bull/test.py` 用的 `ak.bond_cn_yield` 在 akshare 1.20.22 已移除
    （AttributeError），改用 `bond_china_yield`：返回长表，需按曲线名过滤，
    并注意「10年」列在部分非国债曲线上是 NaN。
    """
    end = datetime.date.today()
    start = end - datetime.timedelta(days=30)
    try:
        df = ak.bond_china_yield(start_date=start.strftime("%Y%m%d"),
                                 end_date=end.strftime("%Y%m%d"))
    except Exception as e:
        print("获取国债收益率失败：%s: %s" % (type(e).__name__, str(e)[:120]))
        return None
    if df is None or df.empty or "10年" not in df.columns:
        return None
    gov = df
    if "曲线名称" in df.columns:
        only_gov = df[df["曲线名称"].astype(str).str.contains("国债收益率曲线", na=False)]
        if not only_gov.empty:
            gov = only_gov
    series = pd.to_numeric(gov["10年"], errors="coerce").dropna()
    if series.empty:
        return None
    return float(series.iloc[-1])


def calculate_graham_indicator(avg_pe, treasury_yield_10y_pct):
    """格雷厄姆市场估值指标 = 全A盈利收益率 ÷ 10年期国债收益率。

    盈利收益率 = 1 / PE（小数，如 PE=20 → 0.05）
    国债收益率传入的是百分数（1.5853），需 /100 转小数（0.015853）。
    返回倍数：>1 表示股市盈利收益率高于国债，估值相对便宜。
    """
    if not avg_pe or avg_pe <= 0 or not treasury_yield_10y_pct or treasury_yield_10y_pct <= 0:
        return None
    earning_yield = 1.0 / avg_pe
    treasury_yield = treasury_yield_10y_pct / 100.0
    return round(earning_yield / treasury_yield, 2)


# ---------------------------------------------------------------------------
# 主聚合
# ---------------------------------------------------------------------------
def _empty_result(reason="未获取到全A行情"):
    """行情缺失时的占位结果，保证下游拿到的字段集恒定。"""
    return {
        "全A PB (平均)": None,
        "全A PE (平均)": None,
        "总成交额 (加总, 亿)": None,
        "日换手率 (平均, %)": None,
        "巴菲特指标（%）": None,
        "格雷厄姆指数": None,
        "10年期国债收益率（%）": None,
        "融资余额（亿）": None,
        "融资余额增长额（亿）": None,
        "融资买入占总成交额（%）": None,
        "大盘拥挤度（%，>50过热）": None,
        "MA20是否反转": None,
        "第二高价股与茅台比价": None,
        "恐慌指数 (VIX)": None,
        "备注": reason,
    }


def calculate_market_wide_indicators(all_stocks_df):
    """根据全A行情计算全部指标。任一子项失败只留空，不阻断其他项。"""
    # 原写法 `if all_stocks_data is None` 永不成立（异常分支赋的是 []），改用 empty
    if all_stocks_df is None or all_stocks_df.empty:
        return _empty_result()

    result = _empty_result("")

    # ---- 1. 全A PB 均值（剔除 0/负/空）----
    if "市净率" in all_stocks_df.columns:
        pb = pd.to_numeric(all_stocks_df["市净率"], errors="coerce")
        valid_pb = pb[pb > 0]
        if not valid_pb.empty:
            result["全A PB (平均)"] = round(float(valid_pb.mean()), 2)

    # ---- 2. 全A PE 均值（剔除 0/负/空，亏损股不计入）----
    if "市盈率-动态" in all_stocks_df.columns:
        pe_series = pd.to_numeric(all_stocks_df["市盈率-动态"], errors="coerce")
        valid_pe = pe_series[pe_series > 0]
        if not valid_pe.empty:
            result["全A PE (平均)"] = round(float(valid_pe.mean()), 2)

    # ---- 3. 总成交额（元 → 亿元）----
    total_turnover_amount = None
    if "成交额" in all_stocks_df.columns:
        amount = pd.to_numeric(all_stocks_df["成交额"], errors="coerce")
        if amount.notna().any():
            total_turnover_amount = amount.sum() / 1e8      # 元 → 亿元
            result["总成交额 (加总, 亿)"] = int(total_turnover_amount)

    # ---- 4. 日换手率均值 ----
    # 🔴 原代码误用 valid_pe["换手率"]，只统计了 PE>0 的股票；改用 turnover 自身筛选
    if "换手率" in all_stocks_df.columns:
        turnover = pd.to_numeric(all_stocks_df["换手率"], errors="coerce")
        valid_turnover = turnover[turnover.notna()]
        if not valid_turnover.empty:
            result["日换手率 (平均, %)"] = round(float(valid_turnover.mean()), 2)

    # ---- 5. 巴菲特指标 = 总市值 / GDP ----
    # 🔴 GDP 常量原为 1416500000000（1.4165 万亿元），比真实 141.65 万亿小 100 倍。
    # 少 100 倍使结果被放大 100 倍，恰好把「小数比例」变成「百分数」，两个错误抵消，
    # 数字看起来是对的。现用正确 GDP 并显式 ×100，结果不变但不再依赖巧合。
    if "总市值" in all_stocks_df.columns:
        cap = pd.to_numeric(all_stocks_df["总市值"], errors="coerce")
        if cap.notna().any() and GDP_FIXED_VALUE > 0:
            result["巴菲特指标（%）"] = round(
                float(cap.sum()) / GDP_FIXED_VALUE * 100, 2)

    # ---- 6. 格雷厄姆指数（原 test.py 的唯一独有价值）----
    treasury = get_ten_year_treasury_yield()
    if treasury is not None:
        result["10年期国债收益率（%）"] = round(treasury, 4)
    result["格雷厄姆指数"] = calculate_graham_indicator(
        result["全A PE (平均)"], treasury)

    # ---- 7. 两融（只取一次，复用于余额/增长额/占比）----
    margin_df, margin_err = get_margin_data()
    if margin_df is not None and len(margin_df) >= 2:
        latest = margin_df.iloc[-1]
        prev = margin_df.iloc[-2]
        # stock_margin_account_info 的金额字段单位是「亿元」
        balance = float(latest["融资余额"])
        growth = balance - float(prev["融资余额"])
        result["融资余额（亿）"] = round(balance, 0)
        result["融资余额增长额（亿）"] = round(growth, 0)
        # 占比：融资买入额（亿）÷ 总成交额（亿），两者同为亿元，相除即比例
        if total_turnover_amount and total_turnover_amount > 0:
            buy = float(latest["融资买入额"])
            result["融资买入占总成交额（%）"] = round(
                buy / total_turnover_amount * 100, 2)

    # ---- 8. 大盘拥挤度（末行常为 NaN，取最后一个非空）----
    # ⚠️ congestion 是 0~1 的小数（实测 min 0.2183 / max 0.5728），
    # 标签写「>50 过热」就必须换算成百分数，否则会显示成 0.47% 这种无意义数字。
    try:
        cong = ak.stock_a_congestion_lg()
        if cong is not None and not cong.empty and "congestion" in cong.columns:
            series = pd.to_numeric(cong["congestion"], errors="coerce").dropna()
            if not series.empty:
                result["大盘拥挤度（%，>50过热）"] = round(
                    float(series.iloc[-1]) * 100, 2)
    except Exception as e:
        print("获取大盘拥挤度数据时出错：%s: %s" % (type(e).__name__, str(e)[:100]))

    # ---- 9. 个股类 ----
    result["MA20是否反转"] = calculate_ma20_reversal()
    result["第二高价股与茅台比价"] = get_second_highest_stock_ratio(all_stocks_df)
    result["恐慌指数 (VIX)"] = get_panic_index()

    if margin_err:
        result["备注"] = "两融取数失败：%s" % margin_err
    return result


# ---------------------------------------------------------------------------
# 主程序
# ---------------------------------------------------------------------------
def main():
    print("开始收集A股市场指标...")
    all_stocks_df = get_all_a_stock_basic_info()
    if all_stocks_df is None or all_stocks_df.empty:
        print("\n--- A股市场关键指标 ---")
        print(pd.DataFrame(
            list(_empty_result("全A行情获取失败（东财 push2 可能限流）").items()),
            columns=["指标名称", "数值"],
        ).to_string(index=False))
        return 1

    print("全A行情：%d 只" % len(all_stocks_df))
    indicators = calculate_market_wide_indicators(all_stocks_df)

    print("\n--- A股市场关键指标 ---")
    out = pd.DataFrame(list(indicators.items()), columns=["指标名称", "数值"])
    print(out.to_string(index=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())