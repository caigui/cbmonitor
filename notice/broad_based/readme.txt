=====================================================================
broad_based —— 宽基指数 / 股指期权 / 盈利分布 面板
=====================================================================

【2026-12-14 重构】所有结构化数据统一存入单个 SQLite 文件：
    broad_based.sqlite3
原 *.csv / *.json / opt_multi.sqlite3 / mo_raw.sqlite3 / earnings_cache/ /
_pe_raw/ 中的数据已全量迁入并删除。png / xlsx 是展示产物，仍落本目录，
不属于数据源，可随时重生成。

存储层：bb_store.py（建表 + upsert + 读取，三个脚本共用）
迁移工具：_migrate_to_sqlite.py（幂等，需要时可从备份重放）


=====================================================================
一、统一数据库表说明（broad_based.sqlite3）
=====================================================================
共 18 张表。主键见括号，(A,B) 为联合主键。

--- A. 期权原始行情（来源：中金所月度包，脚本 index_options_panel.py）---

  opt_daily (symbol, trade_date, ts_code)
      股指期权逐合约日行情。symbol=MO/IO/HO；trade_date=YYYYMMDD；
      ts_code=合约代码(MO2208-C-6300)。
      字段：call_put(C/P), strike, expiry_ym, expiry_date,
            open, high, low, close, settle, pre_settle,
            vol, amount, oi, oi_chg, delta。
      约 87.6 万行。原 opt_multi.sqlite3（mo_raw.sqlite3 是其 MO 子集）。

  index_daily (symbol, trade_date)
      股指现货日收盘 close（对应期权标的指数）。约 5115 行。

  rf_daily (trade_date)
      无风险利率 rate，用于 BS 定价。约 1680 行。

  month_log (ym)
      中金所月度 zip 包抓取记录：n_rows, n_days, fetched_at。
      增量更新时据此跳过已抓月份。

--- B. 期权计算结果（脚本 index_options_panel.py，带 symbol 区分 MO/IO/HO）---

  pcr_daily (symbol, trade_date)
      认沽认购比：pcr_oi(持仓量), pcr_vol(成交量),
      oi_c, oi_p, vol_c, vol_p。约 3690 行（原 pcr_daily_*.csv）。

  iv_daily (symbol, trade_date)
      波动率指数：iv_30(30天恒定到期平值IV%), n_expiries,
      index_close, hv20(20日历史波动率%), rf。约 3690 行（原 iv_daily_*.csv）。

  atm_iv_by_expiry (symbol, trade_date, expiry_date)
      ATM IV 明细：days, spot, forward, rf, atm_iv,
      chosen_contract, chosen_delta。约 6174 行（原 atm_iv_by_expiry.csv）。

  panel_daily (trade_date)
      旧版 MO 合并面板（iv+pcr 同表），仅供历史参考，新流程不写。
      约 1054 行（原 panel_daily.csv）。

--- C. 多指数价格面板（脚本 index_options_panel.py --multi）---

  multi_index_daily (date, name)
      多指数归一化面板：close, norm100(首日=100), hv20。
      date=YYYY-MM-DD；name=指数中文名。约 500 行（原 multi_index_daily.csv）。

  multi_index_cache (name, date)
      新浪 K 线缓存（断网时兜底）：close。
      name 为 5 个宽基中文名。约 2500 行（原 multi_index_cache.json，
      由 {name:{dates:[],closes:[]}} 展开成长表，读写见 store.load/save_multi_cache）。

--- D. 风险溢价（脚本 risk_premium_panel.py）---

  rp_daily (code, date)
      风险溢价日度序列：close, pe(滚动市盈率TTM), chg_pct,
      bond10(10年国债%), ey(盈利收益率=100/pe), rp(=ey-bond10)。
      code=000852(中证1000)/000300(沪深300)/000905(中证500)/
          000688(科创50)/399006(创业板指)。约 11159 行（原 rp_daily_*.csv）。

  bond_10y (date)
      中债 10 年期国债收益率 bond10，按年抓取增量更新。约 2476 行
      （原 bond_10y.csv）。

  pe_chinext_cache (date)
      创业板指 PE(TTM) 兜底缓存 pe（akshare funddb 源取数后落库）。
      初始为空表，运行后写入（原 pe_chinext_cache.csv）。

--- E. 盈利增速分布（脚本 earnings_distribution_market.py）---

  earnings_raw (period, security_code)
      东财业绩报表原始明细：parent_netprofit(归母净利润),
      sjltz(净利润同比%)。period=报告期 YYYY-MM-DD，约 18 期 / 15.5 万行
      （原 earnings_cache/{period}.csv）。--refresh 才会重新抓取。

  earnings_distribution (year)
      九档盈利增速分布结果（%）：Remain in loss, <-30%, -30% to -10%,
      -10% to 0%, 0% to 10%, 10% to 30%, 30% to 50%, >=50%,
      Turn profitable。约 16 行（原 earnings_distribution_market.csv）。

--- F. 科创50 历史 PE 原始数据（原 _pe_raw/，当前代码未引用，留档备查）---

  pe_688_idx (date)      科创50 历史：close, pe, chg_pct（原 000688_idx.csv）
  pe_688_px_sina (day)   科创50 新浪K线：open, high, low, close, volume
                         （原 000688_px_sina.csv）
  pe_688_pe (date)       科创50 PE 明细：pe（原 000688_pe.txt）


=====================================================================
二、脚本用法
=====================================================================
pip install pandas numpy matplotlib requests akshare lxml

python index_options_panel.py --all       # 首次全量：MO/IO/HO 期权 + 指数面板
python index_options_panel.py --update    # 日常增量（bat 已使用）
python index_options_panel.py --calc      # 只用库内原始数据重算指标 + 出图
python index_options_panel.py --plot      # 只用库内指标重画（断网可用）
python index_options_panel.py --multi     # 只跑中证1000价格面板
python index_options_panel.py --no-multi  # 跳过价格面板，只更新期权

python risk_premium_panel.py              # 首次全量抓数 + 计算 + 出图
python risk_premium_panel.py --update     # 增量（国债只刷近两年）
python risk_premium_panel.py --plot       # 断网时读库内 rp_daily 重画图
python risk_premium_panel.py --wind-scale # 按截图数值校准盈利收益率系数

python earnings_distribution_market.py             # 抓数（带库缓存）+ 出图
python earnings_distribution_market.py --refresh   # 强制重新抓取全市场业绩

日常调度：run_all_update.bat / run_update.bat / run_risk_premium.bat（/auto 静默）

口径：风险溢价 = 100/PE(TTM) − 中债10年国债收益率；危险/中位/机会 = 20/50/80 分位。
绿线以上持续大买，绿线和灰线之间小买，灰线以下不买，红线以下持续卖出股指、买入国债。


=====================================================================
三、维护提示
=====================================================================
1. 新增字段/表：在 bb_store.py 的 SCHEMA 加 CREATE TABLE IF NOT EXISTS，
   并在 TABLES 列表登记，三个脚本无需改建表逻辑。
2. 所有写入均为 INSERT OR REPLACE（按主键幂等），可安全重复运行。
3. 迁移源文件备份曾置于 _migration_backup/（204MB），确认稳定后可删除。
   若需回退：python _migrate_to_sqlite.py 可从备份重放（脚本会自动找备份或源文件）。
4. 生产在 ARM：改的是本地工作副本，需同步 broad_based.sqlite3 与三个脚本后重启调度。
