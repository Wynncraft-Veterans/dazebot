"""Tests for who may link a Minecraft account through the link probe.

``GET /api/auth/{uuid}/{msg}`` takes the uuid as proof of who is asking, so it
answers picolimbo only, and a code never moves an account another Discord user
already holds. The route is called directly, since the project has no HTTP test
client installed.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from fastapi import HTTPException

from api import main as api_main
from lib.mc import linking
from lib.mc.linking import get_or_issue_code, try_consume_code
from orm import (
    DiscordAccount,
    LinkCode,
    MinecraftAccount,
    MinecraftAlt,
    UNKNOWN_LAST_ONLINE,
    init_db,
)
from tests.mc.test_ensure_mc_account_rename import _isolated_db  # noqa: F401 - fixture

UUID = "1c4f81a9-0000-4000-8000-00000000beef"
NAME = "Steve"
OWNER, OTHER = "111", "222"


@pytest.fixture
async def db(_isolated_db, monkeypatch):  # noqa: F811
    await init_db()
    monkeypatch.setattr(linking, "_enforce_linked_baseline_for", AsyncMock(return_value=True))
    monkeypatch.setattr("lib.mc.resolve.refresh_mc_guild", AsyncMock())


def _bot() -> MagicMock:
    bot = MagicMock()
    bot.fetch_user = AsyncMock(side_effect=discord.HTTPException(MagicMock(status=404), ""))
    return bot


async def _account(uuid: str = UUID, name: str = NAME) -> MinecraftAccount:
    return await MinecraftAccount.create(
        uuid=uuid, wynn_username=name, mc_username=name,
        last_online=UNKNOWN_LAST_ONLINE, last_manual_check=UNKNOWN_LAST_ONLINE,
    )


async def _consume(disc_uuid: str = OTHER):
    row, _ = await get_or_issue_code(disc_uuid, NAME)
    return await try_consume_code(_bot(), UUID, NAME, row.code)


# ---------------------------------------------------------------------------
# try_consume_code
# ---------------------------------------------------------------------------


async def test_a_free_account_is_linked(db):
    mc = await _account()
    outcome = await _consume()
    assert outcome.success
    disc = await DiscordAccount.get(disc_uuid=OTHER)
    assert disc.minecraft_account_id == mc.id
    assert not await LinkCode.exists()


async def test_another_discords_primary_is_refused(db):
    await DiscordAccount.create(disc_uuid=OWNER, minecraft_account=await _account())
    outcome = await _consume()
    assert not outcome.success
    assert "already linked to another" in outcome.reason
    assert (await DiscordAccount.get(disc_uuid=OTHER)).minecraft_account_id is None
    assert not await LinkCode.exists()


async def test_another_discords_alt_is_refused(db):
    owner = await DiscordAccount.create(disc_uuid=OWNER)
    await MinecraftAlt.create(discord_account=owner, minecraft_account=await _account())
    outcome = await _consume()
    assert not outcome.success
    assert "already linked to another" in outcome.reason
    assert (await DiscordAccount.get(disc_uuid=OTHER)).minecraft_account_id is None


async def test_their_own_alt_can_become_the_primary(db):
    mc = await _account()
    owner = await DiscordAccount.create(disc_uuid=OWNER)
    await MinecraftAlt.create(discord_account=owner, minecraft_account=mc)
    outcome = await _consume(OWNER)
    assert outcome.success
    assert (await DiscordAccount.get(disc_uuid=OWNER)).minecraft_account_id == mc.id


async def test_the_uuid_spelling_does_not_get_round_the_check(db, monkeypatch):
    mc = await _account()
    await DiscordAccount.create(disc_uuid=OWNER, minecraft_account=mc)
    monkeypatch.setattr("lib.mc.resolve.ensure_mc_account", AsyncMock(return_value=mc))
    row, _ = await get_or_issue_code(OTHER, NAME)
    outcome = await try_consume_code(_bot(), UUID.replace("-", ""), NAME, row.code)
    assert not outcome.success


# ---------------------------------------------------------------------------
# link_attempt's caller
# ---------------------------------------------------------------------------


async def _probe(client_host: str | None):
    route = next(
        r for r in api_main.create_app(_bot()).routes if r.path == "/api/auth/{uuid}/{msg}"
    )
    client = SimpleNamespace(host=client_host) if client_host else None
    return await route.endpoint(UUID, "hello", SimpleNamespace(client=client))


@pytest.fixture
def probe(monkeypatch):
    monkeypatch.setattr(api_main.mc, "get_mc_username", AsyncMock(return_value=NAME))
    monkeypatch.setattr(api_main, "try_consume_code", AsyncMock(return_value=None))
    return api_main.try_consume_code


async def test_any_caller_is_answered_while_the_host_is_not_set(probe, monkeypatch):
    monkeypatch.delenv("LINK_PROBE_HOST", raising=False)
    assert await _probe("10.0.0.9") == {"status": "ignored"}


async def test_only_the_probe_host_is_answered(probe, monkeypatch):
    monkeypatch.setenv("LINK_PROBE_HOST", "127.0.0.1")
    assert await _probe("127.0.0.1") == {"status": "ignored"}
    for caller in ("10.0.0.9", None):
        with pytest.raises(HTTPException) as refused:
            await _probe(caller)
        assert refused.value.status_code == 403
    probe.assert_awaited_once()


async def test_an_unresolvable_probe_host_answers_nobody(probe, monkeypatch):
    monkeypatch.setenv("LINK_PROBE_HOST", "no-such-host.invalid")
    with pytest.raises(HTTPException) as refused:
        await _probe("127.0.0.1")
    assert refused.value.status_code == 403
    probe.assert_not_awaited()


async def test_the_api_serves_no_docs():
    paths = {r.path for r in api_main.create_app(_bot()).routes}
    assert paths.isdisjoint({"/docs", "/redoc", "/openapi.json"})
