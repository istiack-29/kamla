"""role_passwords.py — alphanumeric passwords that gate the self-service tournament roles.

KAMLA and VISITOR are never password-gated: KAMLA's own role is never handed to a member, and everyone becomes
VISITOR automatically on join (see main.py's on_member_join). Every other tournament
role — ORG, CAP, TABBY, EQUITY, INVITED ADJUDICATOR, INDEPENDENT ADJUDICATOR, DEBATER (plus any later addition
to KAMLA_ROLE_NAMES, e.g. DCA) — needs its password confirmed once, each time someone picks it from the Get
Role menu (roles_cog.py).

Passwords are generated once per role (the first time /st creates that role) and kept ONLY in the hidden
kamla-config channel, under cfg["role_passwords"] — never posted anywhere the server itself can see. The server
owner (an Administrator, who can always open a 'hidden' channel — see config.py's WARNING_MSG) reads them there
and shares each one with whoever should get that role, at their own convenience.

Passwords are case-insensitive letters-and-digits, minimum 6 characters — stored upper-cased so comparison stays
a simple constant-time match against an upper-cased attempt. /repass_cog.py's `/repass` lets the installer or
server owner regenerate every password at once (`/repass all`) or set one role's password to a chosen value
(`/repass {role} pass:{custom}`) without disturbing anyone's existing role membership.
"""

import logging
import secrets
import string

import discord

from config import config_manager, KAMLA_ROLE_NAMES

log = logging.getLogger("kamla.rolepasswords")

CFG_KEY = "role_passwords"
PASSWORD_ROLE_NAMES = [n for n in KAMLA_ROLE_NAMES if n != "VISITOR"]
MIN_LENGTH = 6
_ALPHABET = string.ascii_uppercase + string.digits


def _make_password(length: int = MIN_LENGTH) -> str:
    """A random alphanumeric code of at least MIN_LENGTH characters, e.g. 'A1B2C3'."""
    return "".join(secrets.choice(_ALPHABET) for _ in range(length))


def is_valid_custom_password(password: str) -> bool:
    """True only for letters (either case) and digits, at least MIN_LENGTH characters long."""
    password = (password or "").strip()
    return len(password) >= MIN_LENGTH and password.isalnum() and password.isascii()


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


async def regenerate_all(guild: discord.Guild) -> dict[str, str]:
    """`/repass all` — every password-gated role gets a brand-new random password. Nobody's current role
    membership changes: this only affects the password someone would need to *newly* pick that role from
    Get Role from now on."""
    passwords = {name: _make_password() for name in PASSWORD_ROLE_NAMES}
    await config_manager.update_config(guild, **{CFG_KEY: passwords})
    return passwords


async def set_password(guild: discord.Guild, role_name: str, password: str | None = None) -> str:
    """`/repass {role}` (random) or `/repass {role} pass:{custom}` — set just one role's password. Returns the
    password that was set. Raises ValueError if role_name isn't password-gated or a given custom password is
    invalid (see is_valid_custom_password)."""
    if role_name not in PASSWORD_ROLE_NAMES:
        raise ValueError(f"{role_name!r} is not a password-gated role.")
    if password is not None:
        if not is_valid_custom_password(password):
            raise ValueError("Password must be at least 6 characters, letters and digits only.")
        new_password = password.strip().upper()
    else:
        new_password = _make_password()
    cfg = await config_manager.get_config(guild)
    passwords = dict(cfg.get(CFG_KEY) or {})
    passwords[role_name] = new_password
    await config_manager.update_config(guild, **{CFG_KEY: passwords})
    return new_password
