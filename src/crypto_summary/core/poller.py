"""サーバー内で一定間隔に処理を回すバックグラウンドスレッドの共通部分。

取り込みフォルダの走査（core/inbox.py）と取引所 API の自動同期（core/api_sync.py）が使う。
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class BackgroundPoller:
    """run_once() を interval 秒ごとに呼ぶ。

    複数プロセス（uvicorn のワーカー）で同じディレクトリを見る構成に備え、
    lock_path の排他ロックを取れた 1 プロセスだけが走る。
    """

    thread_name = "poller"
    busy_reason = "別のプロセスが実行しています"

    def __init__(self, interval: int, lock_path: Path | None = None) -> None:
        self.interval = max(1, int(interval))
        self.lock_path = lock_path
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock_fh = None
        self.active = False
        self.reason: str | None = None
        self.last_run: str | None = None
        self.runs = 0

    def run_once(self) -> Any:
        raise NotImplementedError

    def _mark_run(self) -> None:
        self.last_run = datetime.now(timezone.utc).isoformat()
        self.runs += 1

    def _acquire_lock(self) -> bool:
        if self.lock_path is None:
            return True
        try:
            import fcntl
        except ImportError:  # Windows: ロック無しで動かす
            return True
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(self.lock_path, "a+")
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.reason = self.busy_reason
            return False
        self._lock_fh = fh
        return True

    def start(self) -> bool:
        if self._thread is not None:
            return self.active
        if not self._acquire_lock():
            return False
        self.active = True
        self._thread = threading.Thread(target=self._loop, name=self.thread_name, daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        if self._lock_fh is not None:
            try:
                self._lock_fh.close()
            except OSError:
                pass
            self._lock_fh = None
        self.active = False

    def _loop(self) -> None:
        while not self._stop.is_set():
            self.run_once()
            self._stop.wait(self.interval)

    def info(self) -> dict[str, Any]:
        return {
            "active": self.active,
            "interval": self.interval,
            "reason": self.reason,
            "last_run": self.last_run,
            "runs": self.runs,
        }
