"""security_cog.py — the ⛔︱do-not-use trap channel.

What it does (and the panel says exactly this):
  * The channel is visible to AND writable by everyone — it is not locked. Its name is the only warning anyone
    gets; posting in it at all, even once, is treated as unauthorized.
  * Every message posted there is deleted immediately.
  * The author — HUMAN or BOT, no exception either way — is removed (kicked) from the server instantly, the
    very first time. There is no warning first and nothing is posted about it in the channel: the only thing
    anyone sees here is the live "Removed" counter.
  * Safeguards against accidental mass moderation: the owner, KAMLA and allow-listed bots are never kicked
    (anyone Discord itself refuses to kick, e.g. a role above KAMLA's, is skipped and logged); at most 3 kicks per 10 minutes server-wide (then KAMLA just stops
    removing people until the window passes — nothing is posted either way).
The counter is live and persisted in the config channel (cfg["security"]["kicks"]).
"""

import asyncio
import logging
import time

import discord
from discord.ext import commands

from config import config_manager
from guards import is_kamla_message
from naming import CH_SECURITY
from ratelimit import notify, describe

log = logging.getLogger("kamla.security")

STRIKE_WINDOW = 600.0        # the circuit-breaker window below
MAX_KICKS = 3                # server-wide kicks inside STRIKE_WINDOW (circuit breaker)
PANEL_DEBOUNCE = 5.0

_kick_times: dict[int, list[float]] = {}
_panel_tasks: dict[int, asyncio.Task] = {}
_clock = time.monotonic


def counters(cfg: dict) -> dict:
    sec = cfg.get("security") or {}
    return {"kicks": int(sec.get("kicks", 0))}


def build_security_embed(guild: discord.Guild, cfg: dict) -> discord.Embed:
    c = counters(cfg)
    embed = discord.Embed(
        title="⛔ DO NOT USE — this channel is a trap",
        description=(
            "# ⚠️ DO NOT WRITE IN THIS CHANNEL\n"
            "Anything posted here is deleted immediately and the person or bot who posted it is removed from "
            "the server instantly — the channel's name is the only warning anyone gets."
        ),
        color=discord.Color.red(),
    )
    embed.add_field(name="🦵 Removed", value=f"**{c['kicks']}**", inline=True)
    embed.set_footer(text="KAMLA • live counter, saved across restarts")
    return embed


async def post_security_panel(channel: discord.TextChannel) -> discord.Message:
    cfg = config_manager.get_cached(channel.guild.id) or {}
    msg = await channel.send(embed=build_security_embed(channel.guild, cfg))
    sec = dict(cfg.get("security") or {})
    sec["message_id"] = msg.id
    await config_manager.update_config(channel.guild, security=sec)
    return msg


async def _bump(guild: discord.Guild, **inc: int) -> dict:
    cfg = await config_manager.get_config(guild)
    sec = dict(cfg.get("security") or {})
    for k, v in inc.items():
        sec[k] = int(sec.get(k, 0)) + v
    cfg = await config_manager.update_config(guild, security=sec)
    schedule_panel_refresh(guild)
    return cfg


def schedule_panel_refresh(guild: discord.Guild) -> None:
    """Debounced edit of the panel embed: a burst of events becomes one edit."""
    task = _panel_tasks.get(guild.id)
    if task is not None and not task.done():
        return

    async def later():
        try:
            await asyncio.sleep(PANEL_DEBOUNCE)
            await refresh_panel(guild)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("Could not refresh the security panel of guild %s: %s", guild.id, describe(e))
        finally:
            _panel_tasks.pop(guild.id, None)
    _panel_tasks[guild.id] = asyncio.get_running_loop().create_task(later())


async def refresh_panel(guild: discord.Guild) -> bool:
    channel = discord.utils.get(guild.text_channels, name=CH_SECURITY)
    cfg = config_manager.get_cached(guild.id) or {}
    mid = (cfg.get("security") or {}).get("message_id")
    if channel is None or not mid:
        return False
    try:
        msg = await channel.fetch_message(int(mid))
        await msg.edit(embed=build_security_embed(guild, cfg))
        return True
    except discord.NotFound:
        return False


def _can_kick(guild: discord.Guild, member) -> str | None:
    """None when KAMLA should try to remove this member, otherwise the reason it must not.

    Only things that can never be kicked are checked here. Role hierarchy and the Kick Members permission are
    NOT pre-checked from the gateway cache any more (a stale cache made KAMLA silently skip people it could
    perfectly well remove, so it only deleted the message): KAMLA just asks Discord, which is always right,
    and logs a warning if Discord refuses."""
    if not hasattr(member, "top_role"):                 # a plain User (already left) cannot be kicked
        return "not a server member"
    if member.id == getattr(guild, "owner_id", None):
        return "server owner (Discord never lets anyone kick the owner)"
    if guild.me is not None and member.id == guild.me.id:
        return "KAMLA itself"
    return None


class SecurityCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    async def cog_unload(self) -> None:
        for t in list(_panel_tasks.values()):
            t.cancel()
        _panel_tasks.clear()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if not message.guild or getattr(message.channel, "name", None) != CH_SECURITY:
            return
        if is_kamla_message(message, self.bot):
            return
        guild, author = message.guild, message.author
        # No exception for humans and no warning first: anyone who posts here, person or bot, is removed
        # instantly. No alert of any kind is posted — the panel's live counter is the only trace of it.
        # The kick runs alongside the delete (not after it) so a slow delete can never hold the kick back.
        await asyncio.gather(notify.best_effort(message.delete, label="security-delete"),
                             self._kick_instantly(guild, author))

    async def _kick_instantly(self, guild, member) -> None:
        cfg = await config_manager.get_config(guild)
        allow = {int(x) for x in cfg.get("security_allowlist", []) if str(x).isdigit()}
        if member.id in allow:
            return
        now = _clock()
        recent = [t for t in _kick_times.get(guild.id, []) if now - t < STRIKE_WINDOW]
        _kick_times[guild.id] = recent
        reason = _can_kick(guild, member)
        if reason is None and len(recent) >= MAX_KICKS:
            reason = f"kick limit reached ({MAX_KICKS} per 10 minutes)"
        if reason is not None:
            log.warning("Not removing %s from guild %s after a trap-channel post: %s.", member.id, guild.id, reason)
            return
        try:
            await notify.run(lambda: member.kick(reason="KAMLA: posted in the ⛔ do-not-use trap channel"),
                             label="security-kick")
        except discord.Forbidden:
            log.warning("Discord refused to kick %s in guild %s: their top role is above KAMLA's role, or KAMLA "
                        "lacks Kick Members.", member.id, guild.id)
            return
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("Could not kick %s in guild %s: %s", member.id, guild.id, describe(e))
            return
        _kick_times.setdefault(guild.id, []).append(now)
        await _bump(guild, kicks=1)

async def setup(bot: commands.Bot):
    await bot.add_cog(SecurityCog(bot))
