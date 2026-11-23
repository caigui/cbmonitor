python -m venv .venv

.\.venv\Scripts\activate.bat

python -m pip install -r requirements.txt

创建数据库

=====================================================================
2026-11-23 更新：全量档案采集改为「交易时段每 5 分钟 + 非交易时段仅启动一次」
=====================================================================
  - 新增 backend/intraday_collect.py：随 main.py 启动挂 daemon 线程。
  - 交易时段（9:15-11:30 / 13:00-15:05）每 5 分钟拉一次全量档案；
    非交易时段只在进程启动时拉一次，之后不再拉（用户要求）。
  - 用子进程跑 collect_once --mode intraday，不阻塞 uvicorn 事件循环。
  - 🔴 intraday 只写 cb_bond_profile：不写 cb_daily_snapshot（那是收盘存档，
    盘中写会把当天快照污染成 14:32 的价）、不写 data_status（16:30 的 retry
    靠 updated_at.hour>=15 判断「15:35 是否已成功」，盘中 15:02 一写就会误跳过补跑）。
  - 实时层档案感知改为「版本戳」(data_date + updated_at)：原来只比 data_date，
    盘中改写档案永远察觉不到，静态字段会一直停在启动那一版。
  - 新增采集互斥锁 log/.collect.lock：intraday 与 timer 撞车时后来者本轮跳过。
  - 详见下方【5】。

=====================================================================
2026-11-23 更新：C 策略集提醒改为「5 分钟一轮 + 按跌幅触发」
=====================================================================
  - 扫描前先更新到最新：提醒线程先同步抓一次新浪实时行情并重算衍生指标，再判断。
  - 临期债跌幅 > 0.1% 提醒；面值债 / 收益率为正每跌 1% 一档提醒一次。
  - 详见下方【3】。

=====================================================================
2026-11-21 更新：C 策略集 + 税前收益率修正 + 1小时钉钉提醒
=====================================================================

【1】C 策略集（前端「C策略集」Tab，3 个策略）
  - 临期债  (near_maturity)：剩余年限 < 0.5 年，且 现价 - 到期赎回价 < 1 元
  - 收益率为正 (positive_yield)：税前收益率 > 1%，且评级 AA- 及以上
  - 面值债  (par_bond)：现价 < 104 元，且评级 AA- 及以上
  评级归一化：AA+sti / AA-sti 等带后缀写法会归一到 AA+ / AA- 再判断。
  【sti 含义澄清 2026-11-21】sti = Science Technology Innovation（科技创新），
  是评级机构对「采用科创企业评级方法 / 募资投向科创领域」的债项加注的特殊标识，
  不是「私募」标识，等级符号本身（AA+/AA/AA-）与普通评级同义。
  例：国微转债 127038 = AA+sti（中诚信科创评级方法），晶能转债 118034 = AA+sti。
  修正：原 _rating_ok() 只做精确字符串匹配，导致 22 只带 sti 的科创转债
  （其中 21 只评级>=A-）在 A/B 策略集的通用过滤中被整体误剔除；
  现 _rating_ok 与 C 策略共用 _norm_rating，A/B/C 全部策略均正确处理 sti。
  API: GET /api/strategy/{near_maturity|positive_yield|par_bond}
  这三个策略返回全部命中（不截断前 N）。

【2】税前收益率修正（重要数据修复）
  根因：原把东财 EXECUTE_PRICE_SH/HS（强赎执行价，典型 103 元）误当成
        「到期赎回价」用于 YTM 现金流 → 收益率算出 -113%~+32% 荒谬值（73 只 |YTM|>10%）。
  修正：到期赎回价改从 REDEEM_CLAUSE 条款文本解析「面值的 105%」（新增
        parse_maturity_redeem_price()，覆盖率 475/500），解析失败才回退强赎价。
  结果：重采集后 |YTM|>10% 降到 34 只（剩余均为 300~700 元高价转债，YTM 为负属数学合理）。
  数据库新增列 cb_daily_snapshot.maturity_redeem_price，init_database() 自动迁移旧表。
  已重采集 2026-11-21 快照 309 条，309/309 均有到期赎回价。

【3】C 策略集跌幅钉钉提醒（2026-11-23 改版：5 分钟扫描 + 按跌幅触发）
  文件：backend/strategy_c_alert.py
  频率：每 5 分钟一轮（INTERVAL=300，可用 CB_ALERT_INTERVAL 覆盖）。
  取数：**扫描前先刷新到最新**——调 realtime_service.realtime.refresh_now() 同步抓一次
        新浪行情并重算衍生指标，再跑 strategy_engine 同口径策略。
        实时档案为空时回退最新快照；数据非当日则本轮不提醒（跌幅是「相对昨收」的
        当日口径，拿旧快照算会误报）。
  触发：
    - 临期债 (near_maturity)：当日跌幅 > 0.1% 即提醒，每只当日一次
    - 面值债 (par_bond) / 收益率为正 (positive_yield)：每跌 1% 一档，跌一档提醒一次
      首轮已在 -3% 的只发一条并记第 3 档，不补发前两档；价格反弹不降档。
  阈值：CB_ALERT_NEAR_DROP（默认 0.1）/ CB_ALERT_STEP（默认 1.0），改环境变量即可，不用改代码。
  去重：状态落盘 log/strategy_c_alert_state.json，按自然日重置，服务重启不重复刷屏；
        发送失败或 12:30-13:00 静默窗口不落状态，下一轮自动重试。
  钉钉：backend/dingtalk_utils.py（纯标准库版，与 etfarb 同群同 webhook）。
  启动：随 main.py 的 FastAPI startup 事件挂 daemon 线程（每 300 秒），无需单独开窗口。
  自测：python backend/strategy_c_alert.py --once --dry-run
        python backend/strategy_c_alert.py --once --dry-run --ignore-session  # 非交易时段强制扫
  日志：log/strategy_c_alert.log

【4】钉钉提醒规则总表（两个项目的全部提醒，2026-11-23 核对代码后整理）
  两个项目共用同一个钉钉群机器人（同 webhook / 同 secret），消息格式均为 markdown 且 @所有人。
  公共约定：
    - 静默窗口 12:30–13:00 一律不发；send_alert 返回 False，不算「已提醒」。
    - 发送成功后才会落去重标记；失败/静默窗口的信号下一轮自动重试，不会被吞。
    - 提醒线程都是 daemon，随各自主服务启动，异常不外抛。

  ── A. 本项目 cbmonitor：可转债 C 策略集跌幅提醒 ──────────────────────
     文件：backend/strategy_c_alert.py          频率：每 5 分钟
     | 策略       | 池子（选债条件）                      | 提醒条件                     |
     |------------|---------------------------------------|------------------------------|
     | 临期债     | 剩余年限<0.5年 且 现价−到期赎回价<1元 | 当日跌幅 >0.1%，每只当日一次 |
     | 面值债     | 现价<104元 且 评级≥AA-                | 每跌 1% 一档，跌一档提醒一次 |
     | 收益率为正 | 税前收益率>1% 且 评级≥AA-             | 每跌 1% 一档，跌一档提醒一次 |
     · 跌幅 = 相对昨收的当日涨跌幅；扫描前先 refresh_now() 抓最新行情。
     · 阶梯首报：已在 -3% 的只发一条并记第 3 档，不补发前两档；反弹不降档。
     · 交易时段外跳过；数据非当日不提醒（防用旧快照算跌幅误报）。
     · 去重：log/strategy_c_alert_state.json，按自然日重置，按「标的+策略+档位」记。
     · 阈值可用环境变量覆盖：CB_ALERT_NEAR_DROP / CB_ALERT_STEP / CB_ALERT_INTERVAL。


【5】全量档案采集频率（2026-11-23 新增盘中调度）
  文件：backend/intraday_collect.py（调度） + backend/collect_once.py（采集，新增 intraday 模式）

  ── 两层数据先分清 ──────────────────────────────────────────────
  ① 静态档案 cb_bond_profile —— 本节的「全量数据」
     东财一览表 + 东财条款 + 新浪实时，跑一次约 10~40 秒（akshare 为主）。
     是盘中实时层的「基准」，转股价/评级/剩余规模/到期日都来自这里。
  ② 实时行情层 —— 独立的一套，每 30 秒抓新浪（realtime_service.REFRESH_SECONDS），
     只叠加最新价重算溢价率，不写库。这部分原本就是 30 秒，无需改动。

  ── 改造前 vs 改造后 ────────────────────────────────────────────
  改造前：只有 systemd timer 一天 4 次（09:05 pre / 15:35 close /
          16:30 retry / 20:00 retry）。盘中档案一直停在开盘前那一版。
  改造后：
      交易时段（9:15-11:30 / 13:00-15:05）  →  每 5 分钟一次（INTERVAL=300）
      非交易时段                              →  **仅进程启动时一次**
  timer 的 4 次保留不变，继续负责收盘存档。

  ── 为什么 intraday 必须「只写档案」────────────────────────────
  这是本次改动最关键的地方，两个坑都实测验证过：
    · 写 cb_daily_snapshot：该表是**历史收盘存档**，一天一条。
      盘中写进去 → 当天快照变成 14:32 的盘中价，收盘存档永久污染。
    · 写 data_status：should_skip(mode="retry") 用 `updated_at.hour >= 15`
      判断「15:35 是否已成功」。盘中 15:02（交易时段到 15:05）一写，
      updated_at.hour 就是 15，16:30 的补跑会被**误判已成功而跳过**。
  实测验证（跑一次真实 intraday 采集前后对比三张表）：
      snapshot  created_at 不变  ✅
      status    updated_at 不变  ✅
      profile   updated_at 已刷新 ✅

  ── 为什么用子进程 ─────────────────────────────────────────────
  collect_once 要 import akshare + pandas 并跑几十秒网络采集。放 uvicorn
  进程里会与事件循环争 GIL 把看板卡住。子进程与既有 timer 完全同构
  （同一脚本、同一质量闸门），崩溃/超时都不影响主服务。

  ── 实时层如何感知盘中档案更新（重要修复）──────────────────────
  原 realtime._reload_profile 只在 `get_profile_date() != self._profile_date`
  时重载。盘中采集的 data_date 始终是今天 → **永远察觉不到更新**，
  静态字段会一直停在启动那一版，等于白采。
  修复：新增 db_manager.get_profile_stamp() 返回 `data_date|updated_at`，
  实时层比对版本戳。实测采集后 stamp 从
     2026-11-23|2026-11-23 16:38:01  →  2026-11-23|2026-11-23 18:16:40  ✅

  ── 并发保护 ───────────────────────────────────────────────────
  新增采集互斥锁 log/.collect.lock（O_CREAT|O_EXCL）。
  intraday 与 timer 的 close/retry 在 15:35 前后可能撞车，后来者本轮直接跳过
  （日志写「另一采集进程正在运行」）。锁文件超过 300 秒视为上次进程被 kill
  的残留，自动抢占，不会永久卡死。实测：第二次 acquire 返回 False ✅

  ── 调度行为（已用时间线模拟验证）──────────────────────────────
  · 非交易时段启动跑 4 秒 → 采集 1 次（仅启动那次）           ✅
  · 交易时段跑 3.5 秒（间隔 1 秒）→ 采集 4 次（循环生效）      ✅
  · 午休启动 → 1.5s 后开盘 → 4.5s 收盘：采集 3 次，收盘后停止 ✅
  · 非交易时段用 60 秒「哨兵」轮询（IDLE_POLL），只为发现开盘，
    不发任何请求；13:00 开盘最晚 13:01 恢复采集。

  ── 环境变量 ──────────────────────────────────────────────────
  CB_INTRADAY_COLLECT=0     关闭盘中采集（默认 1 开启）
  CB_INTRADAY_INTERVAL=300  交易时段间隔秒（默认 300 = 5 分钟）
  CB_INTRADAY_TIMEOUT=180   单次采集子进程超时秒（默认 180）
  CB_INTRADAY_IDLE_POLL=60  非交易时段哨兵轮询秒（默认 60）

  ── 手工自测 ──────────────────────────────────────────────────
  python backend/intraday_collect.py --once --dry-run   # 只看判定，不采集
  python backend/intraday_collect.py --once             # 立即真实采集一次
  python backend/collect_once.py --mode intraday        # 等同裸跑采集
  日志：log/intraday_collect.log（每轮只记一行摘要，不灌日志）

  ── 部署 ──────────────────────────────────────────────────────
  重启后端生效（start_dashboard.bat 会先杀旧进程）。
  systemd timer 配置**无需改动**，4 次收盘相关任务照旧。


【部署注意】
  - 后端改了字段/策略/提醒，需重启后端服务生效（start_dashboard.bat 会先杀旧进程）。
  - 前端改了 tab/列，需重新构建：cd frontend && npm run build（或 dev 模式自动热更）。
  - 生产库首次启动会自动加 maturity_redeem_price 列；如有旧快照该列为空，重新采集一次即可。
  - cb_bond_profile（实时基准档案）为空时提醒只能吃旧快照、且会因「非当日」跳过；
    上生产先跑一次：python backend/collect_once.py --mode close
