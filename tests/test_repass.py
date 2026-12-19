"""setup_cog.py's /repass command and role_passwords.py's regenerate_all / set_password."""
import types
from unittest import mock

import pytest

import role_passwords
import setup_cog
from tests.fakes import FakeConfig, FakeGuild


@pytest.fixture(autouse=True)
def env(monkeypatch):
    cfg = FakeConfig()
    monkeypatch.setattr(role_passwords, "config_manager", cfg)
    monkeypatch.setattr(setup_cog, "config_manager", cfg)
    return cfg


def interaction(guild, user_id):
    i = mock.MagicMock()
    i.guild, i.user = guild, types.SimpleNamespace(id=user_id, mention=f"<@{user_id}>")
    i.response.send_message = mock.AsyncMock()
    return i


def choice(value):
    return types.SimpleNamespace(value=value)


async def run_repass(i, target, password=None):
    cog = setup_cog.SetupCog(bot=None)
    await cog.repass.callback(cog, i, choice(target), password)


# ── permissions: installer OR owner only ────────────────────────────────────

async def test_repass_denied_for_a_random_member(env):
    g = FakeGuild()
    await env.update_config(g, installer_id=777)
    i = interaction(g, 1)
    await run_repass(i, "ALL")
    assert "Only the person who installed" in i.response.send_message.await_args.args[0]


async def test_repass_allowed_for_the_installer(env):
    g = FakeGuild()
    await env.update_config(g, installer_id=777)
    i = interaction(g, 777)
    await run_repass(i, "ALL")
    assert "regenerated" in i.response.send_message.await_args.args[0]


async def test_repass_allowed_for_the_server_owner_even_if_not_installer(env):
    g = FakeGuild()
    await env.update_config(g, installer_id=777)          # someone else installed it
    i = interaction(g, g.owner_id)                         # but the owner can still /repass
    await run_repass(i, "ALL")
    assert "regenerated" in i.response.send_message.await_args.args[0]


# ── ALL: regenerates every password, keeps existing role membership untouched ──

async def test_repass_all_regenerates_every_password(env):
    g = FakeGuild()
    await env.update_config(g, installer_id=777)
    before = await role_passwords.ensure_passwords(g)
    i = interaction(g, 777)
    await run_repass(i, "ALL")
    after = await role_passwords.get_passwords(g)
    assert set(after) == set(before)
    assert all(after[name] != before[name] for name in before)           # every value actually changed


async def test_repass_all_rejects_a_custom_password(env):
    g = FakeGuild()
    await env.update_config(g, installer_id=777)
    i = interaction(g, 777)
    await run_repass(i, "ALL", password="MyPass1")
    assert "only applies to one specific role" in i.response.send_message.await_args.args[0]


# ── single role: random or custom ───────────────────────────────────────────

async def test_repass_one_role_random(env):
    g = FakeGuild()
    await env.update_config(g, installer_id=777)
    before = await role_passwords.ensure_passwords(g)
    i = interaction(g, 777)
    await run_repass(i, "ORG")
    after = await role_passwords.get_passwords(g)
    assert after["ORG"] != before["ORG"]
    assert after["CAP"] == before["CAP"]                                  # untouched


async def test_repass_one_role_custom_password(env):
    g = FakeGuild()
    await env.update_config(g, installer_id=777)
    i = interaction(g, 777)
    await run_repass(i, "CAP", password="myPass9")
    assert "`MYPASS9`" in i.response.send_message.await_args.args[0]
    assert await role_passwords.check_password(g, "CAP", "mypass9")       # case-insensitive match


@pytest.mark.parametrize("bad", ["abc12", "bad pass1", "héllo1", "abc$ef1"])
async def test_repass_rejects_invalid_custom_passwords(env, bad):
    g = FakeGuild()
    await env.update_config(g, installer_id=777)
    i = interaction(g, 777)
    await run_repass(i, "ORG", password=bad)
    msg = i.response.send_message.await_args.args[0]
    assert msg.startswith("❌")
