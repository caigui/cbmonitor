# -*- coding: utf-8 -*-
"""
从公开市场数据（东方财富业绩报表）获取中国上市公司盈利数据，
按高盛 Exhibit 27 的九档口径计算盈利增速分布，并生成堆积柱图与 Excel。

口径说明：
- 2011-2025：年报（12-31），同比增速取归母净利润同比
- 2026：三季报（09-30）累计同比，作为 2026E（全年未披露）
- 扭亏为盈 / 持续亏损：用本期与上年同期归母净利润符号判定
- 数据源仅覆盖 A 股；原图口径为 A 股 + H 股 + ADR（约 6,000+ 家）

用法：
  python earnings_distribution_market.py            # 抓数（带缓存）+ 出图
  python earnings_distribution_market.py --refresh  # 强制刷新缓存

存储（2026-12-14 统一入库）
---------------------------
  broad_based.sqlite3（bb_store.py）：
    earnings_raw           原始业绩明细缓存，按 period 区分（原 earnings_cache/*.csv）
    earnings_distribution  九档分布结果（原 earnings_distribution_market.csv）
  PNG/XLSX 为展示产物，仍落本目录；原缓存 csv 已并入统一库并删除。
"""
import argparse
import os
import sys
import time
import json
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import pandas as pd
import numpy as np

try:
    import matplotlib
except ImportError:
    import subprocess
    subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", "matplotlib"])
    import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

# ---------------------------------------------------------------- 配置
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)
import bb_store as store              # 统一 sqlite3 存储层（唯一数据文件）

OUT_PNG = os.path.join(HERE, "plot_earnings_growth_distribution_market.png")
OUT_XLSX = os.path.join(HERE, "earnings_growth_distribution_market.xlsx")

API = "https://datacenter-web.eastmoney.com/api/data/v1/get"
REPORT = "RPT_LICO_FN_CPD"
FIELDS = "SECURITY_CODE,PARENT_NETPROFIT,SJLTZ"
PAGE_SIZE = 500
MAX_WORKERS = 6

# 需要抓取的报告期：上一年用于判定扭亏/续亏，故多抓一年
ANNUAL_YEARS = list(range(2010, 2026))
PERIODS = [(y, f"{y}-12-31", "年报") for y in ANNUAL_YEARS]
PERIODS += [(2025, "2025-09-30", "三季报"), (2026, "2026-09-30", "三季报")]

STAGES = [
    "Remain in loss", "<-30%", "-30% to -10%", "-10% to 0%", "0% to 10%",
    "10% to 30%", "30% to 50%", ">=50%", "Turn profitable",
]
COLORS = [
    "#A61C1C", "#8A1F3D", "#B74B62", "#DC8C99", "#B6DAEA",
    "#68B7DA", "#2E83BA", "#003561", "#2D7E32",
]

store.init_db()  # 统一库建表（幂等）


# ---------------------------------------------------------------- 抓数
def _fetch_page(date_str, page):
    params = {
        "reportName": REPORT,
        "columns": FIELDS,
        "pageNumber": page,
        "pageSize": PAGE_SIZE,
        "filter": f"(REPORTDATE='{date_str}')",
        "source": "WEB",
        "client": "WEB",
    }
    last = None
    for attempt in range(3):
        try:
            r = requests.get(API, params=params, timeout=30)
            r.raise_for_status()
            js = r.json()
            result = js.get("result")
            if not result:
                return [], 0
            return result.get("data") or [], result.get("pages", 0)
        except Exception as exc:
            last = exc
            time.sleep(1.2 * (attempt + 1))
    raise RuntimeError(f"fetch failed {date_str} p{page}: {last}")


def fetch_period(year, date_str, label, refresh=False, conn=None):
    """抓取单个报告期全量数据，带统一库缓存（原 earnings_cache/{date}.csv）。"""
    own = conn is None
    conn = conn or store.connect()
    try:
        if not refresh:
            cached = store.load_earnings_raw(conn, date_str)
            if not cached.empty:
                return cached.rename(columns={"security_code": "SECURITY_CODE"})

        first, pages = _fetch_page(date_str, 1)
        if pages <= 1:
            df = pd.DataFrame(first)
            store.save_earnings_raw(conn, date_str, df)
            return df

        all_rows = list(first)
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futures = {pool.submit(_fetch_page, date_str, p): p for p in range(2, pages + 1)}
            for fut in as_completed(futures):
                rows, _ = fut.result()
                all_rows.extend(rows)

        df = pd.DataFrame(all_rows)
        if "SECURITY_CODE" in df.columns:
            df = df.drop_duplicates(subset="SECURITY_CODE", keep="last")
        n = store.save_earnings_raw(conn, date_str, df)
        print(f"  {year} {label}: {len(df)} 家（入库 {n} 行）")
        return df
    finally:
        if own:
            conn.close()


def load_all(refresh=False, conn=None):
    own = conn is None
    conn = conn or store.connect()
    try:
        data = {}
        for year, date_str, label in PERIODS:
            data[(year, label)] = fetch_period(year, date_str, label, refresh, conn)
        return data
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------- 分档
def classify(cur, prev, growth):
    """按原图九档归类。"""
    if pd.isna(cur) or pd.isna(growth):
        return None
    if cur < 0 and pd.notna(prev) and prev < 0:
        return "Remain in loss"
    if cur > 0 and pd.notna(prev) and prev <= 0:
        return "Turn profitable"
    if growth >= 50:
        return ">=50%"
    if growth >= 30:
        return "30% to 50%"
    if growth >= 10:
        return "10% to 30%"
    if growth >= 0:
        return "0% to 10%"
    if growth >= -10:
        return "-10% to 0%"
    if growth >= -30:
        return "-30% to -10%"
    return "<-30%"


def distribution(data):
    result = []
    for year in range(2011, 2027):
        label = "三季报" if year == 2026 else "年报"
        cur = data[(year, label)].copy()
        prev = data[(year - 1, label)]
        prev_map = dict(zip(prev["SECURITY_CODE"], prev["PARENT_NETPROFIT"]))
        cur["prev"] = cur["SECURITY_CODE"].map(prev_map)
        cur["bucket"] = [
            classify(c, p, g) for c, p, g in
            zip(cur["PARENT_NETPROFIT"], cur["prev"], cur["SJLTZ"])
        ]
        counts = cur["bucket"].value_counts()
        total = counts.sum()
        vals = [round(100 * counts.get(b, 0) / total, 2) for b in STAGES]
        # 归一化到 100
        s = sum(vals)
        vals = [round(v / s * 100, 2) for v in vals]
        result.append([year] + vals)
        print(f"  {year} {label}: 样本 {total} 家")
    return pd.DataFrame(result, columns=["年份"] + STAGES)


# ---------------------------------------------------------------- 出图
def make_chart(df):
    years = df["年份"].tolist()
    arr = df[STAGES].to_numpy(dtype=float)
    x = np.arange(len(years))

    fig, ax = plt.subplots(figsize=(13.2, 6.6), dpi=170)
    fig.patch.set_facecolor("white")
    ax.set_facecolor("white")

    bottom = np.zeros(len(years))
    handles = []
    for i, (stage, color) in enumerate(zip(STAGES, COLORS)):
        vals = arr[:, i]
        b = ax.bar(x, vals, bottom=bottom, width=0.64, color=color,
                   edgecolor="white", linewidth=0.45, label=stage, zorder=3)
        handles.append(b)
        bottom += vals

    # 2026 用虚线框 + 星号标注为估算/季报口径
    ax.bar([x[-1]], [100], width=0.64, facecolor="none",
           edgecolor="#555555", linewidth=1.6, linestyle="--", zorder=5)

    ax.set_xticks(x)
    ax.set_xticklabels([str(y) if y < 2026 else "2026E*" for y in years],
                       rotation=60, ha="right", fontsize=10)
    ax.set_yticks(np.arange(0, 101, 10))
    ax.set_yticklabels([f"{v}%" for v in range(0, 101, 10)], fontsize=10)
    ax.set_ylim(0, 102)
    ax.set_xlim(-0.8, len(years) - 0.2)
    ax.grid(axis="y", color="#D9D9D9", linewidth=0.6, zorder=0)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color("#808080")

    fig.text(0.055, 0.945,
             "Exhibit 27 (replicated): The Growth equity universe has become narrower and more concentrated",
             fontsize=11.5, fontweight="bold", color="#222222")
    ax.set_title("All China Earnings Growth (yoy) Distribution",
                 fontsize=16, fontweight="bold", pad=18)
    ax.plot([0.01, 0.99], [1.075, 1.075], transform=ax.transAxes,
            color="#111111", linewidth=1.3, clip_on=False)

    leg = ax.legend(handles[::-1], STAGES[::-1], loc="upper left",
                    bbox_to_anchor=(1.01, 1.0), frameon=False, fontsize=10.5,
                    labelspacing=0.62, handlelength=1.4, handleheight=1.1)
    for t in leg.get_texts():
        t.set_color("#333333")

    fig.text(0.055, 0.075,
             "Note: 2011-2025 based on annual reports; 2026E* based on 3Q26 cumulative results (full-year not yet disclosed). "
             "Turn profitable / Remain in loss identified by sign of current vs prior-year net profit.",
             fontsize=8.1, color="#444444", style="italic")
    fig.text(0.055, 0.038,
             "Source: East Money (A-share listed companies), Wind/FactSet/Bloomberg/GS methodology; replicate by WorkBuddy",
             fontsize=8.1, color="#444444")
    fig.subplots_adjust(left=0.075, right=0.76, top=0.82, bottom=0.24)
    fig.savefig(OUT_PNG, facecolor="white")
    plt.close(fig)
    print("PNG:", OUT_PNG)


# ---------------------------------------------------------------- Excel
def make_excel(df):
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.chart.shapes import GraphicalProperties
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    ws = wb.active
    ws.title = "分布数据"
    ws["A1"] = "All China Earnings Growth (yoy) Distribution — 市场数据复刻"
    ws["A1"].font = Font(name="微软雅黑", size=13, bold=True, color="FFFFFF")
    ws["A1"].fill = PatternFill("solid", fgColor="2F5597")
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=11)
    ws["A2"] = ("数据源：东方财富业绩报表（A 股）；2011-2025 年报，2026E 为 2026 三季报累计同比。"
                "扭亏/续亏由本期与上年同期归母净利润符号判定。各列合计 100%。")
    ws["A2"].font = Font(name="微软雅黑", size=9, italic=True, color="595959")
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=11)

    hdr = 4
    ws.cell(row=hdr, column=1, value="年份")
    for j, s in enumerate(STAGES):
        ws.cell(row=hdr, column=2 + j, value=s)
    ws.cell(row=hdr, column=11, value="合计校验")
    for c in range(1, 12):
        cell = ws.cell(row=hdr, column=c)
        cell.font = Font(name="微软雅黑", size=9, bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="4472C4")
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)

    thin = Side(style="thin", color="D9D9D9")
    for i, row in df.iterrows():
        r = hdr + 1 + i
        y = int(row["年份"])
        ws.cell(row=r, column=1, value="2026E" if y == 2026 else str(y))
        for j, s in enumerate(STAGES):
            ws.cell(row=r, column=2 + j, value=round(float(row[s]), 2)).number_format = "0.0"
        ws.cell(row=r, column=11, value=f"=SUM(B{r}:J{r})").number_format = "0.0"
        for c in range(1, 12):
            cell = ws.cell(row=r, column=c)
            cell.font = Font(name="微软雅黑", size=9, bold=(y == 2026),
                             color="9C0006" if y == 2026 else "1A1A1A")
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = Border(bottom=thin)
            if y == 2026:
                cell.fill = PatternFill("solid", fgColor="FFF2CC")

    first, last = hdr + 1, hdr + len(df)
    ws.column_dimensions["A"].width = 11
    for j in range(len(STAGES)):
        ws.column_dimensions[get_column_letter(2 + j)].width = 14
    ws.column_dimensions["K"].width = 11
    ws.freeze_panes = "B5"

    chart = BarChart()
    chart.type = "col"
    chart.grouping = "stacked"
    chart.overlap = 100
    chart.title = "All China Earnings Growth (yoy) Distribution"
    chart.y_axis.title = "占比"
    chart.y_axis.scaling.max = 100
    chart.y_axis.numFmt = '0"%"'
    chart.height, chart.width = 11.5, 26
    chart.gapWidth = 45
    data = Reference(ws, min_col=2, max_col=10, min_row=hdr, max_row=last)
    cats = Reference(ws, min_col=1, min_row=first, max_row=last)
    chart.add_data(data, titles_from_data=True)
    chart.set_categories(cats)
    for s, color in zip(chart.series, COLORS):
        s.graphicalProperties = GraphicalProperties(solidFill=color[1:])
        s.graphicalProperties.line.noFill = True
    ws.add_chart(chart, "A23")

    note = last + 2
    ws.cell(row=note, column=1,
            value="说明：原图口径为约 6,000+ 家中国上市公司（A 股 + H 股 + ADR），本脚本数据源仅覆盖 A 股，因此绝对占比与原图可能存在差异；"
                  "2026E 采用三季报累计同比推算，非全年数据。")
    ws.cell(row=note, column=1).font = Font(name="微软雅黑", size=9, italic=True, color="595959")
    ws.cell(row=note, column=1).alignment = Alignment(wrap_text=True, vertical="top")
    ws.merge_cells(start_row=note, start_column=1, end_row=note + 1, end_column=11)
    ws.row_dimensions[note].height = 28
    wb.save(OUT_XLSX)
    print("XLSX:", OUT_XLSX)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true", help="强制重新抓取")
    args = ap.parse_args()

    conn = store.connect()
    try:
        print("抓取市场数据 ...")
        data = load_all(args.refresh, conn)
        print("计算分布 ...")
        df = distribution(data)
        n = store.save_earnings_dist(conn, df)
        print(f"分布结果入库 earnings_distribution: {n} 行")
    finally:
        conn.close()
    make_chart(df)
    make_excel(df)
    print("完成")


if __name__ == "__main__":
    main()
