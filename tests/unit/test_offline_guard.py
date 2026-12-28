"""验证离线测试护栏覆盖代理和后台任务。"""

import asyncio
import os
from unittest.mock import patch

import httpx

from tests.offline import OfflineAsyncTestCase, forbid_external_network


class OfflineGuardTests(OfflineAsyncTestCase):
    async def _external_request(self, client: httpx.AsyncClient) -> None:
        with self.assertRaisesRegex(RuntimeError, "forbid real external network"):
            await client.get("https://outside.invalid/resource")

    async def test_proxy_environment_is_sandboxed(self):
        external = {
            "HTTP_PROXY": "http://198.51.100.10:8080",
            "HTTPS_PROXY": "http://198.51.100.10:8080",
            "ALL_PROXY": "http://198.51.100.10:8080",
        }
        with patch.dict(os.environ, external):
            with self.assertRaisesRegex(AssertionError, "outside"):
                with forbid_external_network():
                    self.assertEqual(os.environ["HTTP_PROXY"], "http://127.0.0.1:9")
                    self.assertEqual(os.environ["HTTPS_PROXY"], "http://127.0.0.1:9")
                    async with httpx.AsyncClient() as client:
                        await self._external_request(client)

    async def test_explicit_loopback_and_external_proxies_cannot_escape(self):
        for proxy in (
            "http://127.0.0.1:9",
            "http://198.51.100.10:8080",
        ):
            with self.subTest(proxy=proxy):
                with self.assertRaisesRegex(AssertionError, "outside"):
                    with forbid_external_network():
                        async with httpx.AsyncClient(proxy=proxy) as client:
                            await self._external_request(client)

    async def test_background_task_violation_fails_the_guard(self):
        async def ignored_request() -> None:
            try:
                async with httpx.AsyncClient() as client:
                    await client.get("https://outside.invalid/background")
            except RuntimeError:
                return

        with self.assertRaisesRegex(AssertionError, "outside"):
            with forbid_external_network():
                await asyncio.create_task(ignored_request())
