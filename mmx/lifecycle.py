"""插件自有任务的退出清理。"""

import asyncio

from astrbot.api import logger


async def cancel_tasks(*tasks: asyncio.Task | None) -> None:
    """取消任务并等待它们释放资源。"""
    owned = [task for task in tasks if task is not None]
    for task in owned:
        if not task.done() and not task.cancelling():
            task.cancel()
    for task, result in zip(
        owned, await asyncio.gather(*owned, return_exceptions=True)
    ):
        if isinstance(result, Exception):
            logger.warning(f"[mmx] 后台任务 {task.get_name()} 退出时出错: {result}")
