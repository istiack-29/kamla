"""tab_panel_channels.py — the "Tabbycat integration" /st management style's two standing channels: one place
to submit a ballot, one place to submit feedback. Both live under a single 🎓︱tab category, created once
Tabbycat is connected (tabbycat_cog.py's /tab connect calls ensure_tab_panel) — not per round, not per room.

  🗳️︱ballot    One "Submit Ballot" button. Anyone can press it; Tabbycat's own /me/ballots only ever returns
               something for whoever it is actually waiting on, and KAMLA additionally only lets the CHAIR of
               that debate submit (never a panellist/trainee, even if the tournament has per-adjudicator
               ballots turned on) — see _is_chair_of.
  📝︱feedback  One "Submit Feedback" button, open to every debater and adjudicator (including chairs).

Both submission flows are schema-agnostic (ballot_fields.py): rather than this codebase guessing Tabbycat's
exact nested ballot/feedback JSON — which can vary with a tournament's own configuration — they edit whatever
numeric fields Tabbycat's own /me/ballots or /me/feedback response already contains, a handful at a time
(Discord modals hold at most 5 fields), and send the same object back with just those values changed.
"""

import logging

import discord

import ballot_fields
from naming import chan
from ratelimit import bulk, describe
from tabbycat_client import TabbycatClient, TabbycatError

log = logging.getLogger("kamla.tabpanel")

CAT_TAB = chan("🎓", "tab")
CH_BALLOT = chan("🗳️", "ballot")
CH_FEEDBACK = chan("📝", "feedback")

BALLOT_PROMPT = "🗳️ Chairing a round? Use the button below once your ballot is ready to submit."
FEEDBACK_PROMPT = "📝 Debaters and adjudicators: use the button below to submit feedback."


async def ensure_tab_panel(guild: discord.Guild) -> tuple[discord.TextChannel, discord.TextChannel]:
    """Idempotent: safe to call every time Tabbycat is (re)connected. Creates the 🎓︱tab category and its two
    channels if missing, and posts each channel's button exactly once (tracked via the channel's topic)."""
    category = discord.utils.get(guild.categories, name=CAT_TAB)
    if category is None:
        overwrites = {guild.default_role: discord.PermissionOverwrite(view_channel=True, send_messages=False)}
        category = await bulk.run(lambda: guild.create_category(CAT_TAB, overwrites=overwrites), label="tab category")
    ballot_ch = await _ensure_channel(guild, category, CH_BALLOT, SubmitBallotView(), BALLOT_PROMPT)
    feedback_ch = await _ensure_channel(guild, category, CH_FEEDBACK, SubmitFeedbackView(), FEEDBACK_PROMPT)
    return ballot_ch, feedback_ch


async def _ensure_channel(guild: discord.Guild, category: discord.CategoryChannel, name: str,
                          view: discord.ui.View, prompt: str) -> discord.TextChannel:
    channel = discord.utils.get(category.text_channels, name=name)
    if channel is None:
        channel = await bulk.run(lambda: guild.create_text_channel(name, category=category), label=f"tab channel {name}")
    if not channel.topic:
        await bulk.run(lambda: channel.send(prompt, view=view), label=f"tab prompt {name}")
        await bulk.run(lambda: channel.edit(topic="posted"), label=f"tab topic {name}")
    return channel


async def _is_chair_of(guild: discord.Guild, debate_id: int, participant_id: int) -> bool:
    """True only if participant_id is the CHAIR (never panellist/trainee) of debate_id in the guild's current
    Tabbycat connection. A fresh admin-token lookup each time — this only runs when someone actually presses
    Submit Ballot, not on a poll loop, so the extra round-trip is a non-issue."""
    import tabbycat_links
    conn = await tabbycat_links.get_tab_connection(guild)
    if not conn:
        return False
    client = TabbycatClient(conn["url"], conn["slug"], conn["token"])
    try:
        for rnd in await client.rounds():
            if not rnd.draw_available:
                continue
            for d in await client.pairings(rnd):
                if d.id == debate_id:
                    return d.chair_id == participant_id
    except TabbycatError as e:
        log.warning("Could not verify chair for debate %s in guild %s: %s", debate_id, guild.id, e.message)
        return False
    finally:
        await client.close()
    return False


# ── ballot ──────────────────────────────────────────────────────────────────────────────────────────────────

_sessions: dict[int, "_Session"] = {}   # discord user id -> in-progress edit session (one at a time per person)


class _Session:
    def __init__(self, client, original, chunks, *, submit, done_text):
        self.client = client
        self.original = original
        self.chunks = chunks
        self.step = 0
        self.edits: dict = {}
        self.submit = submit            # async (client, final_obj) -> None — does the actual POST
        self.done_text = done_text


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
        link = await tabbycat_links.get_link(interaction.guild, interaction.user.id)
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
        debate_id = ballot.get("debate")
        participant_id = (link or {}).get("participant_id")
        if link is None or link.get("kind") != "adjudicator" or debate_id is None or participant_id is None \
                or not await _is_chair_of(interaction.guild, debate_id, participant_id):
            await interaction.response.send_message(
                "❌ Only the chair of a room submits its ballot here — ask your chair if you're a panellist "
                "or trainee on this one.", ephemeral=True)
            return
        await _begin_edit_session(interaction, client, ballot,
                                  submit=lambda c, final: c.submit_ballot(final), done_text="✅ Ballot submitted.")


class SubmitFeedbackView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Submit Feedback", emoji="📝", style=discord.ButtonStyle.primary,
                      custom_id="kamla:feedback:submit")
    async def submit_btn(self, interaction: discord.Interaction, button: discord.ui.Button):
        import tabbycat_links
        client = await tabbycat_links.client_for(interaction.guild, interaction.user.id)
        if client is None:
            await interaction.response.send_message(
                "❌ Link your Tabbycat account first: `/t action:link key:<your key>`.", ephemeral=True)
            return
        try:
            targets = await client.feedback_targets()
        except TabbycatError as exc:
            await interaction.response.send_message(f"❌ Could not load feedback: {exc.message}", ephemeral=True)
            return
        if not targets:
            await interaction.response.send_message("You have no feedback owing right now.", ephemeral=True)
            return
        if len(targets) == 1:
            await _begin_edit_session(interaction, client, targets[0],
                                      submit=lambda c, final: c.submit_feedback(final), done_text="✅ Feedback submitted.")
            return
        view = discord.ui.View(timeout=300)
        view.add_item(_FeedbackTargetSelect(client, targets, interaction.user.id))
        await interaction.response.send_message("Who is this feedback for?", view=view, ephemeral=True)


class _FeedbackTargetSelect(discord.ui.Select):
    def __init__(self, client, targets: list[dict], user_id: int):
        self.client, self.targets, self.user_id = client, targets, user_id
        options = [discord.SelectOption(label=_target_label(t, i), value=str(i)) for i, t in enumerate(targets[:25])]
        super().__init__(placeholder="Choose who to give feedback to", options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your feedback to give.", ephemeral=True)
            return
        target = self.targets[int(self.values[0])]
        await _begin_edit_session(interaction, self.client, target,
                                  submit=lambda c, final: c.submit_feedback(final), done_text="✅ Feedback submitted.")


def _target_label(target: dict, index: int) -> str:
    for key in ("name", "adjudicator", "team", "recipient", "target"):
        value = target.get(key)
        if isinstance(value, str) and value:
            return value[:100]
    return f"Option {index + 1}"


# ── shared multi-step numeric editor (ballot and feedback both use this) ────────────────────────────────────

async def _begin_edit_session(interaction: discord.Interaction, client, obj: dict, *, submit, done_text: str) -> None:
    leaves = ballot_fields.find_numeric_leaves(obj)
    if not leaves:
        await interaction.response.send_message(
            "❌ KAMLA couldn't find any fields to fill in here — an organiser should check Tabbycat directly.",
            ephemeral=True)
        return
    session = _Session(client, obj, ballot_fields.chunk_leaves(leaves), submit=submit, done_text=done_text)
    _sessions[interaction.user.id] = session
    await interaction.response.send_modal(_ChunkModal(session, interaction.user.id))


class _ChunkModal(discord.ui.Modal):
    def __init__(self, session: _Session, user_id: int):
        step_fields = session.chunks[session.step]
        super().__init__(title=f"Step {session.step + 1}/{len(session.chunks)}")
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
                    f"❌ \"{item.value}\" isn't a number — nothing was saved for this step. Press the button "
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
            await self.session.submit(self.session.client, final)
        except TabbycatError as exc:
            await interaction.response.send_message(f"❌ Tabbycat rejected this: {exc.message}", ephemeral=True)
            return
        finally:
            _sessions.pop(self.user_id, None)
        await interaction.response.send_message(self.session.done_text, ephemeral=True)


class _ContinueButton(discord.ui.Button):
    def __init__(self, session: _Session, user_id: int):
        super().__init__(label=f"Continue ({session.step + 1}/{len(session.chunks)})",
                         style=discord.ButtonStyle.primary)
        self.session = session
        self.user_id = user_id

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This isn't your submission to continue.", ephemeral=True)
            return
        await interaction.response.send_modal(_ChunkModal(self.session, self.user_id))
