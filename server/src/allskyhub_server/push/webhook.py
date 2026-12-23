"""Messages to an address of the user's own (roadmap N12): ntfy, Home Assistant, anything
that takes a POST.

The address is the user's choice, so it goes nowhere but the public internet: https on port
443 only, the name is resolved here, every address must be public and not the hub's own,
the connection goes to exactly the checked address, and redirects are not followed
(devices/image_url.py, the same checks as for stations' images). Of the answer only the
status counts; the user learns just "arrived" or a kind of problem, never its text.
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Literal
from urllib.parse import urlunsplit

import httpx

from allskyhub_server.devices import image_url
from allskyhub_server.i18n import tr
from allskyhub_server.push.fcm import Message

log = logging.getLogger(__name__)

TIMEOUT_S = 8.0  # for each step
TOTAL_S = 15.0  # for everything: a server that trickles its answer never misses a step
MAX_LENGTH = 500
USER_AGENT = "allskyhub (+https://allskyhub.org)"
Format = Literal["json", "text"]


def problem_text(code: str) -> str:
    """What a stored ``webhook_problem`` means, in the language of the request."""
    texts = {
        "bad_url": tr("Die Adresse muss mit https:// beginnen (Port 443, ohne Zugangsdaten).",
                      "The address must start with https:// (port 443, no credentials)."),
        "not_public": tr("Die Adresse führt nicht ins öffentliche Internet.",
                         "The address does not lead to the public internet."),
        "unreachable": tr("Der Server ist nicht erreichbar.", "The server cannot be reached."),
        "timeout": tr("Der Server antwortet nicht rechtzeitig.",
                      "The server does not answer in time."),
        "refused": tr("Der Server hat die Nachricht abgelehnt.", "The server refused the message."),
    }  # fmt: skip
    return texts.get(code, texts["unreachable"])


def check(url: str) -> str:
    """The address as it is kept; raises ``image_url.FetchError("bad_url")``."""
    url = url.strip()
    parts = image_url.check_url(url)
    if len(url) > MAX_LENGTH or parts.scheme != "https" or parts.port not in (None, 443):
        raise image_url.FetchError("bad_url")
    image_url.ascii_host(parts.hostname or "")
    try:
        httpx.URL(url)  # control characters and the like
    except (httpx.InvalidURL, UnicodeError):
        raise image_url.FetchError("bad_url") from None
    return url


class Webhooks:
    def __init__(
        self,
        own: frozenset[str] = frozenset(),
        resolve: image_url.Resolver = image_url.system_resolve,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._own = own
        self._resolve = resolve
        self._transport = transport

    async def send(self, url: str, form: str, message: Message, link: str) -> str | None:
        """None when it arrived, else the problem's code. Never raises, and never takes
        longer than ``TOTAL_S``, name lookup included."""
        try:
            async with asyncio.timeout(TOTAL_S):
                return await self._send(url, form, message, link)
        except TimeoutError:
            return "timeout"
        except (httpx.InvalidURL, UnicodeError):
            return "bad_url"
        except Exception:
            log.exception("webhook failed")
            return "unreachable"

    async def _send(self, url: str, form: str, message: Message, link: str) -> str | None:
        try:
            parts = image_url.check_url(check(url))
            host = image_url.ascii_host(parts.hostname or "")
            ip = await image_url.pinned_address(host, 443, self._resolve, self._own)
        except image_url.FetchError as e:
            return e.code
        netloc = f"[{ip}]:443" if ":" in ip else f"{ip}:443"
        target = urlunsplit(("https", netloc, parts.path or "/", parts.query, ""))
        if form == "text":
            kind = "text/plain; charset=utf-8"
            body = f"{message.title}\n{message.body}\n{link}"
        else:
            kind = "application/json"
            body = json.dumps(
                {"title": message.title, "message": message.body, "url": link}, ensure_ascii=False
            )
        headers = {"Host": host, "User-Agent": USER_AGENT, "Content-Type": kind}
        transport = self._transport or httpx.AsyncHTTPTransport(retries=0)
        try:
            async with (
                httpx.AsyncClient(
                    transport=transport, trust_env=False, timeout=TIMEOUT_S
                ) as client,
                client.stream(
                    "POST", target, content=body.encode(), headers=headers,
                    extensions={"sni_hostname": host},
                ) as r,
            ):  # fmt: skip
                return None if r.is_success else "refused"
        except httpx.TimeoutException:
            return "timeout"
        except httpx.HTTPError as e:
            log.info("webhook: %s", type(e).__name__)
            return "unreachable"
