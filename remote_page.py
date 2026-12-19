"""Panel routes in remote mode: forward every request to the standalone program.

插件在 remote 模式下不打开本地库，面板请求经桥接转发给独立程序处理，
返回体与本地实现保持一致，因此前端无需改动。
"""

from __future__ import annotations

from .page_api import PAGE_API_PREFIX, _astrbot_request

ROUTES = (
    ("stats", "GET"),
    ("l0", "GET"),
    ("l1", "GET"),
    ("l2", "GET"),
    ("raw_logs", "GET"),
    ("relationship", "GET"),
    ("tasks", "GET"),
    ("archives", "GET"),
    ("l0_update", "POST"),
    ("l0_simplify", "POST"),
    ("l0_summarize", "POST"),
    ("l0_move", "POST"),
    ("l0_delete", "POST"),
    ("l1_delete", "POST"),
    ("l2_delete", "POST"),
)


async def _payload():
    request = _astrbot_request()
    params = {}
    try:
        args = getattr(request, "args", None)
        if args:
            params = {k: args.get(k) for k in args}
    except Exception:
        params = {}
    data = None
    if getattr(request, "method", "GET") == "POST":
        for getter in ("get_json", "json"):
            try:
                value = getattr(request, getter)
                value = value() if callable(value) else value
                if hasattr(value, "__await__"):
                    value = await value
                if value is not None:
                    data = value
                    break
            except Exception:
                continue
    return params, data


class RemotePageApi:
    def __init__(self, plugin) -> None:
        self.plugin = plugin

    def register_routes(self) -> None:
        register = self.plugin.context.register_web_api
        for suffix, method in ROUTES:
            register(
                f"{PAGE_API_PREFIX}/{suffix}",
                self._handler(suffix, method),
                [method],
                f"Cyrene {suffix} (remote)",
            )

    def _handler(self, suffix, method):
        async def handler():
            params, data = await _payload()
            return await self.plugin.remote_memory.page(
                method, suffix, params=params, data=data
            )

        return handler
