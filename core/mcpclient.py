"""Клиентская сторона MCP: соединения сессии и вызовы с JWT.

На каждую сессию — свои HTTP-соединения с MCP-серверами; в каждый запрос
вкладывается Authorization: Bearer <JWT> текущего пользователя (заголовок
ставится один раз в параметры соединения — он уходит и в подключение, и в
запрос списка инструментов, и в каждый вызов).

Для исполнения действия HTTP-аутентификация повторяет только запрос,
отклонённый сервером на входе с Bearer 401. Неопределённый исход
возвращается оркестратору, который может сверить сохранённый результат.
"""
from __future__ import annotations

import asyncio
import json

try:
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    import httpx

from agents.mcp import MCPServerStreamableHttp
from mcp.shared.exceptions import MCPError

from actions.contracts import ACTION_ERROR_CODE
from core import action_channel, config, internal_auth
from core.server_auth import FORBIDDEN_CODE


def _client_factory(headers=None, timeout=None, auth=None, **kwargs):
    """httpx-клиент соединения: мимо системного прокси (trust_env=False)."""
    return httpx.AsyncClient(headers=headers, timeout=timeout, auth=auth, trust_env=False)


class _ActionAuth(httpx.Auth):
    """Перевыпустить JWT только после подтверждённого отказа HTTP-аутентификации."""

    def __init__(self, tokens, resource_key: str) -> None:
        self.tokens = tokens
        self.resource_key = resource_key

    async def async_auth_flow(self, request):
        token = await self.tokens.get(self.resource_key)
        request.headers["Authorization"] = f"Bearer {token}"
        response = yield request
        challenge = response.headers.get("WWW-Authenticate", "").split()
        if response.status_code == 401 and challenge and challenge[0].lower() == "bearer":
            token = await self.tokens.refresh(self.resource_key)
            request.headers["Authorization"] = f"Bearer {token}"
            yield request


class McpPool:
    """Соединения сессии с набором MCP-серверов (resource_key → сервер)."""

    def __init__(self, tokens, resource_keys: tuple[str, ...] = ("crm", "billing", "kb", "actions")) -> None:
        self.tokens = tokens
        self.resource_keys = resource_keys
        self._servers: dict[str, MCPServerStreamableHttp] = {}
        self._action_connection_needs_recovery = False
        self._tools: dict[str, tuple[str, object]] = {}  # имя → (resource_key, Tool)

    async def connect(self) -> None:
        for key in self.resource_keys:
            await self._connect(key)
        for key, server in self._servers.items():
            for tool in await server.list_tools():
                self._tools[tool.name] = (key, tool)

    async def _connect(self, key: str) -> MCPServerStreamableHttp:
        params = {"url": self._url(key), "httpx_client_factory": _client_factory}
        if key == "actions":
            params.update(timeout=config.ACTION_MCP_TIMEOUT_SEC, sse_read_timeout=config.ACTION_MCP_TIMEOUT_SEC,
                          auth=_ActionAuth(self.tokens, key))
            server = MCPServerStreamableHttp(params=params, client_session_timeout_seconds=config.ACTION_MCP_TIMEOUT_SEC)
        else:
            token = await self.tokens.get(key)
            params["headers"] = {"Authorization": f"Bearer {token}"}
            server = MCPServerStreamableHttp(params=params)
        await server.__aenter__()
        self._servers[key] = server
        if key == "actions":
            self._action_connection_needs_recovery = False
        return server

    def _url(self, key: str) -> str:
        if key == "actions":
            return f"{config.ACTIONS_URL}/actions/mcp"
        return f"{config.STAND_URL}/{key}/mcp"

    def tool_names(self) -> list[str]:
        return sorted(self._tools)

    def resource_of(self, name: str) -> str:
        """Какому серверу принадлежит инструмент."""
        return self._tools[name][0]

    def tool_schema(self, name: str) -> dict:
        tool = self._tools[name][1]
        schema = getattr(tool, "input_schema", None) or tool.inputSchema
        return dict(schema)

    def tool_description(self, name: str) -> str:
        return self._tools[name][1].description or name

    async def call(self, resource_key: str, tool_name: str, args: dict | None = None) -> dict:
        """Вызов инструмента с одной попыткой самовосстановления.

        Транспортная ошибка (включая 401 истёкшего токена) → refresh +
        переподключение + один повтор. Ошибки самого инструмента
        (например forbidden по роли) возвращаются вызывающему.
        """
        channel = action_channel.current.get()
        if channel and tool_name in {"execute_action", "create_ticket"}:
            async with asyncio.timeout(config.ACTION_CALL_TIMEOUT_SEC):
                return await self._internal_call(tool_name, args, channel)
        if tool_name == "execute_action":
            return await self._execute_action(resource_key, tool_name, args)
        can_retry = tool_name != "create_ticket" or bool(args and args.get("idempotency_key"))
        try:
            return await self._call_once(resource_key, tool_name, args)
        except MCPError as e:
            if not can_retry or e.code in {ACTION_ERROR_CODE, FORBIDDEN_CODE}:
                raise  # отказ самого инструмента (например, по роли) — не транспорт
            return await self._recover_and_retry(resource_key, tool_name, args)
        except Exception:
            if not can_retry:
                raise
            return await self._recover_and_retry(resource_key, tool_name, args)

    async def _internal_call(self, name: str, args: dict | None, channel: action_channel.Channel) -> dict:
        # Не меняем заголовки общего пула и не повторяем запрос с неизвестным результатом.
        headers = {**internal_auth.headers(), action_channel.GENERATION: str(channel.generation),
                   action_channel.ATTEMPT: channel.attempt}
        params = {"url": f"{config.ACTIONS_URL}/internal-actions/mcp", "headers": headers,
                  "httpx_client_factory": _client_factory, "auth": _ActionAuth(self.tokens, "actions"),
                  "timeout": config.ACTION_MCP_TIMEOUT_SEC, "sse_read_timeout": config.ACTION_MCP_TIMEOUT_SEC}
        async with MCPServerStreamableHttp(params=params, client_session_timeout_seconds=config.ACTION_MCP_TIMEOUT_SEC) as server:
            return self._decode(await server.call_tool(name, args or {}))

    async def _execute_action(self, resource_key: str, tool_name: str, args: dict | None) -> dict:
        try:
            async with asyncio.timeout(config.ACTION_CALL_TIMEOUT_SEC):
                if self._action_connection_needs_recovery:
                    await self._disconnect(resource_key)
                    await self._connect(resource_key)
                return await self._call_once(resource_key, tool_name, args)
        except MCPError as exc:
            if exc.code not in {ACTION_ERROR_CODE, FORBIDDEN_CODE}:
                self._action_connection_needs_recovery = True
            raise
        except Exception:
            # В этом вызове исход неизвестен. Переподключение нужно только
            # для следующей операции, которая получит разрешение отдельно.
            self._action_connection_needs_recovery = True
            raise

    async def _recover_and_retry(self, resource_key: str, tool_name: str, args: dict | None) -> dict:
        await self.tokens.refresh(resource_key)
        await self._disconnect(resource_key)
        await self._connect(resource_key)
        return await self._call_once(resource_key, tool_name, args)

    async def _disconnect(self, resource_key: str) -> None:
        old = self._servers.pop(resource_key, None)
        if old is not None:
            try:
                await old.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001 — закрытие не должно ронять сессию
                pass

    async def _call_once(self, resource_key: str, tool_name: str, args: dict | None) -> dict:
        result = await self._servers[resource_key].call_tool(tool_name, args or {})
        return self._decode(result)

    @staticmethod
    def _decode(result) -> dict:
        text = result.content[0].text if result.content else "{}"
        try:
            return json.loads(text)
        except (TypeError, ValueError):
            return {"raw": text}

    async def close(self) -> None:
        servers, self._servers = self._servers, {}
        for server in servers.values():
            try:
                await server.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001 — закрытие не должно ронять сессию
                pass
