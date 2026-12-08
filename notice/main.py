import asyncio
import time
import signal
import sys
import logging
from datetime import datetime, timedelta
from new_stock_info import NewStockNotifier
from qdii_arbitrage_alert import QDIIQueryStrategy, QdiiStrategyExecutor
from stock_exchange_alert import StockMonitor
from stock_config import StockConfig
from us_etf_premium_alert import UsEtfPremiumMonitor
import date_utils


logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)  # Crucial: Get logger for this specific module

class CancellableTask:
    def __init__(self):
        self._is_cancelled = False
        self._last_error = None
        self._last_error_time = 0

    async def loop(self):
        while not self._is_cancelled:
            try:
                await self.run_task()
                await asyncio.sleep(1)  # Important: Await inside the loop
            except asyncio.CancelledError:
                self._is_cancelled = True
                logging.info(f"{self.__class__.__name__}: Task cancelled.")
                break
            except Exception as e:
                # 同一异常 5 分钟内只打一次完整堆栈，避免异常时每轮刷屏
                now = time.time()
                sig = (type(e).__name__, str(e)[:160])
                if sig != getattr(self, '_last_error', None) or \
                        now - getattr(self, '_last_error_time', 0) >= 300:
                    logging.error(f"{self.__class__.__name__}: An error occurred: {e}", exc_info=True)
                    self._last_error, self._last_error_time = sig, now
                await asyncio.sleep(10)

    async def run_task(self):
        """This method has to be implemented by the child class"""
        raise NotImplementedError()

    def cancel(self):
        self._is_cancelled = True

class CancellableStockMonitor(StockMonitor, CancellableTask):
    def __init__(self, config):
        StockMonitor.__init__(self, config)
        CancellableTask.__init__(self)
    async def run_task(self):
         await self.loop_check(interval_seconds=300)

class CancellableNotifier(NewStockNotifier, CancellableTask):
    def __init__(self):
        NewStockNotifier.__init__(self)
        CancellableTask.__init__(self)
    async def run_task(self):
        await self.notify_at_specified_times()


class CancellableMarketBrief(CancellableTask):
    """市场数据速览：交易日 09:15 推送一次。

    原来靠 systemd 的 ExecStartPre 启动，那只在服务启动时跑一次——
    服务凌晨启动就凌晨推，白天没重启就当天不推，等于没有定时。
    现在改由常驻进程按时间轮询，每日只在交易日 09:15 后首个轮次触发一次。
    """

    def __init__(self):
        CancellableTask.__init__(self)
        self._last_run_date = None

    async def run_task(self):
        now = datetime.now()
        if not date_utils.is_trading_day(now):
            await asyncio.sleep(60)
            return
        if now.hour * 60 + now.minute < 9 * 60 + 15:
            await asyncio.sleep(60)
            return
        today = now.strftime("%Y-%m-%d")
        if self._last_run_date == today:
            await asyncio.sleep(60)
            return
        self._last_run_date = today
        logging.info("市场数据速览：开始采集并推送（%s）" % now.strftime("%H:%M:%S"))
        try:
            await asyncio.to_thread(self._run_job)
        except Exception as e:
            logging.error("市场数据速览执行失败: %s" % e, exc_info=True)
            self._last_run_date = None   # 失败允许本轮重试
        await asyncio.sleep(60)

    @staticmethod
    def _run_job():
        """在独立线程里跑 market_brief 主流程（含大量网络请求与 pandas 计算）。"""
        import importlib.util
        import os
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "market_brief", "market_brief.py")
        spec = importlib.util.spec_from_file_location("market_brief_run", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.run_job(send=True, wechat=False, image=False, style=mod.DINGTALK_STYLE)

async def main():
    notifier = CancellableNotifier()
    stock_monitor = CancellableStockMonitor(StockConfig())
    executor = QdiiStrategyExecutor()

    # Run the notifier task concurrently
    notification_task = asyncio.create_task(notifier.loop())

    # Start QDII Strategy Executor (511360 EFT / 货基策略已迁出，后两项为 None)
    task1, _task2, _task3 = await executor.start()

    # Stock monitoring (every 5 minutes)
    stock_monitoring_task = asyncio.create_task(stock_monitor.loop())

    # 可转债提醒已迁入 cbmonitor 的 strategy_c_alert（用全量数据），notice 侧不再挂载

    # US ETF premium daily report (14:40 after, once per trading day)
    us_etf_monitor = UsEtfPremiumMonitor()
    us_etf_task = asyncio.create_task(us_etf_monitor.loop())

    # 市场数据速览：交易日 09:15 推送一次（不再靠 systemd ExecStartPre）
    market_brief_monitor = CancellableMarketBrief()
    market_brief_task = asyncio.create_task(market_brief_monitor.loop())

    # Graceful shutdown on Ctrl+C
    async def shutdown_signal_handler(signum=None, frame=None):
        logging.info("Shutting down gracefully...")
        notifier.cancel()
        stock_monitor.cancel()
        executor.cancel()
        us_etf_monitor.cancel()
        market_brief_monitor.cancel()

        tasks = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        logging.info(f"Cancelling {len(tasks)} running tasks...")
        
        for task in tasks:
            task.cancel()
        
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=5.0
            )
            logging.info("All tasks cancelled successfully")
        except asyncio.TimeoutError:
            logging.warning("Timeout while waiting for tasks to cancel")
        except Exception as e:
            logging.error(f"Error during shutdown: {e}", exc_info=True)

    # Register shutdown signal handler for graceful shutdown
    signal.signal(signal.SIGINT, lambda signum, frame: asyncio.create_task(shutdown_signal_handler(signum, frame)))
    signal.signal(signal.SIGTERM, lambda signum, frame: asyncio.create_task(shutdown_signal_handler(signum, frame)))

    try:
        while True:
            if date_utils.is_past_1500():
                logging.info("Time past 15:00, initiating shutdown...")
                await shutdown_signal_handler()
                break
            await asyncio.sleep(300)  # Check every 5 minutes
        await asyncio.gather(notification_task, task1,
                             stock_monitoring_task, us_etf_task,
                             market_brief_task)
    except asyncio.CancelledError:
        logging.info("Tasks were cancelled on shutdown")
    except Exception as e:
        logging.error(f"An unexpected error occurred: {e}", exc_info=True)

# Entry point
if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logging.info("Keyboard interrupt caught, exiting...")
    finally:
        logging.info("Exiting Application")