"""Deliver pending listings and acknowledge only confirmed Telegram sends."""
import configparser
import logging
import os
import time

import requests
from dotenv import load_dotenv
from processor import _load_pending, _load_sent_hashes, _save_pending, _save_sent_hashes

load_dotenv()
logger = logging.getLogger(__name__)
config = configparser.ConfigParser()
config.read(os.path.join(os.path.dirname(__file__), "pipeline.cfg"))


def _deliver(url, payload):
    for attempt in range(3):
        try:
            response = requests.post(url, json=payload, timeout=10)
        except requests.exceptions.RequestException as exc:
            # A connection failure may have an ambiguous delivery outcome.
            # Never print a token-bearing URL or raw exception.
            logger.warning("Telegram request failed (%s)", type(exc).__name__)
            return False
        if response.status_code == 200:
            try:
                if response.json().get("ok") is True:
                    return True
            except (ValueError, AttributeError):
                pass
            logger.error("Telegram response did not confirm delivery")
            return False
        if response.status_code == 429:
            try:
                retry_after = int(response.headers.get("Retry-After", 30))
            except (ValueError, TypeError):
                retry_after = 30
            if attempt < 2:
                time.sleep(max(1, min(retry_after, 60)))
                continue
        elif 500 <= response.status_code < 600 and attempt < 2:
            time.sleep(5 * (attempt + 1))
            continue
        logger.error("Telegram rejected delivery (HTTP %s)", response.status_code)
        return False
    return False


def notifier():
    pending = _load_pending()
    sent = _load_sent_hashes()
    remaining = {item["hash"]: item for item in pending if item["hash"] not in sent}
    if not remaining:
        _save_pending([])
        logger.info("No new messages to send")
        return

    chat_id = config.get("telegram", "chat_id", fallback="")
    token = os.getenv("TELEGRAM_API_KEY")
    if not token or not chat_id:
        raise ValueError("Telegram requires API key and chat ID")
    url = "https://api.telegram.org/bot" + token + "/sendMessage"

    total = len(remaining)
    for idx, (job_hash, job) in enumerate(list(remaining.items()), start=1):
        if _deliver(url, {"chat_id": chat_id, "text": job["text"]}):
            sent.add(job_hash)
            _save_sent_hashes(sent)
            del remaining[job_hash]
            _save_pending(list(remaining.values()))
            logger.info("Confirmed Telegram message %s/%s", idx, total)
        else:
            logger.error("Telegram message %s/%s unacknowledged; retained for retry", idx, total)
        if idx < total:
            time.sleep(20)

    if remaining:
        raise RuntimeError(f"{len(remaining)} Telegram messages remain unacknowledged")


if __name__ == "__main__":
    notifier()
