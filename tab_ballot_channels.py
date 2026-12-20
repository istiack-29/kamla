"""tab_ballot_channels.py — per-room, chair-only ballot-submission channels for the "Tabbycat integration" /st
management style.

Each round's released draw gives a venue -> chair mapping (tabbycat_client.DebateInfo.venue / .chair_id). For
every venue, KAMLA keeps ONE persistent text channel (named after the venue) under a dedicated 🗳️︱ballots
category. Every round, that channel's member-level access is reset to exactly the CURRENT round's chair (looked
up via tabbycat_links.linked_discord_id_for) plus staff — the previous round's chair loses access, and nobody
else (never panellists or trainees, even when Tabbycat has per-adjudicator ballots turned on — only the chair
submits, by design).

The channel's topic holds the current debate id so a restart or a slow poll loop never reposts the Submit Ballot
button for a round it has already announced; sync_round is safe to call repeatedly.

Submitting: find_numeric_leaves/apply_edits (ballot_fields.py) make this schema-agnostic — we never assume
Tabbycat's exact nested ballot shape, just edit whatever numeric fields it already sent back, a handful (<=5,
Discord's modal limit) at a time via BallotSessionView/_ChunkModal below.
"""

import logging
import re
from dataclasses import dataclass, field

import discord

import ballot_fields
from naming import chan
from ratelimit import bulk, describe
from tabbycat_client import TabbycatError

log = logging.getLogger("kamla.tabballotchannels")

CAT_BALLOTS = chan("🗳️", "ballots")
STAFF_ROLE_NAMES = ("ORG", "CAP", "TABBY", "EQUITY")


def venue_channel_name(venue: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (venue or "room").lower()).strip("-")
    return chan("🗳️", f"ballot-{slug or 'room'}")


async def get_or_create_category(guild: discord.Guild) -> discord.CategoryChannel:
    cat = discord.utils.get(guild.categories, name=CAT_BALLOTS)
    if cat is None:
        overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False)}
        cat = await bulk.run(lambda: guild.create_category(CAT_BALLOTS, overwrites=overwrites),
                            label="ballots category")
    return cat


async def get_or_create_channel(guild: discord.Guild, category: discord.CategoryChannel,
                                venue: str) -> discord.TextChannel:
    name = venue_channel_name(venue)
    channel = discord.utils.get(category.text_channels, name=name)
    if channel is None:
        overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=False)}
        channel = await bulk.run(lambda: guild.create_text_channel(name, category=category, overwrites=overwrites),
                                label=f"ballot channel {name}")
    return channel


async def sync_chair_access(guild: discord.Guild, channel: discord.TextChannel, chair_member) -> None:
    """Reset channel's member-level overwrites to exactly: staff roles (always) + chair_member (if given) —
    dropping whoever had individual access from a previous round."""
    overwrites = dict(channel.overwrites)
    roles_here = set(guild.roles)
    for target in list(overwrites):
        if target not in roles_here:         # i.e. a member-level overwrite from a previous round's chair
            overwrites.pop(target)
    overwrites[guild.default_role] = discord.PermissionOverwrite(view_channel=False)
    for role_name in STAFF_ROLE_NAMES:
        role = discord.utils.get(guild.roles, name=role_name)
        if role is not None:
            overwrites[role] = discord.PermissionOverwrite(view_channel=True, send_messages=True)
    if chair_member is not None:
        overwrites[chair_member] = discord.PermissionOverwrite(view_channel=True, send_messages=True)
    await bulk.run(lambda: channel.edit(overwrites=overwrites), label=f"ballot perms {channel.name}")


async def post_ballot_prompt(channel: discord.TextChannel, debate) -> None:
    teams = ", ".join(f"{t.side}: {t.name}" for t in debate.teams) if getattr(debate, "teams", None) else ""
    text = f"🗳️ Ballot for this room — {teams}" if teams else "🗳️ Ballot for this room."
    await bulk.run(lambda: channel.send(text, view=SubmitBallotView()), label="ballot prompt")


async def sync_round(guild: discord.Guild, debates: list, linked_discord_id) -> None:
    """debates: DebateInfo list for ONE released round (tabbycat_client.pairings()). linked_discord_id is an
    async callable (chair_id) -> discord member id or None — pass tabbycat_links.linked_discord_id_for bound to
    this guild, kept as a parameter rather than importing tabbycat_links directly so this stays easy to test."""
    with_venue = [d for d in debates if d.venue]
    if not with_venue:
        return
    category = await get_or_create_category(guild)
    for d in with_venue:
        try:
            channel = await get_or_create_channel(guild, category, d.venue)
            chair_member = None
            if d.chair_id is not None:
                discord_id = await linked_discord_id(d.chair_id)
                if discord_id is not None:
                    chair_member = guild.get_member(discord_id)
            await sync_chair_access(guild, channel, chair_member)
            if channel.topic != str(d.id):
                await post_ballot_prompt(channel, d)
                await bulk.run(lambda c=channel, did=d.id: c.edit(topic=str(did)), label="ballot topic")
        except Exception as e:  # noqa: BLE001 - one room's failure must not stop the rest of the round
            log.warning("Could not sync ballot channel for venue %r in guild %s: %s", d.venue, guild.id, describe(e))


# ── submission: schema-agnostic, a handful of fields at a time ────────────────────────────────────────────────

_sessions: dict[int, "_Session"] = {}   # discord user id -> in-progress edit session (short-lived, one at a time)


@dataclass
class _Session:
    client: object
    original: dict
    chunks: list
    step: int = 0
    edits: dict = field(default_factory=dict)


class SubmitBallotView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Submit Ballot", emoji="🗳️", style=discord.ButtonStyle.success,
                      custom_id="kamla:ballot:submit")
    async def submit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        import tabbycat_links
        client = await tabbycat_links.client_for(interaction.guild, interaction.user.id)
        if client is None:
            await interaction.response.send_message(
                "❌ Link your Tabbycat account first: `/t action:link key:<your key>`.", ephemeral=True)
            return
        try:
            ballots = await client.my_ballots()
        except TabbycatError as exc:
            await interaction.response.send_message(f"❌ Could not load your ballot: {exc.message}", ephemeral=True)
            return
        if not ballots:
            await interaction.response.send_message(
                "You have no ballot waiting right now (already submitted, or this round isn't yours to judge).",
                ephemeral=True)
            return
        ballot = ballots[0]
        leaves = ballot_fields.find_numeric_leaves(ballot)
        if not leaves:
            await interaction.response.send_message(
                "❌ KAMLA couldn't find any score fields in this ballot — an organiser should check Tabbycat "
                "directly for this room.", ephemeral=True)
            return
        chunks = ballot_fields.chunk_leaves(leaves)
        session = _Session(client=client, original=ballot, chunks=chunks)
        _sessions[interaction.user.id] = session
        await interaction.response.send_modal(_ChunkModal(session, interaction.user.id))


class _ChunkModal(discord.ui.Modal):
    def __init__(self, session: _Session, user_id: int):
        step_fields = session.chunks[session.step]
        total = len(session.chunks)
        super().__init__(title=f"Ballot — step {session.step + 1}/{total}")
        self.session = session
        self.user_id = user_id
        self.inputs = []
        for path, value, label in step_fields:
            item = discord.ui.TextInput(label=label, default=str(value), max_length=10)
            self.inputs.append((path, item))
            self.add_item(item)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        for path, item in self.inputs:
            try:
                self.session.edits[path] = float(item.value)
            except ValueError:
                await interaction.response.send_message(
                    f"❌ \"{item.value}\" isn't a number — nothing was saved for this step. Press Submit Ballot "
                    "again to retry.", ephemeral=True)
                _sessions.pop(self.user_id, None)
                return
        self.session.step += 1
        if self.session.step < len(self.session.chunks):
            view = discord.ui.View(timeout=300)
            view.add_item(_ContinueButton(self.session, self.user_id))
            await interaction.response.send_message(
                f"Step {self.session.step}/{len(self.session.chunks)} saved. Continue when ready.",
                view=view, ephemeral=True)
            return
        final = ballot_fields.apply_edits(self.session.original, self.session.edits)
        try:
            await self.session.client.submit_ballot(final)
        except TabbycatError as exc:
            await interaction.response.send_message(f"❌ Tabbycat rejected this ballot: {exc.message}", ephemeral=True)
            return
        finally:
            _sessions.pop(self.user_id, None)
        await interaction.response.send_message("✅ Ballot submitted.", ephemeral=True)


class _ContinueButton(discord.ui.Button):
    def __init__(self, session: _Session, user_id: int):
        super().__init__(label=f"Continue ({session.step + 1}/{len(session.chunks)})",
                         style=discord.ButtonStyle.primary)
        self.session = session
        self.user_id = user_id

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your ballot to continue.", ephemeral=True)
            return
        await interaction.response.send_modal(_ChunkModal(self.session, self.user_id))
