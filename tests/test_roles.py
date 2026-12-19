import types
from unittest import mock

import discord
import pytest

import config
import role_passwords
import roles_cog
import setup_cog
from ratelimit import RequestCoordinator
from tests.fakes import http_error


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    async def nosleep(_):
        return None
    monkeypatch.setattr(config, "notify", RequestCoordinator("t", 2, 0, retry_kwargs={"sleep": nosleep}))


_ids = iter(range(100, 10_000))


def role(name, managed=False):
    return types.SimpleNamespace(id=next(_ids), name=name, managed=managed)


class Member:
    def __init__(self, roles=(), forbid_add=False, forbid_remove=False):
        self.id = next(_ids)
        self.roles = list(roles)
        self.forbid_add, self.forbid_remove = forbid_add, forbid_remove

    async def add_roles(self, *roles, reason=None):
        if self.forbid_add:
            raise http_error(403)
        self.roles += list(roles)

    async def remove_roles(self, *roles, reason=None):
        if self.forbid_remove:
            raise http_error(403)
        self.roles = [r for r in self.roles if r not in roles]


def interaction(member, guild_roles):
    i = mock.MagicMock()
    i.user = member
    i.guild = types.SimpleNamespace(id=1, roles=guild_roles)
    i.response.defer = mock.AsyncMock()
    i.response.send_message = mock.AsyncMock()
    i.response.is_done = mock.MagicMock(return_value=False)
    i.followup.send = mock.AsyncMock()
    return i


def said(i):
    for call in (i.followup.send.await_args, i.response.send_message.await_args):
        if call is not None:
            return call.args[0] if call.args else call.kwargs.get("content", "")
    return ""


def guild_roles():
    return [role(n) for n in ("ORG", "CAP", "TABBY", "EQUITY", "INVITED ADJUDICATOR",
                              "INDEPENDENT OR TRAINEE ADJUDICATOR", "DCA", "DEBATER", "VISITOR")]


PASSWORD_NAMES = ("ORG", "CAP", "TABBY", "EQUITY", "INVITED ADJUDICATOR", "INDEPENDENT OR TRAINEE ADJUDICATOR",
                  "DCA", "DEBATER")


@pytest.mark.parametrize("name", PASSWORD_NAMES)
async def test_each_role_can_be_assigned_once_the_password_is_known(name):
    roles = guild_roles()
    m = Member([role("@everyone")])
    i = interaction(m, roles)
    await roles_cog._assign_role(i, name)
    assert [r.name for r in m.roles if r.name == name] == [name]
    assert "now" in said(i) and name in said(i)


async def test_visitor_kamla_and_community_partner_are_never_offered():
    select = roles_cog.RoleSelect()
    values = {o.value for o in select.options}
    assert values == set(PASSWORD_NAMES)
    for excluded in ("VISITOR", "KAMLA", "Community Partner"):
        assert excluded not in values


async def test_switching_replaces_the_old_role():
    roles = guild_roles()
    m = Member([next(r for r in roles if r.name == "VISITOR")])
    i = interaction(m, roles)
    await roles_cog._assign_role(i, "DEBATER")
    assert [r.name for r in m.roles] == ["DEBATER"] and "Switched" in said(i)


async def test_same_role_again_is_a_no_op():
    roles = guild_roles()
    debater = next(r for r in roles if r.name == "DEBATER")
    m = Member([debater])
    i = interaction(m, roles)
    await roles_cog._assign_role(i, "DEBATER")
    assert "already" in said(i) and [r.name for r in m.roles] == ["DEBATER"]


async def test_missing_role_and_hierarchy_problems_are_explained():
    i = interaction(Member(), [])
    await roles_cog._assign_role(i, "DEBATER")
    assert "does not exist yet" in said(i)
    roles = guild_roles()
    m = Member(forbid_add=True)
    j = interaction(m, roles)
    await roles_cog._assign_role(j, "DEBATER")
    assert "could not give you that role" in said(j) and not m.roles


async def test_assign_kamla_role_reports_the_outcome():
    r = role("DEBATER")
    assert await config.assign_kamla_role(Member(), r) is True
    assert await config.assign_kamla_role(Member(forbid_add=True), r) is False


async def test_creator_gets_the_chosen_organiser_role_after_setup():
    roles = guild_roles()
    guild = types.SimpleNamespace(id=5, roles=roles)
    creator = Member()
    await setup_cog._assign_creator_role(guild, creator, "TABBY")
    assert [r.name for r in creator.roles] == ["TABBY"]
    await setup_cog._assign_creator_role(guild, creator, "ORG")                 # replaces: one role per person
    assert [r.name for r in creator.roles] == ["ORG"]
    await setup_cog._assign_creator_role(types.SimpleNamespace(id=6, roles=[]), Member(), "ORG")   # no role: no crash


# ── the password-gated panel ────────────────────────────────────────────────────

def test_panel_is_a_select_menu_with_a_description_per_role():
    view = roles_cog.RoleSelectView()
    select = view.children[0]
    assert isinstance(select, discord.ui.Select) and select.custom_id == roles_cog.SELECT_ID
    assert {o.value for o in select.options} == set(PASSWORD_NAMES)
    assert all(o.description and len(o.description) <= 100 for o in select.options)
    assert view.is_persistent()                                         # survives a restart


async def test_select_callback_opens_a_password_modal():
    sel = roles_cog.RoleSelect()
    monkeypatch_values = mock.PropertyMock(return_value=["DEBATER"])
    type(sel).values = monkeypatch_values
    i = mock.MagicMock()
    i.response.send_modal = mock.AsyncMock()
    await sel.callback(i)
    i.response.send_modal.assert_awaited_once()
    modal = i.response.send_modal.await_args.args[0]
    assert isinstance(modal, roles_cog.PasswordModal) and modal.role_name == "DEBATER"


async def test_wrong_password_refuses_without_assigning(monkeypatch):
    async def wrong(guild, role_name, attempt):
        return False
    monkeypatch.setattr(role_passwords, "check_password", wrong)
    roles = guild_roles()
    m = Member()
    i = interaction(m, roles)
    modal = roles_cog.PasswordModal("DEBATER", "Debater")
    modal.password = types.SimpleNamespace(value="wrong")
    await modal.on_submit(i)
    assert "not correct" in said(i) and not m.roles
    i.response.defer.assert_not_awaited()


async def test_correct_password_defers_then_assigns(monkeypatch):
    async def correct(guild, role_name, attempt):
        return attempt.strip().upper() == "ABC123"
    monkeypatch.setattr(role_passwords, "check_password", correct)
    roles = guild_roles()
    m = Member()
    i = interaction(m, roles)
    modal = roles_cog.PasswordModal("DEBATER", "Debater")
    modal.password = types.SimpleNamespace(value="abc123")
    await modal.on_submit(i)
    i.response.defer.assert_awaited_once()
    assert [r.name for r in m.roles] == ["DEBATER"]


async def test_kamla_needs_manage_roles_and_a_higher_role_and_says_so():
    roles = guild_roles()
    for r in roles:
        r.position = 5
    me = types.SimpleNamespace(guild_permissions=types.SimpleNamespace(manage_roles=False, administrator=False),
                               top_role=types.SimpleNamespace(position=9))
    i = interaction(Member(), roles)
    i.guild = types.SimpleNamespace(id=1, roles=roles, me=me)
    await roles_cog._assign_role(i, "DEBATER")
    assert "Manage Roles" in said(i)
    me.guild_permissions.manage_roles = True
    me.top_role.position = 2        # a stale cached top_role must NOT block anyone: Discord itself is the judge
    k = interaction(Member(), roles)
    k.guild = types.SimpleNamespace(id=1, roles=roles, me=me)
    await roles_cog._assign_role(k, "DEBATER")
    assert "You are now" in said(k)
    j = interaction(Member(), roles)
    j.guild = types.SimpleNamespace(id=1, roles=roles, me=me)
    with mock.patch.object(roles_cog, "assign_kamla_role", mock.AsyncMock(return_value=False)):   # Discord says Forbidden
        await roles_cog._assign_role(j, "DEBATER")
    assert "above" in said(j) and "Server Settings" in said(j)


async def test_an_expired_interaction_is_handled_quietly():
    roles = guild_roles()
    m = Member()
    i = interaction(m, roles)
    i.followup.send = mock.AsyncMock(side_effect=discord.NotFound(mock.MagicMock(status=404), "Unknown interaction"))
    await roles_cog._assign_role(i, "DEBATER")                          # must not raise
    assert [r.name for r in m.roles] == ["DEBATER"]                     # the role change itself still happens


async def test_double_click_does_not_assign_twice():
    import asyncio
    roles = guild_roles()
    m = Member()
    i = interaction(m, roles)
    gate = asyncio.Event()

    async def slow_add(*a, **k):
        await gate.wait()
        m.roles += list(a)
    m.add_roles = slow_add
    first = asyncio.create_task(roles_cog._assign_role(i, "DEBATER"))
    await asyncio.sleep(0.01)
    j = interaction(m, roles)
    await roles_cog._assign_role(j, "DEBATER")
    assert "already being processed" in said(j)
    gate.set()
    await first
    assert [r.name for r in m.roles] == ["DEBATER"]


def test_the_panel_never_creates_a_kamla_role():
    import pathlib
    src = pathlib.Path(roles_cog.__file__).read_text(encoding="utf-8")
    assert "create_role" not in src
