import asyncio

import httpx


class TelegramAPIError(RuntimeError):
    pass


class TelegramBotAPI:
    def __init__(self, token: str):
        self._base_url = f"https://api.telegram.org/bot{token}/"
        self._client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0))

    async def close(self) -> None:
        await self._client.aclose()

    async def call(self, method: str, payload: dict | None = None):
        for attempt in range(4):
            try:
                response = await self._client.post(self._base_url + method, json=payload or {})
            except httpx.RequestError:
                if attempt == 3:
                    raise TelegramAPIError("Telegram API request failed") from None
                await asyncio.sleep(min(2**attempt, 8))
                continue

            try:
                result = response.json()
            except ValueError:
                result = {}
            if response.status_code == 429 or response.status_code >= 500:
                if attempt < 3:
                    retry_after = result.get("parameters", {}).get("retry_after", 2**attempt)
                    await asyncio.sleep(min(max(int(retry_after), 1), 30))
                    continue
            if not response.is_success or not result.get("ok"):
                description = result.get("description", "Telegram API request failed")
                raise TelegramAPIError(str(description)[:200])
            return result.get("result")
        raise TelegramAPIError("Telegram API retry limit reached")

    async def set_webhook(self, url: str, secret: str) -> None:
        await self.call("setWebhook", {"url": url, "secret_token": secret, "allowed_updates": ["message"]})

    async def delete_webhook(self) -> None:
        await self.call("deleteWebhook", {"drop_pending_updates": False})

    async def set_commands(self, commands: list[dict]) -> None:
        await self.call("setMyCommands", {"commands": commands})

    async def send_message(self, chat_id: int, text: str):
        return await self.call("sendMessage", {"chat_id": chat_id, "text": text, "disable_web_page_preview": True})

    async def copy_message(self, chat_id: int, from_chat_id: int, message_id: int):
        return await self.call("copyMessage", {
            "chat_id": chat_id,
            "from_chat_id": from_chat_id,
            "message_id": message_id,
        })

    async def delete_message(self, chat_id: int, message_id: int):
        return await self.call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})