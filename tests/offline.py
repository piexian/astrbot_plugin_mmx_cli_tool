"""测试只允许连接回环地址，模拟传输不经过网络。"""

import ipaddress
import os
import socket
import unittest
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

import httpx


@contextmanager
def forbid_external_network():
    attempts = []

    def check(host):
        if isinstance(host, bytes):
            host = host.decode("ascii")
        if host == "localhost" or host is None:
            return
        try:
            if ipaddress.ip_address(host).is_loopback:
                return
        except ValueError:
            pass  # 非 localhost 的域名不得交给 DNS。
        attempts.append(str(host))
        raise RuntimeError("offline tests forbid real external network")

    resolve = socket.getaddrinfo
    create = socket.create_connection
    send = httpx.HTTPTransport.handle_request
    send_async = httpx.AsyncHTTPTransport.handle_async_request

    def getaddrinfo(host, *args, **kwargs):
        check(host)
        return resolve(host, *args, **kwargs)

    def create_connection(address, *args, **kwargs):
        check(address[0])
        return create(address, *args, **kwargs)

    def guarded_connect(connect):
        def wrapper(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                check(address[0])
            return connect(sock, address)

        return wrapper

    def handle_request(transport, request):
        check(request.url.host)
        return send(transport, request)

    async def handle_async_request(transport, request):
        check(request.url.host)
        return await send_async(transport, request)

    with ExitStack() as stack:
        stack.enter_context(
            patch.dict(
                os.environ,
                {
                    "HTTP_PROXY": "http://127.0.0.1:9",
                    "HTTPS_PROXY": "http://127.0.0.1:9",
                    "ALL_PROXY": "http://127.0.0.1:9",
                    "http_proxy": "http://127.0.0.1:9",
                    "https_proxy": "http://127.0.0.1:9",
                    "all_proxy": "http://127.0.0.1:9",
                    "NO_PROXY": "*",
                    "no_proxy": "*",
                },
            )
        )
        stack.enter_context(patch.object(socket, "getaddrinfo", getaddrinfo))
        stack.enter_context(patch.object(socket, "create_connection", create_connection))
        for name in ("connect", "connect_ex"):
            original = getattr(socket.socket, name)
            stack.enter_context(patch.object(socket.socket, name, guarded_connect(original)))
        # 即使显式指定了回环代理，也要在连接代理前检查原请求的目标。
        stack.enter_context(patch.object(httpx.HTTPTransport, "handle_request", handle_request))
        stack.enter_context(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", handle_async_request))
        yield

    if attempts:
        raise AssertionError(f"测试尝试访问外网：{attempts}")


class OfflineTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.enterClassContext(forbid_external_network())


class OfflineAsyncTestCase(OfflineTestCase, unittest.IsolatedAsyncioTestCase):
    pass
