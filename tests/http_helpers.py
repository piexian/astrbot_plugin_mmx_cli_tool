"""共享 HTTP 传输和分块响应。"""

import asyncio

import httpx

from astrbot_plugin_mmx_cli_tool.mmx.client import MiniMaxClient


async def swap_transport(client: MiniMaxClient, response: httpx.Response) -> None:
    """换掉客户端底层传输层，避免测试发真实请求。"""
    await client._client.aclose()
    client._client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: response)
    )


class Chunks(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks
        self.reads = 0
        self.closed = False
        self.started = asyncio.Event()
        self.block = asyncio.Event()

    async def __aiter__(self):
        self.started.set()
        for chunk in self.chunks:
            self.reads += 1
            if chunk is None:
                await self.block.wait()
            elif isinstance(chunk, Exception):
                raise chunk
            else:
                yield chunk

    async def aclose(self):
        self.closed = True
