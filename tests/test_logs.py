"""Passwords stay out of the log: in request lines, error messages and tracebacks, also those of httpx and uvicorn."""
import io
import logging
import sys

import httpx
import pytest

from hakobiya import app as hakobiya_app
from hakobiya import logs
from hakobiya.genuine import ScreenScraper

ENV = {"QBIT_PASSWORD": "qbit pass/ä", "HAKOBIYA_PROXY_KEY": "proxykey", "ROMM_URL": "http://romm", "ROMM_TOKEN": "rommtoken",
       "SCREENSCRAPER_USER": "someone", "SCREENSCRAPER_PASSWORD": "my pass&w0rd+1", "SCREENSCRAPER_DEV_ID": "devname",
       "SCREENSCRAPER_DEV_PASSWORD": "devsecret"}
LEAKS = ["qbit", "proxykey", "rommtoken", "my pass", "my+pass", "my%20pass", "w0rd", "devname", "devsecret"]


@pytest.fixture
def log(monkeypatch, tmp_path):
    """Hakobiya started as in the container, with only the server itself left out; what its log says so far."""
    for k, v in {**ENV, "HAKOBIYA_CONFIG": str(tmp_path)}.items():
        monkeypatch.setenv(k, v)
    root = logging.getLogger()
    before = root.handlers[:], root.level, {n: logging.getLogger(n).level for n in ("httpx", "uvicorn.error", "uvicorn.access")}

    def run(app, **kw):
        import uvicorn
        uvicorn.Config(app, **kw)                                # sets up uvicorn's own logging, as a start does

    def said():
        text = out.getvalue()
        out.seek(0)
        out.truncate()
        return text

    out = io.StringIO()
    monkeypatch.setattr("sys.stderr", out)
    monkeypatch.setattr("uvicorn.run", run)
    monkeypatch.setattr("logging.raiseExceptions", True)
    hakobiya_app.main()
    yield said
    root.handlers[:], root.level = before[0], before[1]
    for name, level in before[2].items():
        logging.getLogger(name).setLevel(level)


def client(answer) -> ScreenScraper:
    creds = hakobiya_app.Settings.from_env().screenscraper
    return ScreenScraper(creds, httpx.AsyncClient(transport=httpx.MockTransport(answer)))


async def test_requests(log):
    ss = client(lambda req: httpx.Response(200, json={"response": {"jeu": {}}}))
    await ss.game(1)
    assert log() == ""                                           # httpx would log the address of each one
    logging.getLogger("httpx").setLevel(logging.INFO)            # and if it did:
    await ss.game(1)
    await ss.download("https://x/mediaJeu.php?devid=other&devpassword=o%26ther&SSID=them&sspassword=theirs&media=m")
    said = log()
    assert said.count("HTTP Request: GET") == 2 and "gameid=1" in said and "media=m" in said
    assert not [x for x in [*LEAKS, "someone", "other", "o%26", "them", "theirs"] if x in said]


async def test_errors_and_tracebacks(log):
    def fail(req):
        raise httpx.ConnectError(f"no answer from {req.url}")

    for name in ("hakobiya.genuine", "uvicorn.error", "asyncio"):
        try:
            await client(fail).game(1)
        except httpx.ConnectError as e:
            logging.getLogger(name).error("failed: %s", e, exc_info=sys.exc_info())
        said = log()
        assert "Traceback" in said and said.count("gameid=1") == 2
        assert not [x for x in LEAKS if x in said]
    for value in ENV.values():
        logging.getLogger("x").warning("%s and %r", value, value)
    said = log()
    assert said.count("*** and ") == 5 and not [x for x in LEAKS if x in said.replace("devname", "")]


async def test_an_entry_that_cant_be_written(log):
    logging.getLogger("x").warning("%d", ENV["QBIT_PASSWORD"])   # logging would print its arguments as they are
    assert log() == ""


def test_short_values_dont_blank_out_words():
    record = logging.LogRecord("x", logging.INFO, "", 0, "a map of devpassword=ab", None, None)
    assert logs.Masked(["a", ""]).format(record).endswith("x: a map of devpassword=***")
