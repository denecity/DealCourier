"""Logging configuration: rotating file + coloured console.

Two formatters, deliberately different:

* **File** — plain text, fixed columns, parsed back by
  ``dealcourier.web.routers.logs.LOG_LINE_RE`` to power the dashboard's Logs
  tab. Changing this format means changing that regex in the same commit.
* **Console** — the same fields with ANSI colour and shortened logger names.
  Colour never reaches the file, so the parser is unaffected.

The web dashboard reads live lines straight from the file rather than a DB
table: writing one row per record to SQLite caused lock contention with the
SSE reader during long, low-frequency scrape phases (ricardo's 30s
inter-request delay), silently dropping entries from the UI.
"""

import logging
import logging.handlers
import sys
import time
from pathlib import Path

# Shared by the file formatter and web/routers/logs.py. The thread name is in
# here because evaluation runs on worker threads in parallel with scraping --
# without it you can't tell which of several concurrent evaluations logged what.
FILE_FORMAT = "%(asctime)s | %(levelname)-7s | %(threadName)-14s | %(name)s | %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

_RESET = "\033[0m"
_DIM = "\033[2m"
_BOLD = "\033[1m"

_LEVEL_COLOURS = {
    "DEBUG": "\033[38;5;245m",     # grey
    "INFO": "\033[38;5;39m",       # blue
    "WARNING": "\033[38;5;214m",   # amber
    "ERROR": "\033[38;5;203m",     # red
    "CRITICAL": "\033[48;5;196m\033[97m",  # white on red
}

# Give each subsystem its own colour so a scrolling console is scannable.
_LOGGER_COLOURS = {
    "scrapers": "\033[38;5;79m",     # teal
    "ai": "\033[38;5;141m",          # violet
    "scheduler": "\033[38;5;220m",   # yellow
    "notifications": "\033[38;5;213m",  # pink
    "db": "\033[38;5;108m",          # green
    "web": "\033[38;5;110m",         # steel blue
}


def supports_colour(stream) -> bool:
    """Whether ANSI escapes will render on `stream`.

    Public because anything drawing to the terminal needs the same answer --
    the backfill script's progress bar included, and it must not emit escape
    codes when its output is being piped to a file.
    """
    if not hasattr(stream, "isatty") or not stream.isatty():
        return False
    if sys.platform != "win32":
        return True
    # Windows 10+ consoles support ANSI, but virtual terminal processing has
    # to be switched on for the handle first.
    try:
        import ctypes

        kernel32 = ctypes.windll.kernel32
        # -11 = STD_OUTPUT_HANDLE, 0x0007 = existing modes | ENABLE_VIRTUAL_TERMINAL_PROCESSING
        return bool(kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7))
    except Exception:
        return False


class ColourFormatter(logging.Formatter):
    """Console formatter: colourised level, dimmed metadata, plain message."""

    def __init__(self, use_colour: bool):
        super().__init__(datefmt=DATE_FORMAT)
        self.use_colour = use_colour

    def format(self, record: logging.LogRecord) -> str:
        ts = self.formatTime(record, DATE_FORMAT)
        level = record.levelname
        # "dealcourier.scrapers.ricardo" -> "scrapers.ricardo"
        name = record.name
        if name.startswith("dealcourier."):
            name = name[len("dealcourier."):]
        subsystem = name.split(".", 1)[0]

        thread = "" if record.threadName in ("MainThread", None) else record.threadName
        message = record.getMessage()
        if record.exc_info:
            message += "\n" + self.formatException(record.exc_info)

        if not self.use_colour:
            thread_part = f" [{thread}]" if thread else ""
            return f"{ts} | {level:<7} |{thread_part} {name} | {message}"

        lvl_colour = _LEVEL_COLOURS.get(level, "")
        name_colour = _LOGGER_COLOURS.get(subsystem, "")
        thread_part = f" {_DIM}[{thread}]{_RESET}" if thread else ""
        body = f"{_BOLD}{message}{_RESET}" if record.levelno >= logging.WARNING else message

        return (
            f"{_DIM}{ts}{_RESET} "
            f"{lvl_colour}{level:<7}{_RESET}"
            f"{thread_part} "
            f"{name_colour}{name}{_RESET} "
            f"{_DIM}|{_RESET} {body}"
        )


class ResilientTimedRotatingFileHandler(logging.handlers.TimedRotatingFileHandler):
    """A TimedRotatingFileHandler that survives a rename it is not allowed to do.

    On Windows os.rename fails outright (WinError 32) when anything else holds
    the file open -- an editor, a `Get-Content -Wait`, an antivirus scan, or the
    dashboard's own log tail. The stdlib handler lets that out of doRollover,
    and because `rolloverAt` is only advanced on success it then retries on
    *every single record*. Worse, BaseRotatingHandler.emit routes the failure to
    handleError, so none of those records reach the file either: one blocked
    midnight rename silently costs the entire day's log and replaces it with a
    traceback per line on stderr.

    Here the failure is reported once and then dropped until the next window.
    The current file stays open and keeps receiving records -- the day simply
    is not split at midnight, which is strictly better than losing it.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._rollover_failed = False

    def doRollover(self) -> None:
        try:
            super().doRollover()
            self._rollover_failed = False
        except OSError as e:
            # doRollover closes the stream before renaming, so it has to be
            # reopened or every later record goes nowhere.
            if self.stream is None:
                self.stream = self._open()
            # Move past this window; without it shouldRollover stays true and
            # the failure repeats on every record.
            self.rolloverAt = self.computeRollover(int(time.time()))
            if not self._rollover_failed:
                self._rollover_failed = True
                # Straight to stderr, not through logging: this runs inside
                # emit(), and logging from here would re-enter the handler.
                print(
                    f"[logging] could not rotate {self.baseFilename}: {e}. "
                    f"Still writing to the same file; will try again at the "
                    f"next rollover.",
                    file=sys.stderr,
                )


def setup_logging(log_file: str = "logs/dealcourier.log", level: str | int = logging.INFO) -> None:
    """Configure the root logger. `level` accepts "DEBUG" or logging.DEBUG."""
    if isinstance(level, str):
        level = getattr(logging, level.strip().upper(), logging.INFO)

    log_path = Path(log_file)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()

    file_handler = ResilientTimedRotatingFileHandler(
        log_path, when="midnight", backupCount=30, encoding="utf-8",
    )
    file_handler.setFormatter(logging.Formatter(FILE_FORMAT, datefmt=DATE_FORMAT))
    root.addHandler(file_handler)

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(ColourFormatter(supports_colour(console_handler.stream)))
    root.addHandler(console_handler)

    # Quiet noisy libraries regardless of our own level
    for noisy in ("httpx", "httpcore", "apscheduler", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    logging.getLogger("dealcourier").debug(
        f"Logging initialised at {logging.getLevelName(level)}"
    )
