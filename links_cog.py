"""links_cog.py — invite creation helpers.

There is no 🔗︱links channel any more: role invite links were replaced by the password system
(role_passwords.py + roles_cog.py's Get Role menu). What is left here are the two permanent, roleless
invites KAMLA still needs:

  * ensure_kamla_invite — the "Join server" button on the developer's private join-log (webhook.py).
  * ensure_visitor_invite — the ONE link posted in 📊︱server-status (installer.py). Anyone who joins through
    it, or any other way, becomes VISITOR automatically (see main.py's on_member_join), so this invite grants
    no role itself — there is no more per-role invite link for anyone to share.

Discord's "Community Invites" feature (role_ids on an invite) is no longer used for the tournament roles —
those are now handed out by Get Role plus a password (role_passwords.py) — but the raw HTTP helper below is
kept for the one other place in this codebase that still needs a role-granting invite.
"""

import logging

import discord

from config import config_manager
from naming import CH_STATUS
from ratelimit import bulk, describe

log = logging.getLogger("kamla.links")


async def _http_create_invite(channel, payload: dict, reason: str) -> dict:
    """POST /channels/{id}/invites with a raw payload (role_ids is not in discord.py's create_invite)."""
    route = discord.http.Route("POST", "/channels/{channel_id}/invites", channel_id=channel.id)
    return await channel._state.http.request(route, json=payload, reason=reason)


async def create_invite(channel, role, label: str) -> dict:
    """A permanent, unlimited, unique invite. With `role`, Discord is asked to grant it on acceptance.

    Returns {"code", "url", "native"}; native=True means Discord itself grants the role on acceptance."""
    reason = f"KAMLA invite: {label}"
    if role is not None:
        payload = {"max_age": 0, "max_uses": 0, "unique": True, "role_ids": [str(role.id)]}
        try:
            data = await bulk.run(lambda: _http_create_invite(channel, payload, reason), label=f"role invite {label}")
            code = data["code"]
            return {"code": code, "url": f"https://discord.gg/{code}", "native": True}
        except discord.HTTPException as e:
            log.info("Discord refused a role-granting invite for %s (%s); using a plain invite.", label, describe(e))
    inv = await bulk.run(lambda: channel.create_invite(max_age=0, max_uses=0, unique=True, reason=reason),
                         label=f"create invite {label}")
    return {"code": inv.code, "url": inv.url, "native": False}


async def _ensure_plain_invite(guild: discord.Guild, cfg_key: str, label: str) -> str:
    """Shared logic for the two permanent, roleless invites below: reuse the stored one while it still
    exists, otherwise make (and store) a fresh one."""
    channel = discord.utils.get(guild.text_channels, name=CH_STATUS)
    if channel is None:
        return ""
    cfg = await config_manager.get_config(guild)
    entry = dict(cfg.get(cfg_key) or {})
    if entry.get("code"):
        try:
            live_codes = {i.code for i in await guild.invites()}
        except discord.HTTPException:
            live_codes = None
        if live_codes is not None and entry["code"] not in live_codes:
            entry = {}
    if not entry.get("code"):
        made = await create_invite(channel, None, label)
        entry = {"code": made["code"], "url": made["url"]}
        await config_manager.update_config(guild, **{cfg_key: entry})
    return entry.get("url", "")


async def ensure_kamla_invite(guild: discord.Guild) -> str:
    """The permanent 'KAMLA' invite (shown as the 'Join server' button on the developer log). '' on failure."""
    try:
        return await _ensure_plain_invite(guild, "kamla_invite", "KAMLA")
    except Exception as e:  # noqa: BLE001
        log.warning("Could not prepare the KAMLA invite for guild %s: %s", guild.id, describe(e))
        return ""


async def ensure_visitor_invite(guild: discord.Guild) -> str:
    """The permanent VISITOR invite posted in server-status. '' on failure."""
    try:
        return await _ensure_plain_invite(guild, "visitor_invite", "visitor")
    except Exception as e:  # noqa: BLE001
        log.warning("Could not prepare the visitor invite for guild %s: %s", guild.id, describe(e))
        return ""



