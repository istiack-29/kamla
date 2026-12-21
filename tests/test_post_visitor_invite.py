import pytest

import installer as inst
import role_passwords
from naming import CH_STATUS
from ratelimit import RequestCoordinator
from tests.fakes import FakeChannel, FakeConfig, FakeGuild


@pytest.fixture(autouse=True)
def env(monkeypatch):
    async def nosleep(_):
        return None
    fast = RequestCoordinator("t", 2, 0, retry_kwargs={"sleep": nosleep, "rng": lambda: 0.0})
    cfg = FakeConfig()
    monkeypatch.setattr(inst, "bulk", fast)
    monkeypatch.setattr(inst, "config_manager", cfg)
    monkeypatch.setattr(role_passwords, "config_manager", cfg)
    return cfg


def status_guild():
    g = FakeGuild()
    ch = FakeChannel(g, CH_STATUS)
    g._channels[ch.id] = ch
    return g, ch


async def test_default_style_shows_passwords_only(env):
    g, ch = status_guild()
    await role_passwords.ensure_passwords(g)
    await inst.post_visitor_invite(g, "https://discord.gg/visit")
    text = ch.messages[-1].kw.get("content") or ch.messages[-1].content
    assert "Role passwords" in text
    assert "Role invite links" not in text and "Tabbycat integration" not in text


async def test_invite_links_style_lists_the_role_invite_urls(env):
    g, ch = status_guild()
    await role_passwords.ensure_passwords(g)
    urls = {"ORG": "https://discord.gg/orgcode", "CAP": "https://discord.gg/capcode"}
    await inst.post_visitor_invite(g, "https://discord.gg/visit", management_style="invite_links",
                                   role_invite_urls=urls)
    text = ch.messages[-1].kw.get("content") or ch.messages[-1].content
    assert "Role invite links" in text
    assert "https://discord.gg/orgcode" in text and "https://discord.gg/capcode" in text
    assert "Tabbycat integration" not in text


async def test_invite_links_style_with_no_urls_omits_the_block(env):
    g, ch = status_guild()
    await inst.post_visitor_invite(g, "https://discord.gg/visit", management_style="invite_links",
                                   role_invite_urls={})
    text = ch.messages[-1].kw.get("content") or ch.messages[-1].content
    assert "Role invite links" not in text


async def test_tabbycat_style_shows_passwords_plus_the_link_reminder(env):
    g, ch = status_guild()
    await role_passwords.ensure_passwords(g)
    await inst.post_visitor_invite(g, "https://discord.gg/visit", management_style="tabbycat")
    text = ch.messages[-1].kw.get("content") or ch.messages[-1].content
    assert "Role passwords" in text
    assert "Tabbycat integration is on" in text and "/t action:link" in text


async def test_edits_the_same_message_in_place_across_styles(env):
    g, ch = status_guild()
    await inst.post_visitor_invite(g, "https://discord.gg/visit", management_style="password")
    await inst.post_visitor_invite(g, "https://discord.gg/visit", management_style="tabbycat")
    assert len(ch.messages) == 1                                   # edited, not duplicated
