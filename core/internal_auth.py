"""Учебный контур аутентифицирует внутренние HTTP-вызовы общим секретом."""
from __future__ import annotations

import hmac
import os
import secrets

from starlette.requests import Request
from starlette.responses import JSONResponse

from core import config

HEADER = "X-Internal-Token"


_TOKEN_FILE = config.ROOT / ".local-service-token"


def provision() -> None:
    """Общий секрет чистого стенда. Существующую настройку не заменяем."""
    if os.environ.get("INTERNAL_SERVICE_TOKEN"):
        return
    try:
        fd = os.open(_TOKEN_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        if not headers():
            raise ValueError("Пустой файл внутреннего токена")
        return
    with os.fdopen(fd, "w") as stream:
        stream.write(secrets.token_urlsafe(32))


def headers() -> dict[str, str]:
    token = os.environ.get("INTERNAL_SERVICE_TOKEN", "")
    if not token:
        try:
            token = _TOKEN_FILE.read_text().strip()
        except FileNotFoundError:
            return {}
    return {HEADER: token} if token else {}


def authorized(request: Request) -> bool:
    expected = headers().get(HEADER)
    provided = request.headers.get(HEADER)
    return bool(expected and provided and hmac.compare_digest(expected.encode(), provided.encode()))


def _local(request: Request) -> bool:
    """Только локальные клиенты учебного стенда с автоматически созданным секретом."""
    return bool(
        not os.environ.get("INTERNAL_SERVICE_TOKEN") and headers()
        and HEADER not in request.headers and "authorization" not in request.headers
        and "origin" not in request.headers and "sec-fetch-site" not in request.headers
        and request.client and request.client.host == "127.0.0.1"
        and request.url.hostname in {"localhost", "127.0.0.1"}
    )


def local_demo(request: Request) -> bool:
    return _local(request) and (
        request.method == "GET" or request.headers.get("content-type", "").split(";")[0] == "application/json"
    )


def local_reset(request: Request) -> bool:
    return (
        _local(request) and request.method == "POST"
        and request.headers.getlist("host") in ([f"localhost:{config.STAND_PORT}"], [f"127.0.0.1:{config.STAND_PORT}"])
        and not any(k.startswith("x-forwarded") or k in {"forwarded", "via", "x-real-ip", "proxy-authorization"}
                    for k in request.headers)
    )


def unauthorized() -> JSONResponse:
    return JSONResponse({"error": "internal_auth_required"}, status_code=401)


if __name__ == "__main__":
    provision()
