"""Transporte del bot mediante la API HTTPS de Telegram."""

from typing import Any

import httpx


class TelegramError(RuntimeError):
    """Error de Telegram sin incluir el token, la URL ni el contenido del chat."""

    def __init__(self, method: str, code: int = 0, retry_after: int = 0) -> None:
        super().__init__(f"{method} ({code or 'conexión'})")
        self.retry_after = retry_after


class TelegramAPI:
    def __init__(self, client: httpx.AsyncClient, token: str) -> None:
        self.client = client
        self.token = token

    async def call(self, method: str, **data: Any) -> Any:
        try:
            response = await self.client.post(
                f"https://api.telegram.org/bot{self.token}/{method}", json=data
            )
            body = response.json()
        except (httpx.HTTPError, ValueError):
            raise TelegramError(method) from None
        if not isinstance(body, dict) or not body.get("ok"):
            parameters = body.get("parameters", {}) if isinstance(body, dict) else {}
            raise TelegramError(method, response.status_code, parameters.get("retry_after", 0))
        return body["result"]


    async def download(self, file_id: str) -> bytes:
        file = await self.call("getFile", file_id=file_id)
        try:
            response = await self.client.get(
                f"https://api.telegram.org/file/bot{self.token}/{file['file_path']}"
            )
            response.raise_for_status()
        except (httpx.HTTPError, KeyError):
            raise TelegramError("download") from None
        return response.content
