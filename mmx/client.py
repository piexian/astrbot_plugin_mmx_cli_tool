"""MiniMax API 客户端 — 共享 httpx.AsyncClient，统一处理鉴权和错误。

支持单 Key 和多 Key 池模式。多 Key 模式下通过 key_getter(model) 按模型额度选 Key。
"""

from __future__ import annotations

import time
from contextlib import asynccontextmanager
from collections.abc import Callable, Awaitable
from typing import Any

import httpx

from .errors import ErrorCategory, MiniMaxError, classify_error
from .endpoints import REGIONS


_REGION_BY_HOST = {
    **{httpx.URL(base).host: region for region, base in REGIONS.items()},
    "api.minimax.cn": "cn",
}


class MiniMaxClient:
    """MiniMax API 共享异步 HTTP 客户端。"""

    def __init__(
        self,
        api_key: str | None = None,
        key_getter: Callable[[str], Awaitable[tuple[str, int]]] | None = None,
        pool_error_handler: (
            Callable[[int, str, MiniMaxError], Awaitable[None]] | None
        ) = None,
        base_url: str | None = None,
        region: str = "cn",
        timeout: float = 300,
        proxy: str | None = None,
        http_observer: Callable[..., Any] | None = None,
    ) -> None:
        self._api_key = api_key
        self._key_getter = key_getter
        self._pool_error_handler = pool_error_handler
        self._configured_region = region if region in REGIONS else "cn"
        self._base_url = (base_url or REGIONS.get(region, REGIONS["cn"])).rstrip("/")
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(timeout),
            proxy=proxy or None,
        )
        self._streams: set[httpx.Response] = set()
        self._http_observer = http_observer

    def set_http_observer(self, observer: Callable[..., Any] | None) -> None:
        """绑定/解绑运行时 HTTP 日志观察器（由插件工作台实时开关控制）。"""
        self._http_observer = observer

    @property
    def base_url(self) -> str:
        """当前 API 基础地址。"""
        return self._base_url

    @property
    def open_platform_region(self) -> str:
        """官方地址按当前主机判断区域，自定义代理使用配置区域。"""
        return _REGION_BY_HOST.get(httpx.URL(self._base_url).host, self._configured_region)

    @property
    def api_key(self) -> str | None:
        """客户端固定 API Key（key_getter 模式下为 None）。"""
        return self._api_key

    def set_credentials(self, api_key: str | None, base_url: str) -> None:
        """运行时替换固定 Key 与基础地址（登录获取的 Key 随登录区域变化）。"""
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")

    def set_key_getter(
        self, key_getter: Callable[[str], Awaitable[tuple[str, int]]] | None
    ) -> None:
        """运行时切换 Key 池选择器（登录 Key 并入后池可能新建或消失）。"""
        self._key_getter = key_getter

    async def _resolve(self, model: str = "") -> tuple[str, int]:
        """获取本次请求的 (API Key, Key 池序号)；固定 Key 用 -1。"""
        if self._key_getter is not None:
            return await self._key_getter(model)
        if self._api_key is not None:
            return self._api_key, -1
        raise RuntimeError("未配置 API Key")

    async def _notify_pool_error(
        self, key_index: int, model: str, error: MiniMaxError
    ) -> None:
        """把额度或鉴权失败回写 Key 池，回写失败不覆盖原始 API 错误。"""
        if self._pool_error_handler is None or key_index < 0:
            return
        try:
            await self._pool_error_handler(key_index, model, error)
        except Exception as e:
            # 回写失败不能盖住原始 API 错误，挂到异常上一起抛出
            error.add_note(f"Key 池状态回写失败: {e}")

    async def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        data: Any = None,
        files: Any = None,
        headers: dict[str, str] | None = None,
        stream: bool = False,
        auth_style: str = "bearer",
        model: str = "",
        api_key_override: str | None = None,
        timeout: float | None = None,
    ) -> httpx.Response:
        """发送 HTTP 请求，返回原始 Response；timeout 覆盖客户端默认超时。"""
        hdrs: dict[str, str] = {"User-Agent": "astrbot-plugin-mmx/0.5.1"}
        if headers:
            hdrs.update(headers)

        if api_key_override:
            api_key, key_index = api_key_override, -1
        else:
            api_key, key_index = await self._resolve(model)

        if auth_style == "x-api-key":
            hdrs["x-api-key"] = api_key
        else:
            hdrs["Authorization"] = f"Bearer {api_key}"

        if body is not None and data is None and files is None and isinstance(
            body, (dict, list)
        ):
            hdrs.setdefault("Content-Type", "application/json")

        url = (
            path
            if path.startswith(("http://", "https://"))
            else f"{self._base_url}{path}"
        )
        request = self._client.build_request(
            method=method,
            url=url,
            headers=hdrs,
            json=(
                body
                if body is not None
                and data is None
                and files is None
                and not isinstance(body, bytes)
                else None
            ),
            content=body if isinstance(body, bytes) else None,
            data=data,
            files=files,
            timeout=httpx.Timeout(timeout) if timeout is not None else httpx.USE_CLIENT_DEFAULT,
        )
        observer = self._http_observer
        started = time.perf_counter()
        req_ct = request.headers.get("content-type", "")
        req_payload: Any = body if files is None else "[multipart/form-data]"
        if req_payload is None and data is not None:
            req_payload = data
        try:
            res = await self._client.send(request, stream=stream)
        except Exception as exc:
            if observer is not None:
                observer(
                    client="minimax_api",
                    method=method,
                    url=str(request.url),
                    status_code=None,
                    latency_ms=int((time.perf_counter() - started) * 1000),
                    ok=False,
                    stream=stream,
                    model=model,
                    request_headers=request.headers,
                    request_body=req_payload,
                    request_content_type=req_ct,
                    error=f"{type(exc).__name__}: {exc}",
                )
            raise
        latency_ms = int((time.perf_counter() - started) * 1000)
        if not res.is_success:
            try:
                raw_err = await res.aread()
                error = classify_error(res.status_code, res, path)
                if observer is not None:
                    observer(
                        client="minimax_api",
                        method=method,
                        url=str(request.url),
                        status_code=res.status_code,
                        latency_ms=latency_ms,
                        ok=False,
                        stream=stream,
                        model=model,
                        request_headers=request.headers,
                        response_headers=res.headers,
                        request_body=req_payload,
                        request_content_type=req_ct,
                        response_body=raw_err,
                        response_content_type=res.headers.get("content-type", ""),
                        error=str(error),
                    )
                await self._notify_pool_error(key_index, model, error)
                raise error
            finally:
                await res.aclose()
        if observer is not None:
            observer(
                client="minimax_api",
                method=method,
                url=str(request.url),
                status_code=res.status_code,
                latency_ms=latency_ms,
                ok=True,
                stream=stream,
                model=model,
                request_headers=request.headers,
                response_headers=res.headers,
                request_body=req_payload,
                request_content_type=req_ct,
                response_body=None if stream else res.content,
                response_content_type=res.headers.get("content-type", ""),
            )
        if stream:
            self._streams.add(res)
        return res

    @asynccontextmanager
    async def stream(self, method: str, path: str, **kwargs):
        """保持响应流开放，并在完成、取消或异常时释放连接。"""
        response = await self.request(method, path, stream=True, **kwargs)
        try:
            yield response
        finally:
            self._streams.discard(response)
            await response.aclose()

    async def request_json(
        self,
        method: str,
        path: str,
        body: Any = None,
        data: Any = None,
        files: Any = None,
        headers: dict[str, str] | None = None,
        auth_style: str = "bearer",
        model: str = "",
        api_key_override: str | None = None,
        timeout: float | None = None,
    ) -> Any:
        """发送请求并解析 JSON 响应体。"""
        res = await self.request(
            method=method,
            path=path,
            body=body,
            data=data,
            files=files,
            headers=headers,
            auth_style=auth_style,
            model=model,
            api_key_override=api_key_override,
            timeout=timeout,
        )
        return self.decode_json_response(res, path)

    @staticmethod
    def decode_json_response(res: httpx.Response, path: str) -> dict[str, Any]:
        """解析 JSON 并检查 HTTP 200 内的业务错误。"""
        try:
            data = res.json()
        except ValueError as exc:
            raise MiniMaxError(ErrorCategory.GENERAL, "API 返回了无效 JSON") from exc
        if not isinstance(data, dict):
            raise MiniMaxError(ErrorCategory.GENERAL, "API 返回了非对象 JSON")
        base_resp = data.get("base_resp")
        if (isinstance(base_resp, dict) and base_resp.get("status_code", 0) != 0) or data.get("error"):
            raise classify_error(res.status_code, path=path, api_body=data)
        return data

    async def close(self) -> None:
        """关闭底层 httpx 客户端连接。"""
        try:
            for response in tuple(self._streams):
                try:
                    await response.aclose()
                finally:
                    self._streams.discard(response)
        finally:
            await self._client.aclose()
