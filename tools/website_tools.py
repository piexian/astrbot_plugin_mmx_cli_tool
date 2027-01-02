"""托管网站和域名管理 FunctionTools。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from astrbot.api import FunctionTool, logger
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext

from ..mmx.websites import (
    WebsiteAPI,
    availability_label,
    normalize_state,
    normalize_traffic,
    normalize_website,
)
from .result import tool_result
from .schema import boolean_param, integer_param, object_parameters, string_param

_SUBDOMAIN_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")


def _admin_error(context: ContextWrapper[AstrAgentContext]) -> str | None:
    event = getattr(getattr(context, "context", None), "event", None)
    if event is not None and event.is_admin():
        return None
    return "托管网站管理工具仅管理员可用。"


def _error(message: str, hint: str = "") -> ToolExecResult:
    result: dict[str, Any] = {"ok": False, "error": message}
    if hint:
        result["hint"] = hint
    return tool_result(json.dumps(result, ensure_ascii=False))


def _success(data: dict[str, Any], warnings: list[str] | None = None) -> ToolExecResult:
    result: dict[str, Any] = {"ok": True, "data": data}
    if warnings:
        result["warnings"] = warnings
    return tool_result(json.dumps(result, ensure_ascii=False))


def _unknown_warnings(kwargs: dict[str, Any], allowed: set[str]) -> list[str]:
    return [f"已忽略不支持的参数 {name}" for name in sorted(set(kwargs) - allowed)]


def _business_error(response: dict[str, Any], operation: str) -> str | None:
    code = response.get("code")
    if type(code) is not int or code == 0:
        return None
    if code == 17 and "解绑" in operation:
        return "当前托管网站不支持解绑域名。"
    if code == 20 and "域名" in operation:
        return "托管网站已达到域名数量上限。"
    return f"{operation}失败，服务返回业务错误码 {code}。"


@dataclass
class WebsiteReadTool(FunctionTool):
    def __init__(self, api: WebsiteAPI):
        super().__init__(
            name="mmx_website_read",
            description=(
                "列出已托管的网站，或查看一个网站的状态、主域名、副域名和域名上限。"
                "仅管理员可用，需要先登录 MiniMax Code。"
            ),
            parameters=object_parameters(
                {
                    "nodeId": string_param("网站 node_id。提供后查看单个网站详情。"),
                    "offset": integer_param("列表偏移量，范围 0 到 2147483647。"),
                    "limit": integer_param("列表数量，范围 1 到 100。"),
                    "sortBy": string_param(
                        "列表排序字段，只支持 updated_at 或 deployed_at。"
                    ),
                    "sortOrder": string_param("排序方向，只支持 asc 或 desc。"),
                    "keyword": string_param("按网站名称或地址筛选。"),
                    "favoriteOnly": boolean_param("只返回收藏网站。"),
                }
            ),
        )
        self._api = api

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs: Any
    ) -> ToolExecResult:
        if error := _admin_error(context):
            return _error(error)
        warnings = _unknown_warnings(
            kwargs,
            {
                "nodeId",
                "offset",
                "limit",
                "sortBy",
                "sortOrder",
                "keyword",
                "favoriteOnly",
            },
        )
        node_id = ""
        if "nodeId" in kwargs:
            raw_node_id = kwargs["nodeId"]
            if isinstance(raw_node_id, str):
                node_id = raw_node_id.strip()
                if not node_id:
                    warnings.append("已忽略无效的 nodeId")
            else:
                warnings.append("已忽略无效的 nodeId")
        if node_id:
            ignored = {
                name
                for name in (
                    "offset",
                    "limit",
                    "sortBy",
                    "sortOrder",
                    "keyword",
                    "favoriteOnly",
                )
                if name in kwargs
            }
            warnings.extend(
                f"查看详情时已忽略列表参数 {name}" for name in sorted(ignored)
            )
        try:
            if node_id:
                response = await self._api.state(node_id)
                if error := _business_error(response, "托管网站详情查询"):
                    return _error(error)
                data = {"state": normalize_state(response.get("state"))}
            else:
                offset = kwargs.get("offset", 0)
                limit = kwargs.get("limit", 100)
                sort_by = kwargs.get("sortBy", "updated_at")
                sort_order = kwargs.get("sortOrder", "desc")
                if (
                    isinstance(offset, bool)
                    or not isinstance(offset, int)
                    or not 0 <= offset <= 2_147_483_647
                ):
                    warnings.append("已忽略无效的 offset，使用 0")
                    offset = 0
                if (
                    isinstance(limit, bool)
                    or not isinstance(limit, int)
                    or not 1 <= limit <= 100
                ):
                    warnings.append("已忽略无效的 limit，使用 100")
                    limit = 100
                if sort_by not in ("updated_at", "deployed_at"):
                    warnings.append("已忽略无效的 sortBy，使用 updated_at")
                    sort_by = "updated_at"
                if sort_order not in ("asc", "desc"):
                    warnings.append("已忽略无效的 sortOrder，使用 desc")
                    sort_order = "desc"
                keyword = kwargs.get("keyword", "")
                if not isinstance(keyword, str):
                    warnings.append("已忽略无效的 keyword")
                    keyword = ""
                else:
                    keyword = keyword.strip()
                favorite_only = kwargs.get("favoriteOnly", False)
                if not isinstance(favorite_only, bool):
                    warnings.append("已忽略无效的 favoriteOnly，使用 false")
                    favorite_only = False
                response = await self._api.list(
                    offset=offset,
                    limit=limit,
                    sort_by=sort_by,
                    sort_order=sort_order,
                    keyword=keyword,
                    favorite_only=favorite_only,
                )
                if error := _business_error(response, "托管网站列表查询"):
                    return _error(error)
                websites = [
                    normalize_website(raw)
                    for raw in response.get("websites", [])
                    if isinstance(raw, dict)
                ]
                data = {
                    "websites": websites,
                    "total": response.get("total", len(websites)),
                    "has_more": response.get("has_more") is True,
                }
            return _success(data, warnings)
        except Exception as exc:
            logger.error(f"[mmx] 托管网站查询失败: {exc}")
            return _error(f"托管网站查询失败: {exc}")


def _validate_domain_arguments(
    kwargs: dict[str, Any],
) -> tuple[str, str, str | None, list[str]] | str:
    raw_action = kwargs.get("action")
    action = raw_action.strip().lower() if isinstance(raw_action, str) else ""
    raw_subdomain = kwargs.get("subdomain")
    subdomain = raw_subdomain.strip().lower() if isinstance(raw_subdomain, str) else ""
    if action not in {"check", "set", "unbind"}:
        return "action 必须是 check、set 或 unbind。"
    if not _SUBDOMAIN_RE.fullmatch(subdomain):
        return "subdomain 必须是合法的子域名标签，例如 my-site。"
    warnings = _unknown_warnings(kwargs, {"action", "subdomain", "nodeId"})
    node_id: str | None = None
    if "nodeId" in kwargs:
        raw_node_id = kwargs["nodeId"]
        if isinstance(raw_node_id, str):
            node_id = raw_node_id.strip() or None
            if not node_id:
                warnings.append("已忽略无效的 nodeId")
        elif action == "check":
            warnings.append("已忽略无效的 nodeId")
        else:
            return "set 和 unbind 的 nodeId 必须是非空字符串。"
    if action != "check" and not node_id:
        return "set 和 unbind 必须提供 nodeId。"
    return action, subdomain, node_id, warnings


@dataclass
class WebsiteDomainTool(FunctionTool):
    def __init__(self, api: WebsiteAPI):
        super().__init__(
            name="mmx_website_domain",
            description=(
                "检查、绑定、切换或解绑托管网站域名。action 为 check、set 或 unbind。"
                "仅管理员可用，需要先登录 MiniMax Code。"
            ),
            parameters=object_parameters(
                {
                    "action": string_param("操作：check、set 或 unbind。"),
                    "subdomain": string_param(
                        "子域名标签，例如 my-site，不要填写完整 URL。"
                    ),
                    "nodeId": string_param(
                        "网站 node_id。check 可以省略，set 和 unbind 必须提供。"
                    ),
                },
                required=["action", "subdomain"],
            ),
        )
        self._api = api

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs: Any
    ) -> ToolExecResult:
        if error := _admin_error(context):
            return _error(error)
        parsed = _validate_domain_arguments(kwargs)
        if isinstance(parsed, str):
            return _error(parsed)
        action, subdomain, node_id, warnings = parsed
        try:
            if action == "check":
                response = await self._api.check_domain(node_id or "", subdomain)
                code = response.get("code")
                if type(code) is int and code not in (0, 9):
                    return _error(f"域名检查失败，服务返回业务错误码 {code}。")
                data: dict[str, Any] = {
                    "action": action,
                    "subdomain": subdomain,
                    "custom_domain_supported": code != 9,
                    "availability": availability_label(response.get("availability")),
                }
                if "binding" in response:
                    data["binding"] = response["binding"]
            else:
                assert node_id is not None
                response = await (
                    self._api.set_domain(node_id, subdomain)
                    if action == "set"
                    else self._api.unbind_domain(node_id, subdomain)
                )
                if error := _business_error(response, "托管网站域名操作"):
                    return _error(error)
                data = {
                    "action": action,
                    "node_id": node_id,
                    "subdomain": subdomain,
                    "state": normalize_state(response.get("state")),
                }
            return _success(data, warnings)
        except Exception as exc:
            logger.error(f"[mmx] 托管网站域名操作失败: {exc}")
            return _error(f"托管网站域名操作失败: {exc}")


@dataclass
class WebsiteRenameTool(FunctionTool):
    def __init__(self, api: WebsiteAPI):
        super().__init__(
            name="mmx_website_rename",
            description="修改托管网站显示名称，不改变访问域名。仅管理员可用，需要先登录 MiniMax Code。",
            parameters=object_parameters(
                {
                    "nodeId": string_param("网站 node_id。"),
                    "displayName": string_param("新的非空网站显示名称。"),
                },
                required=["nodeId", "displayName"],
            ),
        )
        self._api = api

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs: Any
    ) -> ToolExecResult:
        if error := _admin_error(context):
            return _error(error)
        raw_node_id = kwargs.get("nodeId")
        raw_display_name = kwargs.get("displayName")
        if not isinstance(raw_node_id, str) or not raw_node_id.strip():
            return _error("nodeId 必须是非空字符串。")
        if not isinstance(raw_display_name, str) or not raw_display_name.strip():
            return _error("displayName 必须是非空字符串。")
        node_id = raw_node_id.strip()
        display_name = raw_display_name.strip()
        warnings = _unknown_warnings(kwargs, {"nodeId", "displayName"})
        try:
            response = await self._api.rename(node_id, display_name)
            if error := _business_error(response, "托管网站改名"):
                return _error(error)
            return _success(
                {
                    "node_id": node_id,
                    "display_name": display_name,
                    "state": normalize_state(response.get("state")),
                },
                warnings,
            )
        except Exception as exc:
            logger.error(f"[mmx] 托管网站改名失败: {exc}")
            return _error(f"托管网站改名失败: {exc}")


@dataclass
class WebsiteTrafficTool(FunctionTool):
    def __init__(self, api: WebsiteAPI):
        super().__init__(
            name="mmx_website_traffic",
            description=(
                "查询托管网站的访问流量和热门路径。days 只支持 7 或 30，"
                "granularity 只支持 hour 或 day。仅管理员可用，需要先登录 MiniMax Code。"
            ),
            parameters=object_parameters(
                {
                    "nodeId": string_param("网站 node_id。"),
                    "days": integer_param("统计天数，只支持 7 或 30，默认 7。"),
                    "granularity": string_param("统计粒度，只支持 hour 或 day。"),
                },
                required=["nodeId"],
            ),
        )
        self._api = api

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs: Any
    ) -> ToolExecResult:
        if error := _admin_error(context):
            return _error(error)
        raw_node_id = kwargs.get("nodeId")
        if not isinstance(raw_node_id, str) or not raw_node_id.strip():
            return _error("nodeId 必须是非空字符串。")
        node_id = raw_node_id.strip()
        warnings = _unknown_warnings(kwargs, {"nodeId", "days", "granularity"})
        days = kwargs.get("days", 7)
        if isinstance(days, bool) or not isinstance(days, int) or days not in (7, 30):
            warnings.append("已忽略无效的 days，使用 7")
            days = 7
        granularity = kwargs.get("granularity")
        if granularity is not None and granularity not in ("hour", "day"):
            warnings.append("已忽略无效的 granularity")
            granularity = None
        try:
            response = await self._api.traffic(
                node_id, days=days, granularity=granularity
            )
            if error := _business_error(response, "托管网站流量查询"):
                return _error(error)
            return _success(
                {
                    "node_id": node_id,
                    "days": days,
                    "granularity": granularity,
                    "traffic": normalize_traffic(response),
                },
                warnings,
            )
        except Exception as exc:
            logger.error(f"[mmx] 托管网站流量查询失败: {exc}")
            return _error(f"托管网站流量查询失败: {exc}")


@dataclass
class WebsiteLifecycleTool(FunctionTool):
    def __init__(self, api: WebsiteAPI):
        super().__init__(
            name="mmx_website_lifecycle",
            description=(
                "取消发布或重新发布已有的托管网站。action 支持 unpublish、republish 和 publish，"
                "其中 publish 使用重新发布接口。仅管理员可用，需要先登录 MiniMax Code。"
            ),
            parameters=object_parameters(
                {
                    "action": string_param("操作：unpublish、republish 或 publish。"),
                    "nodeId": string_param("网站 node_id。"),
                },
                required=["action", "nodeId"],
            ),
        )
        self._api = api

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs: Any
    ) -> ToolExecResult:
        if error := _admin_error(context):
            return _error(error)
        raw_action = kwargs.get("action")
        raw_node_id = kwargs.get("nodeId")
        action = raw_action.strip().lower() if isinstance(raw_action, str) else ""
        if action not in {"unpublish", "republish", "publish"}:
            return _error("action 必须是 unpublish、republish 或 publish。")
        if not isinstance(raw_node_id, str) or not raw_node_id.strip():
            return _error("nodeId 必须是非空字符串。")
        node_id = raw_node_id.strip()
        warnings = _unknown_warnings(kwargs, {"action", "nodeId"})
        try:
            response = await (
                self._api.unpublish(node_id)
                if action == "unpublish"
                else self._api.republish(node_id)
            )
            if error := _business_error(response, "托管网站发布状态操作"):
                return _error(error)
            data: dict[str, Any] = {"action": action, "node_id": node_id}
            if isinstance(response.get("state"), dict):
                data["state"] = normalize_state(response["state"])
            if action == "publish":
                warnings.append("publish 已使用现有网站的 republish 接口")
            return _success(data, warnings)
        except Exception as exc:
            logger.error(f"[mmx] 托管网站发布状态操作失败: {exc}")
            return _error(f"托管网站发布状态操作失败: {exc}")
