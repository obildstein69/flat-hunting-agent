"""Minimal Telegram Bot API client (HTTP only, no extra dependency)."""

from __future__ import annotations

import json
import logging
import os
from typing import Any

import httpx

log = logging.getLogger(__name__)


class Telegram:
    def __init__(self, token: str | None = None, chat_id: str | None = None):
        self.token = token or os.environ.get("TELEGRAM_BOT_TOKEN", "")
        self.chat_id = chat_id or os.environ.get("TELEGRAM_CHAT_ID", "")
        # Only these Telegram user ids may press buttons or send commands
        allowed = os.environ.get("TELEGRAM_ALLOWED_USER_IDS", "")
        self.allowed_users = {int(x) for x in allowed.split(",") if x.strip().isdigit()}
        self._client = httpx.Client(timeout=60)

    @property
    def configured(self) -> bool:
        return bool(self.token and self.chat_id)

    def _call(self, method: str, **params: Any) -> Any:
        url = f"https://api.telegram.org/bot{self.token}/{method}"
        payload = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in params.items() if v is not None}
        r = self._client.post(url, data=payload)
        data = r.json()
        new_chat = (data.get("parameters") or {}).get("migrate_to_chat_id")
        if not data.get("ok") and new_chat and str(params.get("chat_id")) == str(self.chat_id):
            # A Telegram group became a supergroup and got a new id: follow it and retry.
            log.warning("Telegram group moved to chat id %s - update the TELEGRAM_CHAT_ID secret to this value", new_chat)
            self.chat_id = str(new_chat)
            params["chat_id"] = self.chat_id
            payload["chat_id"] = self.chat_id
            data = self._client.post(url, data=payload).json()
        if not data.get("ok"):
            raise RuntimeError(f"Telegram {method} failed: {data.get('description')}")
        return data["result"]

    @staticmethod
    def _markup(buttons: list[list[tuple[str, str]]] | None) -> dict | None:
        """Buttons are (label, data). Data starting with http(s) becomes a link button."""
        if not buttons:
            return None
        return {"inline_keyboard": [[{"text": t, "url": d} if d.startswith(("https://", "http://")) else {"text": t, "callback_data": d}
                                     for t, d in row] for row in buttons]}

    def send(self, text: str, buttons: list[list[tuple[str, str]]] | None = None, disable_preview: bool = True) -> int:
        markup = self._markup(buttons)
        res = self._call("sendMessage", chat_id=self.chat_id, text=text[:4096], parse_mode="HTML",
                         disable_web_page_preview=disable_preview, reply_markup=markup)
        return res["message_id"]

    def send_photo(self, photo_url: str, caption: str, buttons: list[list[tuple[str, str]]] | None = None) -> int:
        markup = self._markup(buttons)
        try:
            res = self._call("sendPhoto", chat_id=self.chat_id, photo=photo_url, caption=caption[:1024],
                             parse_mode="HTML", reply_markup=markup)
            return res["message_id"]
        except RuntimeError:
            # Some agency image hosts refuse Telegram's fetcher: fall back to text
            return self.send(caption, buttons)

    def send_album(self, photo_urls: list[str]) -> bool:
        """Send up to 10 photos as one album. Returns False if Telegram could not fetch them."""
        urls = photo_urls[:10]
        if len(urls) < 2:
            return False
        try:
            self._call("sendMediaGroup", chat_id=self.chat_id, media=[{"type": "photo", "media": u} for u in urls])
            return True
        except RuntimeError as exc:
            log.warning("album failed (%d photos): %s", len(urls), exc)
            return False

    def send_card(self, text: str, photo_urls: list[str], buttons: list[list[tuple[str, str]]] | None = None) -> int:
        """A flat: its photos as one album, then the details with buttons underneath.

        Telegram albums cannot carry buttons, so the details follow as their own
        message. With a single photo, the details are its caption.
        """
        if len(photo_urls) >= 2 and self.send_album(photo_urls):
            return self.send(text, buttons)
        if photo_urls and len(text) <= 1024:
            return self.send_photo(photo_urls[0], text, buttons)
        return self.send(text, buttons)

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        try:
            self._call("answerCallbackQuery", callback_query_id=callback_id, text=text[:200])
        except RuntimeError as exc:
            log.debug("answerCallbackQuery: %s", exc)

    def get_updates(self, offset: int | None, timeout: int = 50) -> list[dict]:
        return self._call("getUpdates", offset=offset, timeout=timeout, allowed_updates=["message", "callback_query"])

    def is_allowed(self, user_id: int | None, chat_id: int | str | None) -> bool:
        """Updates must come from the configured chat, and from a listed user when a list is set."""
        if user_id is None or str(chat_id) != str(self.chat_id):
            return False
        return user_id in self.allowed_users if self.allowed_users else True
