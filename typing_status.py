"""Best-effort Telegram typing indicator, stopped before the answer is delivered."""

import threading
import time


class TypingStatus:
    def __init__(self, api, chat_id, *, interval=4.0):
        self.api, self.chat_id, self.interval = api, chat_id, interval
        self.stop = threading.Event()
        self.thread = None

    def __enter__(self):
        if self.chat_id is not None:
            self.thread = threading.Thread(
                target=self.run, name="telegram-typing", daemon=True
            )
            self.thread.start()
        return self

    def run(self):
        while not self.stop.is_set():
            started = time.monotonic()
            try:
                self.api.call(
                    "sendChatAction", {"chat_id": self.chat_id, "action": "typing"}
                )
            except Exception as exc:  # noqa: BLE001 - optional status, no exception text logged
                if getattr(exc, "code", 0) in {400, 403, 429}:
                    break
            if self.stop.wait(max(0, self.interval - (time.monotonic() - started))):
                break

    def __exit__(self, *exc):
        self.stop.set()
        if self.thread:
            # Telegram transport gives optional chat actions a two-second timeout.
            self.thread.join(timeout=2.5)
