"""tabbycat_links.py — ties one Discord member to one Tabbycat speaker/adjudicator identity, for the "Tabbycat
integration" /st management style. A member links their own account with /t link, giving their tournament's
private-URL key (and passcode, if that tournament uses one); Tabbycat's own /me endpoint (see
TabbycatParticipantClient.identify in tabbycat_client.py) then says who that is — there is no separate mapping
to maintain, KAMLA only needs to remember the key itself.

Stored under cfg["tabbycat_links"][str(discord_user_id)], next to the guild's single shared admin connection
(cfg["tabbycat"] — url/slug/token, set up by an organiser with /tab, see tabbycat_cog.py) whose url/slug every
linked key is checked against. A member's own url_key and passcode are credentials — never reposted into a
channel, logged, or shown to anyone but that member (ephemeral replies only).
"""

import logging

from config import config_manager
from tabbycat_client import ParticipantIdentity, TabbycatParticipantClient

log = logging.getLogger("kamla.tabbycatlinks")

CFG_KEY = "tabbycat_links"


async def get_tab_connection(guild) -> dict | None:
    """The guild's shared Tabbycat connection (url/slug/token) set up with /tab, or None if not connected."""
    cfg = await config_manager.get_config(guild)
    conn = cfg.get("tabbycat")
    return dict(conn) if isinstance(conn, dict) and conn.get("url") and conn.get("slug") else None


async def get_link(guild, discord_user_id: int) -> dict | None:
    cfg = await config_manager.get_config(guild)
    links = cfg.get(CFG_KEY) or {}
    link = links.get(str(discord_user_id))
    return dict(link) if isinstance(link, dict) else None


async def set_link(guild, discord_user_id: int, url_key: str, passcode: str, identity: ParticipantIdentity) -> None:
    cfg = await config_manager.get_config(guild)
    links = dict(cfg.get(CFG_KEY) or {})
    links[str(discord_user_id)] = {
        "url_key": url_key,
        "passcode": passcode or "",
        "kind": identity.kind,
        "participant_id": identity.participant_id,
        "name": identity.name,
        "team_name": identity.team_name,
        "team_emoji": identity.team_emoji,
    }
    await config_manager.update_config(guild, **{CFG_KEY: links})


async def remove_link(guild, discord_user_id: int) -> bool:
    """True if a link existed and was removed; False if there was nothing to remove."""
    cfg = await config_manager.get_config(guild)
    links = dict(cfg.get(CFG_KEY) or {})
    if str(discord_user_id) not in links:
        return False
    links.pop(str(discord_user_id), None)
    await config_manager.update_config(guild, **{CFG_KEY: links})
    return True


async def linked_discord_id_for(guild, participant_id: int, kind: str) -> int | None:
    """Reverse lookup: which Discord member (if any) has linked the given Tabbycat speaker/adjudicator id. Used
    when KAMLA needs to go the other way — e.g. mentioning the debaters in a released matchup, or working out
    which Discord member chairs a given room."""
    cfg = await config_manager.get_config(guild)
    for discord_id, link in (cfg.get(CFG_KEY) or {}).items():
        if isinstance(link, dict) and link.get("kind") == kind and link.get("participant_id") == participant_id:
            try:
                return int(discord_id)
            except (TypeError, ValueError):
                continue
    return None


async def client_for(guild, discord_user_id: int) -> TabbycatParticipantClient | None:
    """A ready-to-use participant client for this member's stored link, or None if either the guild has no
    Tabbycat connection or this member hasn't linked an account yet."""
    conn = await get_tab_connection(guild)
    link = await get_link(guild, discord_user_id)
    if not conn or not link or not link.get("url_key"):
        return None
    return TabbycatParticipantClient(conn["url"], conn["slug"], link["url_key"], link.get("passcode", ""))
