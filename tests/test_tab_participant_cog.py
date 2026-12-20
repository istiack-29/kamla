import types
from unittest import mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

import nickname_cog
import tab_participant_cog as cog_mod
import tabbycat_links
from tests.fakes import FakeConfig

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
    monkeypatch.setattr(tabbycat_links, "config_manager", cfg)

    real_cls = cog_mod.TabbycatParticipantClient
    monkeypatch.setattr(cog_mod, "TabbycatParticipantClient",
                        lambda base, slug, key, passcode="": real_cls(base, slug, key, passcode, allow_insecure=True))

    await cfg.set_config(types.SimpleNamespace(id=1),
                         {"tabbycat": {"url": f"http://127.0.0.1:{srv.port}", "slug": SLUG, "token": "admintok"}})
    yield types.SimpleNamespace(srv=srv, cfg=cfg)
    await srv.close()


def guild():
    g = types.SimpleNamespace(id=1, _members={}, owner_id=9999)
    g.me = types.SimpleNamespace(id=1, guild_permissions=types.SimpleNamespace(administrator=True, manage_nicknames=True),
                                 top_role=types.SimpleNamespace(position=99, id=1))
    g.get_member = lambda uid: g._members.get(uid)
    return g


def member(g, uid=42):
    return types.SimpleNamespace(id=uid, guild=g, nick=None, name="someuser", bot=False,
                                 top_role=types.SimpleNamespace(position=1, id=2), roles=[])


def interaction(user, g):
    i = mock.MagicMock()
    i.user, i.guild = user, g
    i.response.send_message = mock.AsyncMock()
    i.response.defer = mock.AsyncMock()
    i.followup.send = mock.AsyncMock()
    return i


def choice(value):
    return types.SimpleNamespace(value=value)


async def call_t(i, action, key=None, passcode=None):
    cog = cog_mod.TabParticipantCog(bot=None)
    await cog.t.callback(cog, i, choice(action), key, passcode)


def last_text(i):
    call = i.followup.send.await_args or i.response.send_message.await_args
    return (call.args[0] if call.args else call.kwargs.get("content", "")) or ""


async def test_link_without_a_key_asks_for_one(env):
    g = guild()
    m = member(g)
    g._members[m.id] = m
    i = interaction(m, g)
    await call_t(i, "link")
    assert "key" in last_text(i).lower()


async def test_link_without_a_tabbycat_connection(monkeypatch, env):
    monkeypatch.setattr(tabbycat_links, "config_manager", FakeConfig())   # fresh, no tabbycat connection saved
    g = guild()
    m = member(g)
    g._members[m.id] = m
    i = interaction(m, g)
    await call_t(i, "link", key="spkkey")
    assert "ask an organiser" in last_text(i)


async def test_link_a_speaker_sets_nickname_and_saves_link(env):
    g = guild()
    m = member(g)
    g._members[m.id] = m
    i = interaction(m, g)
    edited = mock.AsyncMock()
    m.edit = edited
    await call_t(i, "link", key="spkkey")
    assert "Asha Rahman" in last_text(i) and "Alpha" in last_text(i)
    link = await tabbycat_links.get_link(g, m.id)
    assert link["kind"] == "speaker" and link["team_emoji"] == "🦁"
    edited.assert_awaited()
    assert edited.await_args.kwargs["nick"] == "🦁 Asha Rahman"


async def test_link_an_adjudicator_does_not_touch_nickname(env):
    g = guild()
    m = member(g)
    g._members[m.id] = m
    i = interaction(m, g)
    m.edit = mock.AsyncMock()
    await call_t(i, "link", key="adjkey")
    assert "Dr Chair" in last_text(i)
    link = await tabbycat_links.get_link(g, m.id)
    assert link["kind"] == "adjudicator"
    m.edit.assert_not_awaited()


async def test_link_rejects_a_bad_key(env):
    g = guild()
    m = member(g)
    g._members[m.id] = m
    i = interaction(m, g)
    await call_t(i, "link", key="totally-wrong")
    assert "Could not verify" in last_text(i)
    assert await tabbycat_links.get_link(g, m.id) is None


async def test_whoami_before_and_after_linking(env):
    g = guild()
    m = member(g)
    g._members[m.id] = m
    i1 = interaction(m, g)
    await call_t(i1, "whoami")
    assert "haven't linked" in last_text(i1)

    i2 = interaction(m, g)
    m.edit = mock.AsyncMock()
    await call_t(i2, "link", key="spkkey")

    i3 = interaction(m, g)
    await call_t(i3, "whoami")
    assert "Asha Rahman" in last_text(i3)


async def test_unlink(env):
    g = guild()
    m = member(g)
    g._members[m.id] = m
    i1 = interaction(m, g)
    await call_t(i1, "unlink")
    assert "don't have" in last_text(i1)

    i2 = interaction(m, g)
    m.edit = mock.AsyncMock()
    await call_t(i2, "link", key="adjkey")

    i3 = interaction(m, g)
    await call_t(i3, "unlink")
    assert "removed" in last_text(i3)
    assert await tabbycat_links.get_link(g, m.id) is None
