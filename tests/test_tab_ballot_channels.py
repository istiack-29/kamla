import types

import discord
import pytest

import tab_ballot_channels as tbc
from tests.fakes import FakeGuild, FakeRole


class FakeMember:
    """A minimal hashable stand-in for discord.Member — SimpleNamespace defines __eq__ and so isn't hashable,
    but Member objects are routinely used as overwrite-dict keys in this module."""
    def __init__(self, uid):
        self.id = uid
        self.mention = f"<@{uid}>"


def guild_with_member(member_id):
    g = FakeGuild()
    member = FakeMember(member_id)
    g._members = {member_id: member}
    g.get_member = lambda uid: g._members.get(uid)
    return g, member


def debate(venue="Room 1", chair_id=1, debate_id=100):
    return types.SimpleNamespace(venue=venue, chair_id=chair_id, id=debate_id, teams=[])


async def linked_to(discord_id):
    async def _lookup(chair_id):
        return discord_id
    return _lookup


def test_venue_channel_name_is_slugified_and_stable():
    assert tbc.venue_channel_name("Room 1") == "🗳️︱ballot-room-1"
    assert tbc.venue_channel_name("Auditorium A/B") == "🗳️︱ballot-auditorium-a-b"
    assert tbc.venue_channel_name("") == "🗳️︱ballot-room"


async def test_get_or_create_category_is_idempotent():
    g = FakeGuild()
    cat1 = await tbc.get_or_create_category(g)
    cat2 = await tbc.get_or_create_category(g)
    assert cat1 is cat2
    assert len([c for c in g.channels if c.kind == "category"]) == 1


async def test_sync_chair_access_grants_only_staff_and_the_current_chair():
    g, chair = guild_with_member(55)
    g.roles.append(FakeRole("ORG", position=5))
    cat = await tbc.get_or_create_category(g)
    ch = await tbc.get_or_create_channel(g, cat, "Room 1")
    await tbc.sync_chair_access(g, ch, chair)
    assert ch.overwrites[chair].pair()[0].view_channel is True
    org_role = next(r for r in g.roles if r.name == "ORG")
    assert ch.overwrites[org_role].pair()[0].view_channel is True
    assert ch.overwrites[g.default_role].pair()[0].view_channel is False


async def test_sync_chair_access_drops_the_previous_rounds_chair():
    g = FakeGuild()
    old_chair = FakeMember(1)
    new_chair = FakeMember(2)
    cat = await tbc.get_or_create_category(g)
    ch = await tbc.get_or_create_channel(g, cat, "Room 1")
    await tbc.sync_chair_access(g, ch, old_chair)
    assert old_chair in ch.overwrites
    await tbc.sync_chair_access(g, ch, new_chair)
    assert old_chair not in ch.overwrites
    assert new_chair in ch.overwrites


async def test_sync_chair_access_with_no_linked_chair_leaves_only_staff():
    g = FakeGuild()
    g.roles.append(FakeRole("TABBY", position=5))
    cat = await tbc.get_or_create_category(g)
    ch = await tbc.get_or_create_channel(g, cat, "Room 1")
    await tbc.sync_chair_access(g, ch, None)
    members_with_access = [t for t in ch.overwrites if not isinstance(t, FakeRole)]
    assert members_with_access == []


async def test_sync_round_creates_one_channel_per_venue_and_posts_the_button():
    g, chair = guild_with_member(55)
    debates = [debate("Room 1", chair_id=1, debate_id=100), debate("Room 2", chair_id=2, debate_id=101)]
    lookup = await linked_to(55)
    await tbc.sync_round(g, debates, lookup)
    cat = next(c for c in g.channels if c.kind == "category")
    room1 = next(c for c in cat.text_channels if "room-1" in c.name)
    room2 = next(c for c in cat.text_channels if "room-2" in c.name)
    assert len(room1.messages) == 1 and isinstance(room1.messages[0].view, tbc.SubmitBallotView)
    assert len(room2.messages) == 1
    assert room1.topic == "100" and room2.topic == "101"


async def test_sync_round_is_idempotent_within_the_same_round():
    g, chair = guild_with_member(55)
    debates = [debate("Room 1", chair_id=1, debate_id=100)]
    lookup = await linked_to(55)
    await tbc.sync_round(g, debates, lookup)
    await tbc.sync_round(g, debates, lookup)                 # same round polled again
    cat = next(c for c in g.channels if c.kind == "category")
    room1 = next(c for c in cat.text_channels if "room-1" in c.name)
    assert len(room1.messages) == 1                           # button not reposted


async def test_sync_round_reposts_when_the_room_gets_a_new_debate_next_round():
    g, chair = guild_with_member(55)
    lookup = await linked_to(55)
    await tbc.sync_round(g, [debate("Room 1", chair_id=1, debate_id=100)], lookup)
    await tbc.sync_round(g, [debate("Room 1", chair_id=1, debate_id=200)], lookup)  # round 2, same room
    cat = next(c for c in g.channels if c.kind == "category")
    room1 = next(c for c in cat.text_channels if "room-1" in c.name)
    assert len(room1.messages) == 2
    assert room1.topic == "200"


async def test_sync_round_skips_a_debate_with_no_venue():
    g = FakeGuild()
    await tbc.sync_round(g, [debate(venue="", chair_id=1, debate_id=100)], await linked_to(55))
    # no venue means nothing should have been created at all
    assert g.channels == []


async def test_sync_round_one_bad_room_does_not_stop_the_rest():
    g, chair = guild_with_member(55)
    debates = [debate("Room 1", chair_id=1, debate_id=100), debate("Room 2", chair_id=2, debate_id=101)]

    async def failing_lookup(chair_id):
        if chair_id == 1:
            raise RuntimeError("boom")
        return 55
    await tbc.sync_round(g, debates, failing_lookup)
    cat = next(c for c in g.channels if c.kind == "category")
    assert any("room-2" in c.name for c in cat.text_channels)   # room 2 still got synced


# ── SubmitBallotView button ──────────────────────────────────────────────────

class _FakeInteraction:
    def __init__(self, user, guild):
        self.user = user
        self.guild = guild
        self.response = types.SimpleNamespace(
            send_message=_AsyncRecorder(), send_modal=_AsyncRecorder())


class _AsyncRecorder:
    def __init__(self):
        self.calls = []

    async def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))


async def test_submit_button_without_a_link_tells_them_to_link_first(monkeypatch):
    import tabbycat_links

    async def no_client(guild, uid):
        return None
    monkeypatch.setattr(tabbycat_links, "client_for", no_client)
    g, m = guild_with_member(55)
    i = _FakeInteraction(m, g)
    view = tbc.SubmitBallotView()
    await view.submit_btn.callback(i)
    msg = i.response.send_message.calls[0][0][0]
    assert "/t action:link" in msg


async def test_submit_button_with_no_ballots_waiting(monkeypatch):
    import tabbycat_links

    class FakeClient:
        async def my_ballots(self):
            return []
    async def give_client(guild, uid):
        return FakeClient()
    monkeypatch.setattr(tabbycat_links, "client_for", give_client)
    g, m = guild_with_member(55)
    i = _FakeInteraction(m, g)
    view = tbc.SubmitBallotView()
    await view.submit_btn.callback(i)
    msg = i.response.send_message.calls[0][0][0]
    assert "no ballot waiting" in msg


async def test_submit_button_with_a_ballot_opens_a_modal(monkeypatch):
    import tabbycat_links

    class FakeClient:
        async def my_ballots(self):
            return [{"debate": 11, "result": {"sheets": [{"teams": [
                {"side": "aff", "speeches": [{"score": 75}]},
                {"side": "neg", "speeches": [{"score": 74}]},
            ]}]}}]
    async def give_client(guild, uid):
        return FakeClient()
    monkeypatch.setattr(tabbycat_links, "client_for", give_client)
    g, m = guild_with_member(55)
    i = _FakeInteraction(m, g)
    view = tbc.SubmitBallotView()
    await view.submit_btn.callback(i)
    assert len(i.response.send_modal.calls) == 1
    modal = i.response.send_modal.calls[0][0][0]
    assert isinstance(modal, tbc._ChunkModal)
    assert len(modal.inputs) == 3                             # debate id + 2 scores — all under the 5-field cap
    tbc._sessions.pop(m.id, None)                              # cleanup: this session never completes in the test
