"""FastAPI app exposed by dazebot to other VETS services on the verify network.

Two responsibilities, one app:

1. **picolimbo link flow** — picolimbo POSTs every in-game chat line to
   ``GET /api/auth/{uuid}/{msg}`` so we can look for link codes. This was the
   API's original purpose and gives the ``/api/auth`` prefix its name. It
   is **not** a Discord <-> in-game chat bridge — that lives in
   ``temporary-server``.

2. **vetsmod key introspection** — ``temporary-server`` POSTs to
   ``/api/auth/introspect`` to validate vetsmod ``/unlock`` keys at WS connect
   time. See :mod:`lib.verify_keys`.

Neither is exposed publicly (traefik routes only ``/health``), but every
container on the docker ``verify`` and ``proxy`` networks can reach the port,
so each has a check of its own: introspection a shared secret, the link probe
its caller's address (:func:`_is_link_probe_host`).
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import TYPE_CHECKING

import discord
from fastapi import Body, FastAPI, Header, HTTPException, Request

from lib.discord_utils.first_install_view import post_fallback_completion
from lib.mc import mojang as mc
from lib.mc.linking import contains_code_shape, dm_or_log, try_consume_code
from lib.mc.resolve import refresh_mc_guild
from lib.mc.wynn_api.errors import WynnApiError
from lib.role_state import RoleState, ensure_linked_baseline, state_of
from lib.staff import staff_actions
from cogs.activity.activity import currently_online_returners_mc_ids
from cogs.events.returns import week_4 as sudoku_week
from cogs.rewards.ctp.lib import glints as glints_svc
from cogs.rewards.donations.lib import svc as donations_svc
from cogs.rewards.shopping.lib import svc as shopping_svc
from config import CurrConfig
from lib.staff.rank_alerts import post_rank_alert
from lib.staff.verify_keys import _find_member, introspect, resolve_tier
from orm import (
    Blocklist,
    Cult,
    CultMembership,
    DiscordAccount,
    VerifyKey,
    Waitlist,
    is_last_online_unknown,
)

if TYPE_CHECKING:
    from bot import Bot

logger = logging.getLogger("dazebot.api")


async def _is_link_probe_host(request: Request) -> bool:
    """Whether the caller is the host ``LINK_PROBE_HOST`` names (picolimbo).

    The link probe takes the uuid in its path as proof of who is asking, so
    only the server that checked it may call it. Always true while the
    variable is unset, as in local development.
    """
    host = os.environ.get("LINK_PROBE_HOST")
    if not host:
        return True
    caller = request.client.host if request.client else None
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, None)
    except OSError:
        logger.exception("link probe from %s refused: cannot resolve %s", caller, host)
        return False
    if caller in {info[4][0] for info in found}:
        return True
    logger.warning("link probe from %s refused: not %s", caller, host)
    return False


def create_app(bot: Bot) -> FastAPI:
    app = FastAPI(
        title="Dazebot API",
        version="0.2.0",
        # No API docs: every container on two networks can reach this port.
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get("/health")
    async def health():
        # 503 when the Discord gateway is down so external uptime checks
        # (phare.io, etc.) treat a disconnected-but-running bot as down.
        # Bare process liveness without a Discord connection isn't useful
        # to operators — that's the failure mode worth paging on.
        if not bot.is_ready():
            raise HTTPException(status_code=503, detail="bot not ready")
        return {"status": "ok", "bot_ready": True}

    @app.get("/api/auth/{uuid}/{msg}")
    async def link_attempt(uuid: str, msg: str, request: Request):
        """Account-link probe. Picolimbo hits this for *every* line a player
        types in chat, but from our perspective ``msg`` is just an opaque
        string we scan for a 6-character link code -- there is no chat
        bridging here, and there must not be (see module docstring).

        Returns ``{"status": "ignored"}`` when the message is not a link
        code (the common case). Returns
        ``{"status": "linked"|"refused"}`` with the human-readable reason
        when there was a pending code for this username.

        ``chat_message``, when present, is sent back to the player in-game
        by picolimbo. Picolimbo acks every forwarded line with "Code sent."
        regardless of outcome, so without this a mistyped or expired code
        is indistinguishable from a successful link. Ordinary chat still
        gets no message — only lines that were plausibly a code attempt.

        403 to any caller but picolimbo (:func:`_is_link_probe_host`).
        """
        if not await _is_link_probe_host(request):
            raise HTTPException(status_code=403, detail="forbidden")
        try:
            username = await mc.get_mc_username(uuid)
        except Exception:  # noqa: BLE001 - Mojang is third-party
            logger.exception("link_attempt: Mojang lookup failed for %s", uuid)
            return {"status": "ignored", "reason": "mojang_lookup_failed"}

        outcome = await try_consume_code(bot, uuid, username, msg)
        if outcome is None:
            if contains_code_shape(msg):
                # Code-shaped but matched no pending row, or matched more
                # than one. Either way the player meant to link and
                # nothing happened, which they deserve to be told.
                return {
                    "status": "ignored",
                    "reason": "no_matching_code",
                    "chat_message": (
                        "That link code isn't recognised - it may have expired. "
                        "Run /link_code in Discord for a fresh one."
                    ),
                }
            return {"status": "ignored"}

        # DM the user the result so they get feedback even if they're not in
        # the channel where they triggered the original /link flow. If the DM
        # fails (DMs closed), post a public confirmation in the fallback
        # channel so the user still sees the outcome.
        if outcome.discord_user is not None:
            verb = "Link complete" if outcome.success else "Link failed"
            dmed = await dm_or_log(
                outcome.discord_user,
                f"**{verb}** - {outcome.reason}",
                fallback_logger=logger,
            )
            if not dmed:
                await post_fallback_completion(
                    bot,
                    outcome.discord_user,
                    success=outcome.success,
                    reason=outcome.reason,
                )

        return {
            "status": "linked" if outcome.success else "refused",
            "reason": outcome.reason,
            "chat_message": (
                f"Link complete - {outcome.reason}"
                if outcome.success
                else f"Link failed - {outcome.reason}"
            ),
        }

    @app.post("/api/auth/introspect")
    async def introspect_key(
        body: dict = Body(...),
        x_introspect_secret: str | None = Header(default=None),
    ):
        """Validate a vetsmod ``/unlock`` key on behalf of ``temporary-server``.

        Defense in depth: even though this endpoint is only reachable on the
        verify docker network, we also gate it behind a shared secret read
        from ``DAZEBOT_INTROSPECT_SECRET``. Without the env var set, the
        endpoint refuses *all* requests — fail closed if misconfigured.

        Request body: ``{"key": "<vetsmod key>"}``
        Response: ``{"valid": bool, "tier": str|null, "ws_tier": str|null,
                    "disc_uuid": str|null, "mc_uuid": str|null,
                    "mc_username": str|null, "reason": str|null}``
        """
        expected = os.environ.get("DAZEBOT_INTROSPECT_SECRET")
        if not expected:
            logger.error(
                "introspect: DAZEBOT_INTROSPECT_SECRET not set; refusing all requests"
            )
            raise HTTPException(status_code=503, detail="introspection disabled")
        if x_introspect_secret != expected:
            # Don't leak whether the secret is wrong vs not present.
            raise HTTPException(status_code=401, detail="unauthorized")

        key = (body or {}).get("key")
        if not isinstance(key, str) or not key:
            raise HTTPException(status_code=400, detail="missing 'key' in body")

        result = await introspect(bot, key)
        return {
            "valid": result.valid,
            "disc_uuid": result.disc_uuid,
            "mc_uuid": result.mc_uuid,
            "mc_username": result.mc_username,
            "tier": result.tier,
            "ws_tier": result.ws_tier,
            "reason": result.reason,
        }

    @app.post("/api/internal/rank-alert")
    async def rank_alert(
        body: dict = Body(...),
        x_introspect_secret: str | None = Header(default=None),
    ):
        """Post a guild rank-change alert (BAN or KICK) to Discord.

        Called by ``temporary-server`` after it deduplicates rank_change
        frames from vetsmod clients. Reuses ``DAZEBOT_INTROSPECT_SECRET``
        for auth — same shared secret already gates the introspection
        endpoint, and both calls travel the verify docker network.

        Body: ``{actor, target, from_rank, to_rank, classification}``
        where ``classification`` is ``"ban"`` or ``"kick"``. ``"mote"``
        events are handled entirely by temporary-server's bridge sender
        and never reach this endpoint.

        Posting + WAPI verification run in a fire-and-forget background
        task; this endpoint returns ``{"status": "scheduled"}`` immediately
        so temporary-server isn't blocked on Discord round-trips.
        """
        expected = os.environ.get("DAZEBOT_INTROSPECT_SECRET")
        if not expected:
            logger.error(
                "rank_alert: DAZEBOT_INTROSPECT_SECRET not set; refusing"
            )
            raise HTTPException(status_code=503, detail="rank-alert disabled")
        if x_introspect_secret != expected:
            raise HTTPException(status_code=401, detail="unauthorized")

        payload = body or {}
        classification = str(payload.get("classification", "")).strip().lower()
        actor = str(payload.get("actor", "")).strip()
        target = str(payload.get("target", "")).strip()
        from_rank = str(payload.get("from_rank", "")).strip()
        to_rank = str(payload.get("to_rank", "")).strip()

        if classification not in ("ban", "kick"):
            raise HTTPException(
                status_code=400,
                detail="classification must be 'ban' or 'kick'",
            )
        if not actor or not target or not from_rank or not to_rank:
            raise HTTPException(
                status_code=400,
                detail="actor, target, from_rank, to_rank are required",
            )

        # Fire-and-forget: don't keep temporary-server's HTTP call open
        # while we do Discord/WAPI work.
        import asyncio as _asyncio  # local import keeps top-level imports tidy
        _asyncio.create_task(
            post_rank_alert(bot, classification, actor, target, from_rank, to_rank),
            name=f"rank-alert-{classification}",
        )
        return {"status": "scheduled"}

    @app.post("/api/internal/staff-action")
    async def staff_action(
        body: dict = Body(...),
        x_introspect_secret: str | None = Header(default=None),
    ):
        """Record one caution / warning / eject and apply its side-effects.

        Forwarded by ``temporary-server`` after a staff-gated WS frame
        (``caution_add`` / ``warn_add`` / ``eject_add``) lands. Same auth
        gate as ``/api/internal/rank-alert``.

        Body::

            {
              "kind": "caution" | "warning" | "eject",
              "target_username": str,         # mc username or uuid
              "actor_uuid": str,
              "actor_username": str,
              "actor_rank": str | null,       # in-game guild rank
              "message": str | null,          # formal warning / eject text
            }

        Response::

            {
              "status": "ok",
              "target_uuid": str,
              "target_username": str,         # canonical (Mojang-resolved)
              "prior_total": int,
              "new_total": int,
              "triggered": "none" | "warning" | "eject",
              "dm_sent": bool,
              "blocklisted": bool,
              "suggested_dispatch": "kick" | "demote" | null,
            }
        """
        expected = os.environ.get("DAZEBOT_INTROSPECT_SECRET")
        if not expected:
            logger.error(
                "staff_action: DAZEBOT_INTROSPECT_SECRET not set; refusing"
            )
            raise HTTPException(status_code=503, detail="staff-action disabled")
        if x_introspect_secret != expected:
            raise HTTPException(status_code=401, detail="unauthorized")

        payload = body or {}
        kind = str(payload.get("kind", "")).strip().lower()
        target_username = str(payload.get("target_username", "")).strip()
        actor_uuid = str(payload.get("actor_uuid", "")).strip()
        actor_username = str(payload.get("actor_username", "")).strip()
        actor_rank_raw = payload.get("actor_rank")
        actor_rank = str(actor_rank_raw).strip() if actor_rank_raw else None
        message_raw = payload.get("message")
        message = str(message_raw).strip() if message_raw else None

        if kind not in ("caution", "warning", "eject"):
            raise HTTPException(
                status_code=400,
                detail="kind must be one of caution|warning|eject",
            )
        if not target_username or not actor_uuid or not actor_username:
            raise HTTPException(
                status_code=400,
                detail="target_username, actor_uuid, actor_username are required",
            )

        try:
            result = await staff_actions.record_action(
                bot,
                kind=kind,
                target_username=target_username,
                actor_uuid=actor_uuid,
                actor_username=actor_username,
                actor_rank=actor_rank,
                message=message,
            )
        except WynnApiError as exc:
            raise HTTPException(
                status_code=404,
                detail=f"could not resolve target {target_username!r}: {exc.message}",
            )
        except Exception:  # noqa: BLE001 - third-party API
            logger.exception("staff_action: record_action failed")
            raise HTTPException(status_code=500, detail="record_action failed")

        return {
            "status": "ok",
            "target_uuid": result.target_uuid,
            "target_username": result.target_username,
            "prior_total": result.prior_total,
            "new_total": result.new_total,
            "triggered": result.triggered,
            "dm_sent": result.dm_sent,
            "blocklisted": result.blocklisted,
            "suggested_dispatch": result.suggested_dispatch,
        }

    @app.get("/api/internal/staff-actions/{name_or_uuid}")
    async def staff_actions_history(
        name_or_uuid: str,
        x_introspect_secret: str | None = Header(default=None),
    ):
        """Return the cumulative caution-point total + recent action
        history for ``name_or_uuid`` (a Minecraft username or UUID).

        Reads-only. Used by vetsmod's ``/wv check`` (forwarded via
        temporary-server) and by the Discord ``~warnings`` cog
        internally.

        Response::

            {
              "target_uuid": str,
              "target_username": str,
              "total_points": int,           # LIVE count after decay
              "next_expiry": str | null,     # ISO 8601 of soonest live-point expiry
              "entries": [
                {
                  "kind": str,
                  "points": int,             # raw delta this entry contributed
                  "live_points": int,        # how many of those points are still live
                  "actor_username_at_time": str,
                  "message": str | null,
                  "created_at": str,         # ISO 8601 UTC
                },
                ...
              ]
            }

        ``total_points`` is the player's *live* point total under the
        decay curve in ``lib.staff.staff_actions._expiry_days``; fully
        expired entries appear in ``entries`` with ``live_points=0``.

        ``404`` if the target cannot be resolved (no MinecraftAccount,
        Wynncraft API doesn't recognise them either).
        """
        expected = os.environ.get("DAZEBOT_INTROSPECT_SECRET")
        if not expected:
            logger.error(
                "staff_actions_history: DAZEBOT_INTROSPECT_SECRET not set; refusing"
            )
            raise HTTPException(status_code=503, detail="staff-actions disabled")
        if x_introspect_secret != expected:
            raise HTTPException(status_code=401, detail="unauthorized")

        try:
            target_uuid, canonical, _mc = await staff_actions.resolve_target(name_or_uuid)
        except WynnApiError as exc:
            raise HTTPException(
                status_code=404,
                detail=f"could not resolve target {name_or_uuid!r}: {exc.message}",
            )
        except Exception:  # noqa: BLE001 - third-party API
            logger.exception("staff_actions_history: resolve failed")
            raise HTTPException(status_code=502, detail="resolve failed")

        total, next_expiry, paired = await staff_actions.live_breakdown(target_uuid)
        return {
            "target_uuid": target_uuid,
            "target_username": canonical,
            "total_points": total,
            "next_expiry": next_expiry.isoformat() if next_expiry else None,
            "entries": [
                {
                    "kind": r.kind,
                    "points": r.points,
                    "live_points": live_pts,
                    "actor_username_at_time": r.actor_username_at_time,
                    "message": r.message,
                    "created_at": r.created_at.isoformat(),
                }
                for r, live_pts in paired
            ],
        }

    @app.get("/api/internal/check-snapshot/{name_or_uuid}")
    async def check_snapshot(
        name_or_uuid: str,
        x_introspect_secret: str | None = Header(default=None),
    ):
        """Return a membership snapshot for a Minecraft player by name or UUID.

        Used by vetsmod's ``/wv check`` (forwarded via ``temporary-server``)
        to render Discord-link / tier / blocklist / vetsmod-key status in
        one chat response. Read-only; all fields derived from existing DB
        rows + live Discord role state.

        Response::

            {
              "target_uuid":   str,
              "target_username": str,
              "discord": {
                "linked":              bool,
                "disc_uuid":           str | null,
                "disc_display":        str | null,   # best-effort
                "tier":                str | null,   # member|waitlist|honourary|other
                "waitlisted_modifier": bool,         # RoleState.WAITLISTED
                "hiatus":              bool,         # RoleState.HIATUS
                "in_guild":            bool          # false = link exists but left vetscord
              },
              "stage_2_active":      bool,           # vetsmod key tied to this MC
              "blocklisted":         bool,
              "blocklist_reason":    str | null,
              "in_returners_guild":  bool,           # MinecraftAccount.guild == "Returners"
              "waitlist_count":      int,            # total Waitlist rows (guild-wide stat)
              "cult": {                              # null when not in any cult
                "name":          str,
                "is_figurehead": bool                # owns the cult (vs just a member)
              },
              "last_seen_observed": {                # server_watcher best-guess
                "ts":                    int,        # unix seconds; 0 = never observed
                "server_at_observation": str | null,
                "observed_at":           int | null
              }
            }

        ``404`` when the target cannot be resolved (no MinecraftAccount,
        Wynncraft API doesn't recognise them either).
        """
        expected = os.environ.get("DAZEBOT_INTROSPECT_SECRET")
        if not expected:
            logger.error(
                "check_snapshot: DAZEBOT_INTROSPECT_SECRET not set; refusing"
            )
            raise HTTPException(status_code=503, detail="check-snapshot disabled")
        if x_introspect_secret != expected:
            raise HTTPException(status_code=401, detail="unauthorized")

        try:
            target_uuid, canonical, mc_row = await staff_actions.resolve_target(name_or_uuid)
        except WynnApiError as exc:
            raise HTTPException(
                status_code=404,
                detail=f"could not resolve target {name_or_uuid!r}: {exc.message}",
            )
        except Exception:  # noqa: BLE001 - third-party API
            logger.exception("check_snapshot: resolve failed")
            raise HTTPException(status_code=502, detail="resolve failed")

        # /wv check is interactive and rare; staff are explicitly asking
        # "what's the freshest snapshot we can give?". Refresh mc.guild
        # from live Wynncraft (no periodic path clears a stale guild --
        # see refresh_mc_guild docstring), then reconcile Discord roles
        # against it. This is what fixes stale HIATUS for a member who
        # rejoined Returners before the next janitor pass.
        await refresh_mc_guild(mc_row)
        disc_row = await DiscordAccount.filter(minecraft_account=mc_row).first()
        if disc_row is not None:
            try:
                disc_uuid_int_pre: int | None = int(disc_row.disc_uuid)
            except (TypeError, ValueError):
                disc_uuid_int_pre = None
            member_pre = (
                _find_member(bot, disc_uuid_int_pre)
                if disc_uuid_int_pre is not None else None
            )
            if member_pre is not None:
                blocked_pre = await Blocklist.filter(minecraft_account=mc_row).exists()
                try:
                    await ensure_linked_baseline(
                        member_pre,
                        in_returners=(mc_row.guild == "Returners"),
                        in_other_guild=(
                            mc_row.guild is not None and mc_row.guild != "Returners"
                        ),
                        blocked=blocked_pre,
                        reason=f"/wv check refresh for {canonical}",
                    )
                except discord.HTTPException as e:
                    # Fall through with stale state rather than 5xx the check.
                    logger.warning(
                        "check_snapshot: ensure_linked_baseline failed for %s: %s",
                        canonical, e,
                    )
        if disc_row is None:
            discord_payload = {
                "linked": False,
                "disc_uuid": None,
                "disc_display": None,
                "tier": None,
                "waitlisted_modifier": False,
                "hiatus": False,
                "in_guild": False,
            }
        else:
            disc_uuid_str = disc_row.disc_uuid
            try:
                disc_uuid_int: int | None = int(disc_uuid_str)
            except (TypeError, ValueError):
                disc_uuid_int = None
            member = _find_member(bot, disc_uuid_int) if disc_uuid_int is not None else None
            in_guild = member is not None
            if member is not None:
                resolved = await resolve_tier(member)
                tier = resolved.tier
                state = state_of(member)
                waitlisted_modifier = RoleState.WAITLISTED in state
                hiatus = RoleState.HIATUS in state
                disc_display: str | None = member.display_name
            else:
                tier = None
                waitlisted_modifier = False
                hiatus = False
                disc_display = None
                if disc_uuid_int is not None:
                    user = bot.get_user(disc_uuid_int)
                    if user is None:
                        try:
                            user = await bot.fetch_user(disc_uuid_int)
                        except Exception:  # noqa: BLE001 - best-effort only
                            user = None
                    if user is not None:
                        disc_display = user.name
            discord_payload = {
                "linked": True,
                "disc_uuid": disc_uuid_str,
                "disc_display": disc_display,
                "tier": tier,
                "waitlisted_modifier": waitlisted_modifier,
                "hiatus": hiatus,
                "in_guild": in_guild,
            }

        stage_2_active = await VerifyKey.filter(
            mc_uuid=target_uuid, revoked_at__isnull=True
        ).exists()

        block_row = await Blocklist.filter(minecraft_account=mc_row).first()

        # Guild-wide stat included on every per-target snapshot so vetsmod's
        # /gu invite gate can decide "do we have room?" without a second
        # round-trip. Cheap: indexed COUNT(*) over a small table.
        waitlist_count = await Waitlist.all().count()

        # /return 0 cult affiliation. Ownership (figurehead) is keyed on
        # MinecraftAccount; membership is keyed on DiscordAccount (and is
        # one-to-one per the OneToOne FK). Prefer the owned cult when both
        # exist -- figurehead label is the more informative one.
        cult_payload = None
        owned_cult = await Cult.filter(owner=mc_row).first()
        if owned_cult is not None:
            cult_payload = {"name": owned_cult.name, "is_figurehead": True}
        elif disc_row is not None:
            cult_mem = (
                await CultMembership.filter(discord_account=disc_row)
                .select_related("cult")
                .first()
            )
            if cult_mem is not None and cult_mem.cult is not None:
                cult_payload = {"name": cult_mem.cult.name, "is_figurehead": False}

        # Best-guess "last observed online" derived from server_watcher.
        # For API-disabled players (mc.last_online == epoch sentinel),
        # ts is 0 and the renderer falls back to `(hidden)`. For everyone
        # else (including privacy-on players whose server-field flapped
        # since their last poll), this is the freshest signal we have.
        last_seen_observed_payload = {
            "ts": (
                0 if is_last_online_unknown(mc_row.last_online)
                else int(mc_row.last_online.timestamp())
            ),
            "server_at_observation": mc_row.last_seen_server,
            "observed_at": (
                int(mc_row.server_observed_at.timestamp())
                if mc_row.server_observed_at is not None else None
            ),
        }

        return {
            "target_uuid": target_uuid,
            "target_username": canonical,
            "discord": discord_payload,
            "stage_2_active": stage_2_active,
            "blocklisted": block_row is not None,
            "blocklist_reason": block_row.reason if block_row is not None else None,
            "in_returners_guild": mc_row.guild == "Returners",
            "waitlist_count": waitlist_count,
            "cult": cult_payload,
            "last_seen_observed": last_seen_observed_payload,
        }

    @app.post("/api/internal/anni-identity")
    async def anni_identity(
        body: dict = Body(...),
        x_introspect_secret: str | None = Header(default=None),
    ):
        """Resolve a Discord user id to their linked Minecraft identity + tier.

        Added for **vets-anni / fishbot** ``/rsvp``: fishbot needs to know who
        the invoking Discord user *is* in Minecraft terms, but dazebot owns the
        Discord<->MC link, so it asks here instead of duplicating linking.

        Same auth + fail-closed pattern as the other ``/api/internal/*``
        endpoints (shared ``DAZEBOT_INTROSPECT_SECRET``, verify network only).
        Reuses :func:`resolve_tier` / :func:`_find_member` — no new dazebot
        model, env var, or migration.

        Body: ``{"discord_id": "<snowflake string>"}``
        Response (200 even when not linked, so callers branch on ``linked``)::

            {"linked": bool, "disc_uuid": str,
             "mc_uuid": str|null, "mc_username": str|null,
             "tier": str|null,        # member|waitlist|honourary|other
             "blocked": bool, "reason": str|null}
        """
        expected = os.environ.get("DAZEBOT_INTROSPECT_SECRET")
        if not expected:
            logger.error(
                "anni_identity: DAZEBOT_INTROSPECT_SECRET not set; refusing"
            )
            raise HTTPException(status_code=503, detail="anni-identity disabled")
        if x_introspect_secret != expected:
            raise HTTPException(status_code=401, detail="unauthorized")

        raw = (body or {}).get("discord_id")
        discord_id = str(raw).strip() if raw is not None else ""
        if not discord_id.isdigit():
            raise HTTPException(
                status_code=400, detail="missing/invalid 'discord_id' in body"
            )

        member = _find_member(bot, int(discord_id))
        if member is None:
            return {
                "linked": False,
                "disc_uuid": discord_id,
                "mc_uuid": None,
                "mc_username": None,
                "tier": None,
                "blocked": False,
                "reason": "discord member not found in any guild",
            }

        resolved = await resolve_tier(member)
        linked = resolved.mc_uuid is not None
        return {
            "linked": linked,
            "disc_uuid": discord_id,
            "mc_uuid": resolved.mc_uuid,
            "mc_username": resolved.mc_username,
            "tier": resolved.tier,
            "blocked": resolved.blocked,
            "reason": None if linked else "no linked minecraft account",
        }

    @app.get("/api/internal/glinted")
    async def glinted(
        x_introspect_secret: str | None = Header(default=None),
    ):
        """Return the 8-slot "currently glinted" list for temporary-server.

        Slots 1-4 are filled from the top 4 entries of
        ``glints.leaderboard(bot)`` (already filtered to MEMBER /
        WAITLISTED / HONOURARY by ``is_eligible_member``).

        Slot 5 is the top shopping-donation recipient over the rolling
        30-day window, restricted to currently-online Returners (same
        180s recency as slot 6). NO FALLTHROUGH — if the top monthly
        shopping donor is offline, ineligible, or already occupying an
        earlier / later slot, this position is ``null``. The intent is
        to spotlight the current top shopping contributor when they're
        around; a duplicate or offline situation just leaves the slot
        empty rather than promoting a lower-ranked donor.

        Slot 6 is the top cumulative donation recipient among Returners
        observed online in the last ``ONLINE_RECENCY_SECONDS`` (180s),
        deduped against the mc_ids already occupying slots 1-5 and 7-8.
        Unique to this slot: dedup/ineligibility *falls through* to the
        next-best candidate rather than yielding null — the intent is
        "recognise the top historical donor who's around right now",
        so a conflict should keep searching, not waste the slot.
        ``null`` only when no eligible online donor exists at all.

        Slots 7-8 are filled from the two most-recent distinct recipients
        with a qualifying donation milestone (``value >= 5%`` of their
        cumulative-received total at the time of that donation). Subject
        to the same MEMBER / WAITLISTED / HONOURARY eligibility filter as
        slots 1-5 — an ineligible/unlinked recipient yields ``null``
        rather than promoting a lower-ranked donor.

        Slot positions are positional: if a slot can't be filled (no
        linked MC, ineligible role, fewer than 4 CTP glinters, no
        eligible online top monthly shopper, no online donor, fewer
        than 2 milestone donors), that slot is ``null``. Slot 6 is the
        sole exception to "no promotion": it walks the online-donor
        ranking until it finds an eligible non-duplicate.

        Response::

            {"slots": [{"mc_uuid": str, "mc_username": str} | null, x8]}

        Same auth + fail-closed pattern as the other ``/api/internal/*``
        endpoints (``DAZEBOT_INTROSPECT_SECRET``, verify network only).
        """
        expected = os.environ.get("DAZEBOT_INTROSPECT_SECRET")
        if not expected:
            logger.error(
                "glinted: DAZEBOT_INTROSPECT_SECRET not set; refusing"
            )
            raise HTTPException(status_code=503, detail="glinted disabled")
        if x_introspect_secret != expected:
            raise HTTPException(status_code=401, detail="unauthorized")

        # Pre-fetch slot 7-8 candidates up front so slots 5 and 6 can dedup
        # against them. Reusing the list also avoids a second DB call
        # when we fill slots 7-8 below. Online set is used by BOTH slot 5
        # (shopping) and slot 6 (donations) — fetch once.
        glinted_members, _standby = await glints_svc.leaderboard(bot)
        milestone_recipients = await donations_svc.donation_milestone_recipients(limit=2)
        online_mc_ids = await currently_online_returners_mc_ids()
        guild = bot.get_guild(CurrConfig.GUILD)

        # Slots 1-4: top 4 CTP glinters. Track filled mc_ids for slot-5/6 dedup.
        slots: list[dict | None] = []
        used_mc_ids: set = set()
        for member, _total in glinted_members[:4]:
            disc = (
                await DiscordAccount.filter(disc_uuid=str(member.id))
                .select_related("minecraft_account")
                .first()
            )
            mc = disc.minecraft_account if disc is not None else None
            if mc is None:
                slots.append(None)
                continue
            slots.append({"mc_uuid": mc.uuid, "mc_username": mc.mc_username})
            used_mc_ids.add(mc.id)
        while len(slots) < 4:
            slots.append(None)

        # Slot 5: top monthly shopping donor among currently-online Returners.
        # NO FALLTHROUGH — offline / dedup / ineligible => slot = None.
        # Deduped against slots 1-4 and the about-to-be-filled 7-8.
        used_mc_ids |= {mc.id for mc in milestone_recipients}
        top_shopper = await shopping_svc.top_monthly_shopping_donor_online(online_mc_ids)
        slot5: dict | None = None
        if top_shopper is not None and top_shopper.id not in used_mc_ids:
            disc = await DiscordAccount.filter(minecraft_account_id=top_shopper.id).first()
            member = None
            if disc is not None and guild is not None:
                try:
                    member = guild.get_member(int(disc.disc_uuid))
                except (TypeError, ValueError):
                    member = None
            if member is not None and glints_svc.is_eligible_member(member):
                slot5 = {"mc_uuid": top_shopper.uuid, "mc_username": top_shopper.mc_username}
                used_mc_ids.add(top_shopper.id)
        slots.append(slot5)

        # Slot 6: top cumulative donor among currently-online Returners,
        # de-duped against slots 1-5 (via used_mc_ids) and 7-8. Unlike
        # slots 5, 7, 8, this slot *falls through* on dedup or
        # ineligibility — see endpoint docstring.
        ranked_online = await donations_svc.leaderboard_totals_for_mc_ids(online_mc_ids)
        slot6: dict | None = None
        for mc, _total in ranked_online:
            if mc.id in used_mc_ids:
                continue
            disc = await DiscordAccount.filter(minecraft_account_id=mc.id).first()
            member = None
            if disc is not None and guild is not None:
                try:
                    member = guild.get_member(int(disc.disc_uuid))
                except (TypeError, ValueError):
                    member = None
            if member is None or not glints_svc.is_eligible_member(member):
                continue
            slot6 = {"mc_uuid": mc.uuid, "mc_username": mc.mc_username}
            break
        slots.append(slot6)

        # Slots 7-8: two most recent distinct donation-milestone
        # recipients, same eligibility filter as slots 1-4.
        for mc in milestone_recipients:
            disc = (
                await DiscordAccount.filter(minecraft_account_id=mc.id).first()
                if guild is not None else None
            )
            member = None
            if disc is not None and guild is not None:
                try:
                    member = guild.get_member(int(disc.disc_uuid))
                except (TypeError, ValueError):
                    member = None
            if member is None or not glints_svc.is_eligible_member(member):
                slots.append(None)
                continue
            slots.append({"mc_uuid": mc.uuid, "mc_username": mc.mc_username})
        while len(slots) < 8:
            slots.append(None)
        return {"slots": slots}

    @app.get("/api/internal/donor_candidates")
    async def donor_candidates(
        x_introspect_secret: str | None = Header(default=None),
    ):
        """Return the top-20 cumulative donation recipients, filtered to
        members holding MEMBER / WAITLISTED / HONOURARY, ranked desc by
        cumulative-donation total.

        Consumed by temporary-server's ``donor_pool_poller``, which proxies
        to ``GET /v1/outbound/donor_pool`` for vetsmod. vetsmod intersects
        this list with its real-time tab-list observation to pick the
        highest-ranked currently-online donor and shimmer them — the slot-6
        equivalent, but computed client-side at game-tick cadence so the
        shimmer lights up effectively instantly on login (vs. the
        ``glinted`` endpoint's worst-case ~5min refresh).

        Response::

            {"donors": [{"mc_uuid": str, "mc_username": str}, ...]}

        Up to 20 entries. No "currently online" filter — that happens in
        vetsmod. No dedup against CTP slots 1-5 / milestone slots 7-8;
        set-union on the vetsmod side handles overlap.

        Same auth + fail-closed pattern as ``/api/internal/glinted``.
        """
        expected = os.environ.get("DAZEBOT_INTROSPECT_SECRET")
        if not expected:
            logger.error(
                "donor_candidates: DAZEBOT_INTROSPECT_SECRET not set; refusing"
            )
            raise HTTPException(status_code=503, detail="donor_candidates disabled")
        if x_introspect_secret != expected:
            raise HTTPException(status_code=401, detail="unauthorized")

        ranked = await donations_svc.top_eligible_donors(bot, limit=20)
        return {
            "donors": [
                {"mc_uuid": mc.uuid, "mc_username": mc.mc_username}
                for mc, _total in ranked
            ]
        }

    @app.get("/api/internal/sudoku/today")
    async def sudoku_today(
        x_introspect_secret: str | None = Header(default=None),
    ):
        """Return the newest daily sudoku for temporary-server's poller.

        Response: ``{"day": "YYYY-MM-DD", "givens": "<81 digits, 0 = blank>",
        "difficulty": "easy"|"medium"|"hard"}``. ``503`` if no puzzle exists yet.

        Same auth + fail-closed pattern as the other ``/api/internal/*``
        endpoints (``DAZEBOT_INTROSPECT_SECRET``, verify network only).
        """
        expected = os.environ.get("DAZEBOT_INTROSPECT_SECRET")
        if not expected:
            logger.error(
                "sudoku_today: DAZEBOT_INTROSPECT_SECRET not set; refusing"
            )
            raise HTTPException(status_code=503, detail="sudoku disabled")
        if x_introspect_secret != expected:
            raise HTTPException(status_code=401, detail="unauthorized")

        puzzle = await sudoku_week.today()
        if puzzle is None:
            raise HTTPException(status_code=503, detail="no puzzle yet")
        return puzzle

    @app.post("/api/internal/sudoku/submit")
    async def sudoku_submit(
        body: dict = Body(...),
        x_introspect_secret: str | None = Header(default=None),
    ):
        """Record one solved board, forwarded by ``temporary-server``, which
        stamps ``disc_uuid`` from the session.

        Body: ``{"disc_uuid": str, "day": "YYYY-MM-DD",
        "grid": "<81 digits 1-9>", "fills": [81 ints]}``
        Response: ``{"status": "ok", "seconds": int, "rank": int,
        "streak": int, "duplicate": bool}``

        ``400`` malformed or wrong board, ``403`` not a member of the server,
        ``410`` that day is closed or unknown, ``503`` bot not ready. Same auth
        pattern as above.
        """
        expected = os.environ.get("DAZEBOT_INTROSPECT_SECRET")
        if not expected:
            logger.error(
                "sudoku_submit: DAZEBOT_INTROSPECT_SECRET not set; refusing"
            )
            raise HTTPException(status_code=503, detail="sudoku disabled")
        if x_introspect_secret != expected:
            raise HTTPException(status_code=401, detail="unauthorized")
        # Uvicorn starts before the gateway is ready, and with no guilds cached
        # every player would look like a non-member.
        if not bot.is_ready():
            raise HTTPException(status_code=503, detail="bot not ready")

        try:
            return await sudoku_week.submit(bot, body)
        except sudoku_week.SubmitRejected as exc:
            raise HTTPException(status_code=exc.status, detail=exc.detail)

    return app
