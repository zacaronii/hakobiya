"""The log, without passwords. ScreenScraper takes its login in the address, and an address turns up in request lines,
error messages and tracebacks, also those of the libraries. So each entry is cleaned as it is written, whoever made it."""

from __future__ import annotations

import logging
import re
from urllib.parse import quote, quote_plus

LOGIN = re.compile(r"\b(devid|devpassword|ssid|sspassword)=[^&\s\"'<>]+", re.IGNORECASE)


class Masked(logging.Formatter):
    """Formats an entry, traceback included, and blanks out these values and any ScreenScraper login."""

    def __init__(self, secrets: list[str]):
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")
        # one of a few letters would blank out ordinary words
        forms = {f for s in secrets if len(s) >= 4 for f in (s, quote(s, safe=""), quote_plus(s), repr(s)[1:-1])}
        self.secrets = re.compile("|".join(re.escape(f) for f in sorted(forms, key=len, reverse=True))) if forms else None

    def format(self, record: logging.LogRecord) -> str:
        text = LOGIN.sub(r"\1=***", super().format(record))
        return self.secrets.sub("***", text) if self.secrets else text


def setup(secrets: list[str]) -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(Masked(secrets))
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)
    logging.raiseExceptions = False                              # or an entry that can't be formatted is printed raw
    logging.getLogger("httpx").setLevel(logging.WARNING)         # a line for every request, with its whole address
