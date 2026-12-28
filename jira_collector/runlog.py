"""One JSON log file per collection and local calendar day."""

from collections.abc import Callable
from datetime import datetime
import json
import os
from uuid import uuid4

from .config import Settings


class RunLog:
    def __init__(self, settings: Settings, *, clock: Callable[[], datetime] | None = None):
        self.settings = settings
        self.run_id = uuid4().hex
        self.clock = clock or datetime.now
        settings.log_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

    def write(self, event: str, **data: object) -> None:
        now = self.clock().astimezone()
        path = self.settings.log_dir / f"{self.settings.profile}-{now.date().isoformat()}.log"
        line = json.dumps(
            {"timestamp": now.isoformat(timespec="seconds"), "collection": self.settings.profile,
             "jira_site_id": self.settings.site_id, "run_id": self.run_id, "event": event, **data},
            ensure_ascii=False,
        ) + "\n"
        fd = os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8", newline="\n") as log:
            log.write(line)
