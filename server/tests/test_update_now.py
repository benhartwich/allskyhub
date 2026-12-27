"""The owner asks the camera to install an update now (SPEC §6.5 `update`)."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from allskyhub_protocol import Ack, Command, CommandName, ErrorReply, Hello, parse_envelope
from tests.fake_device import FakeDevice
from tests.helpers import home_csrf, make_account
from tests.ws_helpers import device_ws, paired_token, send


@pytest.mark.parametrize(
    ("code", "says"),
    [
        (None, "sucht jetzt nach einem Update"),
        ("unsupported", "System → Updates"),
        ("not_found", "von Hand eingespielt"),
    ],
)
async def test_update_now(
    client: httpx.AsyncClient, live_app: str, code: str | None, says: str
) -> None:
    dev = FakeDevice()
    token = await paired_token(client, dev)
    base = f"/cameras/{dev.device_id}"
    async with device_ws(live_app, token) as ws:
        await send(ws, Hello(device_id=dev.device_id, profile=dev.profile, agent_version="1"))

        async def answer() -> Command:
            while True:
                env = parse_envelope(await asyncio.wait_for(ws.recv(), 15))
                if isinstance(env.body, Command) and env.body.name is CommandName.UPDATE:
                    ref = env.id
                    await send(ws, Ack(ref=ref) if code is None else ErrorReply(ref=ref, code=code))
                    return env.body

        camera = asyncio.create_task(answer())
        page = await client.get(base)
        assert f'action="{base}/update"' in page.text
        r = await client.post(f"{base}/update", data={"csrf_token": await home_csrf(client)})
        assert (await camera).args == {}  # no version, no address: the camera decides
        assert r.status_code == 303
        assert says in (await client.get(r.headers["location"])).text
        assert says not in (await client.get(base)).text  # shown once


async def test_update_now_is_the_owners_and_needs_a_connection(
    client: httpx.AsyncClient, new_client: httpx.AsyncClient
) -> None:
    dev = FakeDevice()
    await paired_token(client, dev)
    base = f"/cameras/{dev.device_id}"
    friend = await make_account(new_client)
    data = {"email": friend, "role": "admin", "csrf_token": await home_csrf(client)}
    assert (await client.post(f"{base}/members", data=data)).status_code == 303
    r = await new_client.post(f"{base}/update", data={"csrf_token": await home_csrf(new_client)})
    assert r.status_code == 404
    assert f'action="{base}/update"' not in (await client.get(base)).text  # offline: no button
    r = await client.post(f"{base}/update", data={"csrf_token": await home_csrf(client)})
    assert "nicht verbunden" in (await client.get(r.headers["location"])).text
