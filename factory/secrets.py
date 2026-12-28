"""User-supplied environment variables. Values live in memory only and are never persisted."""

from __future__ import annotations

import os
import re

from factory.vault import Vault

NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Credentials that drive the factory itself. The operator may preset them in the
# process environment; they are never forwarded to the generated app from there.
PLATFORM = (
    "ANTHROPIC_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "GITHUB_TOKEN",
    "VERCEL_TOKEN",
    "VERCEL_TEAM_ID",
)


# Set only when the factory runs on the user's own computer.
vault: Vault | None = None


def open_vault() -> Vault:
    global vault
    vault = Vault(PLATFORM)
    return vault


def _preset(name: str) -> str | None:
    return (vault.values.get(name) if vault else None) or os.environ.get(name) or None


def parse_env(text: str) -> dict[str, str]:
    """Parse .env-style text. Raises ValueError naming the line number, never its content."""
    result: dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, value = line.removeprefix("export ").partition("=")
        name, value = name.strip(), value.strip()
        if not separator or not NAME.match(name):
            raise ValueError(f"Linia {number}: oczekiwano NAZWA=wartość")
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0]
        if value:
            result[name] = value
    return result


class Secrets:
    def __init__(self, user: dict[str, str] | None = None):
        self.user = dict(user or {})

    def platform(self, name: str) -> str | None:
        return self.user.get(name) or _preset(name)

    def for_app(self, declared: set[str]) -> dict[str, str]:
        """Variables to set on the hosted app.

        Everything the user supplied goes to the app, except platform credentials.
        ANTHROPIC_API_KEY is the one overlap: it is forwarded only when the user
        supplied it and the approved brief lists it.
        """
        return {
            name: value
            for name, value in self.user.items()
            if name not in PLATFORM or (name == "ANTHROPIC_API_KEY" and name in declared)
        }

    def _values(self) -> list[str]:
        values = set(self.user.values()) | {_preset(name) or "" for name in PLATFORM}
        return sorted((v for v in values if len(v) >= 8), key=len, reverse=True)

    def redact(self, text: str) -> str:
        for value in self._values():
            text = text.replace(value, "[ukryte]")
        return text

    def found_in(self, data: bytes) -> bool:
        return any(value.encode() in data for value in self._values())
