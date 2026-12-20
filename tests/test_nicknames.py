import asyncio
import types
from unittest import mock

import pytest

import nickname_cog as nc
from ratelimit import RequestCoordinator
from tests.fakes import http_error


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    async def nosleep(_):
        return None
    monkeypatch.setattr(nc, "bulk", RequestCoordinator("t", 2, 0, retry_kwargs={"sleep": nosleep}))
    monkeypatch.setattr(nc, "DEBOUNCE_SECONDS", 0.02)
    monkeypatch.setattr(nc, "STARTUP_DELAY", 0)
    monkeypatch.setattr(nc, "STARTUP_GAP", 0)


def make_guild(owner_id=1000, bot_pos=50):
    return types.SimpleNamespace(id=555, owner_id=owner_id, me=types.SimpleNamespace(top_role=types.SimpleNamespace(position=bot_pos)),
                                 members=[], get_member=lambda i: None)


def make_member(guild, uid, roles=(), nick=None, name="alice", global_name=None, pos=1, bot=False):
    m = types.SimpleNamespace(
        id=uid, guild=guild, bot=bot, nick=nick, name=name, global_name=global_name, display_name=name,
        roles=[types.SimpleNamespace(name=r) for r in roles],
        top_role=types.SimpleNamespace(position=pos),
    )
    m.edits = []

    async def edit(nick=None, reason=None):
        m.edits.append(nick)
        m.nick = nick
    m.edit = edit
    guild.members.append(m)
    return m


@pytest.mark.parametrize("role,tag", [
    ("ORG", "[O]"), ("EQUITY", "[E]"), ("TABBY", "[T]"), ("CAP", "[CA]"), ("DCA", "[DCA]"),
    ("INVITED ADJUDICATOR", "[J]"), ("INDEPENDENT OR TRAINEE ADJUDICATOR", "[IA&T]"),
    ("VISITOR", "[V]"), ("DEBATER", "[D]"),
])
def test_each_role_gets_its_tag(role, tag):
    g = make_guild()
    m = make_member(g, 1, [role, "@everyone"], global_name="Alice")
    assert nc.desired_nick(m) == f"{tag} Alice"


def test_tag_replaces_old_tag_and_keeps_custom_nickname():
    g = make_guild()
    m = make_member(g, 1, ["DEBATER"], nick="[V] Rafi")
    assert nc.desired_nick(m) == "[D] Rafi"


def test_most_senior_role_wins():
    g = make_guild()
    assert nc.desired_nick(make_member(g, 1, ["DEBATER", "ORG"], name="x")) == "[O] x"


def test_length_never_exceeds_32():
    g = make_guild()
    m = make_member(g, 1, ["INDEPENDENT OR TRAINEE ADJUDICATOR"], name="x" * 60)
    assert len(nc.desired_nick(m)) == 32 and nc.desired_nick(m).startswith("[IA&T] ")


def test_losing_all_roles_removes_the_tag():
    g = make_guild()
    assert nc.desired_nick(make_member(g, 1, [], nick="[D] Alice", name="alice", global_name="Alice")) is None
    assert nc.desired_nick(make_member(g, 2, [], nick="[D] Custom", name="alice", global_name="Alice")) == "Custom"
    assert nc.desired_nick(make_member(g, 3, [], nick="Untouched", name="a")) == "Untouched"   # not ours


async def test_sync_is_idempotent_and_skips_forbidden_members_without_requests():
    g = make_guild(owner_id=7, bot_pos=10)
    a = make_member(g, 1, ["DEBATER"], name="a")
    owner = make_member(g, 7, ["ORG"], name="o")
    boss = make_member(g, 8, ["CAP"], name="b", pos=99)       # above the bot
    robot = make_member(g, 9, ["DEBATER"], name="r", bot=True)
    assert await nc.sync_member(a) == "updated" and a.nick == "[D] a"
    assert await nc.sync_member(a) == "ok" and a.edits == ["[D] a"]       # second run: no request
    assert await nc.sync_member(owner) == "skipped" and owner.edits == []
    assert await nc.sync_member(boss) == "skipped" and boss.edits == []
    assert await nc.sync_member(robot) == "skipped" and robot.edits == []


async def test_forbidden_and_failures_are_reported_not_retried():
    g = make_guild()
    m = make_member(g, 1, ["DEBATER"], name="a")
    calls = []

    async def boom(nick=None, reason=None):
        calls.append(1)
        raise http_error(403)
    m.edit = boom
    assert await nc.sync_member(m) == "skipped" and len(calls) == 1


async def test_role_swap_causes_one_edit(monkeypatch):
    g = make_guild()
    m = make_member(g, 1, ["VISITOR"], nick="[V] a", name="a")
    g.get_member = lambda i: m
    cog = nc.NicknameCog(bot=None)
    # KAMLA removes the old role then adds the new one => two member-update events
    for roles in ([], ["DEBATER"]):
        m.roles = [types.SimpleNamespace(name=r) for r in roles]
        cog._schedule(m)
    await asyncio.sleep(0.3)
    assert m.edits == ["[D] a"]                      # the intermediate "no role" state never hit the API
    await cog.cog_unload()


async def test_command_syncs_everyone_and_reports():
    g = make_guild(owner_id=7)
    a = make_member(g, 1, ["DEBATER"], name="a")
    b = make_member(g, 2, ["ORG"], name="b")
    make_member(g, 3, ["VISITOR"], nick="[V] c", name="c")      # already correct
    owner = make_member(g, 7, ["ORG"], name="o")
    admin = types.SimpleNamespace(guild_permissions=types.SimpleNamespace(administrator=True), roles=[])
    inter = mock.MagicMock(guild=g, user=admin)
    inter.response.defer = mock.AsyncMock()
    inter.edit_original_response = mock.AsyncMock()
    cog = nc.NicknameCog(bot=None)
    await cog.nicknames.callback(cog, inter)
    msg = inter.edit_original_response.await_args.kwargs["content"]
    assert "2** updated" in msg and "1** already correct" in msg and "1** skipped" in msg
    assert (a.nick, b.nick) == ("[D] a", "[O] b") and owner.edits == []
    # non-admin is refused
    stranger = types.SimpleNamespace(guild_permissions=types.SimpleNamespace(administrator=False), roles=[])
    inter2 = mock.MagicMock(guild=g, user=stranger)
    inter2.response.send_message = mock.AsyncMock()
    await cog.nicknames.callback(cog, inter2)
    inter2.response.send_message.assert_awaited()


# ── diagnostics: every "not changed" has a reason ────────────────────────────

def test_skip_reasons():
    g = make_guild(owner_id=7, bot_pos=10)
    assert nc.skip_reason(make_member(g, 1, ["DEBATER"])) is None
    assert nc.skip_reason(make_member(g, 7, ["ORG"])) == nc.REASON_OWNER
    assert nc.skip_reason(make_member(g, 2, ["ORG"], pos=99)) == nc.REASON_HIERARCHY
    g.me.guild_permissions = types.SimpleNamespace(administrator=False, manage_nicknames=False)
    assert nc.skip_reason(make_member(g, 3, ["DEBATER"])) == nc.REASON_PERMISSION          # no doomed requests at all
    g.me.guild_permissions = types.SimpleNamespace(administrator=True, manage_nicknames=False)
    assert nc.skip_reason(make_member(g, 4, ["DEBATER"])) is None


# ── live hierarchy override (fixes a stale-cache false "role is below KAMLA") ───────────────────

def test_hierarchy_uses_fresh_role_positions_when_given():
    # Cached positions say the member outranks the bot (would normally be REASON_HIERARCHY), but a fresh
    # fetch (passed in as `hierarchy = (by_id, my_role_ids)`, keyed by role id) says the opposite — e.g. right
    # after an admin just dragged KAMLA's role to the top and the cached Role.position hadn't caught up yet.
    nc._hierarchy_cache.clear()
    g = make_guild(bot_pos=5)
    g.me.top_role.id = 9001
    m = make_member(g, 1, ["ORG"], pos=50)
    m.top_role.id = 9002
    assert nc.skip_reason(m) == nc.REASON_HIERARCHY                       # stale cache: still looks blocked
    fresh_by_id = {9001: types.SimpleNamespace(id=9001, position=999),
                  9002: types.SimpleNamespace(id=9002, position=10)}      # live truth: bot is now on top
    hierarchy = (fresh_by_id, None)
    assert nc.skip_reason(m, hierarchy) is None
    assert nc.plan(m, hierarchy) == ("edit", "[O] alice")


def test_hierarchy_uses_kamlas_own_fresh_role_set_when_given():
    # The bot's cached top_role (id 1) says it's still below the member (would be REASON_HIERARCHY), but a
    # fresh fetch_member reveals it was ALSO just granted a higher role (id 2) that the gateway cache hasn't
    # caught up with yet.
    nc._hierarchy_cache.clear()
    g = make_guild(bot_pos=1)
    g.me.top_role.id = 1
    m = make_member(g, 1, ["ORG"], pos=50)
    m.top_role.id = 50
    assert nc.skip_reason(m) == nc.REASON_HIERARCHY
    fresh_by_id = {1: types.SimpleNamespace(id=1, position=1),
                  2: types.SimpleNamespace(id=2, position=999),           # KAMLA's newly-granted top role
                  50: types.SimpleNamespace(id=50, position=50)}
    hierarchy = (fresh_by_id, {1, 2})                                    # KAMLA's freshly-fetched role ids
    assert nc.skip_reason(m, hierarchy) is None


async def test_live_hierarchy_falls_back_to_cache_on_fetch_failure():
    nc._hierarchy_cache.clear()
    g = make_guild()

    async def boom():
        raise RuntimeError("rate limited")
    g.fetch_roles = boom
    by_id, my_ids = await nc.live_hierarchy(g)
    assert by_id == {} and my_ids is None                                # nothing cached yet either: empty, not a crash

    nc._hierarchy_cache[g.id] = (0.0, {123: types.SimpleNamespace(id=123, position=5)}, {55})  # an old reading
    by_id, my_ids = await nc.live_hierarchy(g)
    assert my_ids == {55} and set(by_id) == {123}                        # falls back rather than losing it entirely


async def test_unchanged_nicknames_are_logged_with_the_reason(caplog):
    import logging
    g = make_guild(owner_id=7)
    owner = make_member(g, 7, ["ORG"], name="o")
    with caplog.at_level(logging.INFO, logger="kamla.nick"):
        assert await nc.sync_member(owner) == "skipped"
    assert any("server owner" in r.message for r in caplog.records)


async def test_command_explains_who_was_skipped_and_how_to_fix_it():
    g = make_guild(owner_id=7, bot_pos=10)
    make_member(g, 1, ["DEBATER"], name="rafi")
    make_member(g, 7, ["ORG"], name="boss")
    make_member(g, 8, ["CAP"], name="highrole", pos=99)
    g.chunked = True
    admin = types.SimpleNamespace(guild_permissions=types.SimpleNamespace(administrator=True), roles=[])
    inter = mock.MagicMock(guild=g, user=admin)
    inter.response.defer = mock.AsyncMock()
    inter.edit_original_response = mock.AsyncMock()
    cog = nc.NicknameCog(bot=None)
    await cog.nicknames.callback(cog, inter)
    msg = inter.edit_original_response.await_args.kwargs["content"]
    assert "1** updated" in msg and "2** skipped" in msg
    assert "boss" in msg and "highrole" in msg and "above all tournament roles" in msg


# ── start-up reconcile ───────────────────────────────────────────────────────

async def test_startup_reconcile_tags_members_whose_role_changed_while_offline():
    g1, g2 = make_guild(owner_id=7), make_guild(owner_id=7)
    late = make_member(g1, 1, ["DEBATER"], name="late")
    fine = make_member(g1, 2, ["VISITOR"], nick="[V] fine", name="fine")
    other = make_member(g2, 3, ["ORG"], name="other")
    owner = make_member(g1, 7, ["ORG"], name="boss")
    cog = nc.NicknameCog(bot=types.SimpleNamespace(guilds=[g1, g2]))
    await cog.on_ready()
    await cog.on_ready()                                 # reconnects must not start a second pass
    await cog._startup_task
    assert late.nick == "[D] late" and other.nick == "[O] other"
    assert fine.edits == [] and owner.edits == []        # already correct / not allowed: no requests


async def test_startup_reconcile_can_be_switched_off(monkeypatch):
    monkeypatch.setenv("KAMLA_NICKNAME_STARTUP_SYNC", "0")
    g = make_guild()
    m = make_member(g, 1, ["DEBATER"], name="x")
    cog = nc.NicknameCog(bot=types.SimpleNamespace(guilds=[g]))
    await cog.on_ready()
    assert cog._startup_task is None and m.edits == []


# ── apply_tabbycat_name (tab_participant_cog.py's /t link) ──────────────────────

async def test_apply_tabbycat_name_sets_base_then_layers_the_role_prefix():
    g = make_guild()
    m = make_member(g, 1, ["DEBATER"], name="old-name")
    outcome = await nc.apply_tabbycat_name(m, "🦁 Asha Rahman")
    assert outcome == "updated"                            # base set, then sync_member layers the [D] prefix
    assert m.nick == "[D] 🦁 Asha Rahman"


async def test_apply_tabbycat_name_with_no_role_yet_sets_just_the_base():
    g = make_guild()
    m = make_member(g, 1, [], name="old-name")              # not yet granted a tournament role
    outcome = await nc.apply_tabbycat_name(m, "🦁 Asha Rahman")
    assert outcome == "ok"
    assert m.nick == "🦁 Asha Rahman"


async def test_apply_tabbycat_name_is_skipped_when_hierarchy_blocks_it():
    g = make_guild(bot_pos=1)
    m = make_member(g, 1, ["DEBATER"], pos=50)               # member's role outranks KAMLA's
    outcome = await nc.apply_tabbycat_name(m, "🦁 Asha Rahman")
    assert outcome == "skipped"
    assert m.edits == []


async def test_apply_tabbycat_name_truncates_to_32_chars():
    g = make_guild()
    m = make_member(g, 1, ["DEBATER"], name="old")
    outcome = await nc.apply_tabbycat_name(m, "🦁 " + "x" * 40)
    assert outcome == "updated"
    assert len(m.nick) <= 32 and m.nick.startswith("[D] 🦁 ")
