"""Matrix 与账户 REST 请求的单次凭据刷新。"""

from collections.abc import Awaitable, Callable

from .errors import ErrorCategory, MiniMaxError

LOGIN_HINT = "该功能需要 MiniMax 账号授权，请管理员发送 /mmx login 完成绑定"
EXPIRED_HINT = "登录凭据已失效。" + LOGIN_HINT


async def run_with_auth_retry[T](
    region: str,
    token: str,
    *,
    send: Callable[[str, str], Awaitable[T]],
    refresh: Callable[[], Awaitable[tuple[str, str]]] | None,
    empty_hint: str = EXPIRED_HINT,
    retry_hint: str | None = None,
) -> T:
    if not token:
        raise MiniMaxError(ErrorCategory.AUTH, LOGIN_HINT)
    try:
        return await send(region, token)
    except MiniMaxError as exc:
        if exc.category is not ErrorCategory.AUTH or refresh is None:
            raise
        region, token = await refresh()
        if not token:
            raise MiniMaxError(ErrorCategory.AUTH, empty_hint) from exc

    try:
        return await send(region, token)
    except MiniMaxError as exc:
        if exc.category is ErrorCategory.AUTH and retry_hint is not None:
            raise MiniMaxError(ErrorCategory.AUTH, retry_hint) from exc
        raise
