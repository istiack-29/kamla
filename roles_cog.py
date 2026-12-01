"""roles_cog.py — the Get Role panel.

Every tournament role except KAMLA's own and VISITOR (handed out automatically on join — see members_cog.py)
can be self-served from this one select menu, provided the member knows that role's password
(role_passwords.py). The panel never creates roles — it hands out the tournament roles that /st created, and
never any role outside that fixed list.
"""

import logging

import discord
from discord.ext import commands

from config import assign_kamla_role, get_member_kamla_role, kamla_role

log = logging.getLogger("kamla.roles")

# (role name, emoji, label, description shown in the menu — max 100 characters)
ROLE_INFO = [
    ("ORG",                     "🔴", "Org",                     "Tournament organiser"),
    ("CAP",                     "🟠", "Cap",                     "Tournament captain"),
    ("TABBY",                   "🟡", "Tabby",                   "Tabulation team"),
    ("EQUITY",                  "🟢", "Equity",                  "Equity team"),
    ("INVITED ADJUDICATOR",     "🔵", "Invited Adjudicator",     "Officially invited judge of the tournament"),
    ("INDEPENDENT ADJUDICATOR", "🟣", "Independent Adjudicator", "Self-registered judge"),
    ("DEBATER",                 "🩵", "Debater",                 "A competing speaker"),
]
SELECT_ID = "kamla:role:select"
MODAL_ID_PREFIX = "kamla:role:pwmodal:"

_busy: set[tuple[int, int]] = set()          # (guild, member) with a role change in progress → no double assignment


def build_get_role_embed(guild: discord.Guild | None = None) -> discord.Embed:
    embed = discord.Embed(
        title="🎭 Get Your Role",
        description=("Open the menu below and pick the role that matches you.\n"
                     "Each role needs its **password** — ask the server owner / ORG for it.\n"
                     "You hold **one role** at a time — choosing another one replaces the previous one."),
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="Roles",
        value="\n".join(f"{emoji} **{label}** — {desc}" for _n, emoji, label, desc in ROLE_INFO),
        inline=False,
    )
    embed.set_footer(text="KAMLA • Role changes are instant once the password is confirmed")
    return embed


async def _respond(interaction: discord.Interaction, text: str, *, followup: bool) -> None:
    """Answer an interaction without ever raising: an expired interaction (older than 3 s / 15 min) is simply dropped."""
    try:
        if followup or interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)
    except discord.NotFound:
        log.info("Role interaction expired before KAMLA could answer it.")
    except discord.HTTPException as e:
        log.warning("Could not answer a role interaction: %s", e)


async def _assign_role(interaction: discord.Interaction, role_name: str) -> None:
    """Give the member `role_name` (replacing any other tournament role they hold). Called only after the
    role's password has already been confirmed (see PasswordModal below)."""
    guild, member = interaction.guild, interaction.user
    if guild is None or member is None:
        await _respond(interaction, "This only works inside the server.", followup=True)
        return

    role = next((r for r in guild.roles if r.name == role_name and not r.managed), None)
    if role is None:
        await _respond(interaction, f"❌ The **{role_name}** role does not exist yet. An admin must finish `/st` first.",
                       followup=True)
        return
    existing = get_member_kamla_role(member)
    if existing and existing.id == role.id:
        await _respond(interaction, f"You already have the **{role_name}** role — nothing to change.", followup=True)
        return

    me = getattr(guild, "me", None)
    if me is not None:
        perms = getattr(me, "guild_permissions", None)
        if perms is not None and not (getattr(perms, "manage_roles", False) or getattr(perms, "administrator", False)):
            await _respond(interaction, "❌ KAMLA is missing the **Manage Roles** permission. Please tell an admin.",
                           followup=True)
            return
        top = getattr(me, "top_role", None) or kamla_role(guild)
        if top is not None and getattr(role, "position", -1) >= getattr(top, "position", 10**9):
            await _respond(interaction, "❌ KAMLA's role is **below** the tournament roles, so it cannot give this one. "
                                        "An admin must drag **KAMLA's role to the top** (Server Settings → Roles).",
                           followup=True)
            return

    key = (getattr(guild, "id", 0), member.id)
    if key in _busy:
        await _respond(interaction, "⏳ Your role change is already being processed.", followup=True)
        return
    _busy.add(key)
    try:
        if not await assign_kamla_role(member, role):
            await _respond(interaction, "❌ KAMLA could not give you that role. An admin must move **KAMLA's role above "
                                        "the tournament roles** (Server Settings → Roles).", followup=True)
            return
        if existing:
            await _respond(interaction, f"🔄 Switched your role from **{existing.name}** to **{role_name}**.", followup=True)
        else:
            await _respond(interaction, f"✅ You are now **{role_name}**.", followup=True)
    finally:
        _busy.discard(key)


class PasswordModal(discord.ui.Modal):
    """'Confirm password for role X' — shown right after the member picks a role from the menu."""

    password = discord.ui.TextInput(label="Password", placeholder="6-digit code (or the ORG/CAP/TABBY/EQUITY word)",
                                    max_length=64, required=True)

    def __init__(self, role_name: str, label: str):
        super().__init__(title=f"Confirm password for {label}", custom_id=f"{MODAL_ID_PREFIX}{role_name}")
        self.role_name = role_name

    async def on_submit(self, interaction: discord.Interaction):
        import role_passwords
        guild = interaction.guild
        if guild is None:
            await _respond(interaction, "This only works inside the server.", followup=False)
            return
        ok = await role_passwords.check_password(guild, self.role_name, self.password.value)
        if not ok:
            await _respond(interaction, "❌ That password is not correct for this role.", followup=False)
            return
        try:
            await interaction.response.defer(ephemeral=True)
        except discord.NotFound:
            log.info("Role interaction expired before it could be deferred.")
            return
        await _assign_role(interaction, self.role_name)


class RoleSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(
            custom_id=SELECT_ID,
            placeholder="Choose your role…",
            min_values=1, max_values=1,
            options=[discord.SelectOption(label=label, value=name, emoji=emoji, description=desc)
                     for name, emoji, label, desc in ROLE_INFO],
        )

    async def callback(self, interaction: discord.Interaction):
        name, label = self.values[0], next(l for n, _e, l, _d in ROLE_INFO if n == self.values[0])
        await interaction.response.send_modal(PasswordModal(name, label))


class RoleSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(RoleSelect())


class RolesCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot


async def setup(bot: commands.Bot):
    await bot.add_cog(RolesCog(bot))
