import pytest

import tabbycat_links as links
from tabbycat_client import ParticipantIdentity
from tests.fakes import FakeConfig, FakeGuild


@pytest.fixture(autouse=True)
def env(monkeypatch):
    cfg = FakeConfig()
    monkeypatch.setattr(links, "config_manager", cfg)
    return cfg


SPEAKER = ParticipantIdentity(kind="speaker", participant_id=3, name="Asha Rahman",
                              team_name="Alpha", team_emoji="🦁", url_key="spkkey")
ADJ = ParticipantIdentity(kind="adjudicator", participant_id=7, name="Dr Chair", url_key="adjkey")


async def test_no_connection_means_no_client(env):
    g = FakeGuild()
    assert await links.get_tab_connection(g) is None
    assert await links.client_for(g, 1) is None


async def test_set_and_get_link(env):
    g = FakeGuild()
    await links.set_link(g, 42, "spkkey", "", SPEAKER)
    link = await links.get_link(g, 42)
    assert link == {"url_key": "spkkey", "passcode": "", "kind": "speaker", "participant_id": 3,
                    "name": "Asha Rahman", "team_name": "Alpha", "team_emoji": "🦁"}
    assert await links.get_link(g, 999) is None


async def test_remove_link(env):
    g = FakeGuild()
    await links.set_link(g, 42, "spkkey", "", SPEAKER)
    assert await links.remove_link(g, 42) is True
    assert await links.get_link(g, 42) is None
    assert await links.remove_link(g, 42) is False               # already gone


async def test_links_are_independent_per_member(env):
    g = FakeGuild()
    await links.set_link(g, 1, "spkkey", "", SPEAKER)
    await links.set_link(g, 2, "adjkey", "", ADJ)
    assert (await links.get_link(g, 1))["kind"] == "speaker"
    assert (await links.get_link(g, 2))["kind"] == "adjudicator"
    await links.remove_link(g, 1)
    assert await links.get_link(g, 1) is None
    assert (await links.get_link(g, 2))["kind"] == "adjudicator"  # untouched


async def test_linked_discord_id_for_reverse_lookup(env):
    g = FakeGuild()
    await links.set_link(g, 55, "adjkey", "", ADJ)
    assert await links.linked_discord_id_for(g, 7, "adjudicator") == 55
    assert await links.linked_discord_id_for(g, 7, "speaker") is None       # kind must match too
    assert await links.linked_discord_id_for(g, 999, "adjudicator") is None


async def test_client_for_needs_both_a_connection_and_a_link(env):
    g = FakeGuild()
    await links.set_link(g, 42, "spkkey", "pass1", SPEAKER)
    assert await links.client_for(g, 42) is None                  # no guild Tabbycat connection yet
    await env.update_config(g, tabbycat={"url": "https://tab.example.com", "slug": "kijani", "token": "admintok"})
    client = await links.client_for(g, 42)
    assert client is not None
    assert client.base == "https://tab.example.com" and client.slug == "kijani"
    assert client.url_key == "spkkey" and client._passcode == "pass1"
    await client.close()
    assert await links.client_for(g, 999) is None                 # connection exists, but this member never linked
