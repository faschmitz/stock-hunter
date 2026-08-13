"""Console + rotating-file logging."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler

from rich.logging import RichHandler

from stock_hunter.config import AppConfig

_CONFIGURED = False


def configure(cfg: AppConfig, verbose: bool = False) -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return
    cfg.ensure_dirs()

    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)

    console = RichHandler(rich_tracebacks=True, show_path=False, show_time=False)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(logging.Formatter("%(message)s"))
    root.addHandler(console)

    file_handler = RotatingFileHandler(
        cfg.log_dir / "stock-hunter.log", maxBytes=5_000_000, backupCount=5
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    )
    root.addHandler(file_handler)

    # These libraries are chatty at INFO and drown out the scan's own progress.
    for noisy in ("httpx", "httpcore", "urllib3", "praw", "prawcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    _CONFIGURED = True
