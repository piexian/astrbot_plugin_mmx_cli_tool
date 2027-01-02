"""MiniMax Code 托管网站和域名管理接口。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from .auth_retry import EXPIRED_HINT, LOGIN_HINT, run_with_auth_retry
from .client import MiniMaxClient
from .endpoints import MATRIX_BASES

CredentialGetter = Callable[[], Awaitable[tuple[str, str]]]

_WEBSITES_PATH = "/mavis/api/v1/drive/websites"
_AVAILABILITY = {
    0: "AVAILABLE",
    1: "BOUND_TO_CURRENT_SITE",
    2: "BOUND_TO_SELF",
    3: "OCCUPIED",
}


def _domains(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for index, raw in enumerate(value):
        if not isinstance(raw, dict):
            continue
        domain = str(raw.get("domain") or "").strip()
        url = str(raw.get("url") or "").strip()
        if not domain or not url:
            continue
        item: dict[str, Any] = {
            "domain": domain,
            "url": url,
            "is_primary": index == 0,
        }
        if isinstance(raw.get("created_at"), (int, float)):
            item["created_at"] = raw["created_at"]
        result.append(item)
    return result


def normalize_state(value: Any) -> dict[str, Any]:
    raw = value if isinstance(value, dict) else {}
    domains = _domains(raw.get("domains"))
    result: dict[str, Any] = {
        "node_id": raw.get("node_id"),
        "display_name": raw.get("display_name"),
        "default_url": raw.get("default_url"),
        "deployment_status": raw.get("deployment_status"),
        "watermark_enabled": raw.get("watermark_enabled"),
        "updated_at": raw.get("updated_at"),
        "domains": domains,
        "domain_count": len(domains),
    }
    if isinstance(raw.get("domain_limit"), (int, float)):
        result["domain_limit"] = raw["domain_limit"]
    return result


def normalize_domains(value: Any) -> list[dict[str, Any]]:
    return _domains(value)


def availability_label(value: Any) -> str | None:
    return _AVAILABILITY.get(value) if isinstance(value, int) else None


class WebsiteAPI:
    """调用桌面端使用的托管网站网关。"""

    def __init__(
        self,
        client: MiniMaxClient,
        credentials: CredentialGetter,
        refresher: CredentialGetter | None = None,
    ) -> None:
        self._client = client
        self._credentials = credentials
        self._refresher = refresher

    async def _post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        async def send(region: str, token: str) -> dict[str, Any]:
            base = MATRIX_BASES.get(region, MATRIX_BASES["cn"])
            response = await self._client.request(
                "POST",
                f"{base}{_WEBSITES_PATH}/{path}",
                body=body,
                headers={"User-Agent": "MiniMaxAgent"},
                api_key_override=token,
                timeout=120,
            )
            return MiniMaxClient.decode_json_response(
                response, f"{_WEBSITES_PATH}/{path}"
            )

        region, token = await self._credentials()
        return await run_with_auth_retry(
            region,
            token,
            send=send,
            refresh=self._refresher,
            empty_hint=LOGIN_HINT,
            retry_hint=EXPIRED_HINT,
        )

    async def list(
        self,
        *,
        offset: int = 0,
        limit: int = 100,
        sort_by: str = "updated_at",
        sort_order: str = "desc",
    ) -> dict[str, Any]:
        return await self._post(
            "list",
            {
                "offset": offset,
                "limit": limit,
                "sort_by": sort_by,
                "sort_order": sort_order,
            },
        )

    async def state(self, node_id: str) -> dict[str, Any]:
        return await self._post("state/get", {"node_id": node_id})

    async def rename(self, node_id: str, display_name: str) -> dict[str, Any]:
        return await self._post(
            "name/update", {"node_id": node_id, "display_name": display_name}
        )

    async def check_domain(self, node_id: str, subdomain: str) -> dict[str, Any]:
        return await self._post(
            "alias/check", {"node_id": node_id, "alias": subdomain}
        )

    async def set_domain(self, node_id: str, subdomain: str) -> dict[str, Any]:
        return await self._post(
            "alias/set", {"node_id": node_id, "alias": subdomain}
        )

    async def unbind_domain(self, node_id: str, subdomain: str) -> dict[str, Any]:
        return await self._post(
            "alias/unbind", {"node_id": node_id, "alias": subdomain}
        )
