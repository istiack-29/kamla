import io
import json
import logging
import time
import discord

from ratelimit import notify, describe
from naming import CH_CONFIG

log = logging.getLogger("kamla.config")

# How long to remember "this guild has no readable config" so callers that run on
# every message (POI, timers) do not re-read the config channel history each time.
_MISS_TTL = 60.0

CHANNEL_NAME = CH_CONFIG
WARNING_MSG = (
    "⚠️ **DO NOT DELETE THIS CHANNEL.** KAMLA USES IT AS ITS INTERNAL STORAGE.\n"
    "Deleting this channel will cause KAMLA to recreate it and restore the last known configuration.\n\n"
    "🔕 Nobody can post here and KAMLA only writes to it for its own bookkeeping, so there's nothing to read — "
    "Discord has no way for a bot (or a server admin, for that matter) to mute a channel for everyone; each "
    "person has to do it themselves. Right-click the channel → **Mute Channel** and you'll never hear from it."
)

CONFIG_FILE = "kamla-config.json"       # large configs (over one message) are stored as this attached file
MAX_INLINE = 1990                        # Discord messages are limited to 2000 characters
MAX_FILE_BYTES = 2_000_000

KAMLA_ROLE_NAMES = [
    "ORG", "CAP", "TABBY", "EQUITY",
    "INVITED ADJUDICATOR", "INDEPENDENT OR TRAINEE ADJUDICATOR", "DCA", "DEBATER", "VISITOR"
]

ADMIN_ROLE_NAMES = ["ORG", "CAP", "TABBY", "EQUITY"]


def is_organiser(interaction: discord.Interaction) -> bool:
    """Server owner / Administrator / ORG, CAP, TABBY, EQUITY.

    This is the ONE place that answers "is this user an organiser?" — every command or button with that
    requirement should call this rather than re-deriving its own check, because the naive version (just
    `member.guild_permissions.administrator`) has a known failure mode: whenever the guild is not fully
    cached, that cached permission snapshot can be wrong and tell the server's own owner they have no
    permission. Discord's own answer for THIS interaction (`interaction.permissions`, computed fresh by
    Discord and delivered with every interaction) is checked first to avoid exactly that, before falling
    back to owner_id, then to the cached permissions, then to role name."""
    user = interaction.user
    if getattr(interaction.permissions, "administrator", False) is True:
        return True
    guild = interaction.guild
    if guild is not None and getattr(guild, "owner_id", None) == getattr(user, "id", None):
        return True
    perms = getattr(user, "guild_permissions", None)
    if perms is not None and getattr(perms, "administrator", False) is True:
        return True
    return any(getattr(r, "name", None) in ADMIN_ROLE_NAMES for r in getattr(user, "roles", []))


def bot_is_in_guild(interaction: discord.Interaction) -> bool:
    """False when KAMLA only has the slash commands in this server (installed without the 'bot' scope): Discord
    then delivers /commands, but KAMLA cannot see members/roles or create anything."""
    try:
        return interaction.client.get_guild(interaction.guild_id) is not None
    except Exception:  # noqa: BLE001
        return True


def not_a_member_message(interaction: discord.Interaction) -> str:
    url = discord.utils.oauth_url(
        interaction.application_id or interaction.client.user.id,
        permissions=discord.Permissions(administrator=True),
        scopes=("bot", "applications.commands"),
        guild=discord.Object(id=interaction.guild_id),
        disable_guild_select=True,
    )
    return ("⛔ KAMLA was added to this server with the *slash commands only* option, so it is not a real member "
            "here: it cannot see your roles or build channels.\n"
            f"Please add it again with the **Bot** option (the server owner must do this): {url}\n"
            "(If you add KAMLA from the App Directory, its Default Install Settings in the Developer Portal must "
            "include the `bot` scope.)")


def is_own_config(msg, me_id: int) -> bool:
    """A configuration copy written by KAMLA itself (inline JSON or the attached file). Messages from anyone
    else — including other bots — are never trusted: the config can hold secrets and drives permissions."""
    if getattr(msg.author, "id", None) != me_id:
        return False
    if (msg.content or "").lstrip().startswith("{"):
        return True
    return any(getattr(a, "filename", "") == CONFIG_FILE for a in getattr(msg, "attachments", None) or [])


async def read_config_message(msg) -> dict | None:
    text = msg.content or ""
    if not text.lstrip().startswith("{"):
        att = next((a for a in msg.attachments if getattr(a, "filename", "") == CONFIG_FILE), None)
        if att is None:
            return None
        text = (await att.read()).decode("utf-8")
    data = json.loads(text)
    return data if isinstance(data, dict) else None


def find_config_channel(guild: discord.Guild):
    """The existing config channel: the exact name first, otherwise a channel with 'kamla-config' in its name —
    but ONLY one that @everyone cannot see (a visible look-alike must never receive the saved token)."""
    hidden = []
    for ch in guild.text_channels:
        if "kamla-config" not in ch.name:
            continue
        try:
            visible = bool(ch.permissions_for(guild.default_role).view_channel)
        except Exception:  # noqa: BLE001
            visible = False
        if visible:
            log.warning("Ignoring channel %s in guild %s: it looks like the config channel but @everyone can see it.",
                        ch.id, guild.id)
            continue
        if ch.name == CHANNEL_NAME:
            return ch
        hidden.append(ch)
    return hidden[0] if hidden else None


# Nobody may start a thread anywhere KAMLA manages: these three are denied to @everyone on every channel (a deny on
# @everyone also removes grants that come from a role's base permissions; Administrators bypass overwrites, which is
# why a listener deletes stray threads as a fallback — see guards.py).
THREAD_DENY = dict(create_public_threads=False, create_private_threads=False, send_messages_in_threads=False)


def with_thread_lock(guild: discord.Guild, overwrites: dict) -> dict:
    """A copy of `overwrites` whose @everyone entry also denies every thread permission."""
    out = dict(overwrites or {})
    base = out.get(guild.default_role)
    ow = discord.PermissionOverwrite.from_pair(*base.pair()) if base is not None else discord.PermissionOverwrite()
    ow.update(**THREAD_DENY)
    out[guild.default_role] = ow
    return out


def thread_locked(channel) -> bool:
    """True when @everyone is already denied all three thread permissions on this channel."""
    try:
        ow = channel.overwrites_for(channel.guild.default_role)
    except Exception:  # noqa: BLE001
        return False
    return all(getattr(ow, name) is False for name in THREAD_DENY)


def kamla_role(guild: discord.Guild) -> discord.Role | None:
    """KAMLA's ONE role: the bot's own (integration / managed) role. KAMLA never creates a second role of that
    name; this is where everything that needs 'the KAMLA role' gets it."""
    role = getattr(guild, "self_role", None)
    if role is not None:
        return role
    me = getattr(guild, "me", None)
    for r in getattr(me, "roles", []) or []:
        if getattr(r, "managed", False):
            return r
    return None


class ConfigManager:
    _cache: dict[int, dict] = {}
    _channel_ids: dict[int, int] = {}
    _miss_until: dict[int, float] = {}
    _message_ids: dict[int, int] = {}          # guild_id -> the ONE config message's id (in memory; re-found via
                                                # history on a cache miss, e.g. right after a restart)

    async def ensure_config_channel(self, guild: discord.Guild) -> discord.TextChannel:
        existing = find_config_channel(guild)
        if existing is not None:
            self._channel_ids[guild.id] = existing.id
            return existing

        overwrites = with_thread_lock(guild, {
            # hidden AND read-only: it stores secrets, and nobody — owner included — may write in it (guards.py
            # deletes anything that is not KAMLA's own message as a fallback).
            guild.default_role: discord.PermissionOverwrite(view_channel=False, send_messages=False),
            guild.me: discord.PermissionOverwrite(
                view_channel=True,
                send_messages=True,
                read_message_history=True,
                manage_messages=True,
                manage_channels=True,
                manage_threads=True,
            ),
        })
        try:
            channel = await guild.create_text_channel(
                CHANNEL_NAME,
                overwrites=overwrites,
                topic="KAMLA internal configuration storage (read-only). DO NOT DELETE.",
                reason="KAMLA config storage channel",
            )
            await channel.send(WARNING_MSG)
            if guild.id in self._cache and self._cache[guild.id]:
                await self._write(guild.id, channel, json.dumps(self._cache[guild.id], ensure_ascii=False),
                                  getattr(guild.me, "id", None))
            self._channel_ids[guild.id] = channel.id
            return channel
        except discord.Forbidden:
            raise RuntimeError("KAMLA needs Administrator permission to create the config channel.")

    async def get_config(self, guild: discord.Guild) -> dict:
        if guild.id in self._cache and self._cache[guild.id]:
            return dict(self._cache[guild.id])
        if time.monotonic() < self._miss_until.get(guild.id, 0.0):
            return {}

        try:
            channel = await self.ensure_config_channel(guild)
            found_id = None
            async for message in channel.history(limit=100, oldest_first=False):
                if is_own_config(message, guild.me.id):
                    found_id = message.id          # the newest one is kept; any extra older ones are leftovers
                    try:
                        data = await read_config_message(message)
                    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
                        continue
                    if data is not None:
                        self._cache[guild.id] = data
                        self._message_ids[guild.id] = found_id
                        return dict(data)
        except Exception as e:
            log.warning("get_config error for guild %s: %s", guild.id, describe(e))

        self._miss_until[guild.id] = time.monotonic() + _MISS_TTL
        return {}

    async def _write(self, guild_id: int, channel, payload: str, bot_id: int | None = None) -> None:
        """Keep the config to exactly ONE message in the whole channel, edited in place — KAMLA never posts a
        second config message. The existing message is found first (memory cache, else a short history scan);
        it is edited to the new content, and only if Discord refuses the edit is it deleted and a fresh message
        sent (so the channel still never ends up with two)."""
        data = payload.encode("utf-8")
        if len(data) > MAX_FILE_BYTES:
            raise ValueError(f"config is too large to store ({len(data)} bytes)")
        as_file = len(payload) > MAX_INLINE
        content = "📦 KAMLA configuration (stored as a file because it is large)." if as_file else payload
        file = discord.File(io.BytesIO(data), filename=CONFIG_FILE) if as_file else None

        message = None
        mid = self._message_ids.get(guild_id)
        if mid:
            try:
                message = await channel.fetch_message(mid)
            except (discord.NotFound, discord.HTTPException):
                message = None
        if message is None:
            async for m in channel.history(limit=20):
                if is_own_config(m, bot_id):
                    message = m
                    break

        if message is not None:
            try:
                await message.edit(content=content, attachments=([file] if file else []))
                self._message_ids[guild_id] = getattr(message, "id", mid)
                return
            except discord.HTTPException as e:
                log.warning("Could not edit the config message in guild %s (%s); replacing it.",
                           guild_id, describe(e))
                try:
                    await message.delete()
                except discord.HTTPException:
                    pass

        sent = await channel.send(content, file=file)
        self._message_ids[guild_id] = getattr(sent, "id", None)

    async def set_config(self, guild: discord.Guild, data: dict) -> bool:
        """Remember the config (cache) and save it in the config channel. Returns True when it was saved there;
        False means it only lives in memory until the next restart."""
        self._cache[guild.id] = dict(data)
        self._miss_until.pop(guild.id, None)
        payload = json.dumps(data, ensure_ascii=False)
        try:
            channel = await self.ensure_config_channel(guild)
            await self._write(guild.id, channel, payload, getattr(guild.me, "id", None))
            return True
        except Exception as e:
            log.error("Could not save the config of guild %s: %s", guild.id, describe(e))
            return False

    async def update_config(self, guild: discord.Guild, **kwargs) -> dict:
        current = await self.get_config(guild)
        current.update(kwargs)
        await self.set_config(guild, current)
        return current

    def get_cached(self, guild_id: int) -> dict:
        return dict(self._cache.get(guild_id, {}))

    async def compact(self, guild: discord.Guild) -> None:
        """No-op now that the config channel is kept to exactly one, edited-in-place message (see _write) —
        there is nothing left to compact. Kept only so existing callers (e.g. after rotating a Tabbycat token)
        do not need to change; any stray extra message left over from an older KAMLA version is cleaned up here
        once, defensively."""
        try:
            channel = await self.ensure_config_channel(guild)
            newest_seen, stale = False, []
            async for msg in channel.history(limit=500):          # newest first
                if is_own_config(msg, guild.me.id):
                    if newest_seen:
                        stale.append(msg)
                    newest_seen = True
                    self._message_ids.setdefault(guild.id, msg.id)
            for m in stale:
                await notify.best_effort(lambda m=m: m.delete(), label="config-compact")
            if stale:
                log.info("Removed %d stray old config message(s) in guild %s.", len(stale), guild.id)
        except Exception as e:
            log.warning("Could not compact the config channel of guild %s: %s", guild.id, describe(e))

    def invalidate(self, guild_id: int) -> None:
        self._cache.pop(guild_id, None)
        self._miss_until.pop(guild_id, None)


def get_kamla_role(guild: discord.Guild, name: str) -> discord.Role | None:
    return discord.utils.get(guild.roles, name=name)


def get_member_kamla_role(member: discord.Member) -> discord.Role | None:
    for role_name in KAMLA_ROLE_NAMES:
        for role in member.roles:
            if role.name == role_name:
                return role
    return None


async def assign_kamla_role(member: discord.Member, role: discord.Role) -> bool:
    """One KAMLA role per person: remove any other KAMLA role, then add `role`.
    Returns True when Discord accepted it, False when KAMLA is not allowed to (role hierarchy / permission)."""
    to_remove = [
        r for r in member.roles
        if r.name in KAMLA_ROLE_NAMES and r.id != role.id
    ]
    if to_remove:
        try:
            await notify.run(
                lambda: member.remove_roles(*to_remove, reason="KAMLA role replacement"),
                label="remove_roles",
            )
        except discord.Forbidden:
            log.warning("Missing permission to remove roles from %s (check role hierarchy).", member.id)
            return False
    try:
        await notify.run(
            lambda: member.add_roles(role, reason="KAMLA role assignment"),
            label="add_roles",
        )
    except discord.Forbidden:
        log.warning("Missing permission to add role %s to %s (check role hierarchy).", role.name, member.id)
        return False
    return True


config_manager = ConfigManager()
