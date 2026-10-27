"""日志：一份人类可读的文本日志 + 一份结构化 JSONL（便于事后统计和排错）。"""
from __future__ import annotations

import json
import logging
import sys
import time
from pathlib import Path

_LOGGER_NAME = "xianyu"


class JsonlHandler(logging.Handler):
    def __init__(self, path: Path):
        super().__init__()
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, record: logging.LogRecord) -> None:
        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "event": getattr(record, "event", "-"),
            "msg": record.getMessage(),
        }
        data = getattr(record, "data", None)
        if data:
            payload["data"] = data
        try:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(payload, ensure_ascii=False) + "\n")
        except Exception:  # 日志自身绝不能把主流程搞挂
            pass


def setup(log_dir: Path, verbose: bool = True) -> tuple[logging.Logger, Path]:
    log_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    txt_path = log_dir / f"run_{stamp}.log"

    log = logging.getLogger(_LOGGER_NAME)
    log.setLevel(logging.DEBUG)
    log.handlers.clear()
    log.propagate = False

    fmt = logging.Formatter("%(asctime)s %(levelname)-5s | %(message)s", "%H:%M:%S")

    fh = logging.FileHandler(txt_path, encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    log.addHandler(fh)

    log.addHandler(JsonlHandler(log_dir / "events.jsonl"))

    if verbose:
        sh = logging.StreamHandler(sys.stdout)
        sh.setLevel(logging.INFO)
        sh.setFormatter(fmt)
        log.addHandler(sh)

    return log, txt_path


def ev(log: logging.Logger, event: str, msg: str, level: int = logging.INFO, **data) -> None:
    """带事件名的日志，event 用于后续 grep / 统计。"""
    log.log(level, msg, extra={"event": event, "data": data or None})
