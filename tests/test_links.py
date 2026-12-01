"""links_cog.py: the two permanent, roleless invites (KAMLA's own + the one VISITOR link) that remain after
the 🔗︱links channel and its per-role invite links were retired in favour of role_passwords.py."""
import pytest

import config as cfgmod
import links_cog as lk
from naming import CH_STATUS
from ratelimit import RequestCoordinator
from tests.fakes import FakeChannel, FakeConfig, FakeGuild


class Inv:
    def __init__(self, code, uses=0):
        self.code, self.url = code, f"https://discord.gg/{code}"
        self.uses = uses                  # read by invite_roles_cog._snapshot's use-count tracking
        self.deleted = False


class LinkGuild(FakeGuild):
    def __init__(self):
        super().__init__()
        self.live: dict[str, Inv] = {}
        self.n = 0
        ch = FakeChannel(self, CH_STATUS)
        self._channels[ch.id] = ch
        self.status = ch

        async def create_invite(**kw):
            assert kw["max_age"] == 0 and kw["max_uses"] == 0 and kw["unique"] is True
            self.n += 1
            inv = Inv(f"code{self.n}")
            self.live[inv.code] = inv
            return inv
        ch.create_invite = create_invite

    async def invites(self):
        return list(self.live.values())


@pytest.fixture
def env(monkeypatch):
    async def nosleep(_):
        return None
    fast = RequestCoordinator("t", 2, 0, retry_kwargs={"sleep": nosleep, "rng": lambda: 0.0})
    cfg = FakeConfig()
    monkeypatch.setattr(lk, "bulk", fast)
    monkeypatch.setattr(lk, "config_manager", cfg)
    return cfg


async def test_kamla_invite_is_plain_and_grants_no_role(env):
    g = LinkGuild()
    url = await lk.ensure_kamla_invite(g)
    assert url and url.startswith("https://discord.gg/")
    assert env.data[g.id]["kamla_invite"]["url"] == url


async def test_visitor_invite_is_plain_and_grants_no_role(env):
    g = LinkGuild()
    url = await lk.ensure_visitor_invite(g)
    assert url and url.startswith("https://discord.gg/")
    assert env.data[g.id]["visitor_invite"]["url"] == url


async def test_rerun_reuses_the_same_invite_no_duplicates(env):
    g = LinkGuild()
    first = await lk.ensure_visitor_invite(g)
    again = await lk.ensure_visitor_invite(g)
    assert first == again and len(g.live) == 1


async def test_revoked_invite_is_silently_replaced(env):
    g = LinkGuild()
    first = await lk.ensure_visitor_invite(g)
    g.live.clear()                                                        # someone revoked it
    again = await lk.ensure_visitor_invite(g)
    assert again != first and len(g.live) == 1


async def test_kamla_and_visitor_invites_are_independent(env):
    g = LinkGuild()
    kamla_url = await lk.ensure_kamla_invite(g)
    visitor_url = await lk.ensure_visitor_invite(g)
    assert kamla_url != visitor_url and len(g.live) == 2


async def test_no_status_channel_means_no_invite(env):
    g = FakeGuild()                                                       # no server-status channel at all
    assert await lk.ensure_kamla_invite(g) == ""
    assert await lk.ensure_visitor_invite(g) == ""


def test_no_code_path_sends_a_direct_message():
    """KAMLA must never DM anyone: scan every module for the ways discord.py sends one."""
    import pathlib, re
    root = pathlib.Path(__file__).resolve().parent.parent
    pattern = re.compile(r"create_dm\(|dm_channel|(?:user|member|author|owner|installer|creator|m|u)\.send\(|"
                         r"interaction\.user\.send\(")
    offenders = []
    for path in root.glob("*.py"):
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.search(line) and not line.lstrip().startswith("#"):
                offenders.append(f"{path.name}:{n}: {line.strip()}")
    assert offenders == []
