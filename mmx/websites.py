"""MiniMax Code 托管网站和域名管理接口。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote, urlencode

from .auth_retry import EXPIRED_HINT, LOGIN_HINT, run_with_auth_retry
from .client import MiniMaxClient
from .endpoints import MATRIX_BASES

CredentialGetter = Callable[[], Awaitable[tuple[str, str]]]

_WEBSITES_PATH = "/minimax-cloud/api/v1/drive/websites"
_FILES_PATH = "/minimax-cloud/api/v1/drive/file"
_AVAILABILITY = {
    0: "AVAILABLE",
    1: "BOUND_TO_CURRENT_SITE",
    2: "BOUND_TO_SELF",
    3: "OCCUPIED",
}
_DEPLOYMENT_STATUS = {
    0: "active",
    1: "safety-withdrawn",
    2: "unpublished",
    3: "review-rejected",
    4: "updating",
}


def _domains(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for raw in value:
        if not isinstance(raw, dict):
            continue
        domain = str(raw.get("domain") or "").strip()
        url = str(raw.get("url") or "").strip()
        if not domain or not url:
            continue
        item: dict[str, Any] = {
            "domain": domain,
            "url": url,
            "is_primary": not result,
        }
        if isinstance(raw.get("created_at"), (int, float)):
            item["created_at"] = raw["created_at"]
        result.append(item)
    return result


def _status(value: Any) -> Any:
    if type(value) is int:
        return _DEPLOYMENT_STATUS.get(value, value)
    return value


def normalize_state(value: Any) -> dict[str, Any]:
    raw = value if isinstance(value, dict) else {}
    domains = _domains(raw.get("domains"))
    deployment_status = raw.get("deployment_status")
    result: dict[str, Any] = {
        "node_id": raw.get("node_id"),
        "display_name": raw.get("display_name"),
        "default_url": raw.get("default_url"),
        "deployment_status": deployment_status,
        "status": _status(deployment_status),
        "is_custom_domain": raw.get("is_custom_domain"),
        "screenshot_url": raw.get("screenshot_url"),
        "is_legacy_deployment": raw.get("is_legacy_deployment"),
        "watermark_enabled": raw.get("watermark_enabled"),
        "watermark_mutable": raw.get("watermark_mutable"),
        "alias": raw.get("alias"),
        "alias_url": raw.get("alias_url"),
        "alias_mutable": raw.get("alias_mutable"),
        "updated_at": raw.get("updated_at"),
        "republish_supported": raw.get("republish_supported"),
        "domains": domains,
        "domain_count": len(domains),
    }
    if isinstance(raw.get("domain_limit"), (int, float)):
        result["domain_limit"] = raw["domain_limit"]
    return result


def normalize_website(value: Any) -> dict[str, Any]:
    raw = value if isinstance(value, dict) else {}
    deployment_status = raw.get("deployment_status")
    result: dict[str, Any] = {
        "node_id": raw.get("node_id"),
        "display_name": raw.get("display_name"),
        "display_url": raw.get("display_url"),
        "deployment_status": deployment_status,
        "status": _status(deployment_status),
        "screenshot_url": raw.get("screenshot_url"),
        "is_legacy_deployment": raw.get("is_legacy_deployment"),
        "is_favorited": raw.get("is_favorited"),
        "project_source_retained": raw.get("project_source_retained"),
        "deployed_at": raw.get("deployed_at"),
        "updated_at": raw.get("updated_at"),
        "pv_7d": raw.get("pv_7d"),
        "uv_7d": raw.get("uv_7d"),
        "review_reason_code": raw.get("review_reason_code"),
        "session_id": raw.get("session_id"),
        "republish_supported": raw.get("republish_supported"),
        "domains": _domains(raw.get("domains")),
    }
    if "thumbnail_url" in raw:
        result["thumbnail_url"] = raw.get("thumbnail_url")
    if "parent_id" in raw:
        result["parent_id"] = raw.get("parent_id")
    return result


def normalize_domains(value: Any) -> list[dict[str, Any]]:
    return _domains(value)


def normalize_traffic(value: Any) -> dict[str, Any]:
    raw = value if isinstance(value, dict) else {}
    return {
        "total_pv": raw.get("total_pv"),
        "total_uv": raw.get("total_uv"),
        "pv_points": raw.get("pv_points", []),
        "uv_points": raw.get("uv_points", []),
        "top_paths": raw.get("top_paths", []),
        "data_through": raw.get("data_through"),
        "tracking_enabled": raw.get("tracking_enabled"),
        "data_available_from": raw.get("data_available_from"),
        "path_data_truncated": raw.get("path_data_truncated"),
        "reporting_timezone": raw.get("reporting_timezone"),
        "metric_basis": raw.get("metric_basis"),
    }


def availability_label(value: Any) -> str | None:
    return _AVAILABILITY.get(value) if type(value) is int else None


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

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        request_path = f"{path}?{urlencode(query)}" if query else path

        async def send(region: str, token: str) -> dict[str, Any]:
            base = MATRIX_BASES.get(region, MATRIX_BASES["cn"])
            response = await self._client.request(
                method,
                f"{base}{request_path}",
                body=body,
                headers={"User-Agent": "MiniMaxAgent"},
                api_key_override=token,
                timeout=120,
            )
            if response.status_code == 204:
                return {}
            return MiniMaxClient.decode_json_response(response, request_path)

        region, token = await self._credentials()
        return await run_with_auth_retry(
            region,
            token,
            send=send,
            refresh=self._refresher,
            empty_hint=LOGIN_HINT,
            retry_hint=EXPIRED_HINT,
        )

    @staticmethod
    def _file_path(node_id: str, suffix: str) -> str:
        return f"{_FILES_PATH}/{quote(node_id, safe='')}/{suffix}"

    async def list(
        self,
        *,
        offset: int = 0,
        limit: int = 100,
        sort_by: str = "updated_at",
        sort_order: str = "desc",
        keyword: str = "",
        favorite_only: bool = False,
    ) -> dict[str, Any]:
        query: dict[str, Any] = {
            "offset": offset,
            "limit": limit,
            "sort_by": sort_by,
            "sort_order": sort_order,
        }
        if keyword:
            query["keyword"] = keyword
        if favorite_only:
            query["favorite_only"] = "true"
        return await self._request("GET", _WEBSITES_PATH, query=query)

    async def state(self, node_id: str) -> dict[str, Any]:
        return await self._request("GET", self._file_path(node_id, "website-settings"))

    async def traffic(
        self, node_id: str, *, days: int = 7, granularity: str | None = None
    ) -> dict[str, Any]:
        query: dict[str, Any] = {"days": days}
        if granularity:
            query["granularity"] = granularity
        return await self._request(
            "GET", self._file_path(node_id, "traffic"), query=query
        )

    async def rename(self, node_id: str, display_name: str) -> dict[str, Any]:
        return await self._request(
            "PUT",
            self._file_path(node_id, "website-settings/name"),
            body={"display_name": display_name},
        )

    async def check_domain(self, node_id: str, subdomain: str) -> dict[str, Any]:
        return await self._request(
            "POST",
            self._file_path(node_id, "website-settings/alias/check"),
            body={"alias": subdomain},
        )

    async def set_domain(self, node_id: str, subdomain: str) -> dict[str, Any]:
        return await self._request(
            "PUT",
            self._file_path(node_id, "website-settings/alias"),
            body={"alias": subdomain},
        )

    async def unbind_domain(self, node_id: str, subdomain: str) -> dict[str, Any]:
        return await self._request(
            "POST",
            self._file_path(node_id, "website-settings/alias/unbind"),
            body={"alias": subdomain},
        )

    async def unpublish(self, node_id: str) -> dict[str, Any]:
        return await self._request("POST", self._file_path(node_id, "unpublish"))

    async def republish(self, node_id: str) -> dict[str, Any]:
        return await self._request("POST", self._file_path(node_id, "republish"))
