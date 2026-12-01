import asyncio
import re
import types
from unittest import mock

import discord
import pytest

import devtools
import invite_roles_cog as ir
import webhook
from ratelimit import RequestCoordinator
from tests.fakes import FakeConfig, FakeGuild
import links_cog
from tests.test_links import Inv, LinkGuild as InviteGuild

OWNER = 777


@pytest.fixture(autouse=True)
def env(monkeypatch):
    async def nosleep(_):
        return None
    fast = RequestCoordinator("t", 2, 0, retry_kwargs={"sleep": nosleep})
    monkeypatch.setattr(ir, "bulk", fast)
    monkeypatch.setattr(ir, "BATCH_DELAY", 0.02)
    cfg = FakeConfig()
    monkeypatch.setattr(ir, "config_manager", cfg)
    monkeypatch.setattr(links_cog, "config_manager", cfg)
    monkeypatch.setattr(links_cog, "bulk", fast)

    async def native(channel, payload, reason):
        return {"code": channel.guild._new().code}
    monkeypatch.setattr(links_cog, "_http_create_invite", native)
    ir._uses.clear()
    ir._tracked.clear()
    devtools.reset_owner_cache()
    monkeypatch.setenv("OWNER_ID", str(OWNER))


class DevGuild(InviteGuild):
    def __init__(self):
        super().__init__()
        self.members_by_id = {}
        self.me.top_role = types.SimpleNamespace(position=10)
        self.owner = None

    def get_member(self, i):
        return self.members_by_id.get(i)


def person(uid, guild):
    m = types.SimpleNamespace(id=uid, guild=guild, bot=False, roles=[], granted=[])

    async def add_roles(*roles, reason=None):
        m.roles += list(roles)
        m.granted += [r.name for r in roles]
    m.add_roles = add_roles
    return m


# ── the KAMLA invite (no second role) ─────────────────────────────────────────

async def test_kamla_invite_comes_from_the_links_channel_and_creates_no_role():
    g = DevGuild()
    roles_before = [r.name for r in g.roles]
    url = await ir.ensure_dev_invite(g, OWNER)
    assert url.startswith("https://discord.gg/")
    assert [r.name for r in g.roles] == roles_before and "KAMLA" not in [r.name for r in g.roles if not r.managed]
    assert not any(kind == "role" for kind, _ in g.create_calls)             # KAMLA never creates a role for this
    assert await ir.ensure_dev_invite(g, OWNER) == url                        # idempotent: same link, nothing new
    assert len([i for i in g.live.values()]) == 1                             # just the one KAMLA invite, no extras


async def test_without_a_links_channel_there_is_simply_no_invite():
    g = DevGuild()
    g._channels.clear()
    assert await ir.ensure_dev_invite(g, OWNER) == ""


# ── webhook: buttons instead of a link ────────────────────────────────────────

def log_guild():
    g = types.SimpleNamespace(id=31, name="Kijani", icon=None, owner=None, member_count=3,
                              created_at=discord.utils.utcnow())
    return g


async def test_log_through_the_bot_has_role_link_button_and_leave_button(monkeypatch):
    webhook._join_message_ids.clear(); webhook._bot_messages.clear()
    sent = {}

    class Channel:
        async def send(self, embed=None, view=None):
            sent.update(embed=embed, view=view)
            return types.SimpleNamespace(id=555, edit=mock.AsyncMock())
    monkeypatch.setattr(webhook, "_log_channel", mock.AsyncMock(return_value=Channel()))
    monkeypatch.setattr(webhook, "_dev_invite", mock.AsyncMock(return_value="https://discord.gg/abc"))
    g = log_guild()
    await webhook.send_join_log(g, None)
    fields = " ".join(f["name"] + str(f["value"]) for f in sent["embed"].to_dict()["fields"])
    assert "discord.gg" not in fields and "Invite" not in fields                       # no raw link any more
    items = sent["view"].children
    link = next(i for i in items if getattr(i, "url", None))
    assert link.label == "Join server" and link.url == "https://discord.gg/abc"
    leave = next(i for i in items if getattr(i, "custom_id", "") == f"kamla:dev:leave:{g.id}")
    assert leave.item.label == "Leave the server"
    assert webhook._join_message_ids[g.id] == "555"


async def test_edit_and_delete_go_through_the_same_message(monkeypatch):
    webhook._join_message_ids.clear(); webhook._bot_messages.clear()
    msg = types.SimpleNamespace(id=9, edit=mock.AsyncMock())
    g = log_guild()
    webhook._bot_messages[g.id] = msg
    webhook._join_message_ids[g.id] = "9"
    monkeypatch.setattr(webhook, "_dev_invite", mock.AsyncMock(return_value="https://discord.gg/abc"))
    await webhook.edit_join_log(g, {"format": "ap", "rooms": 3, "locked": True, "tournament_name": "T"})
    assert msg.edit.await_count == 1 and msg.edit.await_args.kwargs["view"] is not None
    await webhook.mark_guild_deleted(g)
    assert msg.edit.await_args.kwargs["view"] is None and g.id not in webhook._join_message_ids


async def test_webhook_fallback_uses_a_link_button_only(monkeypatch):
    webhook._join_message_ids.clear(); webhook._bot_messages.clear()
    posted = {}

    async def fake_post(payload):
        posted.update(payload)
        return "321"
    monkeypatch.setattr(webhook, "_post", fake_post)
    monkeypatch.setattr(webhook, "_log_channel", mock.AsyncMock(return_value=None))     # KAMLA is not in the log server
    monkeypatch.setattr(webhook, "_dev_invite", mock.AsyncMock(return_value="https://discord.gg/abc"))
    g = log_guild()
    await webhook.send_join_log(g, None)
    button = posted["components"][0]["components"][0]
    assert button["style"] == 5 and button["url"] == "https://discord.gg/abc" and button["label"] == "Join server"
    assert "Leave button" in posted["embeds"][0]["footer"]["text"]                       # tells the developer how to enable it
    assert webhook._join_message_ids[g.id] == "321"


async def test_no_invite_means_no_role_button(monkeypatch):
    webhook._admin_invite_urls.clear()
    assert webhook._webhook_components(999, "") == []


async def test_admin_invite_adds_a_second_button_without_a_second_message(monkeypatch):
    webhook._admin_invite_urls.clear()
    assert webhook._webhook_components(1, "https://discord.gg/join") == [
        {"type": 1, "components": [
            {"type": 2, "style": 5, "label": "Join server", "emoji": {"name": "👑"}, "url": "https://discord.gg/join"}]}]
    webhook.set_admin_invite(1, "https://discord.gg/admin")
    comps = webhook._webhook_components(1, "https://discord.gg/join")[0]["components"]
    assert [c["label"] for c in comps] == ["Join server", "Admin access"]
    assert comps[1]["url"] == "https://discord.gg/admin"
    webhook.set_admin_invite(1, "")                                        # cleared → back to just the one button
    assert len(webhook._webhook_components(1, "https://discord.gg/join")[0]["components"]) == 1


# ── leave button ──────────────────────────────────────────────────────────────

def test_leave_button_template_roundtrip():
    m = re.fullmatch(devtools.LeaveButton.__discord_ui_compiled_template__, "kamla:dev:leave:1234")
    assert m and m["gid"] == "1234"


async def test_only_the_developer_may_press_leave():
    item = devtools.LeaveButton(31)
    inter = mock.MagicMock()
    inter.client = types.SimpleNamespace()
    inter.response.send_message = mock.AsyncMock()
    inter.user = types.SimpleNamespace(id=1)
    assert await item.interaction_check(inter) is False
    inter.user = types.SimpleNamespace(id=OWNER)
    assert await item.interaction_check(inter) is True


class LeaveGuild:
    def __init__(self, general=True):
        self.id, self.name, self.left = 31, "Kijani", False
        self.me = types.SimpleNamespace()
        self.sent = []
        ch = types.SimpleNamespace(name="📨︱ga-text", permissions_for=lambda me: types.SimpleNamespace(send_messages=True))
        other = types.SimpleNamespace(name="random", permissions_for=lambda me: types.SimpleNamespace(send_messages=True))
        self.text_channels = [other] + ([ch] if general else [])
        self.system_channel = None
        for c in self.text_channels:
            async def send(content, allowed_mentions=None, c=c):
                self.sent.append((c.name, content, allowed_mentions))
            c.send = send

    async def leave(self):
        self.left = True


async def test_leave_announces_in_general_chat_then_leaves():
    g = LeaveGuild()
    assert await devtools.leave_guild(g) is True
    name, text, mentions = g.sent[0]
    assert name == "📨︱ga-text" and text.startswith("@everyone") and "Unauthorised activity detected" in text
    assert mentions.everyone is True and g.left


async def test_leave_falls_back_to_another_channel_and_survives_a_failed_notice():
    g = LeaveGuild(general=False)
    assert await devtools.leave_guild(g) and g.sent[0][0] == "random"
    g2 = LeaveGuild()
    g2.text_channels[1].send = mock.AsyncMock(side_effect=RuntimeError("boom"))
    assert await devtools.leave_guild(g2) and g2.left


async def test_leave_needs_confirmation():
    item = devtools.LeaveButton(31)
    g = LeaveGuild()
    inter = mock.MagicMock()
    inter.client = types.SimpleNamespace(get_guild=lambda i: g)
    inter.response.send_message = mock.AsyncMock()
    await item.callback(inter)
    assert not g.left and isinstance(inter.response.send_message.await_args.kwargs["view"], devtools.ConfirmLeaveView)


# ── custom leave notice (per-server, via the confirmation view's buttons) ───

async def test_confirm_view_default_button_leaves_with_the_standard_notice():
    g = LeaveGuild()
    view = devtools.ConfirmLeaveView(g)
    inter = mock.MagicMock()
    inter.response.edit_message = mock.AsyncMock()
    inter.followup.send = mock.AsyncMock()
    await view.confirm.callback(inter)
    assert g.left and g.sent[0][1] == devtools.LEAVE_NOTICE


async def test_confirm_view_custom_button_opens_the_modal():
    g = LeaveGuild()
    view = devtools.ConfirmLeaveView(g)
    inter = mock.MagicMock()
    inter.response.send_modal = mock.AsyncMock()
    await view.custom.callback(inter)
    assert not g.left
    modal = inter.response.send_modal.await_args.args[0]
    assert isinstance(modal, devtools.LeaveNoticeModal) and modal.notice.default == devtools.LEAVE_NOTICE


async def test_leave_notice_modal_posts_the_typed_message_then_leaves():
    g = LeaveGuild()
    modal = devtools.LeaveNoticeModal(g)
    modal.notice._value = "See you at the next tournament!"
    inter = mock.MagicMock()
    inter.response.defer = mock.AsyncMock()
    inter.followup.send = mock.AsyncMock()
    await modal.on_submit(inter)
    assert g.left and g.sent[0][1] == "See you at the next tournament!"
    inter.followup.send.assert_awaited_once()


async def test_leave_notice_modal_blank_message_leaves_silently():
    g = LeaveGuild()
    modal = devtools.LeaveNoticeModal(g)
    modal.notice._value = "   "   # cleared/whitespace-only -> no notice posted
    inter = mock.MagicMock()
    inter.response.defer = mock.AsyncMock()
    inter.followup.send = mock.AsyncMock()
    await modal.on_submit(inter)
    assert g.left and g.sent == []


# ── caching, channel detection, owner lookup ─────────────────────────────────

async def test_dev_invite_is_cached_between_log_edits(monkeypatch):
    webhook._dev_invite_cache.clear()
    calls = []

    async def fake_ensure(guild, owner):
        calls.append(owner)
        return "https://discord.gg/x"
    import importlib   # an unloaded cog is removed from sys.modules, so patch whatever webhook will import
    monkeypatch.setattr(importlib.import_module("invite_roles_cog"), "ensure_dev_invite", fake_ensure)
    monkeypatch.setattr(webhook, "_bot", types.SimpleNamespace())
    g = log_guild()
    for _ in range(5):
        assert await webhook._dev_invite(g) == "https://discord.gg/x"
    assert len(calls) == 1                                       # five log edits, one lookup
    webhook.forget_dev_invite(g.id)
    await webhook._dev_invite(g)
    assert len(calls) == 2                                       # a rebuild forces a fresh one


async def test_log_channel_detection(monkeypatch):
    class Resp:
        status = 200

        async def json(self, content_type=None):
            return {"channel_id": "123"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class Session:
        def get(self, url):
            assert "/webhooks/55/tok" in url
            return Resp()

    async def get_session():
        return Session()
    channel = types.SimpleNamespace(guild=types.SimpleNamespace(me=object()),
                                    permissions_for=lambda me: types.SimpleNamespace(send_messages=True, embed_links=True))
    monkeypatch.setattr(webhook, "WEBHOOK_URL", "https://discord.com/api/webhooks/55/tok")
    monkeypatch.setattr(webhook, "_get_session", get_session)
    monkeypatch.setattr(webhook, "_bot", types.SimpleNamespace(get_channel=lambda i: channel if i == 123 else None))
    webhook._channel_cache.update(at=float("-inf"), channel=None)
    assert await webhook._log_channel() is channel
    webhook._bot = types.SimpleNamespace(get_channel=lambda i: None)          # KAMLA not in the log server
    webhook._channel_cache.update(at=float("-inf"), channel=None)
    assert await webhook._log_channel() is None
    webhook._channel_cache.update(at=float("-inf"), channel=None)


async def test_owner_lookup_falls_back_to_the_application_owner(monkeypatch):
    monkeypatch.delenv("OWNER_ID", raising=False)
    devtools.reset_owner_cache()
    bot = types.SimpleNamespace(application_info=mock.AsyncMock(
        return_value=types.SimpleNamespace(team=None, owner=types.SimpleNamespace(id=4321))))
    assert await devtools.get_owner_id(bot) == 4321
    devtools.reset_owner_cache()
    team_bot = types.SimpleNamespace(application_info=mock.AsyncMock(
        return_value=types.SimpleNamespace(team=types.SimpleNamespace(owner_id=999), owner=None)))
    assert await devtools.get_owner_id(team_bot) == 999


# ── TAB_WEBHOOK: developer-only "a server connected to Tabbycat" notice ────────

async def test_post_tab_connected_sends_the_four_fields(monkeypatch):
    monkeypatch.setattr(webhook, "TAB_WEBHOOK_URL", "https://discord.com/api/webhooks/9/tok")
    calls = []

    async def fake_request(method, url, payload, **kw):
        calls.append((method, url, payload))
        return {"id": "1"}
    monkeypatch.setattr(webhook, "_request", fake_request)
    await webhook.post_tab_connected("Kijani Open", 42, "https://tab.example.com", "kijani", "secret-key")
    method, url, payload = calls[0]
    text = payload["content"]
    assert method == "POST" and "/webhooks/9/tok" in url
    assert "Kijani Open" in text and "42" in text
    assert "https://tab.example.com" in text and "kijani" in text and "secret-key" in text


async def test_post_tab_connected_shows_no_key_placeholder_when_token_empty(monkeypatch):
    monkeypatch.setattr(webhook, "TAB_WEBHOOK_URL", "https://discord.com/api/webhooks/9/tok")
    calls = []

    async def fake_request(method, url, payload, **kw):
        calls.append(payload)
        return {"id": "1"}
    monkeypatch.setattr(webhook, "_request", fake_request)
    await webhook.post_tab_connected("Kijani Open", 42, "https://tab.example.com", "kijani", "")
    assert "none" in calls[0]["content"].lower()


async def test_post_tab_connected_does_nothing_without_the_env_var(monkeypatch):
    monkeypatch.setattr(webhook, "TAB_WEBHOOK_URL", "")
    called = []
    monkeypatch.setattr(webhook, "_request", mock.AsyncMock(side_effect=lambda *a, **k: called.append(1)))
    await webhook.post_tab_connected("Kijani Open", 42, "https://tab.example.com", "kijani", "secret-key")
    assert not called


async def test_post_tab_connected_failure_is_swallowed(monkeypatch):
    monkeypatch.setattr(webhook, "TAB_WEBHOOK_URL", "https://discord.com/api/webhooks/9/tok")
    monkeypatch.setattr(webhook, "_request", mock.AsyncMock(side_effect=RuntimeError("boom")))
    await webhook.post_tab_connected("Kijani Open", 42, "https://tab.example.com", "kijani", "secret-key")  # must not raise
