"""Runtime configuration. Factory credentials are never accepted by an app."""
from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass


class ConfigurationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Config:
    app_token: str
    world_url: str
    bind: str
    port: int
    state_dir: str


def load_config(environ=None) -> Config:
    env = os.environ if environ is None else environ
    forbidden = [name for name in ("FACTORY_TOKEN", "REGISTRATION_SECRET") if env.get(name)]
    if forbidden:
        raise ConfigurationError("factory credentials must not be present in the app environment")
    token = env.get("APP_TOKEN", "")
    # Health-only probes may start without a configured world door; a real
    # ticket will fail closed at the HTTPS client rather than inventing tools.
    url = env.get("WORLD_MCP_URL", "https://world.invalid/mcp")
    if not token:
        raise ConfigurationError("APP_TOKEN is required")
    try:
        port = int(env.get("PORT", "8080"))
    except (TypeError, ValueError) as exc:
        raise ConfigurationError("PORT must be an integer") from exc
    if not 0 <= port <= 65535:
        raise ConfigurationError("PORT is outside the valid range")
    state_dir = env.get("APP_STATE_DIR")
    if not state_dir:
        state_dir = tempfile.mkdtemp(prefix="counter-state-")
    os.makedirs(state_dir, exist_ok=True)
    # The factory contract requires loopback only. Ignore BIND overrides so the
    # app cannot accidentally listen on an externally reachable interface.
    return Config(token, url, "127.0.0.1", port, state_dir)
