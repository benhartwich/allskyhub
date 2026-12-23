"""What the hub writes into its log (logconfig.py)."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import httpx
import pytest

from allskyhub_server.logconfig import configure_logging


@pytest.fixture
def restored() -> Iterator[None]:
    root, outgoing = logging.getLogger(), logging.getLogger("httpx")
    before = (root.handlers[:], root.level, outgoing.filters[:])
    yield
    root.handlers[:], level, outgoing.filters[:] = before
    root.setLevel(level)


@pytest.mark.usefixtures("restored")
@pytest.mark.parametrize("fmt", ["json", "console"])
async def test_outgoing_requests_are_logged_without_path_and_query(
    fmt: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A place in the query, a webhook's secret in the path: neither is for the log."""
    configure_logging("INFO", fmt)
    transport = httpx.MockTransport(lambda _: httpx.Response(204))
    async with httpx.AsyncClient(transport=transport) as client:
        await client.post("https://me:pw@ntfy.example:8443/SECRET-PATH?lat=50.04&auth=SECRET")
    out = capsys.readouterr().out
    assert "POST https://ntfy.example:8443" in out
    assert "204" in out
    for secret in ("SECRET", "50.04", "me:pw"):
        assert secret not in out


@pytest.mark.usefixtures("restored")
async def test_failed_requests_do_not_tell_the_address_either(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging()
    transport = httpx.MockTransport(lambda _: httpx.Response(404))
    async with httpx.AsyncClient(transport=transport) as client:
        try:
            r = await client.get("https://me:pw@places.example/search?q=SECRET")
            r.raise_for_status()
        except httpx.HTTPStatusError as exc:
            logging.getLogger("x").exception("search failed: %s", exc, extra={"error": str(exc)})
    out = capsys.readouterr().out
    assert out.count("for url 'https://places.example[REDACTED]'") == 3  # text, extra, traceback
    assert "SECRET" not in out
    assert "me:pw" not in out


@pytest.mark.usefixtures("restored")
@pytest.mark.parametrize(
    ("location", "said"),
    [
        ("https://me:pw@other.example/SECRET?q=SECRET", "'https://other.example[REDACTED]'"),
        ("HTTPS://other.example/SECRET", "://other.example[REDACTED]'"),
        ("/search?q=SECRET", "Redirect location: '[REDACTED]'"),
        ("//other.example/SECRET", "Redirect location: '[REDACTED]'"),
    ],
)
async def test_redirects_do_not_tell_it_either(
    location: str, said: str, capsys: pytest.CaptureFixture[str]
) -> None:
    configure_logging()
    transport = httpx.MockTransport(lambda _: httpx.Response(302, headers={"location": location}))
    async with httpx.AsyncClient(transport=transport) as client:
        try:
            (await client.get("https://places.example/x")).raise_for_status()
        except httpx.HTTPStatusError as exc:
            logging.getLogger("x").exception("failed: %s", exc, extra={"error": str(exc)})
    out = capsys.readouterr().out
    assert out.count(said) == 3
    assert "SECRET" not in out
    assert "me:pw" not in out
