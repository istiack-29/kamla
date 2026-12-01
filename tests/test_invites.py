"""Fallback tracking of role links that Discord would not create with a role (invite_roles_cog).

Independent of how an invite_roles config entry gets created (that used to be the retired 🔗︱links channel;
now it is only devaccess.py's single admin-access invite when Discord refuses the native role grant) — this
file drives invite_roles_cog directly against hand-built config entries, the way it is actually used today."""
import asyncio
import types

import pytest

import config as cfgmod
import invite_roles_cog as ir
import links_cog as lk
from ratelimit import RequestCoordinator
from tests.fakes import FakeConfig, FakeGuild, FakeRole, http_error
from tests.test_links import Inv


class TrackGuild(FakeGuild):
    def __init__(self):
        super().__init__()
        self.live: dict[str, Inv] = {}
        self.n = 0
        self.self_role = FakeRole("KAMLA", position=50, managed=True)     # the bot's OWN role
        self.me.roles = [self.self_role]
        self.roles.append(self.self_role)
        for name in cfgmod.KAMLA_ROLE_NAMES:
            self.roles.append(FakeRole(name, position=len(self.roles)))

    def _new(self, uses=0):
        self.n += 1
        inv = Inv(f"code{self.n}", uses)
        self.live[inv.code] = inv
        return inv

    async def invites(self):
        return list(self.live.values())


KEY_TO_ROLE = {"org": "ORG", "captain": "CAP", "tabby": "TABBY", "equity": "EQUITY",
              "invited": "INVITED ADJUDICATOR", "independent": "INDEPENDENT ADJUDICATOR",
              "debater": "DEBATER", "visitor": "VISITOR"}


async def setup_guild():
    """A fresh guild with one non-native (fallback-tracked) invite per tournament role, plus one plain invite
    ('kamla') that grants no role at all — mirroring devaccess.py's admin-access invite when Discord refuses
    the native role grant, and the roleless KAMLA/visitor invites from links_cog.py, respectively."""
    g = TrackGuild()
    rows = {}
    invite_roles = {}
    for key, role_name in KEY_TO_ROLE.items():
        role = next(r for r in g.roles if r.name == role_name)
        inv = g._new()
        rows[key] = {"code": inv.code, "role": role}
        invite_roles[inv.code] = {"key": key, "roles": [role_name], "role_id": role.id, "native": False}
    kamla_inv = g._new()                                                   # roleless: never registered for tracking
    rows["kamla"] = {"code": kamla_inv.code}
    ir.config_manager.data[g.id] = {"invite_roles": invite_roles}
    await ir._snapshot(g)                                                 # arm tracking, as devaccess.py does
    ir._tracked.add(g.id)
    return g, rows


@pytest.fixture(autouse=True)
def env(monkeypatch):
    async def nosleep(_):
        return None
    fast = RequestCoordinator("t", 2, 0, retry_kwargs={"sleep": nosleep, "rng": lambda: 0.0})
    cfg = FakeConfig()
    import config as cfgmod2
    monkeypatch.setattr(cfgmod2, "notify", fast)
    for mod in (ir, lk):
        monkeypatch.setattr(mod, "bulk", fast)
        monkeypatch.setattr(mod, "config_manager", cfg)
    monkeypatch.setattr(ir, "BATCH_DELAY", 0.02)

    async def refuse(channel, payload, reason):                       # force the plain-invite fallback
        raise http_error(400, code=50035)
    monkeypatch.setattr(lk, "_http_create_invite", refuse)
    ir._uses.clear(); ir._tracked.clear()


def member(guild, uid=1, bot=False):
    m = types.SimpleNamespace(id=uid, guild=guild, bot=bot, granted=[], roles=[])

    async def add_roles(*roles, reason=None):
        m.granted += [r.name for r in roles]
        m.roles += list(roles)

    async def remove_roles(*roles, reason=None):
        m.roles = [r for r in m.roles if r not in roles]
    m.add_roles, m.remove_roles = add_roles, remove_roles
    return m


async def joined_via(cog, g, code, who):
    g.live[code].uses += 1
    for m in who:
        await cog.on_member_join(m)
    await asyncio.sleep(0.07)


async def test_member_joining_via_each_fallback_link_gets_that_role():
    g, rows = await setup_guild()
    cog = ir.InviteRolesCog(bot=None)
    keys = ["org", "captain", "tabby", "equity", "invited", "independent", "debater", "visitor"]
    people = [member(g, i) for i in range(1, len(keys) + 1)]
    for key, who in zip(keys, people):
        await joined_via(cog, g, rows[key]["code"], [who])
    expected = [["ORG"], ["CAP"], ["TABBY"], ["EQUITY"], ["INVITED ADJUDICATOR"], ["INDEPENDENT ADJUDICATOR"],
                ["DEBATER"], ["VISITOR"]]
    assert [p.granted for p in people] == expected
    assert all(len(p.roles) == 1 for p in people)                    # never more than one role


async def test_an_untracked_roleless_invite_never_grants_the_bots_own_role():
    g, rows = await setup_guild()
    cog = ir.InviteRolesCog(bot=None)
    dev = member(g, 77)
    await joined_via(cog, g, rows["kamla"]["code"], [dev])
    assert dev.granted == [] and dev.roles == []                     # not even registered for tracking


async def test_invite_never_stacks_roles_on_someone_who_already_has_one():
    g, rows = await setup_guild()
    cog = ir.InviteRolesCog(bot=None)
    rejoiner = member(g, 1)
    rejoiner.roles = [r for r in g.roles if r.name == "VISITOR"]
    await joined_via(cog, g, rows["org"]["code"], [rejoiner])
    assert [r.name for r in rejoiner.roles] == ["ORG"]


async def test_burst_of_joins_on_one_link_costs_one_lookup():
    g, rows = await setup_guild()
    cog = ir.InviteRolesCog(bot=None)
    ms = [member(g, i) for i in range(10, 20)]
    g.live[rows["visitor"]["code"]].uses += 10
    counter = {"n": 0}
    orig = g.invites

    async def counting():
        counter["n"] += 1
        return await orig()
    g.invites = counting
    for m in ms:
        await cog.on_member_join(m)
    await asyncio.sleep(0.07)
    assert counter["n"] == 1 and all(m.granted == ["VISITOR"] for m in ms)


async def test_ambiguous_joins_never_grant_roles():
    g, rows = await setup_guild()
    cog = ir.InviteRolesCog(bot=None)
    a, b = member(g, 1), member(g, 2)
    g.live[rows["visitor"]["code"]].uses += 1
    g.live[rows["org"]["code"]].uses += 1                            # two invites changed, one an organiser link
    await cog.on_member_join(a); await cog.on_member_join(b)
    await asyncio.sleep(0.07)
    assert a.granted == [] and b.granted == []
    c = member(g, 3)
    g.live[rows["org"]["code"]].uses += 2                            # more uses than joins we saw
    await cog.on_member_join(c)
    await asyncio.sleep(0.07)
    assert c.granted == []


async def test_native_links_need_no_tracking_and_never_double_assign():
    """A native (role-granting) invite is never put in invite_roles at all — Discord itself hands out the
    role, so there is nothing for invite_roles_cog to do when someone joins through it."""
    g = TrackGuild()
    native_code = g._new().code                                       # no invite_roles entry for this code
    ir.config_manager.data[g.id] = {"invite_roles": {}}
    cog = ir.InviteRolesCog(bot=None)
    m = member(g, 5)
    await joined_via(cog, g, native_code, [m])
    assert m.granted == []                                            # Discord grants native roles itself


async def test_normal_invite_and_untracked_guild_do_nothing():
    g, rows = await setup_guild()
    g.live["plain"] = Inv("plain")
    ir._uses[g.id]["plain"] = 0
    cog = ir.InviteRolesCog(bot=None)
    m = member(g, 1)
    await joined_via(cog, g, "plain", [m])
    assert m.granted == []
    other = TrackGuild()
    await cog.on_member_join(member(other, 5))
    await asyncio.sleep(0.07)
    assert other.id not in ir._tracked


async def test_priming_only_touches_guilds_with_fallback_links():
    g1, g2 = TrackGuild(), TrackGuild()
    ir.config_manager.data[g1.id] = {"invite_roles": {"x": {"key": "visitor", "roles": ["VISITOR"]}}}
    counter = {"n": 0}
    for g in (g1, g2):
        orig = g.invites

        async def counting(orig=orig, g=g):
            counter[g.id] = counter.get(g.id, 0) + 1
            return await orig()
        g.invites = counting
    cog = ir.InviteRolesCog(bot=types.SimpleNamespace(guilds=[g1, g2]))
    await cog.on_ready(); await cog.on_ready()                       # reconnect must not re-prime
    await cog._prime_task
    assert counter.get(g1.id) == 1 and counter.get(g2.id) is None and g1.id in ir._tracked
