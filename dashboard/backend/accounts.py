"""Account model + resolution.

The real ``hwsched`` backend is single-account (one ``hwsched.toml`` + one run store).
The dashboard aggregates across several "accounts" (a.k.a. workspaces), so we model an
account as a thin config layer that points at an hwsched config and/or store.

Resolution precedence:
1. ``dashboard/backend/accounts.json`` if present (git-ignored; see accounts.example.json).
2. Otherwise a single ``default`` account using ``load_config()`` on the repo default.
"""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path

from pydantic import BaseModel

_HERE = Path(__file__).resolve().parent
ACCOUNTS_JSON = _HERE / "accounts.json"
MODAL_TOML = Path.home() / ".modal.toml"


class Account(BaseModel):
    """A dashboard account = a thin pointer at one hwsched config/store."""

    id: str
    name: str
    plan: str = "Starter $30"
    # Optional path to an hwsched.toml; None => repo-default config (load_config()).
    config_path: str | None = None
    # Optional store path override (wins over the config's [store] path).
    store_path: str | None = None
    # Optional explicit monthly budget; None => taken from the resolved config/ledger.
    monthly_budget_usd: float | None = None
    # Optional UI accent color (hex). Purely cosmetic; the frontend may ignore it.
    color: str | None = None
    # Modal API credentials. When both are present the dashboard reads *live* data
    # (spend, apps, billing) straight from Modal's control plane for this account.
    # Kept only in the git-ignored accounts.json; never logged or returned by the API.
    token_id: str | None = None
    token_secret: str | None = None

    @property
    def has_modal_creds(self) -> bool:
        return bool(self.token_id and self.token_secret)


def _default_account() -> Account:
    return Account(id="default", name="Starter", plan="Starter $30")


def resolve_accounts() -> list[Account]:
    """Resolve the configured accounts (see module docstring for precedence).

    Never raises: a malformed ``accounts.json`` falls back to the single default
    account so the dashboard always has at least one account to render.
    """
    if ACCOUNTS_JSON.exists():
        try:
            raw = json.loads(ACCOUNTS_JSON.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return [_default_account()]
        # Accept either a bare list or {"accounts": [...]}.
        items = raw.get("accounts") if isinstance(raw, dict) else raw
        accounts: list[Account] = []
        if isinstance(items, list):
            for item in items:
                try:
                    accounts.append(Account.model_validate(item))
                except (ValueError, TypeError):
                    continue
        return accounts or [_default_account()]
    return [_default_account()]


def ambient_modal_token_id() -> str | None:
    """The Modal token ``hwsched`` itself runs with: ``MODAL_TOKEN_ID`` or the active
    profile in ``~/.modal.toml``. Never raises; returns None when nothing is set."""
    env = os.environ.get("MODAL_TOKEN_ID", "").strip()
    if env:
        return env
    try:
        profiles = tomllib.loads(MODAL_TOML.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    for cfg in profiles.values():
        if isinstance(cfg, dict) and cfg.get("active") and cfg.get("token_id"):
            return str(cfg["token_id"])
    return None


def store_owner_ids(accounts: list[Account]) -> set[str]:
    """Which accounts' hwsched run stores should be read.

    An account that names its own ``config_path``/``store_path`` always owns that store.
    The repo-default store is different: ``hwsched`` keeps exactly one, for whichever
    workspace it is authenticated against, so it is claimed by at most one account --
    the one whose ``token_id`` matches the ambient Modal credential. Without that guard
    a single local store's runs would be duplicated under every account in the dashboard.
    """
    owners = {a.id for a in accounts if a.config_path or a.store_path}
    shared = [a for a in accounts if a.id not in owners]
    if not shared:
        return owners
    token = ambient_modal_token_id()
    match = next((a for a in shared if token and a.token_id == token), None)
    if match is None and len(shared) == 1:
        # Single-account setup (incl. the no-credentials default): it owns the store.
        match = shared[0]
    if match is not None:
        owners.add(match.id)
    return owners
