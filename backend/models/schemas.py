"""
Pydantic 数据模型 - API 请求/响应结构
"""
from pydantic import BaseModel, Field
from typing import Optional, List


class BondVO(BaseModel):
    """可转债视图对象 - 返回给前端"""
    bond_code: str = ""
    bond_name: str = ""
    stock_code: str = ""
    stock_name: str = ""
    bond_price: float = 0.0
    bond_change_pct: float = 0.0
    stock_price: float = 0.0
    stock_change_pct: float = 0.0
    convert_price: float = 0.0
    convert_value: float = 0.0
    premium_rate: float = 0.0
    double_low: float = 0.0
    pre_tax_yield: float = 0.0
    pre_tax_put_yield: float = 0.0
    remaining_years: float = 0.0
    remaining_size: float = 0.0
    maturity_date: str = ""
    credit_rating: str = ""
    # 信用风险提示（正股ST / 低评级），由 calc_engine.bond_risk_flag 统一生成；空串=无提示
    risk_flag: str = ""
    pure_bond_value: float = 0.0
    put_value: float = 0.0
    # 到期赎回价（含末期利息，来自东财 REDEEM_CLAUSE 真值）；C 策略「临期债」依赖此字段
    maturity_redeem_price: float = 0.0
    elasticity: float = 0.0
    pb_ratio: float = 0.0
    redeem_trigger_price: float = 0.0
    put_trigger_price: float = 0.0
    turnover_rate: float = 0.0
    turnover_amount: float = 0.0
    historical_volatility: float = 0.0
    ma20_premium_rate: float = 0.0
    # [2026-12-09] 溢价率是否"当日同源可比"：
    #   转债与正股一边已成交、一边未成交（集合竞价 / 停牌）时溢价率不可算，
    #   此时 premium_rate 沿用档案快照值（不做错的自算），本标记置 True，
    #   提醒规则（负溢价 / 偏离20日均值）据此跳过，避免假信号。
    premium_stale: bool = False
    # [2026-12-09] 今日是否真实成交过。False = 集合竞价未撮合 / 停牌，
    # 此时 bond_change_pct 是档案里的旧值，任何"当日涨跌幅"类规则都必须跳过。
    # 默认 True：DB 快照回退路径（_record_to_vo）没有实时行情可判，收盘快照本身
    # 就是真实成交结果，按"已成交"处理才与旧行为一致；实时层会显式覆盖此字段。
    bond_traded_today: bool = True
    theoretical_value: float = 0.0
    deviation: float = 0.0
    data_date: str = ""
    source: str = ""


class StrategyResultVO(BaseModel):
    """策略筛选结果"""
    strategy_name: str = ""
    strategy_key: str = ""
    bonds: List[BondVO] = []
    filter_desc: str = ""
    data_date: str = ""


class DataStatusVO(BaseModel):
    """数据状态：静态档案 + 实时行情分开报，避免把两种口径混成一个日期"""
    data_date: str = ""
    source: str = ""
    total_count: int = 0
    updated_at: str = ""
    # ---- 实时层 ----
    profile_date: str = ""
    quote_date: str = ""
    quote_time: str = ""
    is_trading: bool = False
    stale: bool = True
    error: str = ""
    refresh_seconds: int = 30
    version: int = 0
