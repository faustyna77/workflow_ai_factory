"""Runs one turn of the coding agent (Claude Code, headless) inside a project workspace."""

from __future__ import annotations

import json
import os
import pwd
import shutil
import signal
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from factory import FactoryError
from factory.secrets import Secrets

DEFAULT_MODEL = "claude-opus-5-5"
TURN_TIMEOUT_S = 4 * 3600
EXIT_GRACE_S = 20


@dataclass
class Turn:
    output: dict
    session_id: str
    session_cost_usd: float


class Cancelled(FactoryError):
    def __init__(self):
        super().__init__("Zatrzymano na życzenie użytkownika.")


def agent_account() -> pwd.struct_passwd | None:
    """The unprivileged account agents run as (container mode), or None for the current user."""
    name = os.environ.get("FACTORY_AGENT_USER")
    return pwd.getpwnam(name) if name else None


def has_model_access(secrets: Secrets) -> bool:
    """True with a supplied credential or, outside the container, a local Claude Code login."""
    if secrets.platform("ANTHROPIC_API_KEY") or secrets.platform("CLAUDE_CODE_OAUTH_TOKEN"):
        return True
    binary = shutil.which("claude")
    if agent_account() or not binary:
        return False
    try:
        status = subprocess.run([binary, "auth", "status"], capture_output=True, text=True,
                                stdin=subprocess.DEVNULL, timeout=20)
        return json.loads(status.stdout).get("loggedIn") is True
    except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
        return False


class Agent:
    def __init__(self):
        self._process: subprocess.Popen | None = None
        self._lock = threading.Lock()
        self.cancelled = threading.Event()

    def cancel(self) -> None:
        self.cancelled.set()
        with self._lock:
            if self._process:
                self._kill(signal.SIGTERM)

    def _kill(self, sig: int) -> None:
        try:
            os.killpg(self._process.pid, sig)
        except ProcessLookupError:
            pass

    @staticmethod
    def _environment(secrets: Secrets, account: pwd.struct_passwd | None) -> dict[str, str]:
        # Allow-list: GitHub/Vercel tokens and the app's own secrets never reach the agent.
        env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TZ") if k in os.environ}
        env["HOME"] = account.pw_dir if account else os.environ.get("HOME", "/")
        env["USER"] = account.pw_name if account else os.environ.get("USER", "agent")
        env.update(CI="1", DISABLE_AUTOUPDATER="1", NEXT_TELEMETRY_DISABLED="1")
        for name in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
            value = secrets.platform(name)
            if value:
                env[name] = value
                break
        return env

    def run(
        self,
        *,
        cwd: Path,
        prompt: str,
        schema: dict,
        secrets: Secrets,
        session_id: str | None,
        model: str,
        max_usd: float,
        tools: str = "default",
        on_activity: Callable[[], None] = lambda: None,
    ) -> Turn:
        binary = shutil.which("claude")
        if not binary:
            raise FactoryError("Brak programu `claude` (Claude Code) na tej maszynie.")
        command = [
            binary, "-p",
            "--output-format", "stream-json", "--verbose",
            "--json-schema", json.dumps(schema),
            "--model", model,
            "--max-budget-usd", f"{max_usd:.2f}",
            "--permission-mode", os.environ.get("FACTORY_PERMISSION_MODE", "auto"),
            "--permission-prompts", "none",
            "--setting-sources", "project",
            "--strict-mcp-config",
            "--tools", tools,
        ]
        if session_id:
            command += ["--resume", session_id]

        account = agent_account()
        identity = (
            {"user": account.pw_uid, "group": account.pw_gid, "extra_groups": []} if account else {}
        )
        with tempfile.TemporaryFile() as stderr, tempfile.TemporaryFile() as stdin:
            stdin.write(prompt.encode())
            stdin.seek(0)
            with self._lock:
                if self.cancelled.is_set():
                    raise Cancelled()
                process = self._process = subprocess.Popen(
                    command, cwd=cwd, env=self._environment(secrets, account),
                    stdin=stdin, stdout=subprocess.PIPE, stderr=stderr,
                    start_new_session=True, **identity,
                )
            timed_out = threading.Event()

            def expire():
                timed_out.set()
                self._kill(signal.SIGTERM)

            timer = threading.Timer(TURN_TIMEOUT_S, expire)
            timer.start()
            result = None
            try:
                for line in process.stdout:
                    on_activity()
                    try:
                        message = json.loads(line)
                    except ValueError:
                        continue
                    if message.get("type") == "result":
                        # Do not wait for dev servers the agent may have left running.
                        result = message
                        break
                try:
                    process.wait(EXIT_GRACE_S if result else None)
                except subprocess.TimeoutExpired:
                    pass
            finally:
                timer.cancel()
                with self._lock:
                    self._kill(signal.SIGKILL)
                    process.wait()
                    process.stdout.close()
                    self._process = None
            stderr.seek(0)
            errors = stderr.read()[-2000:].decode(errors="replace").strip()

        if self.cancelled.is_set():
            raise Cancelled()
        if timed_out.is_set():
            raise FactoryError("Przekroczono maksymalny czas pracy. Możesz wznowić projekt.")
        if result is None:
            raise FactoryError(secrets.redact(f"Silnik zakończył się bez wyniku. {errors}".strip()))
        turn = Turn(
            result.get("structured_output"),
            result.get("session_id") or session_id,
            float(result.get("total_cost_usd") or 0),
        )
        if not isinstance(turn.output, dict):
            if result.get("subtype") == "error_max_budget_usd":
                message = "Osiągnięto limit kosztów projektu. Wznów z wyższym limitem."
            else:
                detail = result.get("result") or "; ".join(result.get("errors") or []) or errors
                message = f"Silnik nie zwrócił wyniku. {detail}".strip()
            raise AgentFailed(secrets.redact(message), turn)
        return turn


class AgentFailed(FactoryError):
    """The turn failed but the session exists, so it can be resumed and its cost counted."""

    def __init__(self, message: str, turn: Turn):
        super().__init__(message)
        self.turn = turn
