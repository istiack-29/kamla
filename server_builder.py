import asyncio
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

import discord
import time
from config import (
    KAMLA_ROLE_NAMES, ADMIN_ROLE_NAMES, config_manager, with_thread_lock
)
from ratelimit import bulk, classify, describe, Kind
import naming
from naming import (
    CH_CONFIG, CH_STATUS,
    CAT_ORGCOM, CAT_GA, CAT_PLAY, CAT_INFO, CAT_SECURITY, CH_SECURITY, CH_SETTINGS, CH_ORG, CH_DOCUMENT, VC_ORG,
    VC_CONTROL, CH_GA_TEXT, CH_MOTION, CH_ANNOUNCEMENT, CH_BREAK, CH_MATCHUP, CH_BALLOT, CH_POLL, CH_YES_NO, VC_GA,
    VC_CLASH, CH_TTT, CH_RPS, CH_TOSS, CH_SCHEDULE, CH_FORMS, CH_DEBATER_BRIEF, CH_JUDGE_BRIEF, CH_EQUITY_BRIEF,
    CH_TIMER, VC_DEBATE, VC_ADJ, CH_DEVELOPERS, CH_MEMBERS, CH_GET_ROLE, CH_HOW_TO, ROOM_CATEGORY_RE,
    AP_PREP, BP_PREP, prep_name, room_category,
)

log = logging.getLogger("kamla.builder")

_building_guilds: set[int] = set()
_restoring_guilds: set[int] = set()

# NOBODY gets the Administrator permission. Every role is an ordinary member role; the
# four organiser roles ("staff") additionally get a fixed set of moderation facilities that
# the old Administrator flag used to imply inside tournament channels. Channel visibility and
# posting rights come from the explicit per-channel overwrites below, not from a role bit.
ROLE_CONFIG = [
    {"name": "ORG",                    "color": discord.Color.red(),        "staff": True,  "hoist": True},
    {"name": "CAP",                    "color": discord.Color.orange(),     "staff": True,  "hoist": True},
    {"name": "TABBY",                  "color": discord.Color.yellow(),     "staff": True,  "hoist": True},
    {"name": "EQUITY",                 "color": discord.Color.green(),      "staff": True,  "hoist": True},
    {"name": "INVITED ADJUDICATOR",    "color": discord.Color.blue(),       "staff": False, "hoist": True},
    {"name": "INDEPENDENT OR TRAINEE ADJUDICATOR", "color": discord.Color.purple(), "staff": False, "hoist": True},
    {"name": "DCA",                    "color": discord.Color.dark_purple(),"staff": False, "hoist": True},
    {"name": "DEBATER",                "color": discord.Color.teal(),       "staff": False, "hoist": True},
    {"name": "VISITOR",                "color": discord.Color.light_grey(), "staff": False, "hoist": False},
]

MEMBER_PERMISSIONS = dict(
    view_channel=True, send_messages=True, read_message_history=True,
    connect=True, speak=True, stream=True, use_voice_activation=True,
    embed_links=True, attach_files=True, add_reactions=True,
)
# Moderation facilities of ORG / CAP / TABBY / EQUITY. Deliberately NOT included: administrator,
# manage_guild / manage_roles / manage_channels, kick / ban, and create_instant_invite.
STAFF_EXTRA_PERMISSIONS = dict(
    manage_messages=True, mute_members=True, deafen_members=True,
    move_members=True, priority_speaker=True, mention_everyone=True,
)


def role_permissions(staff: bool) -> discord.Permissions:
    values = dict(MEMBER_PERMISSIONS)
    if staff:
        values.update(STAFF_EXTRA_PERMISSIONS)
    return discord.Permissions(**values)


ORG_ACCESS_ROLES = ["ORG", "CAP", "TABBY", "EQUITY", "INVITED ADJUDICATOR"]

# ── Protected structure ────────────────────────────────────────────────────────

PROTECTED_CATEGORIES = {CAT_ORGCOM, CAT_GA, CAT_PLAY, CAT_INFO, CAT_SECURITY}

PROTECTED_TOP_LEVEL_CHANNELS = {CH_DEVELOPERS, CH_MEMBERS, CH_GET_ROLE, CH_HOW_TO}

CATEGORY_CHANNEL_STRUCTURE: dict[str, dict] = {
    CAT_ORGCOM: {
        "text":  [CH_SETTINGS, CH_ORG, CH_DOCUMENT],
        "voice": [VC_ORG, VC_CONTROL],
    },
    CAT_GA: {
        "text":  [CH_GA_TEXT, CH_MOTION, CH_ANNOUNCEMENT, CH_BREAK, CH_MATCHUP, CH_BALLOT, CH_POLL, CH_YES_NO],
        "voice": [VC_GA, VC_CLASH],
    },
    CAT_PLAY: {
        "text":  [CH_TTT, CH_RPS, CH_TOSS],
        "voice": [],
    },
    CAT_INFO: {
        "text":  [CH_SCHEDULE, CH_FORMS, CH_DEBATER_BRIEF, CH_JUDGE_BRIEF, CH_EQUITY_BRIEF],
        "voice": [],
    },
    CAT_SECURITY: {
        "text":  [CH_SECURITY],
        "voice": [],
    },
}


def _allow(*perms) -> discord.PermissionOverwrite:
    ow = discord.PermissionOverwrite()
    for p in perms:
        setattr(ow, p, True)
    return ow


def _role_ow(admin: bool = False, view: bool = True, send: bool = True) -> discord.PermissionOverwrite:
    ow = discord.PermissionOverwrite(view_channel=view)
    if view:
        ow.read_message_history = True
    if send:
        ow.send_messages = True
        ow.attach_files = True
        ow.embed_links = True
    if admin:
        ow.manage_messages = True
    return ow


# ── Discord hard limits ────────────────────────────────────────────────────────
# Documented by Discord support / community references: 500 channels per server
# (categories included) and 50 categories per server. A request that exceeds them
# can never succeed, but the old code only discovered that after hundreds of calls
# and then a retry would wipe + rebuild from zero — a self-inflicted request storm.
DISCORD_MAX_CHANNELS = 500
DISCORD_MAX_CATEGORIES = 50

TOP_LEVEL_CHANNELS = [CH_DEVELOPERS, CH_MEMBERS, CH_GET_ROLE, CH_HOW_TO]
INFO_CHANNELS = [CH_SCHEDULE, CH_FORMS, CH_DEBATER_BRIEF, CH_JUDGE_BRIEF, CH_EQUITY_BRIEF]
GA_ANNOUNCE_CHANNELS = [CH_MOTION, CH_ANNOUNCEMENT, CH_BREAK, CH_MATCHUP, CH_BALLOT, CH_POLL, CH_YES_NO]
# Channels KAMLA creates before /st runs (the installer's two management channels).
MANAGEMENT_CHANNELS = 2


def base_channel_count() -> int:
    """Channels (categories included) created by a fresh build, excluding ROOM categories."""
    total = len(TOP_LEVEL_CHANNELS)
    for structure in CATEGORY_CHANNEL_STRUCTURE.values():
        total += 1 + len(structure["text"]) + len(structure["voice"])
    return total


def room_channel_count(fmt: str) -> int:
    """Channels in one ROOM XX category, category itself included."""
    preps = 2 if fmt.lower() == "ap" else 4
    return 1 + 1 + 1 + preps + 1          # category + timer + DEBATE ROOM + preps + ADJUDICATION


def max_rooms_for_fresh_build(fmt: str) -> int:
    """Largest room count a fresh server can hold (the two management channels already exist)."""
    by_channels = (DISCORD_MAX_CHANNELS - MANAGEMENT_CHANNELS - base_channel_count()) // room_channel_count(fmt)
    by_categories = DISCORD_MAX_CATEGORIES - len(CATEGORY_CHANNEL_STRUCTURE)
    return max(0, min(by_channels, by_categories))


def capacity_problem_fresh_build(fmt: str, rooms: int) -> str | None:
    limit = max_rooms_for_fresh_build(fmt)
    if rooms <= limit:
        return None
    return (
        f"Discord allows at most {DISCORD_MAX_CHANNELS} channels and {DISCORD_MAX_CATEGORIES} categories per server, "
        f"so a {fmt.upper()} tournament can have at most **{limit}** rooms (you asked for {rooms}). "
        "Nothing was changed."
    )


def capacity_problem_add_room(guild: discord.Guild, fmt: str) -> str | None:
    if len(guild.channels) + room_channel_count(fmt) > DISCORD_MAX_CHANNELS:
        return f"This server would exceed Discord's {DISCORD_MAX_CHANNELS}-channel limit."
    if len(guild.categories) + 1 > DISCORD_MAX_CATEGORIES:
        return f"This server would exceed Discord's {DISCORD_MAX_CATEGORIES}-category limit."
    return None


# ── Job coordination ──────────────────────────────────────────────────────────

class BuildInProgress(RuntimeError):
    """Another structure-changing job is already running for this guild."""


_job_locks: dict[int, asyncio.Lock] = {}


@asynccontextmanager
async def building_job(guild: discord.Guild):
    """Exclusive per-guild structure job (build / add room / remove room / switch format).
    Two admins pressing buttons at once used to run two builds concurrently (duplicates,
    doubled traffic); the second now gets a clear message instead."""
    lock = _job_locks.setdefault(guild.id, asyncio.Lock())
    if lock.locked():
        raise BuildInProgress("A server build/change is already running. Wait for it to finish.")
    async with lock:
        added = guild.id not in _building_guilds
        _building_guilds.add(guild.id)
        try:
            yield
        finally:
            if added:
                _building_guilds.discard(guild.id)


@asynccontextmanager
async def _marked_building(guild: discord.Guild):
    """Keep the channel guard quiet while a wipe/build runs, even when called outside building_job."""
    added = guild.id not in _building_guilds
    _building_guilds.add(guild.id)
    try:
        yield
    finally:
        if added:
            _building_guilds.discard(guild.id)


# ── Reporting ─────────────────────────────────────────────────────────────────

@dataclass
class BuildReport:
    created: list[str] = field(default_factory=list)
    reused: list[str] = field(default_factory=list)
    reconciled: list[str] = field(default_factory=list)
    failed: list[tuple[str, str, str]] = field(default_factory=list)   # (what, kind, detail)
    _perm_streak: int = 0

    @property
    def ok(self) -> bool:
        return not self.failed

    def merge(self, other: "BuildReport") -> None:
        self.created += other.created
        self.reused += other.reused
        self.reconciled += other.reconciled
        self.failed += other.failed

    def summary(self) -> str:
        line = f"created {len(self.created)}, reused {len(self.reused)}"
        if self.reconciled:
            line += f", fixed permissions on {len(self.reconciled)}"
        if self.failed:
            line += f", FAILED {len(self.failed)}"
        return line

    def failure_text(self, limit: int = 8) -> str:
        rows = [f"• {what} — {kind}: {detail}" for what, kind, detail in self.failed[:limit]]
        if len(self.failed) > limit:
            rows.append(f"…and {len(self.failed) - limit} more (see logs)")
        return "\n".join(rows)


class BuildIncomplete(RuntimeError):
    def __init__(self, report: BuildReport, message: str = "") -> None:
        self.report = report
        super().__init__(message or f"Build incomplete: {report.summary()}")


async def _step(report: BuildReport, what: str, factory):
    """Run one setup step. Failures are recorded (not swallowed, not retried forever) and the
    workflow carries on with independent steps. Repeated permission errors or a Cloudflare
    block abort the whole job instead of grinding through every remaining request."""
    try:
        result = await factory()
        report._perm_streak = 0
        return result
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        kind = classify(exc)
        report.failed.append((what, kind.value, describe(exc)))
        log.warning("Setup step failed: %s (%s): %s", what, kind.value, describe(exc))
        if kind is Kind.PERMISSION:
            report._perm_streak += 1
            if report._perm_streak >= 3:
                raise BuildIncomplete(
                    report, "KAMLA is missing permissions (3 consecutive permission errors). "
                            "Give KAMLA the Administrator permission and place its role above the others.")
        else:
            report._perm_streak = 0
        if kind is Kind.GLOBAL_BLOCK:
            raise BuildIncomplete(report, "Discord is temporarily blocking this bot's API access (HTTP 429 without "
                                          "rate-limit headers). Stopped to avoid extending the block; retry later.")
        return None


# ── Idempotent resource helpers ───────────────────────────────────────────────
# Matching rule (deterministic): exact, case-sensitive name AND same channel type AND
# same parent category (None for top-level). Similar-looking names are never reused.

def _overwrites_equal(current: dict, desired: dict) -> bool:
    if set(current) != set(desired):
        return False
    return all(current[k] == desired[k] for k in desired)


def _pick(matches: list, what: str):
    if len(matches) > 1:
        matches = sorted(matches, key=lambda c: (c.position, c.id))
        log.warning("Found %d existing resources matching %s; reusing the first, leaving the rest untouched.",
                    len(matches), what)
    return matches[0]


async def _reconcile(channel, overwrites: dict, report: BuildReport, what: str, user_limit: int | None = None) -> None:
    changes = {}
    if overwrites is not None and not _overwrites_equal(channel.overwrites, overwrites):
        changes["overwrites"] = overwrites
    if user_limit is not None and getattr(channel, "user_limit", user_limit) != user_limit:
        changes["user_limit"] = user_limit
    if changes:
        await bulk.run(lambda: channel.edit(reason="KAMLA setup reconcile", **changes), label=f"reconcile {what}")
        report.reconciled.append(what)


async def _ensure_category(guild, name, overwrites, report):
    overwrites = with_thread_lock(guild, overwrites)
    matches = [c for c in guild.categories if c.name == name]
    if matches:
        cat = _pick(matches, f"category {name!r}")
        await _reconcile(cat, overwrites, report, f"category {name}")
        report.reused.append(f"category {name}")
        return cat, False
    await _pace(guild)
    cat = await bulk.run(lambda: guild.create_category(name, overwrites=overwrites, reason="KAMLA tournament setup"),
                         label=f"create category {name}")
    report.created.append(f"category {name}")
    return cat, True


async def _ensure_text(guild, name, category, overwrites, report):
    overwrites = with_thread_lock(guild, overwrites)
    pool = category.text_channels if category else [c for c in guild.text_channels if c.category_id is None]
    matches = [c for c in pool if c.name == name]
    where = f"#{name}" + (f" in {category.name}" if category else "")
    if matches:
        ch = _pick(matches, where)
        await _reconcile(ch, overwrites, report, where)
        report.reused.append(where)
        return ch, False
    kwargs = {"overwrites": overwrites, "reason": "KAMLA tournament setup"}
    if category is not None:
        kwargs["category"] = category
    await _pace(guild)
    ch = await bulk.run(lambda: guild.create_text_channel(name, **kwargs), label=f"create {where}")
    report.created.append(where)
    return ch, True


async def _ensure_voice(guild, name, category, overwrites, report, user_limit=None):
    overwrites = with_thread_lock(guild, overwrites)
    pool = category.voice_channels if category else [c for c in guild.voice_channels if c.category_id is None]
    matches = [c for c in pool if c.name == name]
    where = f"🔊{name}" + (f" in {category.name}" if category else "")
    if matches:
        ch = _pick(matches, where)
        await _reconcile(ch, overwrites, report, where, user_limit)
        report.reused.append(where)
        return ch, False
    kwargs = {"overwrites": overwrites, "reason": "KAMLA tournament setup"}
    if category is not None:
        kwargs["category"] = category
    if user_limit:
        kwargs["user_limit"] = user_limit
    await _pace(guild)
    ch = await bulk.run(lambda: guild.create_voice_channel(name, **kwargs), label=f"create {where}")
    report.created.append(where)
    return ch, True


async def _send(channel, **kwargs):
    return await bulk.run(lambda: channel.send(**kwargs), label=f"send #{getattr(channel, 'name', '?')}")


async def _bot_already_posted(channel) -> bool:
    """One history request, used only when a channel was REUSED, so a resumed/re-run build
    does not post duplicate panels. Freshly created channels are known to be empty."""
    me_id = channel.guild.me.id

    async def look() -> bool:
        async for m in channel.history(limit=10):
            if m.author.id == me_id:
                return True
        return False
    try:
        return await bulk.run(look, label=f"check #{channel.name}")
    except Exception as exc:  # noqa: BLE001 - when unsure, prefer not to double-post
        log.warning("Could not inspect #%s (%s); assuming content is already there.", channel.name, describe(exc))
        return True


async def _post_if_needed(channel_and_created, poster, report: BuildReport, what: str) -> None:
    if channel_and_created is None:
        return
    channel, created = channel_and_created
    if not created and await _bot_already_posted(channel):
        return
    await _step(report, f"post {what}", poster)


# KAMLA never wipes a server: there is no wipe, no mass deletion of channels or roles. A server that already holds
# other people's channels or roles is reported as "not a fresh server" by installer.check_compatibility and no setup
# is offered; KAMLA only ever creates, reuses or edits resources that carry its own names.


# ── Pacing / progress ─────────────────────────────────────────────────────────────────────────────────────────
CHANNEL_INTERVAL = 2.0          # one channel (or category) is created at most every 2 seconds
_sleep = asyncio.sleep          # injectable for tests
_clock = time.monotonic
_last_create: dict[int, float] = {}
_trackers: dict[int, object] = {}


async def _pace(guild: discord.Guild) -> None:
    """Wait until CHANNEL_INTERVAL seconds have passed since this guild's previous channel creation."""
    last = _last_create.get(guild.id)
    if last is not None:
        wait = CHANNEL_INTERVAL - (_clock() - last)
        if wait > 0:
            await _sleep(wait)
    _last_create[guild.id] = _clock()


def attach_tracker(guild: discord.Guild, tracker) -> None:
    _trackers[guild.id] = tracker


def detach_tracker(guild: discord.Guild) -> None:
    _trackers.pop(guild.id, None)


async def _progress(guild: discord.Guild, report: "BuildReport", phase: str) -> None:
    tracker = _trackers.get(guild.id)
    if tracker is not None:
        try:
            await tracker.update(report, phase)
        except Exception as exc:  # noqa: BLE001 - a status display must never break a build
            log.debug("tracker update failed: %s", describe(exc))


async def _create_roles(guild: discord.Guild, report: BuildReport | None = None) -> dict[str, discord.Role]:
    """Create (or reuse by exact name) every KAMLA role, with NO administrator permission.
    Roles that already exist keep their identity but their permissions are brought in line, so a
    resumed/re-run build also removes Administrator from roles created by an older version.
    A missing role would silently produce channels without that role's permissions, so a failure
    to create one aborts the build."""
    report = report if report is not None else BuildReport()
    roles: dict[str, discord.Role] = {}
    existing = {r.name: r for r in guild.roles}
    for cfg in reversed(ROLE_CONFIG):
        name = cfg["name"]
        desired = role_permissions(cfg["staff"])
        if name in existing:
            role = existing[name]
            roles[name] = role
            report.reused.append(f"role {name}")
            current = getattr(role, "permissions", None)
            if current is not None and current != desired:
                async def fix(r=role, p=desired, n=name):
                    await bulk.run(lambda: r.edit(permissions=p, reason="KAMLA: no administrator permission"),
                                   label=f"fix permissions of role {n}")
                    report.reconciled.append(f"role {n} permissions")
                await _step(report, f"fix permissions of role {name}", fix)
            continue

        async def make(cfg=cfg, name=name, desired=desired):
            role = await bulk.run(
                lambda: guild.create_role(name=name, color=cfg["color"], hoist=cfg["hoist"],
                                          permissions=desired, reason="KAMLA tournament setup"),
                label=f"create role {name}")
            roles[name] = role
            report.created.append(f"role {name}")
        await _step(report, f"create role {name}", make)

    missing = [c["name"] for c in ROLE_CONFIG if c["name"] not in roles]
    if missing:
        raise BuildIncomplete(report, f"Could not create required role(s): {', '.join(missing)}.")
    return roles


async def _forbid_member_invites(guild: discord.Guild, report: BuildReport) -> None:
    """Nobody may invite anybody and nobody may start a thread: remove 'Create Invite' and the thread
    permissions from @everyone (every KAMLA role is created without them too). Only the server owner and KAMLA
    itself can still create invites; threads are blocked per channel as well (see enforce_thread_lock)."""
    everyone = guild.default_role
    perms = everyone.permissions
    wanted = dict(create_instant_invite=False, create_public_threads=False, create_private_threads=False,
                  send_messages_in_threads=False)
    if all(getattr(perms, name) is False for name in wanted):
        return
    new = discord.Permissions(perms.value)
    new.update(**wanted)

    async def go():
        await bulk.run(lambda: everyone.edit(permissions=new, reason="KAMLA: no member invites, no threads"),
                       label="harden @everyone")
        report.reconciled.append("@everyone: Create Invite and thread permissions removed")
    await _step(report, "remove 'Create Invite' and thread permissions from @everyone", go)


async def enforce_thread_lock(guild: discord.Guild, report: BuildReport | None = None) -> tuple[int, int, int]:
    """Deny thread creation to @everyone on EVERY channel and category of the guild, then verify it.
    Returns (checked, fixed, unverified). A channel that is already locked costs no request."""
    from config import THREAD_DENY, thread_locked
    report = report if report is not None else BuildReport()
    channels = [c for c in guild.channels if hasattr(c, "overwrites_for")]
    fixed = 0
    for channel in channels:
        if thread_locked(channel):
            continue

        async def lock(ch=channel):
            ow = ch.overwrites_for(guild.default_role)
            ow.update(**THREAD_DENY)
            await bulk.run(lambda: ch.set_permissions(guild.default_role, overwrite=ow, reason="KAMLA: no threads"),
                           label=f"thread lock {ch.name}")
        failed_before = len(report.failed)
        await _step(report, f"thread lock {channel.name}", lock)
        if len(report.failed) == failed_before:
            fixed += 1
    unverified = sum(1 for ch in channels if not thread_locked(ch))
    return len(channels), fixed, unverified


def _bot_ow(guild):
    # create_instant_invite: members cannot invite (see _forbid_member_invites), but KAMLA
    # itself must still be able to create the role-granting invite links.
    # manage_channels: KAMLA itself must be able to edit its own channels (slowmode, rename-back) even though
    # the announcement channels deny it to @everyone (see _build_announce_overwrites).
    return _allow("view_channel", "send_messages", "read_message_history",
                  "manage_messages", "embed_links", "attach_files",
                  "connect", "speak", "move_members", "create_instant_invite", "manage_channels", "manage_threads")


def _build_orgcom_overwrites(guild, roles):
    ow = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: _bot_ow(guild),
    }
    for rn in ORG_ACCESS_ROLES:
        if rn in roles:
            ow[roles[rn]] = _role_ow(admin=True, view=True, send=True)
    for rn in KAMLA_ROLE_NAMES:
        if rn in ORG_ACCESS_ROLES:
            continue
        if rn in roles:
            ow[roles[rn]] = discord.PermissionOverwrite(view_channel=False)
    return ow


def _build_settings_overwrites(guild, roles):
    """The settings panel: organisers see it, NOBODY can write in it (its buttons still work)."""
    ow = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False, send_messages=False),
        guild.me: _bot_ow(guild),
    }
    for rn in ORG_ACCESS_ROLES:
        if rn in roles:
            ow[roles[rn]] = discord.PermissionOverwrite(view_channel=True, read_message_history=True, send_messages=False)
    for rn in KAMLA_ROLE_NAMES:
        if rn not in ORG_ACCESS_ROLES and rn in roles:
            ow[roles[rn]] = discord.PermissionOverwrite(view_channel=False)
    return ow


def _build_all_role_overwrites(guild, roles, send=True):
    ow = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: _bot_ow(guild),
    }
    for rn in KAMLA_ROLE_NAMES:
        if rn in roles:
            ow[roles[rn]] = _role_ow(
                admin=rn in ADMIN_ROLE_NAMES,
                view=True,
                send=send or rn in ADMIN_ROLE_NAMES,
            )
    return ow


def _build_announce_overwrites(guild, roles):
    ow = {
        # manage_channels=False: even if a role is later given Manage Channels, nobody but a server administrator
        # can delete or rename these channels (an administrator is handled by the restore / rename-back guards).
        guild.default_role: discord.PermissionOverwrite(view_channel=False, manage_channels=False),
        guild.me: _bot_ow(guild),
    }
    for rn in KAMLA_ROLE_NAMES:
        if rn in roles:
            is_admin = rn in ADMIN_ROLE_NAMES
            ow[roles[rn]] = discord.PermissionOverwrite(
                view_channel=True, read_message_history=True,
                send_messages=is_admin, manage_messages=is_admin,
                embed_links=is_admin, attach_files=is_admin,
            )
    return ow


def _build_public_overwrites(guild):
    return {
        guild.default_role: discord.PermissionOverwrite(
            view_channel=True, send_messages=False, read_message_history=True,
        ),
        guild.me: _bot_ow(guild),
    }


def _build_trap_overwrites(guild):
    """The ⛔︱do-not-use trap channel: visible to AND writable by everyone — unlike the other public
    channels, nothing here is locked, so anyone who posts (human or bot) triggers security_cog's response."""
    return {
        guild.default_role: discord.PermissionOverwrite(
            view_channel=True, send_messages=True, read_message_history=True,
        ),
        guild.me: _bot_ow(guild),
    }


def _build_play_overwrites(guild, roles):
    """PLAY category: every KAMLA role except VISITOR can view/use it."""
    ow = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: _bot_ow(guild),
    }
    for rn in KAMLA_ROLE_NAMES:
        if rn == "VISITOR":
            if rn in roles:
                ow[roles[rn]] = discord.PermissionOverwrite(view_channel=False)
            continue
        if rn in roles:
            ow[roles[rn]] = _role_ow(admin=rn in ADMIN_ROLE_NAMES, view=True, send=True)
    return ow


def _build_toss_overwrites(guild, roles):
    """toss-coin channel: visible to everyone but VISITOR; only CAP/TABBY/ORG (+admins) may send."""
    toss_allowed = {"CAP", "TABBY", "ORG"}
    ow = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: _bot_ow(guild),
    }
    for rn in KAMLA_ROLE_NAMES:
        if rn == "VISITOR":
            if rn in roles:
                ow[roles[rn]] = discord.PermissionOverwrite(view_channel=False)
            continue
        if rn in roles:
            can_send = rn in toss_allowed or rn in ADMIN_ROLE_NAMES
            ow[roles[rn]] = discord.PermissionOverwrite(
                view_channel=True, read_message_history=True, send_messages=can_send,
            )
    return ow


def _room_category_ow(guild, roles):
    ow = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: _bot_ow(guild),
    }
    for rn in KAMLA_ROLE_NAMES:
        if rn in roles:
            ow[roles[rn]] = discord.PermissionOverwrite(
                view_channel=True, read_message_history=True,
            )
    return ow


def _room_text_ow(guild, roles, *, hide_from=(), allow_send=True):
    ow = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: _bot_ow(guild),
    }
    for rn in KAMLA_ROLE_NAMES:
        if rn not in roles:
            continue
        if rn in hide_from:
            ow[roles[rn]] = discord.PermissionOverwrite(view_channel=False)
        else:
            is_admin = rn in ADMIN_ROLE_NAMES
            ow[roles[rn]] = discord.PermissionOverwrite(
                view_channel=True,
                read_message_history=True,
                send_messages=allow_send or is_admin,
                embed_links=True,
                attach_files=True,
            )
    return ow


def _room_voice_ow(guild, roles, *, hide_from=(), no_speak=()):
    ow = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: _bot_ow(guild),
    }
    for rn in KAMLA_ROLE_NAMES:
        if rn not in roles:
            continue
        if rn in hide_from:
            ow[roles[rn]] = discord.PermissionOverwrite(view_channel=False, connect=False)
            continue
        can_speak = rn not in no_speak
        ow[roles[rn]] = discord.PermissionOverwrite(
            view_channel=True,
            connect=True,
            speak=can_speak,
            use_voice_activation=can_speak,
            stream=can_speak,
        )
    return ow


async def wipe_pre_install_channels(guild: discord.Guild) -> list[str]:
    """Called once, right before the very first (and only) /st build on a genuinely fresh server — never on a
    resumed/incomplete install (see installer.check_compatibility: already_installed skips this entirely, so an
    interrupted build's partial progress is never touched). Deletes every channel and category already in the
    guild (the handful of Discord's own defaults, or anything organisers added before running /st) except
    KAMLA's own kamla-config/server-status, which must survive since they hold the install's own state. Channels
    are deleted before their (now-empty) categories. Best-effort per item: one failure never aborts the rest."""
    keep = {CH_CONFIG, CH_STATUS}
    category_ids = {c.id for c in guild.categories}
    channels = [c for c in guild.channels if c.name not in keep and c.id not in category_ids]
    categories = [c for c in guild.categories if c.name not in keep]
    deleted = []
    for c in channels + categories:
        try:
            await bulk.run(lambda c=c: c.delete(reason="KAMLA: clearing a fresh server before its one-time /st"),
                          label=f"wipe {c.name}")
            deleted.append(c.name)
        except Exception as e:  # noqa: BLE001 - best effort; a stray channel KAMLA can't delete shouldn't block setup
            log.warning("Could not delete pre-install channel/category %r in guild %s: %s", c.name, guild.id, describe(e))
    return deleted


async def build_server(guild, fmt, rooms, timezone, tournament_name, creator_id, progress=None,
                       management_style: str = "password") -> BuildReport:
    """Idempotent: existing matching resources are reused, so running it again (or resuming
    after a failure) reconciles instead of duplicating. Raises BuildIncomplete when something
    could not be created; everything that did succeed is kept and reused on the next run."""
    async with _marked_building(guild):
        return await _build_server_inner(guild, fmt, rooms, timezone, tournament_name, creator_id, progress,
                                         management_style)


async def _tell(progress, text: str) -> None:
    if progress is not None:
        try:
            await progress(text)
        except Exception as exc:  # noqa: BLE001 - progress display must never break a build
            log.debug("progress callback failed: %s", describe(exc))


async def _ensure_tree(guild, report, cat_name, cat_ow, entries):
    """Create/reuse a category and its children. entries: (kind, name, overwrites[, user_limit])."""
    got = await _step(report, f"category {cat_name}", lambda: _ensure_category(guild, cat_name, cat_ow, report))
    if got is None:
        return None, {}
    cat, _ = got
    children = {}
    for entry in entries:
        kind, name, ow = entry[0], entry[1], entry[2]
        if kind == "text":
            children[name] = await _step(report, f"#{name}", lambda n=name, o=ow: _ensure_text(guild, n, cat, o, report))
        else:
            limit = entry[3] if len(entry) > 3 else None
            children[name] = await _step(report, f"🔊{name}", lambda n=name, o=ow, l=limit: _ensure_voice(guild, n, cat, o, report, l))
    return cat, children


async def _build_server_inner(
    guild: discord.Guild,
    fmt: str,
    rooms: int,
    timezone: str,
    tournament_name: str,
    creator_id: int,
    progress=None,
    management_style: str = "password",
) -> BuildReport:
    report = BuildReport()
    await _tell(progress, "Creating roles…")
    await _progress(guild, report, "roles")
    roles = await _create_roles(guild, report)
    await _forbid_member_invites(guild, report)
    await _progress(guild, report, "roles_done")

    await bulk.best_effort(lambda: guild.edit(name=tournament_name, reason="KAMLA tournament setup"),
                           label="rename server")
    await bulk.best_effort(lambda: guild.me.edit(nick=tournament_name[:32]), label="set bot nickname")

    await _tell(progress, "Creating core channels…")
    pub_ow = _build_public_overwrites(guild)
    top = {}
    for name in TOP_LEVEL_CHANNELS:
        top[name] = await _step(report, f"#{name}", lambda n=name, o=pub_ow: _ensure_text(guild, n, None, o, report))
        await _progress(guild, report, "structure")

    orgcom_ow = _build_orgcom_overwrites(guild, roles)
    settings_ow = _build_settings_overwrites(guild, roles)
    _, orgcom = await _ensure_tree(guild, report, CAT_ORGCOM, orgcom_ow, [
        ("text", CH_SETTINGS, settings_ow), ("text", CH_ORG, orgcom_ow), ("text", CH_DOCUMENT, orgcom_ow),
        ("voice", VC_ORG, orgcom_ow), ("voice", VC_CONTROL, orgcom_ow),
    ])

    ga_all_ow = _build_all_role_overwrites(guild, roles, send=True)
    ga_ann_ow = _build_announce_overwrites(guild, roles)
    ga_entries = [("text", CH_GA_TEXT, ga_all_ow)]
    ga_entries += [("text", n, ga_ann_ow) for n in GA_ANNOUNCE_CHANNELS]
    ga_entries += [("voice", VC_GA, _build_all_role_overwrites(guild, roles)),
                   ("voice", VC_CLASH, _build_all_role_overwrites(guild, roles))]
    await _ensure_tree(guild, report, CAT_GA, _build_all_role_overwrites(guild, roles), ga_entries)

    play_ow = _build_play_overwrites(guild, roles)
    await _ensure_tree(guild, report, CAT_PLAY, play_ow, [
        ("text", CH_TTT, play_ow),
        ("text", CH_RPS, play_ow),
        ("text", CH_TOSS, _build_toss_overwrites(guild, roles)),
    ])

    info_send_ow = _build_announce_overwrites(guild, roles)
    await _ensure_tree(guild, report, CAT_INFO, _build_all_role_overwrites(guild, roles, send=False),
                       [("text", n, info_send_ow) for n in INFO_CHANNELS])

    # Trap channel: visible to AND writable by everybody — see security_cog for what happens to anyone who posts.
    trap_ow = _build_trap_overwrites(guild)
    _, security = await _ensure_tree(guild, report, CAT_SECURITY, trap_ow, [("text", CH_SECURITY, trap_ow)])

    settings = orgcom.get(CH_SETTINGS)
    previous = config_manager.get_cached(guild.id) or {}
    cfg_data = dict(previous)                       # installer_id, security counters, link message ids… survive
    cfg_data.update({
        "format":              fmt,
        "rooms":               rooms,
        "timezone":            timezone,
        "tournament_name":     tournament_name,
        "created_by":          creator_id,
        "created_at":          previous.get("created_at") or discord.utils.utcnow().isoformat(),
        "settings_channel_id": settings[0].id if settings else None,
        "locked":              previous.get("locked", False),
    })
    await config_manager.set_config(guild, cfg_data)

    await _tell(progress, "Posting guide messages…")
    await _post_if_needed(top.get(CH_DEVELOPERS), lambda: _post_meet_developer(top[CH_DEVELOPERS][0]), report, "meet-our-developers")
    await _post_if_needed(top.get(CH_MEMBERS), lambda: _post_members_info(top[CH_MEMBERS][0]), report, "members-update")
    await _post_if_needed(top.get(CH_GET_ROLE), lambda: _post_get_role(guild), report, "get-role")
    await _post_if_needed(top.get(CH_HOW_TO), lambda: _post_how_to_use(guild), report, "how-to-use")
    if settings:
        await _post_if_needed(settings, lambda: _post_settings_panel(settings[0], cfg_data), report, "settings panel")
    sec = security.get(CH_SECURITY)
    if sec:
        await _post_if_needed(sec, lambda: _post_security_panel(sec[0]), report, "security panel")

    await _create_rooms(guild, roles, fmt, rooms, start_index=1, report=report, progress=progress)

    await _progress(guild, report, "permissions")
    await enforce_thread_lock(guild, report)

    # Role passwords (kamla-config; shown in server-status to the installer) + the one VISITOR invite link
    # (server-status). For the "Invite Links" style, a permanent per-role invite is generated instead (still
    # alongside the passwords, which Get Role still accepts as a fallback either way). Needs Create Invite; a
    # failure is reported, not hidden.
    async def post_role_access():
        import role_passwords
        from links_cog import ensure_visitor_invite, ensure_role_invites
        import installer as installer_mod
        await role_passwords.ensure_passwords(guild)
        role_invite_urls = {}
        if management_style == "invite_links":
            role_invite_urls = await ensure_role_invites(guild)
        url = await ensure_visitor_invite(guild)
        if url:
            await installer_mod.post_visitor_invite(guild, url, management_style=management_style,
                                                    role_invite_urls=role_invite_urls)
    await _step(report, "role passwords and visitor invite", post_role_access)

    if not report.ok:
        raise BuildIncomplete(report)
    return report


async def switch_format_rooms(guild: discord.Guild, new_fmt: str, rooms: int) -> BuildReport:
    """Re-lay the prep/adjudication channels of every room for `new_fmt`. Rooms already in the
    target layout are left alone (idempotent); an interrupted run continues where it stopped."""
    report = BuildReport()
    roles = {r.name: r for r in guild.roles}
    prep_ow = _room_voice_ow(guild, roles, hide_from=("VISITOR",))
    adj_ow  = _room_voice_ow(guild, roles, hide_from=("DEBATER", "VISITOR"))
    all_prep = AP_PREP_NAMES | BP_PREP_NAMES
    fmt = new_fmt.lower()
    wanted = ([(prep_name(n), 2) for n in BP_PREP] if fmt == "bp"
              else [(prep_name(n), 3) for n in AP_PREP])
    wanted_names = {n for n, _ in wanted}

    async with _marked_building(guild):
        for i in range(1, rooms + 1):
            cat = discord.utils.get(guild.categories, name=room_category(i)) or discord.utils.get(guild.categories, name=f"ROOM {i:02d}")
            if not cat:
                continue
            have = {ch.name for ch in cat.voice_channels}
            if (have & all_prep) == wanted_names and VC_ADJ in have:
                report.reused.append(f"room {i:02d} layout")
                continue

            for ch in list(cat.voice_channels):
                if ch.name in (all_prep - wanted_names) or ch.name == VC_ADJ:
                    async def drop(c=ch):
                        try:
                            await bulk.run(lambda: c.delete(reason="KAMLA format switch"), label=f"delete {c.name}")
                        except discord.NotFound:
                            pass
                    await _step(report, f"delete {ch.name} in ROOM {i:02d}", drop)

            for prep_channel, limit in wanted:
                await _step(report, f"{prep_channel} in ROOM {i:02d}",
                            lambda n=prep_channel, l=limit, c=cat: _ensure_voice(guild, n, c, prep_ow, report, l))
            await _step(report, f"ADJUDICATION in ROOM {i:02d}",
                        lambda c=cat: _ensure_voice(guild, VC_ADJ, c, adj_ow, report))

    if not report.ok:
        raise BuildIncomplete(report)
    return report


async def _create_rooms(
    guild: discord.Guild,
    roles: dict,
    fmt: str,
    count: int,
    start_index: int = 1,
    report: BuildReport | None = None,
    progress=None,
) -> BuildReport:
    """Create (or complete) ROOM categories. Existing, exactly-named channels are reused, so
    this is safe to re-run. Raises BuildIncomplete only if called standalone (report=None)
    and something failed; when a report is passed in, the caller decides."""
    standalone = report is None
    report = report if report is not None else BuildReport()
    cat_ow    = _room_category_ow(guild, roles)
    text_ow   = _room_text_ow(guild, roles, hide_from=("VISITOR",), allow_send=True)
    debate_ow = _room_voice_ow(guild, roles, no_speak=("VISITOR",))
    prep_ow   = _room_voice_ow(guild, roles, hide_from=("VISITOR",))
    adj_ow    = _room_voice_ow(guild, roles, hide_from=("DEBATER", "VISITOR"))

    if fmt.lower() == "ap":
        preps = [(prep_name(n), 3) for n in AP_PREP]
    else:
        preps = [(prep_name(n), 2) for n in BP_PREP]

    for i in range(start_index, start_index + count):
        await _tell(progress, f"Creating rooms… {i - start_index + 1}/{count}")
        entries = [("text", CH_TIMER, text_ow), ("voice", VC_DEBATE, debate_ow)]
        entries += [("voice", n, prep_ow, limit) for n, limit in preps]
        entries += [("voice", VC_ADJ, adj_ow)]
        await _ensure_tree(guild, report, room_category(i), cat_ow, entries)
        await _progress(guild, report, "structure")

    if standalone and not report.ok:
        raise BuildIncomplete(report)
    return report


async def remove_room(guild: discord.Guild, index: int) -> BuildReport:
    """Delete ROOM {index} (children first). Already-missing resources count as success."""
    report = BuildReport()
    cat = (discord.utils.get(guild.categories, name=room_category(index))
           or discord.utils.get(guild.categories, name=f"ROOM {index:02d}"))
    if not cat:
        return report
    async with _marked_building(guild):
        for ch in list(cat.channels):
            async def drop(c=ch):
                try:
                    await bulk.run(lambda: c.delete(reason="KAMLA remove room"), label=f"delete {c.name}")
                except discord.NotFound:
                    pass
            await _step(report, f"delete {ch.name}", drop)
        async def drop_cat():
            try:
                await bulk.run(lambda: cat.delete(reason="KAMLA remove room"), label=f"delete {cat.name}")
            except discord.NotFound:
                pass
        await _step(report, f"delete {cat.name}", drop_cat)
    if not report.ok:
        raise BuildIncomplete(report)
    return report


SUPPORT_SERVER_URL = "https://discord.gg/9zhXq4MNHs"
SUPPORT_SERVER_LABEL = "JOIN KAMLA Support Server"


def developer_view() -> discord.ui.View:
    """The buttons under the developer message: the support server, and the tournament creation site."""
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label=SUPPORT_SERVER_LABEL, style=discord.ButtonStyle.link, url=SUPPORT_SERVER_URL))
    view.add_item(discord.ui.Button(label="Create Tournament", style=discord.ButtonStyle.link,
                                    url="https://kamla-bot.pages.dev"))
    return view


async def _post_meet_developer(channel: discord.TextChannel) -> None:
    embed = discord.Embed(
        title="👨‍💻 Meet Our Developers",
        description=(
            "KAMLA was built by **Istiack Ahamed Khan (Founder & Developer)** & **KM Mamunoor Islam (Developer)**\n\n"
            "Need help? Join the KAMLA support server, or create a tournament with the buttons below."
        ),
        color=discord.Color.blurple(),
    )
    view = developer_view()

    import pathlib
    logo_path = pathlib.Path(__file__).parent / "m.png"
    if logo_path.exists():
        embed.set_image(url="attachment://m.png")
        # A discord.File is consumed by one send; build a fresh one per attempt.
        await bulk.run(
            lambda: channel.send(embed=embed, file=discord.File(str(logo_path), filename="m.png"), view=view),
            label="send meet-our-developers",
        )
    else:
        await _send(channel, embed=embed, view=view)


async def _post_members_info(channel: discord.TextChannel) -> None:
    await _send(channel, embed=discord.Embed(
        title="👥 Members Update",
        description=("Joins, leaves, bans and unbans of this server are logged here automatically, with the "
                     "moderator responsible when Discord's audit log provides it.\n\n"
                     "This channel is **read-only** for everyone."),
        color=discord.Color.blurple()))


async def _post_get_role(guild: discord.Guild) -> None:
    channel = discord.utils.get(guild.text_channels, name=CH_GET_ROLE)
    if not channel:
        return
    from roles_cog import RoleSelectView, build_get_role_embed
    await _send(channel, embed=build_get_role_embed(guild), view=RoleSelectView())


async def _post_how_to_use(guild: discord.Guild) -> None:
    channel = discord.utils.get(guild.text_channels, name=CH_HOW_TO)
    if not channel:
        return
    embed = discord.Embed(title="📖 How to Use This Server", color=discord.Color.blurple())
    embed.add_field(name="📌 Channels",
        value=f"• **{CH_GET_ROLE}** — Claim your role\n• **{CH_MEMBERS}** — Joins, leaves, bans\n"
              "• **GRAND AUDITORIUM** — Main hub\n• **INFORMATION** — Official documents\n"
              "• **ROOM XX** — Individual debate rooms", inline=False)
    embed.add_field(name="⏱️ Timer (everywhere)",
        value="In a room's **timer** channel send a time: `5m` `2h` `4h45m` `2 hours 30 minutes` (max 5 hours).\n"
              "In any other channel start with a dot: `.5m` `.4h45m`. The dot only switches the timer on — "
              "`.5m` is **5 minutes**.", inline=False)
    embed.add_field(name="🔴 All-In",
        value="Type `.allin` in a room's timer channel to pull everyone from the prep rooms back to the debate room. "
              "Not available to Visitors and Debaters.",
        inline=False)
    await _send(channel, embed=embed)


async def _post_security_panel(channel: discord.TextChannel) -> None:
    from security_cog import post_security_panel
    await bulk.run(lambda: post_security_panel(channel), label="send security panel")


async def _post_settings_panel(channel: discord.TextChannel, cfg: dict) -> None:
    from settings_cog import build_settings_embed, SettingsView
    embed = build_settings_embed(cfg)
    await _send(channel, embed=embed, view=SettingsView())


# ── Channel / Category Restoration ────────────────────────────────────────────

AP_PREP_NAMES = {prep_name(n) for n in AP_PREP}
BP_PREP_NAMES = {prep_name(n) for n in BP_PREP}


def _room_number(category_name: str) -> int | None:
    match = ROOM_CATEGORY_RE.fullmatch(category_name)
    return int(match.group("number")) if match else None


def _room_channel_names(fmt: str) -> tuple[list[str], list[str]]:
    text = [CH_TIMER]
    prep = [prep_name(n) for n in (AP_PREP if fmt.lower() == "ap" else BP_PREP)]
    return text, [VC_DEBATE, *prep, VC_ADJ]


_guard_locks: dict[int, asyncio.Lock] = {}


def _guard_lock(guild: discord.Guild) -> asyncio.Lock:
    return _guard_locks.setdefault(guild.id, asyncio.Lock())


async def _saved_config(guild: discord.Guild) -> dict:
    cfg = config_manager.get_cached(guild.id)
    if cfg:
        return cfg
    try:
        return await asyncio.wait_for(config_manager.get_config(guild), timeout=3.0)
    except Exception as e:  # noqa: BLE001 - treat a timeout/error as unconfigured
        log.warning("Could not load config for channel guard: %s", describe(e))
        return {}


async def restore_if_protected(
    guild: discord.Guild,
    channel_name: str,
    is_category: bool,
    parent_category_name: str | None = None,
) -> bool:
    """
    Called from on_guild_channel_delete.
    Returns True if the channel/category was protected and has been restored.
    Runs in the background — fire-and-forget via asyncio.create_task.
    Restores for one guild are serialised, so deleting many protected channels at once
    produces a queue of paced restores instead of overlapping bursts.
    """
    async with _guard_lock(guild):
        try:
            restored = await _restore_if_protected_locked(guild, channel_name, is_category, parent_category_name)
            if restored and (await _saved_config(guild)).get("locked"):
                import lockdown
                lockdown.start_slowmode(guild, lockdown.SLOWMODE_SECONDS)     # restored chats join the lock's slowmode
            return restored
        except Exception as exc:  # noqa: BLE001
            log.error("Restore of %r failed (%s): %s", channel_name, classify(exc).value, describe(exc))
            return False


async def _restore_if_protected_locked(
    guild: discord.Guild,
    channel_name: str,
    is_category: bool,
    parent_category_name: str | None = None,
) -> bool:
    _restoring_guilds.add(guild.id)
    try:
        if is_category:
            if channel_name in PROTECTED_CATEGORIES:
                await asyncio.sleep(1)
                await _restore_category(guild, channel_name)
                await normalize_kamla_order(guild)
                return True

            room_index = _room_number(channel_name)
            cfg = await _saved_config(guild) if room_index else {}
            if room_index and room_index <= int(cfg.get("rooms", 0)):
                await asyncio.sleep(1)
                await _restore_room_category(guild, room_index)
                await normalize_kamla_order(guild)
                return True
            return False

        if channel_name in PROTECTED_TOP_LEVEL_CHANNELS:
            await asyncio.sleep(1)
            await _restore_top_level_channel(guild, channel_name)
            await normalize_kamla_order(guild)
            return True

        # Restore channels inside the fixed KAMLA categories.
        for cat_name, structure in CATEGORY_CHANNEL_STRUCTURE.items():
            if channel_name in structure["text"] or channel_name in structure["voice"]:
                cat = discord.utils.get(guild.categories, name=cat_name)
                if cat is None:
                    return False
                await asyncio.sleep(1)
                roles = {r.name: r for r in guild.roles}
                is_voice = channel_name in structure["voice"]
                await _restore_single_channel(guild, roles, cat, cat_name, channel_name, is_voice)
                await normalize_kamla_order(guild)
                return True

        # Restore a missing channel inside ROOM XX.
        room_index = _room_number(parent_category_name or "")
        cfg = await _saved_config(guild) if room_index else {}
        if room_index and room_index <= int(cfg.get("rooms", 0)):
            text_names, voice_names = _room_channel_names(cfg.get("format", "ap"))
            if channel_name in text_names or channel_name in voice_names:
                cat = discord.utils.get(guild.categories, name=parent_category_name)
                if cat is None:
                    await _restore_room_category(guild, room_index)
                else:
                    roles = {r.name: r for r in guild.roles}
                    await _restore_room_channel(
                        guild, roles, cat, channel_name, cfg.get("format", "ap")
                    )
                await normalize_kamla_order(guild)
                return True
        return False
    finally:
        _restoring_guilds.discard(guild.id)


async def _restore_category(guild: discord.Guild, cat_name: str) -> None:
    """Recreate a protected category and ALL its missing channels."""
    roles = {r.name: r for r in guild.roles}

    # Compute the right overwrites for this category
    ow = with_thread_lock(guild, _category_overwrites(guild, roles, cat_name))

    # Check if it already got recreated while we were sleeping
    existing_cat = discord.utils.get(guild.categories, name=cat_name)
    if existing_cat is None:
        try:
            await _pace(guild)
            existing_cat = await bulk.run(lambda: guild.create_category(cat_name, overwrites=ow),
                                          label=f"restore category {cat_name}")
            log.info("Recreated category: %s", cat_name)
        except Exception as e:
            log.error("Failed to recreate category %s: %s", cat_name, describe(e))
            return

    structure = CATEGORY_CHANNEL_STRUCTURE.get(cat_name, {"text": [], "voice": []})
    existing_names = {ch.name for ch in existing_cat.channels}

    for ch_name in structure["text"]:
        if ch_name not in existing_names:
            await _restore_single_channel(guild, roles, existing_cat, cat_name, ch_name, False)
            await asyncio.sleep(0.3)

    for ch_name in structure["voice"]:
        if ch_name not in existing_names:
            await _restore_single_channel(guild, roles, existing_cat, cat_name, ch_name, True)
            await asyncio.sleep(0.3)

    # Re-post content for channels that need it
    await _repost_channel_content(guild, cat_name, existing_cat)
    if cat_name == CAT_SECURITY:
        sec = discord.utils.get(existing_cat.text_channels, name=CH_SECURITY)
        if sec is not None and not await _bot_already_posted(sec):
            await _post_security_panel(sec)


async def _restore_top_level_channel(guild: discord.Guild, ch_name: str) -> None:
    """Recreate a protected top-level (no-category) channel."""
    existing = discord.utils.get(guild.text_channels, name=ch_name)
    if existing:
        return  # already back

    roles = {r.name: r for r in guild.roles}
    pub_ow = with_thread_lock(guild, _build_public_overwrites(guild))
    try:
        await _pace(guild)
        new_ch = await bulk.run(lambda: guild.create_text_channel(ch_name, overwrites=pub_ow),
                                label=f"restore {ch_name}")
        log.info("Recreated top-level channel: %s", ch_name)
    except Exception as e:
        log.error("Failed to recreate channel %s: %s", ch_name, describe(e))
        return

    # Re-post embedded content
    if ch_name == CH_DEVELOPERS:
        await _post_meet_developer(new_ch)
    elif ch_name == CH_MEMBERS:
        await _post_members_info(new_ch)
    elif ch_name == CH_GET_ROLE:
        await _post_get_role(guild)
    elif ch_name == CH_HOW_TO:
        await _post_how_to_use(guild)


async def _restore_single_channel(
    guild: discord.Guild,
    roles: dict,
    cat: discord.CategoryChannel,
    cat_name: str,
    ch_name: str,
    is_voice: bool,
) -> None:
    """Recreate one channel inside a protected category."""
    existing = discord.utils.get(
        cat.voice_channels if is_voice else cat.text_channels, name=ch_name
    )
    if existing:
        return  # already back

    ow = with_thread_lock(guild, _channel_overwrites(guild, roles, cat_name, ch_name))
    try:
        await _pace(guild)
        if is_voice:
            await bulk.run(lambda: guild.create_voice_channel(ch_name, category=cat, overwrites=ow),
                           label=f"restore {ch_name}")
        else:
            new_ch = await bulk.run(lambda: guild.create_text_channel(ch_name, category=cat, overwrites=ow),
                                    label=f"restore {ch_name}")
            if ch_name == CH_SECURITY:
                await _post_security_panel(new_ch)
            # Re-post settings panel if it's the settings channel
            if ch_name == CH_SETTINGS:
                from config import config_manager
                cfg = config_manager.get_cached(guild.id) or {}
                if cfg:
                    await _post_settings_panel(new_ch, cfg)
        log.info("Recreated channel #%s in %s", ch_name, cat_name)
    except Exception as e:
        log.error("Failed to recreate channel %s: %s", ch_name, describe(e))


async def _restore_room_category(guild: discord.Guild, room_index: int) -> None:
    """Recreate one ROOM category with the saved AP/BP channel layout."""
    cfg = await _saved_config(guild)
    fmt = cfg.get("format", "ap")
    roles = {r.name: r for r in guild.roles}
    room_name = room_category(room_index)

    existing = discord.utils.get(guild.categories, name=room_name)
    if existing is None:
        try:
            await _create_rooms(guild, roles, fmt, 1, start_index=room_index)
            log.info("Recreated category: %s", room_name)
        except BuildIncomplete as e:
            log.error("Could not fully recreate %s: %s", room_name, e.report.summary())
        return

    text_names, voice_names = _room_channel_names(fmt)
    for channel_name in text_names:
        await _restore_room_channel(guild, roles, existing, channel_name, fmt)
        await asyncio.sleep(0.2)
    for channel_name in voice_names:
        await _restore_room_channel(guild, roles, existing, channel_name, fmt)
        await asyncio.sleep(0.2)


async def _restore_room_channel(
    guild: discord.Guild,
    roles: dict,
    category: discord.CategoryChannel,
    channel_name: str,
    fmt: str,
) -> None:
    """Recreate one missing channel in a ROOM category."""
    text_names, voice_names = _room_channel_names(fmt)
    is_voice = channel_name in voice_names
    existing = discord.utils.get(
        category.voice_channels if is_voice else category.text_channels,
        name=channel_name,
    )
    if existing:
        return

    if is_voice:
        if channel_name == VC_DEBATE:
            overwrites = _room_voice_ow(guild, roles, no_speak=("VISITOR",))
        elif channel_name == VC_ADJ:
            overwrites = _room_voice_ow(guild, roles, hide_from=("DEBATER", "VISITOR"))
        else:
            overwrites = _room_voice_ow(guild, roles, hide_from=("VISITOR",))
    else:
        overwrites = _room_text_ow(guild, roles, hide_from=("VISITOR",), allow_send=True)
    overwrites = with_thread_lock(guild, overwrites)

    try:
        await _pace(guild)
        if is_voice:
            user_limit = 3 if fmt.lower() == "ap" else 2
            await bulk.run(
                lambda: guild.create_voice_channel(
                    channel_name,
                    category=category,
                    overwrites=overwrites,
                    user_limit=user_limit if "PREP" in channel_name else 0,
                ),
                label=f"restore {channel_name}",
            )
        else:
            await bulk.run(
                lambda: guild.create_text_channel(channel_name, category=category, overwrites=overwrites),
                label=f"restore {channel_name}",
            )
        log.info("Recreated channel #%s in %s", channel_name, category.name)
    except Exception as e:
        log.error("Failed to recreate room channel %s: %s", channel_name, describe(e))


_normalizing: set[int] = set()
_normalize_dirty: set[int] = set()


async def normalize_kamla_order(guild: discord.Guild) -> None:
    """
    Put KAMLA's categories, room categories, and their child channels back into
    the canonical order. User-created channels/categories are left untouched.

    Cheap when nothing is wrong: the current order is compared with the desired one
    first and NO request is made if it already matches (previously every call issued a
    position edit for every category and channel — hundreds of requests per restore).
    Concurrent calls for one guild collapse into a single follow-up pass.
    """
    if guild.id in _normalizing:
        _normalize_dirty.add(guild.id)
        return
    _normalizing.add(guild.id)
    try:
        while True:
            _normalize_dirty.discard(guild.id)
            await _normalize_once(guild)
            if guild.id not in _normalize_dirty:
                break
    finally:
        _normalizing.discard(guild.id)


async def _normalize_once(guild: discord.Guild) -> None:
    desired_category_names = [CAT_ORGCOM, CAT_GA, CAT_PLAY, CAT_INFO, CAT_SECURITY]
    rooms = sorted(
        (
            (room_index, category)
            for category in guild.categories
            if (room_index := _room_number(category.name)) is not None
        ),
        key=lambda item: item[0],
    )
    desired_categories: list[discord.CategoryChannel] = []
    for name in desired_category_names:
        category = discord.utils.get(guild.categories, name=name)
        if category:
            desired_categories.append(category)
    desired_categories.extend(category for _, category in rooms)

    current_top = sorted(guild.categories, key=lambda c: (c.position, c.id))[:len(desired_categories)]
    if [c.id for c in current_top] != [c.id for c in desired_categories]:
        # Discord positions are global; moving in reverse order avoids later moves
        # shifting already placed categories.
        for position, category in reversed(list(enumerate(desired_categories))):
            await bulk.best_effort(
                lambda c=category, p=position: c.edit(position=p, reason="KAMLA canonical channel order"),
                label="reorder category")

    cfg = None
    for category in desired_categories:
        if category.name in CATEGORY_CHANNEL_STRUCTURE:
            structure = CATEGORY_CHANNEL_STRUCTURE[category.name]
            ordered_names = [*structure["text"], *structure["voice"]]
        else:
            if cfg is None:
                cfg = await _saved_config(guild)
            text_names, voice_names = _room_channel_names(cfg.get("format", "ap"))
            ordered_names = [*text_names, *voice_names]

        current = {channel.name: channel for channel in category.channels}
        ordered_channels = [current[name] for name in ordered_names if name in current]
        actual = sorted(category.channels, key=lambda c: (c.position, c.id))[:len(ordered_channels)]
        if [c.id for c in actual] == [c.id for c in ordered_channels]:
            continue
        for position, channel in reversed(list(enumerate(ordered_channels))):
            await bulk.best_effort(
                lambda c=channel, p=position: c.edit(position=p, reason="KAMLA canonical channel order"),
                label="reorder channel")


def _category_overwrites(guild: discord.Guild, roles: dict, cat_name: str) -> dict:
    if cat_name == CAT_ORGCOM:
        return _build_orgcom_overwrites(guild, roles)
    elif cat_name == CAT_GA:
        return _build_all_role_overwrites(guild, roles)
    elif cat_name == CAT_PLAY:
        return _build_play_overwrites(guild, roles)
    elif cat_name == CAT_INFO:
        return _build_all_role_overwrites(guild, roles, send=False)
    elif cat_name == CAT_SECURITY:
        return _build_trap_overwrites(guild)
    return {}


GRAND_AUDITORIUM = CAT_GA
# The channels KAMLA's Tabbycat commands post into. Nobody may delete or rename them.
TAB_CHANNELS = (CH_MATCHUP, CH_MOTION, CH_BALLOT, CH_BREAK)


async def protect_tab_channels(guild: discord.Guild) -> int:
    """Make sure matchup / motion / ballot / break exist in GRAND AUDITORIUM and cannot be deleted or renamed
    by normal roles. Missing ones are recreated (e.g. deleted while KAMLA was offline); existing ones get the
    manage_channels deny for @everyone and an allow for KAMLA if they predate that rule. Idempotent and cheap:
    no request is made for a channel that is already right. Returns how many channels were restored."""
    cat = discord.utils.get(guild.categories, name=GRAND_AUDITORIUM)
    if cat is None or guild.id in _building_guilds:
        return 0
    restored = 0
    for name in TAB_CHANNELS:
        ch = discord.utils.get(cat.text_channels, name=name)
        if ch is None:
            if await restore_if_protected(guild, name, False, parent_category_name=GRAND_AUDITORIUM):
                restored += 1
            continue
        try:
            for target, want, attr in ((guild.default_role, False, "manage_channels"), (guild.me, True, "manage_channels")):
                current = ch.overwrites_for(target)
                if getattr(current, attr) is want:
                    continue
                setattr(current, attr, want)
                await bulk.best_effort(lambda ch=ch, t=target, c=current: ch.set_permissions(t, overwrite=c, reason="KAMLA — protected channel"),
                                       label=f"protect {name}")
        except Exception as e:  # noqa: BLE001
            log.warning("Could not harden #%s in guild %s: %s", name, guild.id, describe(e))
    return restored


def _channel_overwrites(guild: discord.Guild, roles: dict, cat_name: str, ch_name: str) -> dict:
    if cat_name == CAT_ORGCOM:
        return _build_settings_overwrites(guild, roles) if ch_name == CH_SETTINGS else _build_orgcom_overwrites(guild, roles)
    elif cat_name == CAT_GA:
        if ch_name in GA_ANNOUNCE_CHANNELS:
            return _build_announce_overwrites(guild, roles)
        return _build_all_role_overwrites(guild, roles, send=True)
    elif cat_name == CAT_PLAY:
        if ch_name == CH_TOSS:
            return _build_toss_overwrites(guild, roles)
        return _build_play_overwrites(guild, roles)
    elif cat_name == CAT_INFO:
        return _build_announce_overwrites(guild, roles)
    elif cat_name == CAT_SECURITY:
        return _build_trap_overwrites(guild)
    return {}


async def _repost_channel_content(
    guild: discord.Guild,
    cat_name: str,
    cat: discord.CategoryChannel,
) -> None:
    """Re-post embedded bot messages in channels that need them after restoration."""
    if cat_name == CAT_ORGCOM:
        settings_ch = discord.utils.get(cat.text_channels, name=CH_SETTINGS)
        if settings_ch:
            from config import config_manager
            cfg = config_manager.get_cached(guild.id) or {}
            if cfg:
                try:
                    # Only post if the channel is empty
                    history = [m async for m in settings_ch.history(limit=1)]
                    if not history:
                        await _post_settings_panel(settings_ch, cfg)
                except Exception as e:  # noqa: BLE001 - settings panel is cosmetic
                    log.debug("Could not post settings panel after restore: %s", describe(e))


# ── Migration of servers built by an older KAMLA ──────────────────────────────────────────────────────────────

async def migrate_legacy_names(guild: discord.Guild) -> list[str]:
    """Rename KAMLA's own old channels to the `{emoji}︱{name}` names and remove the retired dedicated `all-in`
    channels (All-In is now `.allin` in the timer channel). Renames only: a channel is matched by its EXACT old name
    and, for room channels, its parent ROOM category, so nothing a person created themselves is ever touched.
    Returns what was done. Idempotent: a second run finds nothing to do."""
    done: list[str] = []
    if guild.id in _building_guilds:
        return done

    async def rename(channel, new):
        if any(c.name == new and c.id != channel.id and getattr(c, "category_id", None) == getattr(channel, "category_id", None)
               for c in guild.channels):
            return                                              # the new name is taken: never create a duplicate
        old = channel.name
        if await bulk.best_effort(lambda: channel.edit(name=new, reason="KAMLA naming convention"), label="rename"):
            done.append(f"{old} -> {new}")

    category_ids = {c.id for c in guild.categories}
    for channel in list(guild.channels):
        if channel.id in category_ids:
            number = _room_number(channel.name)
            if number is not None and channel.name == f"ROOM {number:02d}":
                await rename(channel, room_category(number))
            continue
        category = getattr(channel, "category", None)
        in_room = category is not None and _room_number(category.name) is not None
        if in_room:
            if channel.name == "all-in" and channel in guild.text_channels:
                if await bulk.best_effort(lambda c=channel: c.delete(reason="KAMLA: All-In is now `.allin`"),
                                          label="remove all-in"):
                    done.append(f"removed #{channel.name}")
                continue
            new = naming.LEGACY_ROOM_CHILDREN.get(channel.name)
        else:
            new = naming.LEGACY_RENAMES.get(channel.name)
            if new is not None and channel.name in ("ORG", "Control Room", "schedule", "important-forms",
                                                    "debater-briefing", "judge-briefing", "equity-briefing"):
                if category is None or category.name not in (CAT_ORGCOM, CAT_INFO):
                    new = None                                  # only inside KAMLA's own categories
        if new and new != channel.name:
            await rename(channel, new)
    return done
