"""members_cog.py — join-log ordinal (no account age) and role-grant announcements."""
import types

import pytest

import members_cog
import naming
from tests.fakes import FakeChannel, FakeConfig, FakeGuild, FakeRole


class Logs(FakeGuild):
    def __init__(self):
        super().__init__()
        self.me.top_role = FakeRole("KAMLA", position=90, managed=True)
        self.roles.append(self.me.top_role)
        ch = FakeChannel(self, naming.CH_MEMBERS)
        self._channels[ch.id] = ch
        self.log = ch


@pytest.fixture(autouse=True)
def env(monkeypatch):
    cfg = FakeConfig()
    import guards
    monkeypatch.setattr(guards, "config_manager", cfg)
    import config as config_module
    monkeypatch.setattr(config_module, "config_manager", cfg)

    async def nosleep_rl(_):
        return None
    from ratelimit import RequestCoordinator
    fast = RequestCoordinator("t", 2, 0, retry_kwargs={"sleep": nosleep_rl, "rng": lambda: 0.0})
    monkeypatch.setattr(members_cog, "notify", fast)
    return cfg


def member(guild, roles=(), uid=5, bot=False):
    m = types.SimpleNamespace(id=uid, guild=guild, bot=bot, roles=list(roles), mention=f"<@{uid}>",
                              display_avatar=types.SimpleNamespace(url="u"))
    m.__str__ = lambda self=m: f"user{uid}"
    return m


def titles(g):
    return [msg.embed.title for msg in g.log.messages]


def descriptions(g):
    return [msg.embed.description for msg in g.log.messages]


# ── join log: member-number ordinal, never account age ──────────────────────

async def test_join_shows_member_ordinal_not_account_age(env):
    g = Logs()
    g.member_count = 42
    m = member(g)
    await members_cog.MembersCog(bot=None).on_member_join(m)
    assert titles(g) == ["📥 Member joined"]
    desc = descriptions(g)[0]
    assert "42nd" in desc and "member of this server" in desc
    assert "age" not in desc.lower()


@pytest.mark.parametrize("count,ordinal", [(1, "1st"), (2, "2nd"), (3, "3rd"), (4, "4th"),
                                           (11, "11th"), (12, "12th"), (13, "13th"), (21, "21st"), (101, "101st")])
async def test_ordinal_suffixes(env, count, ordinal):
    g = Logs()
    g.member_count = count
    m = member(g)
    await members_cog.MembersCog(bot=None).on_member_join(m)
    assert ordinal in descriptions(g)[0]


async def test_bot_join_gets_no_member_ordinal(env):
    g = Logs()
    g.member_count = 7
    m = member(g, bot=True)
    await members_cog.MembersCog(bot=None).on_member_join(m)
    assert titles(g) == ["🤖 Bot added"]
    assert "\n" not in descriptions(g)[0]           # no extra line at all for bots


# ── role grants ───────────────────────────────────────────────────────────────

async def test_role_grant_is_logged():
    g = Logs()
    role = FakeRole("DEBATER", position=5)
    before = member(g, roles=[])
    after = member(g, roles=[role])
    await members_cog.MembersCog(bot=None).on_member_update(before, after)
    assert titles(g) == ["🏷️ Role granted"]
    assert "DEBATER" in descriptions(g)[0]


async def test_no_role_change_is_a_no_op():
    g = Logs()
    role = FakeRole("DEBATER", position=5)
    before = member(g, roles=[role])
    after = member(g, roles=[role])
    await members_cog.MembersCog(bot=None).on_member_update(before, after)
    assert titles(g) == []


async def test_losing_a_role_is_not_announced():
    g = Logs()
    role = FakeRole("DEBATER", position=5)
    before = member(g, roles=[role])
    after = member(g, roles=[])
    await members_cog.MembersCog(bot=None).on_member_update(before, after)
    assert titles(g) == []


async def test_visitor_grant_is_not_logged_separately_from_the_join_line():
    g = Logs()
    role = FakeRole("VISITOR", position=2)
    before = member(g, roles=[])
    after = member(g, roles=[role])
    await members_cog.MembersCog(bot=None).on_member_update(before, after)
    assert titles(g) == []


async def test_kamlas_own_managed_role_is_never_logged():
    g = Logs()
    role = FakeRole("KAMLA", position=90, managed=True)
    before = member(g, roles=[])
    after = member(g, roles=[role])
    await members_cog.MembersCog(bot=None).on_member_update(before, after)
    assert titles(g) == []


async def test_bot_role_changes_are_ignored():
    g = Logs()
    role = FakeRole("DEBATER", position=5)
    before = member(g, roles=[], bot=True)
    after = member(g, roles=[role], bot=True)
    await members_cog.MembersCog(bot=None).on_member_update(before, after)
    assert titles(g) == []
