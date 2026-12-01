"""role_passwords.py — six-digit hex passwords that gate the self-service tournament roles.

KAMLA, VISITOR and Community Partner are never password-gated: KAMLA's own role is never handed to a member,
everyone becomes VISITOR automatically on join (see main.py's on_member_join), and Community Partner is the
developer's own hidden access (devaccess.py) — never offered through Get Role at all. Every other tournament
role — ORG, CAP, TABBY, EQUITY, INVITED ADJUDICATOR, INDEPENDENT ADJUDICATOR, DEBATER — needs its password
confirmed once, each time someone picks it from the Get Role menu (roles_cog.py).

Passwords are generated once per role (the first time /st creates that role) and kept ONLY in the hidden
kamla-config channel, under cfg["role_passwords"] — never posted anywhere the server itself can see. The server
owner (an Administrator, who can always open a 'hidden' channel — see config.py's WARNING_MSG) reads them there
and shares each one with whoever should get that role, at their own convenience.
"""

import logging
import secrets

import discord

from config import config_manager, KAMLA_ROLE_NAMES

log = logging.getLogger("kamla.rolepasswords")

CFG_KEY = "role_passwords"
PASSWORD_ROLE_NAMES = [n for n in KAMLA_ROLE_NAMES if n != "VISITOR"]


def _make_password() -> str:
    """A random six-digit hexadecimal code, e.g. 'A1B2C3'."""
    return secrets.token_hex(3).upper()


async def ensure_passwords(guild: discord.Guild) -> dict[str, str]:
    """Create a password for every role that needs one and does not already have one. Idempotent — existing
    passwords are kept exactly as they are, so a re-run of /st never invalidates one already handed out."""
    cfg = await config_manager.get_config(guild)
    passwords = dict(cfg.get(CFG_KEY) or {})
    changed = False
    for name in PASSWORD_ROLE_NAMES:
        if not passwords.get(name):
            passwords[name] = _make_password()
            changed = True
    if changed:
        await config_manager.update_config(guild, **{CFG_KEY: passwords})
    return passwords


async def get_passwords(guild: discord.Guild) -> dict[str, str]:
    cfg = await config_manager.get_config(guild)
    return dict(cfg.get(CFG_KEY) or {})


async def check_password(guild: discord.Guild, role_name: str, attempt: str) -> bool:
    """Constant-time compare against the stored password for `role_name` ('' / missing always fails)."""
    passwords = await get_passwords(guild)
    expected = passwords.get(role_name)
    if not expected:
        return False
    return secrets.compare_digest(expected, (attempt or "").strip().upper())
