import types
from unittest import mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import config as cfgmod
import nickname_cog
import role_passwords
import roles_cog
import tabbycat_links
from ratelimit import RequestCoordinator
from tests.fakes import FakeConfig, FakeGuild, FakeRole

SLUG = "kijani"
ROOT = f"/api/v1/tournaments/{SLUG}"


def build_me_app():
    routes = web.RouteTableDef()

    @routes.get(ROOT + "/me")
    async def me(request):
        auth = request.headers.get("Authorization", "")
        if auth == "Key spkkey":
            return web.json_response({"speakerId": 3, "name": "Asha Rahman",
                                      "team": {"short_name": "Alpha", "emoji": "🦁"}})
        if auth == "Key adjkey":
            return web.json_response({"adjudicatorId": 7, "name": "Dr Chair"})
        raise web.HTTPUnauthorized()

    app = web.Application()
    app.add_routes(routes)
    return app


@pytest.fixture
async def env(monkeypatch):
    srv = TestServer(build_me_app())
    await srv.start_server()
    cfg = FakeConfig()
    monkeypatch.setattr(cfgmod, "config_manager", cfg)
    monkeypatch.setattr(tabbycat_links, "config_manager", cfg)
    monkeypatch.setattr(role_passwords, "config_manager", cfg)

    async def nosleep(_):
        return None
    fast = RequestCoordinator("t", 2, 0, retry_kwargs={"sleep": nosleep, "rng": lambda: 0.0})
    monkeypatch.setattr(cfgmod, "notify", fast)

    yield types.SimpleNamespace(srv=srv, cfg=cfg)
    await srv.close()


def guild_with_roles(roles_list):
    g = FakeGuild()
    g.me.top_role = FakeRole("KAMLA", position=99, managed=True)
    g.me.guild_permissions = types.SimpleNamespace(administrator=True, manage_nicknames=True)
    for name in roles_list:
        g.roles.append(FakeRole(name, position=len(g.roles)))
    g._members = {}
    g.get_member = lambda uid: g._members.get(uid)
    return g


class Member:
    def __init__(self, uid, g):
        self.id = uid
        self.guild = g
        self.roles = []
        self.top_role = FakeRole("@everyone", position=0)
        self.bot = False
        g._members[uid] = self

    async def add_roles(self, *roles, reason=None):
        self.roles += list(roles)

    async def remove_roles(self, *roles, reason=None):
        self.roles = [r for r in self.roles if r not in roles]


def interaction(member, guild):
    i = mock.MagicMock()
    i.user = member
    i.guild = guild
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


async def run_modal(i, role_name, password, key=None, passcode=None):
    modal = roles_cog.PasswordModal(role_name, role_name.title(), with_tabbycat=True)
    modal.password = types.SimpleNamespace(value=password)
    modal.tab_key = types.SimpleNamespace(value=key)
    modal.tab_passcode = types.SimpleNamespace(value=passcode)
    await modal.on_submit(i)


@pytest.fixture(autouse=True)
def _patch_client(monkeypatch):
    import tabbycat_client
    real_cls = tabbycat_client.TabbycatParticipantClient
    monkeypatch.setattr(roles_cog, "TabbycatParticipantClient",
                        lambda base, slug, key, passcode="": real_cls(base, slug, key, passcode, allow_insecure=True))


async def test_get_role_without_tab_connection(env):
    g = guild_with_roles(["DEBATER"])
    await role_passwords.ensure_passwords(g)
    pw = (await role_passwords.get_passwords(g))["DEBATER"]
    m = Member(1, g)
    i = interaction(m, g)
    await run_modal(i, "DEBATER", pw, key="spkkey")
    assert "ask an organiser" in said(i)
    assert m.roles == []                                        # role never granted without a valid tab link


async def test_get_role_with_wrong_password_never_touches_tabbycat(env):
    g = guild_with_roles(["DEBATER"])
    await role_passwords.ensure_passwords(g)
    await cfgmod.config_manager.update_config(
        g, tabbycat={"url": f"http://127.0.0.1:{env.srv.port}", "slug": SLUG, "token": "admintok"})
    m = Member(1, g)
    i = interaction(m, g)
    await run_modal(i, "DEBATER", "WRONGPW", key="spkkey")
    assert "password is not correct" in said(i)
    assert m.roles == []


async def test_get_role_with_a_bad_tab_key_grants_no_role(env):
    g = guild_with_roles(["DEBATER"])
    await role_passwords.ensure_passwords(g)
    pw = (await role_passwords.get_passwords(g))["DEBATER"]
    await cfgmod.config_manager.update_config(
        g, tabbycat={"url": f"http://127.0.0.1:{env.srv.port}", "slug": SLUG, "token": "admintok"})
    m = Member(1, g)
    i = interaction(m, g)
    await run_modal(i, "DEBATER", pw, key="totally-wrong-key")
    assert "Could not verify" in said(i)
    assert m.roles == []
    assert await tabbycat_links.get_link(g, m.id) is None


async def test_get_role_with_everything_correct_grants_role_links_and_renames(env):
    g = guild_with_roles(["DEBATER"])
    await role_passwords.ensure_passwords(g)
    pw = (await role_passwords.get_passwords(g))["DEBATER"]
    await cfgmod.config_manager.update_config(
        g, tabbycat={"url": f"http://127.0.0.1:{env.srv.port}", "slug": SLUG, "token": "admintok"})
    m = Member(1, g)
    m.nick = None
    m.name = "someuser"
    m.guild = g

    async def member_edit(**kw):
        if "nick" in kw:
            m.nick = kw["nick"]
    m.edit = member_edit
    i = interaction(m, g)
    await run_modal(i, "DEBATER", pw, key="spkkey")

    debater_role = next(r for r in g.roles if r.name == "DEBATER")
    assert debater_role in m.roles
    link = await tabbycat_links.get_link(g, m.id)
    assert link["kind"] == "speaker" and link["name"] == "Asha Rahman" and link["team_emoji"] == "🦁"
    assert m.nick is not None and "Asha Rahman" in m.nick and "🦁" in m.nick


async def test_get_role_as_adjudicator_does_not_rename(env):
    g = guild_with_roles(["INVITED ADJUDICATOR"])
    await role_passwords.ensure_passwords(g)
    pw = (await role_passwords.get_passwords(g))["INVITED ADJUDICATOR"]
    await cfgmod.config_manager.update_config(
        g, tabbycat={"url": f"http://127.0.0.1:{env.srv.port}", "slug": SLUG, "token": "admintok"})
    m = Member(1, g)
    m.nick = None
    m.name = "someuser"
    renamed = mock.AsyncMock()
    m.edit = renamed
    i = interaction(m, g)
    await run_modal(i, "INVITED ADJUDICATOR", pw, key="adjkey")

    role = next(r for r in g.roles if r.name == "INVITED ADJUDICATOR")
    assert role in m.roles
    link = await tabbycat_links.get_link(g, m.id)
    assert link["kind"] == "adjudicator" and link["name"] == "Dr Chair"
    renamed.assert_not_awaited()


async def test_password_only_style_never_asks_for_a_tab_key():
    """RoleSelect.callback only builds the Tabbycat-extended modal when management_style == 'tabbycat'."""
    modal = roles_cog.PasswordModal("DEBATER", "Debater", with_tabbycat=False)
    assert modal.tab_key is None
    assert all(not isinstance(c, type(modal.password)) or c is modal.password for c in modal.children)
