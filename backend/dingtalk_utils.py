# -*- coding: utf-8 -*-
"""
钉钉通知封装 —— cbmonitor 统一入口（薄兼容层）
================================================
真正实现只有一份：`../notice/dingtalk_utils.py`。
本文件按文件路径加载它并转出 DingTalkNotifier，使后端（strategy_c_alert）
与 notice 各提醒脚本共用同一份代码、同一套 webhook/secret，避免两处实现漂移。

为何不在 sys.path 直接加 notice 目录：notice 下有一个同名 dingtalk_utils.py，
直接加路径会造成模块名冲突；用 importlib 按文件加载可精确指向唯一实现。

对外接口（与旧版 backend 版完全一致）：
    from dingtalk_utils import DingTalkNotifier
    DingTalkNotifier().send_alert(message, title)   # @所有人，12:30-13:00 静默
    DingTalkNotifier().send_markdown(title, text, at_all=False)
    DingTalkNotifier().send_text(content)
"""
import importlib.util
import os

_HERE = os.path.dirname(os.path.abspath(__file__))
_IMPL = os.path.normpath(os.path.join(_HERE, "..", "notice", "dingtalk_utils.py"))

if not os.path.exists(_IMPL):
    raise ImportError("钉钉实现文件缺失：%s" % _IMPL)

_spec = importlib.util.spec_from_file_location("_dingtalk_impl", _IMPL)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

DingTalkNotifier = _mod.DingTalkNotifier
WEBHOOK = _mod.DEFAULT_WEBHOOK
SECRET = _mod.DEFAULT_SECRET

__all__ = ["DingTalkNotifier", "WEBHOOK", "SECRET"]
