"""MiniMax API 端点 URL 构建器。"""

from urllib.parse import urlsplit

# API 区域 → 基础地址
REGIONS: dict[str, str] = {
    "global": "https://api.minimax.io",
    "cn": "https://api.minimaxi.com",
}


def chat_endpoint(base: str) -> str:
    """对话端点（Anthropic 兼容格式）。"""
    return f"{base}/anthropic/v1/messages"


def speech_endpoint(base: str) -> str:
    """语音合成端点。"""
    return f"{base}/v1/t2a_v2"


def speech_to_text_endpoint(base: str) -> str:
    """语音转文字端点。"""
    return f"{base}/v1/speech_to_text"


def voices_endpoint(base: str) -> str:
    """音色列表端点。"""
    return f"{base}/v1/get_voice"


def image_endpoint(base: str) -> str:
    """图片生成端点。"""
    return f"{base}/v1/image_generation"


def h3_image_generations_endpoint(base: str) -> str:
    """H3 Image 文生图端点（/v1/images/generations）。"""
    return f"{base}/v1/images/generations"


def h3_image_edits_endpoint(base: str) -> str:
    return f"{base}/v1/images/edits"


def video_gen_endpoint(base: str) -> str:
    """视频生成端点（V1 legacy）。"""
    return f"{base}/v1/video_generation"


def video_gen_v2_endpoint(base: str) -> str:
    """视频生成端点（V2，MiniMax-H3）。"""
    return f"{base}/v2/video_generation"


def video_task_endpoint(base: str, task_id: str) -> str:
    """视频任务查询端点（V1 legacy）。"""
    return f"{base}/v1/query/video_generation?task_id={task_id}"


def video_task_v2_endpoint(base: str, task_id: str) -> str:
    """视频任务查询端点（V2，MiniMax-H3）。"""
    return f"{base}/v2/query/video_generation/{task_id}"

def search_endpoint(base: str) -> str:
    """联网搜索端点。"""
    return f"{base}/v1/coding_plan/search"


def vision_endpoint(base: str) -> str:
    """视觉理解（VLM）端点。"""
    return f"{base}/v1/coding_plan/vlm"


def _is_cn_host(base: str) -> bool:
    host = (urlsplit(base).hostname or "").lower()
    return host in {"minimaxi.com", "minimax.cn"} or host.endswith(
        (".minimaxi.com", ".minimax.cn")
    )


def _api_quota_host(base: str) -> str:
    return "https://api.minimaxi.com" if _is_cn_host(base) else "https://api.minimax.io"


def _www_quota_host(base: str) -> str:
    return "https://www.minimaxi.com" if _is_cn_host(base) else "https://www.minimax.io"


def quota_endpoint(base: str) -> str:
    """Token Plan 额度查询端点（mmx-cli >= 1.0.19 主端点）。"""
    return f"{_api_quota_host(base)}/v1/token_plan/remains"


def account_balance_endpoint(base: str) -> str:
    """账户余额查询端点（sk-api- 开头的 Key，mmx-cli >= 1.0.25）。"""
    return f"{_api_quota_host(base)}/account/query_balance"


def legacy_quota_endpoint(base: str) -> str:
    """旧版 www 子域额度端点，用于兼容仍返回旧路径的部署。"""
    return f"{_www_quota_host(base)}/v1/token_plan/remains"


def legacy_openplatform_quota_endpoint(base: str) -> str:
    """mmx-cli 1.0.16 的 openplatform 额度端点（已被上游移除，仅作回退）。"""
    return f"{_api_quota_host(base)}/v1/api/openplatform/coding_plan/remains"


def quota_endpoints(base: str) -> list[str]:
    """按优先级返回 Token Plan 额度查询候选端点。"""
    return [
        quota_endpoint(base),
        legacy_openplatform_quota_endpoint(base),
        legacy_quota_endpoint(base),
    ]


def file_upload_endpoint(base: str) -> str:
    """文件上传端点（mmx-cli >= 1.0.19）。"""
    return f"{base}/v1/files/upload"


def file_list_endpoint(base: str) -> str:
    """文件列表端点。"""
    return f"{base}/v1/files/list"


def file_delete_endpoint(base: str) -> str:
    """文件删除端点。"""
    return f"{base}/v1/files/delete"


def file_retrieve_endpoint(base: str, file_id: str) -> str:
    """文件信息检索端点。"""
    return f"{base}/v1/files/retrieve?file_id={file_id}"


# OAuth 账号服务区域 → 认证地址（RFC 8628 Device Authorization Grant）
ACCOUNT_ORIGINS: dict[str, str] = {
    "cn": "https://account.minimax.cn",
    "global": "https://account.minimax.io",
}

# Matrix MCP 网关区域 → 基础地址
MATRIX_BASES: dict[str, str] = {
    "cn": "https://agent.minimax.cn",
    "global": "https://agent.minimax.io",
}

OAUTH_CLIENT_ID = "mcode-public"
OAUTH_SCOPE = "agent.default"
OAUTH_AUDIENCE = "agent-backend"
OAUTH_DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"


def _account_origin(region: str) -> str:
    return ACCOUNT_ORIGINS.get(region, ACCOUNT_ORIGINS["cn"])


def oauth_device_code_endpoint(region: str) -> str:
    """OAuth 设备码发起端点。"""
    return f"{_account_origin(region)}/oauth2/device/code"


def oauth_token_endpoint(region: str) -> str:
    """OAuth Token 端点（设备码轮询与刷新）。"""
    return f"{_account_origin(region)}/oauth2/token"


def oauth_revoke_endpoint(region: str) -> str:
    """OAuth Token 撤销端点。"""
    return f"{_account_origin(region)}/oauth2/revoke"


def matrix_mcp_endpoint(region: str, tool: str) -> str:
    """Matrix MCP 工具端点（桌面网关 /mavis 前缀）。"""
    base = MATRIX_BASES.get(region, MATRIX_BASES["cn"])
    return f"{base}/mavis/api/v1/mcp/{tool}"
