"""可以原样告诉调用方的错误。"""

from __future__ import annotations


class ToolError(Exception):
    """工具执行或确认流程里，消息可以直接给用户看的错误。"""
