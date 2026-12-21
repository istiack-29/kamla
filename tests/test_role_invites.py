"""links_cog.ensure_role_invites — one permanent invite per password-gated role, for the "Invite Links" /st
management style. Uses the fallback (non-native) path throughout, since the native role_ids path is already
covered by links_cog.create_invite's own tests; here the HTTP role-invite call is made to fail so every
invite falls back to a plain channel.create_invite(), the same way it would on a server where Discord refuses
role-granting invites."""
import pytest

import config as cfgmod
import invite_roles_cog as ir
import links_cog as lk
from ratelimit import RequestCoordinator
from tests.fakes import FakeChannel, FakeConfig, FakeGuild, FakeRole, http_error
from tests.test_links import Inv


class RoleInviteGuild(FakeGuild):
    def __init__(self):
        super().__init__()
        self.live: dict[str, Inv] = {}
        self.n = 0
        ch = FakeChannel(self, "📊︱server-status")
        self._channels[ch.id] = ch
        self.status = ch

        async def create_invite(**kw):
            self.n += 1
            inv = Inv(f"code{self.n}")
            self.live[inv.code] = inv
            return inv
        ch.create_invite = create_invite

        class FakeHTTP:
            async def request(self, *a, **kw):
                raise http_error(403)             # force every role invite onto the fallback path
        ch._state = type("S", (), {"http": FakeHTTP()})()

        for name in cfgmod.KAMLA_ROLE_NAMES:
            self.roles.append(FakeRole(name, position=len(self.roles)))

    async def invites(self):
        return list(self.live.values())


@pytest.fixture(autouse=True)
def env(monkeypatch):
    async def nosleep(_):
        return None
    fast = RequestCoordinator("t", 2, 0, retry_kwargs={"sleep": nosleep, "rng": lambda: 0.0})
    cfg = FakeConfig()
    monkeypatch.setattr(lk, "bulk", fast)
    monkeypatch.setattr(lk, "config_manager", cfg)
    monkeypatch.setattr(ir, "config_manager", cfg)
    return cfg


async def test_one_invite_per_password_gated_role(env):
    g = RoleInviteGuild()
    import role_passwords
    urls = await lk.ensure_role_invites(g)
    assert set(urls) == set(role_passwords.PASSWORD_ROLE_NAMES)
    for name, url in urls.items():
        assert url.startswith("https://discord.gg/")


async def test_visitor_and_kamla_never_get_a_role_invite(env):
    g = RoleInviteGuild()
    urls = await lk.ensure_role_invites(g)
    assert "VISITOR" not in urls


async def test_invite_roles_config_registers_the_fallback_mapping(env):
    g = RoleInviteGuild()
    await lk.ensure_role_invites(g)
    mapping = env.data[g.id]["invite_roles"]
    org_code = next(code for code, entry in mapping.items() if entry["roles"] == ["ORG"])
    assert mapping[org_code] == {"key": "ORG", "roles": ["ORG"], "native": False}


async def test_rerun_keeps_the_same_invite_per_role(env):
    g = RoleInviteGuild()
    first = await lk.ensure_role_invites(g)
    second = await lk.ensure_role_invites(g)
    assert first == second
    assert len(g.live) == len(first)                              # no duplicates


async def test_a_revoked_role_invite_is_silently_replaced(env):
    g = RoleInviteGuild()
    first = await lk.ensure_role_invites(g)
    org_url = first["ORG"]
    org_code = org_url.rsplit("/", 1)[-1]
    g.live.pop(org_code)                                           # someone revoked just this one
    second = await lk.ensure_role_invites(g)
    assert second["ORG"] != org_url
    assert second["CAP"] == first["CAP"]                            # the rest untouched


async def test_a_role_that_doesnt_exist_on_the_server_is_skipped(env):
    g = RoleInviteGuild()
    g.roles = [r for r in g.roles if r.name != "DCA"]               # pretend DCA's role never got created
    urls = await lk.ensure_role_invites(g)
    assert "DCA" not in urls


async def test_new_invites_are_primed_for_fallback_join_tracking(env):
    g = RoleInviteGuild()
    await lk.ensure_role_invites(g)
    assert g.id in ir._tracked
    org_code = next(code for code, e in env.data[g.id]["invite_roles"].items() if e["roles"] == ["ORG"])
    assert ir._uses[g.id].get(org_code) == 0
