"""The hub's read-only widget API (server/src/allskyhub_server/api/widget.py).

The key comes from the allskyhub app (camera, "Home Assistant"). It reads one camera's
latest picture, a few sky values and last night's keogram and star trails, nothing else.
"""

from __future__ import annotations

from typing import Any

import aiohttp

TIMEOUT = aiohttp.ClientTimeout(total=20)


class AuthError(Exception):
    """The hub refused the key (removed, replaced or the camera no longer shared)."""


class HubError(Exception):
    """The hub could not be reached or answered with an error."""


class HubClient:
    def __init__(self, session: aiohttp.ClientSession, hub: str, key: str) -> None:
        self._session = session
        self._hub = hub.rstrip("/")
        self._headers = {"Authorization": f"Bearer {key}"}

    async def _get(self, path: str) -> aiohttp.ClientResponse:
        try:
            response = await self._session.get(
                f"{self._hub}/api/v1/widget{path}", headers=self._headers, timeout=TIMEOUT
            )
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HubError(str(err)) from err
        if response.status == 401:
            response.release()
            raise AuthError
        return response

    async def state(self) -> dict[str, Any]:
        response = await self._get("")
        if response.status != 200:
            response.release()
            raise HubError(f"HTTP {response.status}")
        data: dict[str, Any] = await response.json()
        return data

    async def image(self, path: str) -> bytes | None:
        """A JPEG, or None while there is none (HTTP 404)."""
        response = await self._get(path)
        if response.status == 404:
            response.release()
            return None
        if response.status != 200:
            response.release()
            raise HubError(f"HTTP {response.status}")
        return await response.read()
