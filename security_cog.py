"""security_cog.py — the ⛔︱do-not-use trap channel.

What it does (and the panel says exactly this):
  * The channel is visible to AND writable by everyone — it is not locked. Its name is the only warning anyone
    gets; posting in it at all, even once, is treated as unauthorized.
  * Every message posted there is deleted immediately.
  * The author — HUMAN or BOT, no exception either way — gets one big, explicit warning the first time within
    10 minutes, and is removed (kicked) from the server the second time within that window.
  * Safeguards against accidental mass moderation: the owner, KAMLA, allow-listed bots and anyone whose role is not
    below KAMLA's are never kicked; at most 3 kicks per 10 minutes server-wide (then it only alerts the organisers).
  * A newly added bot is announced here (who added it) — announced only, never removed for joining.
The counters in the panel embed are live and persisted in the config channel (cfg["security"]); every warning and
kick alert also shows the running total of people removed through this channel.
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

STRIKE_WINDOW = 600.0        # seconds in which a bot's messages count together
KICK_AFTER = 2               # messages inside the window before a bot is removed
MAX_KICKS = 3                # server-wide kicks inside STRIKE_WINDOW (circuit breaker)
PANEL_DEBOUNCE = 5.0

_strikes: dict[tuple[int, int], list[float]] = {}
_kick_times: dict[int, list[float]] = {}
_panel_tasks: dict[int, asyncio.Task] = {}
_clock = time.monotonic


def counters(cfg: dict) -> dict:
    sec = cfg.get("security") or {}
    return {"kicks": int(sec.get("kicks", 0)), "deleted": int(sec.get("deleted", 0)), "alerts": int(sec.get("alerts", 0))}


def build_security_embed(guild: discord.Guild, cfg: dict) -> discord.Embed:
    c = counters(cfg)
    org = discord.utils.get(getattr(guild, "roles", []), name="ORG")
    owner = f"<@{guild.owner_id}>" if getattr(guild, "owner_id", None) else None
    contacts = " ".join(x for x in (org.mention if org else None, owner) if x) or "the server organisers"
    embed = discord.Embed(
        title="⛔ DO NOT USE — this channel is a trap",
        description=(
            "# ⚠️ DO NOT WRITE IN THIS CHANNEL\n"
            "It is watched by KAMLA. Anything posted here is **deleted immediately**, and the person or bot who "
            "posted it is treated as unauthorized — the name is the only warning anyone gets."
        ),
        color=discord.Color.red(),
    )
    embed.add_field(
        name="What happens if you post here",
        value=("• Your message is deleted immediately.\n"
               "• **First time** within 10 minutes: a warning, human or bot, no exception.\n"
               "• **Second time** within that window: you are **removed from the server**.\n"
               "• KAMLA never removes the owner, itself, allow-listed bots, or anyone ranked above it, and stops "
               f"after {MAX_KICKS} removals per 10 minutes to avoid accidents."),
        inline=False)
    embed.add_field(name="Report / questions", value=f"{contacts} — see the other channels for support.", inline=False)
    embed.add_field(name="🦵 Removed", value=f"**{c['kicks']}**", inline=True)
    embed.add_field(name="🗑️ Messages deleted", value=f"**{c['deleted']}**", inline=True)
    embed.add_field(name="🔔 Alerts", value=f"**{c['alerts']}**", inline=True)
    embed.set_footer(text="KAMLA • live counters, saved across restarts")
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
    """None when KAMLA may remove this member, otherwise the reason it must not."""
    if not hasattr(member, "top_role"):                 # a plain User (already left) cannot be kicked
        return "not a server member"
    if member.id == getattr(guild, "owner_id", None):
        return "server owner"
    if guild.me is not None and member.id == guild.me.id:
        return "KAMLA itself"
    me_top = getattr(guild.me, "top_role", None)
    their_top = getattr(member, "top_role", None)
    if me_top is not None and their_top is not None and their_top.position >= me_top.position:
        return "their role is not below KAMLA's"
    if not getattr(getattr(guild.me, "guild_permissions", None), "kick_members", False) and not getattr(
            getattr(guild.me, "guild_permissions", None), "administrator", False):
        return "KAMLA lacks the Kick Members permission"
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
        guild, author, channel = message.guild, message.author, message.channel
        await notify.best_effort(message.delete, label="security-delete")
        await _bump(guild, deleted=1)
        # No exception for humans: anyone who posts here, person or bot, goes through the same warn-then-kick rule.
        await self._handle_offender(guild, channel, author)

    async def _handle_offender(self, guild, channel, member) -> None:
        cfg = await config_manager.get_config(guild)
        allow = {int(x) for x in cfg.get("security_allowlist", []) if str(x).isdigit()}
        if member.id in allow:
            return
        total_kicks = counters(cfg)["kicks"]
        now = _clock()
        key = (guild.id, member.id)
        hits = [t for t in _strikes.get(key, []) if now - t < STRIKE_WINDOW] + [now]
        _strikes[key] = hits
        who = f"**{member}** (`{member.id}`)"
        if len(hits) < KICK_AFTER:
            embed = discord.Embed(
                title="⚠️ WARNING — unauthorized message removed",
                description=(f"{member.mention} posted in the ⛔ trap channel. The channel's name was the only "
                             "warning: posting here at all is treated as unauthorized, whether you're a person "
                             "or a bot.\n\n**One more message here within 10 minutes and you are removed from "
                             "the server.**"),
                color=discord.Color.orange())
            embed.add_field(name="Who", value=who, inline=True)
            embed.add_field(name="🦵 Total removed through this channel so far", value=f"**{total_kicks}**",
                            inline=False)
            await notify.best_effort(
                lambda: channel.send(embed=embed, allowed_mentions=discord.AllowedMentions(users=[member])
                                     if not member.bot else discord.AllowedMentions.none()),
                label="security-warn")
            return
        recent = [t for t in _kick_times.get(guild.id, []) if now - t < STRIKE_WINDOW]
        _kick_times[guild.id] = recent
        reason = _can_kick(guild, member)
        if reason is None and len(recent) >= MAX_KICKS:
            reason = f"kick limit reached ({MAX_KICKS} per 10 minutes)"
        if reason is not None:
            await _bump(guild, alerts=1)
            embed = discord.Embed(
                title="🚨 REPEAT OFFENCE — not removed automatically",
                description=(f"{who} posted in the trap channel again but was **not** removed ({reason}). "
                             "Organisers: please review and act manually if needed."),
                color=discord.Color.red())
            embed.add_field(name="🦵 Total removed through this channel so far", value=f"**{total_kicks}**",
                            inline=False)
            await notify.best_effort(lambda: channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none()),
                                     label="security-alert")
            return
        ok = await notify.best_effort(
            lambda: member.kick(reason="KAMLA: posted in the ⛔ do-not-use trap channel more than once"),
            label="security-kick")
        if ok:
            _kick_times.setdefault(guild.id, []).append(now)
            _strikes.pop(key, None)
            new_total = counters(await _bump(guild, kicks=1))["kicks"]
            embed = discord.Embed(
                title="🦵 REMOVED — repeated trap-channel message",
                description=(f"{who} was removed from the server after posting in the ⛔ trap channel more than "
                             "once within 10 minutes. The channel's name ('do not use') was the only warning given."),
                color=discord.Color.dark_red())
            embed.add_field(name="🦵 Total removed through this channel so far", value=f"**{new_total}**",
                            inline=False)
            await notify.best_effort(lambda: channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none()),
                                     label="security-log")
        else:
            await _bump(guild, alerts=1)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        """A new bot is announced (who added it), never removed just for joining."""
        if not member.bot or member.id == getattr(self.bot.user, "id", None):
            return
        channel = discord.utils.get(member.guild.text_channels, name=CH_SECURITY)
        if channel is None:
            return
        adder = None
        try:
            await asyncio.sleep(1)
            async for entry in member.guild.audit_logs(action=discord.AuditLogAction.bot_add, limit=5):
                if entry.target and entry.target.id == member.id:
                    adder = entry.user
                    break
        except (discord.Forbidden, discord.HTTPException):
            pass
        who = f"by {adder.mention}" if adder else "(who added it is unavailable)"
        await _bump(member.guild, alerts=1)
        await notify.best_effort(
            lambda: channel.send(f"🤖 New bot joined: **{member}** (`{member.id}`) added {who}. "
                                 "If this was not expected, remove it.", allowed_mentions=discord.AllowedMentions.none()),
            label="security-bot-join")


async def setup(bot: commands.Bot):
    await bot.add_cog(SecurityCog(bot))
