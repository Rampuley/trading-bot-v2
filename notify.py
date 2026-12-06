"""Notifikasi Telegram opsional. Kalau token kosong, fungsi ini diam saja."""
import logging
import os

import requests

log = logging.getLogger("notify")


def send(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return
    try:
        requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                      data={"chat_id": chat_id, "text": text}, timeout=10)
    except requests.RequestException as e:
        log.warning("Telegram gagal: %s", type(e).__name__)
