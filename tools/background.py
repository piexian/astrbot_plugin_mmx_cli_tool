"""接入 AstrBot 后台执行的媒体工具。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager

from astrbot.api import FunctionTool
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext

MediaOperation = Callable[[], AbstractContextManager[None]]


class BackgroundMediaTool(FunctionTool):
    def __init__(self, *, operation: MediaOperation, **schema):
        super().__init__(is_background_task=True, **schema)
        self._operation = operation

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs
    ) -> ToolExecResult:
        with self._operation():
            return await self._run(**kwargs)

    async def _run(self, **kwargs) -> ToolExecResult:
        raise NotImplementedError
