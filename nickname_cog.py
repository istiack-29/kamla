"""
nickname_cog.py — keeps a role tag at the start of every member's nickname.

    [O] ORG   [CA] CAP   [T] TABBY   [E] EQUITY   [DCA] DCA
    [J] INVITED ADJUDICATOR   [IA&T] INDEPENDENT OR TRAINEE ADJUDICATOR   [D] DEBATER   [V] VISITOR

* Automatic: whenever a member's roles (or nickname) change, the tag is re-applied.
  Changes are debounced per member, so the role swap KAMLA performs (remove old role,
  add new one) results in ONE nickname edit, not two.
* /nicknames: admins can sync everyone who is already in the server (paced).
* Members who lost every KAMLA role get their tag removed again.
* Zero-request fast path: members whose nickname is already correct are skipped
  locally, and the server owner / members above the bot are skipped *before* calling
  Discord (a guaranteed 403 would only count towards Discord's invalid-request limit).
"""

import asyncio
import logging
import os
import re
import time

import discord
from discord import app_commands
from discord.ext import commands

from config import is_organiser
from ratelimit import bulk, describe

log = logging.getLogger("kamla.nick")

# Highest priority first: a member who somehow holds several roles gets the most senior tag.
PRIORITY = [
    ("ORG", "[O]"),
    ("CAP", "[CA]"),
    ("TABBY", "[T]"),
    ("EQUITY", "[E]"),
    ("DCA", "[DCA]"),
    ("INVITED ADJUDICATOR", "[J]"),
    ("INDEPENDENT OR TRAINEE ADJUDICATOR", "[IA&T]"),
    ("DEBATER", "[D]"),
    ("VISITOR", "[V]"),
]
_PREFIX_RE = re.compile(r"^\s*\[(?:O|CA|T|E|DCA|J|IA&T|D|V)\]\s*")
MAX_NICK = 32
DEBOUNCE_SECONDS = 2.0
STARTUP_DELAY = 30.0          # let the bot settle before the start-up reconcile
STARTUP_GAP = 2.0             # pause between servers


def prefix_for(member) -> str | None:
    names = {r.name for r in member.roles}
    for role_name, prefix in PRIORITY:
        if role_name in names:
            return prefix
    return None


def strip_prefix(name: str) -> str:
    previous = None
    while previous != name:
        previous = name
        name = _PREFIX_RE.sub("", name, count=1)
    return name.strip()


def _natural_name(member) -> str:
    return getattr(member, "global_name", None) or member.name


def desired_nick(member) -> str | None:
    """The nickname the member SHOULD have (None = no nickname)."""
    base = strip_prefix(member.nick or _natural_name(member)) or member.name
    prefix = prefix_for(member)
    if prefix:
        room = MAX_NICK - len(prefix) - 1
        return f"{prefix} {base[:room].rstrip()}"
    if member.nick and _PREFIX_RE.match(member.nick):      # lost their role: remove our tag
        return None if base == _natural_name(member) else base[:MAX_NICK]
    return member.nick                                       # nothing of ours to touch


async def apply_tabbycat_name(member, base_name: str) -> str:
    """Set member's nickname BASE (the part after any [D]/[J]/... tag) to base_name — used when linking a
    Tabbycat account (tabbycat_links.py): base_name is '{team emoji} {Tabbycat display name}' for a debater.
    Setting member.nick here, then immediately resyncing, means the normal tag system (desired_nick/sync_member
    above) keeps this exact base under whatever prefix the member's current role calls for, from now on —
    no separate code path needed to keep it in sync later. Returns the same outcomes as sync_member."""
    reason = skip_reason(member)
    if reason:
        log.info("Tabbycat-linked nickname for %s not applied: %s.", member.id, reason)
        return "skipped"
    try:
        await bulk.run(lambda: member.edit(nick=base_name[:MAX_NICK].rstrip(), reason="KAMLA Tabbycat link"),
                      label="nickname")
    except discord.Forbidden:
        log.warning("Discord refused the Tabbycat-linked nickname for %s (403).", member.id)
        return "skipped"
    except Exception as e:  # noqa: BLE001
        log.warning("Could not set Tabbycat-linked nickname for %s: %s", member.id, describe(e))
        return "failed"
    return await sync_member(member)   # layer the normal [D]/[J]/... prefix on top of the new base


REASON_PERMISSION = "KAMLA lacks the Manage Nicknames permission"
REASON_OWNER = "server owner (Discord never lets a bot change the owner's nickname)"
REASON_HIERARCHY = "their top role is above KAMLA's role"


def _rank(role) -> tuple[int, int]:
    """Discord's real ordering: a higher position wins; on a tie the LOWER role id is the higher role.
    Mirrors installer.py's `_rank`, which fixes the exact same gateway-cache lag for the server-status
    hierarchy reminder — keep both in sync if Discord's tie-break rule ever changes."""
    return (getattr(role, "position", 0), -int(getattr(role, "id", 0) or 0))


# ── live hierarchy snapshot ──────────────────────────────────────────────────
# discord.py's cached Role.position (and, occasionally, KAMLA's own cached role set) can lag behind a role
# drag-and-drop reorder done in the Discord UI for a little while (a long-known gateway-cache quirk — see
# Rapptz/discord.py#4087). That lag is exactly what makes /nicknames say "their top role is above KAMLA's
# role" right after an admin has *just* dragged KAMLA's role to the top. A short-lived, fresh-from-the-API
# snapshot sidesteps that: it's used whenever it's available, and silently falls back to the (possibly stale)
# cached Role objects if the fetch fails, so this is never a hard dependency.
POSITION_TTL = 20.0
_hierarchy_cache: dict[int, tuple[float, dict, set | None]] = {}


async def live_hierarchy(guild) -> tuple[dict, set | None]:
    """A fresh id -> Role map (straight from the API) plus KAMLA's own freshly-fetched role ids, cached per
    guild for POSITION_TTL seconds. Falls back to the last good reading (or an empty/`None` pair) if a
    request fails, so this is never a hard dependency."""
    now = time.monotonic()
    cached = _hierarchy_cache.get(guild.id)
    if cached and now - cached[0] < POSITION_TTL:
        return cached[1], cached[2]
    try:
        fresh_roles = await guild.fetch_roles()
    except Exception as e:  # noqa: BLE001 - never let a stale read become a hard failure
        log.info("Could not refresh role positions for guild %s (using cached data): %s", guild.id, describe(e))
        return (cached[1], cached[2]) if cached else ({}, None)
    by_id = {r.id: r for r in fresh_roles}
    my_role_ids: set | None = None
    try:
        my_role_ids = {r.id for r in (await guild.fetch_member(guild.me.id)).roles}
    except Exception as e:  # noqa: BLE001
        log.info("Could not refresh KAMLA's own role set for guild %s (using cached data): %s", guild.id, describe(e))
    _hierarchy_cache[guild.id] = (now, by_id, my_role_ids)
    return by_id, my_role_ids


def _effective_role(role, fresh_by_id: dict | None):
    """`role`, or its fresher equivalent from `fresh_by_id` when one exists."""
    if fresh_by_id:
        fresh = fresh_by_id.get(getattr(role, "id", None))
        if fresh is not None:
            return fresh
    return role


def _top_rank(member, guild, hierarchy: tuple[dict, set] | None) -> tuple[int, int]:
    """The highest-ranked role `member` holds, as a Discord-order rank tuple (see `_rank`). For KAMLA itself
    (`member is guild.me`), the freshly-fetched role set (when available) is trusted over the cached `.roles`
    list, since that is the one known to occasionally lag — see `live_hierarchy`. `guild` is taken as a
    separate argument (rather than `member.guild`) so this also works for a bare `guild.me` that has no
    `.guild` back-reference of its own."""
    fresh_by_id, my_role_ids = hierarchy or (None, None)
    if (my_role_ids is not None and fresh_by_id
            and getattr(member, "id", None) == getattr(guild.me, "id", None)):
        held = [fresh_by_id[i] for i in my_role_ids if i in fresh_by_id]
        if held:
            return max(_rank(r) for r in held)
    return _rank(_effective_role(member.top_role, fresh_by_id))


def skip_reason(member, hierarchy: tuple[dict, set] | None = None) -> str | None:
    """Why KAMLA cannot change this member's nickname, or None if it can. Pure/local (no API request) unless
    a fresh `hierarchy` snapshot (from live_hierarchy) is supplied, in which case the hierarchy check uses
    that instead of the possibly-stale cached Role data."""
    guild = member.guild
    perms = getattr(guild.me, "guild_permissions", None)
    if perms is not None and not (perms.administrator or perms.manage_nicknames):
        return REASON_PERMISSION
    if member.id == guild.owner_id:
        return REASON_OWNER
    if _top_rank(member, guild, hierarchy) >= _top_rank(guild.me, guild, hierarchy):
        return REASON_HIERARCHY
    return None


def plan(member, hierarchy: tuple[dict, set] | None = None) -> tuple[str, str | None]:
    """('ok'|'skip'|'edit', nick). Pure/local unless `hierarchy` is supplied (see skip_reason)."""
    if member.bot:
        return "skip", None
    desired = desired_nick(member)
    if desired == member.nick:
        return "ok", None
    if skip_reason(member, hierarchy):
        return "skip", None
    return "edit", desired


async def sync_member(member, hierarchy: tuple[dict, set] | None = None) -> str:
    """Returns 'updated' | 'ok' | 'skipped' | 'failed'. Every non-obvious outcome is logged with its reason,
    so "the nickname did not change" can always be explained from the logs."""
    action, nick = plan(member, hierarchy)
    if action == "ok":
        return "ok"
    if action == "skip":
        log.info("Nickname of %s left unchanged: %s.", member.id, skip_reason(member, hierarchy) or "bot account")
        return "skipped"
    try:
        await bulk.run(lambda: member.edit(nick=nick, reason="KAMLA role tag"), label="nickname")
        log.info("Nickname of %s set to %r.", member.id, nick)
        return "updated"
    except discord.Forbidden:
        log.warning("Discord refused the nickname change for %s (403). In Server Settings → Roles, move KAMLA's "
                    "role above every tournament role and make sure it has Manage Nicknames.", member.id)
        return "skipped"
    except Exception as e:  # noqa: BLE001
        log.warning("Could not set nickname for %s: %s", member.id, describe(e))
        return "failed"


class NicknameCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._tasks: dict[tuple[int, int], asyncio.Task] = {}
        self._rerun: set[tuple[int, int]] = set()
        self._sweeping: set[int] = set()
        self._startup_task: asyncio.Task | None = None
        self._startup_done = False

    async def cog_unload(self) -> None:
        for t in list(self._tasks.values()) + ([self._startup_task] if self._startup_task else []):
            if t and not t.done():
                t.cancel()
        self._tasks.clear()

    # ── start-up reconcile ──────────────────────────────────────────────────
    # Role changes that happened while KAMLA was offline (or before this feature existed) never produced an
    # event, so those members would stay untagged until someone ran /nicknames. After every start KAMLA
    # therefore makes one quiet, paced pass: only members who actually need a change cost a request.
    # Disable with KAMLA_NICKNAME_STARTUP_SYNC=0.

    @commands.Cog.listener()
    async def on_ready(self):
        if self._startup_done or os.getenv("KAMLA_NICKNAME_STARTUP_SYNC", "1").strip() == "0":
            return
        self._startup_done = True                    # on_ready repeats after reconnects; do this once
        self._startup_task = asyncio.get_running_loop().create_task(self._startup_sweep())

    async def _startup_sweep(self) -> None:
        try:
            await asyncio.sleep(STARTUP_DELAY)
            for guild in list(self.bot.guilds):
                hierarchy = await live_hierarchy(guild)
                todo = [m for m in guild.members if plan(m, hierarchy)[0] == "edit"]
                changed = 0
                for member in todo:
                    if await sync_member(member, hierarchy) == "updated":
                        changed += 1
                if todo:
                    log.info("Start-up nickname reconcile in guild %s: %d of %d needed update.", guild.id, changed, len(todo))
                await asyncio.sleep(STARTUP_GAP)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("Start-up nickname reconcile failed: %s", describe(e))

    # ── automatic: on role / nickname change ────────────────────────────────

    @commands.Cog.listener()
    async def on_member_update(self, before: discord.Member, after: discord.Member):
        if after.bot:
            return
        if before.roles == after.roles and before.nick == after.nick:
            return
        self._schedule(after)

    def _schedule(self, member: discord.Member) -> None:
        key = (member.guild.id, member.id)
        running = self._tasks.get(key)
        if running and not running.done():
            self._rerun.add(key)           # state changed again meanwhile: re-check once more
            return

        async def job() -> None:
            try:
                while True:
                    self._rerun.discard(key)
                    await asyncio.sleep(DEBOUNCE_SECONDS)
                    current = member.guild.get_member(member.id)
                    if current is not None:
                        hierarchy = await live_hierarchy(current.guild)
                        await sync_member(current, hierarchy)
                    if key not in self._rerun:
                        break
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                log.warning("Nickname sync failed for %s: %s", member.id, describe(e))
            finally:
                self._tasks.pop(key, None)

        self._tasks[key] = asyncio.get_running_loop().create_task(job())

    # ── /nicknames: sync everyone already in the server ─────────────────────

    @app_commands.command(name="nicknames", description="Set the [O]/[CA]/[T]/[E]/[J]/[D]/[V] role tag in everyone's nickname")
    @app_commands.guild_only()
    async def nicknames(self, interaction: discord.Interaction):
        if not is_organiser(interaction):
            await interaction.response.send_message("⛔ Only admins can use this command.", ephemeral=True)
            return
        guild = interaction.guild
        if guild.id in self._sweeping:
            await interaction.response.send_message("⏳ A nickname sync is already running.", ephemeral=True)
            return
        self._sweeping.add(guild.id)
        try:
            await interaction.response.defer(ephemeral=True, thinking=True)
            if not getattr(guild, "chunked", True):
                try:
                    await guild.chunk()               # make sure every member is known, not just the cached ones
                except Exception as e:  # noqa: BLE001
                    log.warning("Could not load the full member list of guild %s: %s", guild.id, describe(e))
            hierarchy = await live_hierarchy(guild)
            members = [m for m in guild.members if not m.bot]
            plans = [(m, plan(m, hierarchy)[0]) for m in members]
            todo = [m for m, action in plans if action == "edit"]
            counts = {
                "updated": 0, "failed": 0,
                "ok": sum(1 for _, a in plans if a == "ok"),
                # owner / above the bot: skipped locally, no doomed request is sent
                "skipped": sum(1 for _, a in plans if a == "skip"),
            }

            last = time.monotonic()
            for i, member in enumerate(todo, 1):
                result = await sync_member(member, hierarchy)
                counts[result] += 1
                if time.monotonic() - last > 5:
                    last = time.monotonic()
                    try:
                        await interaction.edit_original_response(
                            content=f"⏳ Updating nicknames… {i}/{len(todo)}")
                    except Exception:  # noqa: BLE001 - progress is cosmetic
                        pass

            note = ""
            skipped = [(m, skip_reason(m, hierarchy)) for m, a in plans if a == "skip" and skip_reason(m, hierarchy)]
            if skipped:
                reasons: dict[str, list] = {}
                for m, why in skipped:
                    reasons.setdefault(why, []).append(m)
                lines = []
                for why, ms in reasons.items():
                    who = ", ".join(getattr(m, "display_name", str(m.id)) for m in ms[:6]) + (" …" if len(ms) > 6 else "")
                    lines.append(f"• **{len(ms)}** — {why}: {who}")
                note = "\n\nNot changed:\n" + "\n".join(lines)
                if REASON_HIERARCHY in reasons or REASON_PERMISSION in reasons:
                    note += ("\n\n**Fix:** Server Settings → Roles → drag **KAMLA's role above all tournament roles** "
                             "(and keep Manage Nicknames or Administrator on it).")
            elif not members or not any(a == "edit" or a == "ok" for _, a in plans):
                note = "\n\nNo members with a KAMLA role were found."
            await interaction.edit_original_response(content=(
                f"✅ Nicknames synced: **{counts['updated']}** updated, **{counts['ok']}** already correct, "
                f"**{counts['skipped']}** skipped, **{counts['failed']}** failed.{note}")[:1900])
        except Exception as e:  # noqa: BLE001
            log.exception("Nickname sync failed in guild %s", guild.id)
            try:
                await interaction.edit_original_response(content=f"❌ Nickname sync failed: {describe(e)}")
            except Exception:  # noqa: BLE001
                pass
        finally:
            self._sweeping.discard(guild.id)


async def setup(bot: commands.Bot):
    await bot.add_cog(NicknameCog(bot))
