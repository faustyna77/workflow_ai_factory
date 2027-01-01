"""Deterministic delivery: GitHub repository, hosting provider, deployment, health check.

The agent never takes part here, so it never needs the delivery credentials.
"""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import re
import secrets as random
import shutil
import signal
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator

from factory import FactoryError
from factory.agent import agent_account
from factory.secrets import Secrets

GITHUB_API = "https://api.github.com"
VERCEL_API = "https://api.vercel.com"
NETLIFY_API = "https://api.netlify.com/api/v1"
CLOUDFLARE_API = "https://api.cloudflare.com/client/v4"

# Hosting choice -> keys without which the factory cannot carry it out.
PROVIDER_KEYS = {
    "vercel-github": ("GITHUB_TOKEN", "VERCEL_TOKEN"),
    "vercel": ("VERCEL_TOKEN",),
    "netlify": ("NETLIFY_TOKEN",),
    "cloudflare": ("CLOUDFLARE_API_TOKEN",),
    "github": ("GITHUB_TOKEN",),
    "none": (),
}
STATIC_PROVIDERS = {"netlify", "cloudflare"}  # they receive a finished site, with no server part
SELF_PUBLISHED = {"github", "none"}  # the user hosts the app, so the factory sets no variables
POLL_S = 5
DEPLOY_TIMEOUT_S = 25 * 60
BUILD_TIMEOUT_S = 15 * 60
HEALTH_ATTEMPTS = 12
BRANCH = "main"

SKIPPED_DIRS = {
    ".git", "node_modules", ".next", ".nuxt", ".svelte-kit", ".astro", ".vercel", ".turbo", ".venv", "__pycache__",
    "test-results", "playwright-report", "coverage",
}
FRAMEWORKS = (
    ("next", "nextjs"), ("nuxt", "nuxtjs"), ("astro", "astro"),
    ("@sveltejs/kit", "sveltekit-1"), ("react-scripts", "create-react-app"), ("vite", "vite"),
)


class ApiError(FactoryError):
    def __init__(self, service: str, status: int, message: str):
        super().__init__(f"{service}: {message} (HTTP {status})")
        self.status = status


class DeploymentFailed(FactoryError):
    """The app itself failed to build or serve; `log` is what the agent needs to repair it."""

    def __init__(self, message: str, log: str):
        super().__init__(message)
        self.log = log


def _request(service: str, method: str, url: str, token: str, body=None, headers=None):
    data = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {token}",
        "User-Agent": "app-factory",
        "Content-Type": "application/json",
        **(headers or {}),
    })
    # Only reads are retried: repeating a create after an ambiguous failure could duplicate it.
    attempts = 4 if method == "GET" else 1
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                raw = response.read()
            return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as error:
            if error.code >= 500 and attempt < attempts:
                time.sleep(attempt)
                continue
            try:
                payload = json.loads(error.read())
            except ValueError:
                payload = {}
            detail = payload.get("error")
            errors = payload.get("errors")
            if not detail and isinstance(errors, list) and errors and isinstance(errors[0], dict):
                detail = errors[0]
            message = (detail.get("message") if isinstance(detail, dict) else None) \
                or payload.get("message") or error.reason
            raise ApiError(service, error.code, message) from None
        except (urllib.error.URLError, TimeoutError) as error:
            if attempt == attempts:
                raise FactoryError(f"{service}: brak połączenia ({error}).") from None
            time.sleep(attempt)


class GitHub:
    def __init__(self, token: str):
        self.token = token

    def _call(self, method: str, path: str, body=None):
        return _request("GitHub", method, GITHUB_API + path, self.token, body,
                        {"Accept": "application/vnd.github+json"})

    def user(self) -> dict:
        try:
            return self._call("GET", "/user")
        except ApiError as error:
            if error.status == 401:
                raise FactoryError("GITHUB_TOKEN jest nieprawidłowy lub wygasł.") from None
            raise

    def create_repo(self, name: str, private: bool, description: str) -> dict:
        try:
            return self._call("POST", "/user/repos", {
                "name": name, "private": private, "description": description[:300],
            })
        except ApiError as error:
            if error.status == 422:
                raise FactoryError(
                    f"Nie można utworzyć repozytorium „{name}” – prawdopodobnie już istnieje. "
                    "Niczego nie nadpisano. Usuń je lub zmień jego nazwę na GitHubie i wznów projekt."
                ) from None
            if error.status in (403, 404):
                raise FactoryError(
                    "GITHUB_TOKEN nie ma uprawnień do tworzenia repozytoriów "
                    "(classic: `repo`; fine-grained: Administration i Contents – write)."
                ) from None
            raise


class Vercel:
    def __init__(self, token: str, team_id: str | None = None):
        self.token, self.team_id = token, team_id

    def _call(self, method: str, path: str, body=None, headers=None, **query):
        if self.team_id:
            query["teamId"] = self.team_id
        url = VERCEL_API + path + ("?" + urllib.parse.urlencode(query) if query else "")
        return _request("Vercel", method, url, self.token, body, headers)

    def check(self) -> None:
        try:
            self._call("GET", "/v2/user")
        except ApiError as error:
            if error.status in (401, 403):
                raise FactoryError("VERCEL_TOKEN jest nieprawidłowy lub wygasł.") from None
            raise

    def create_project(self, name: str, framework: str | None, repo: str | None) -> dict:
        body: dict = {"name": name}
        if framework:
            body["framework"] = framework
        if repo:
            body["gitRepository"] = {"type": "github", "repo": repo}
        try:
            return self._call("POST", "/v11/projects", body)
        except ApiError as error:
            if error.status == 409:
                raise FactoryError(
                    f"Projekt „{name}” już istnieje na Vercelu. Niczego nie nadpisano. "
                    "Usuń go lub zmień jego nazwę i wznów projekt."
                ) from None
            if repo and error.status in (400, 403, 404):
                raise FactoryError(
                    f"{error} Vercel musi mieć dostęp do repozytorium {repo}: zainstaluj aplikację "
                    "https://github.com/apps/vercel z dostępem do wszystkich repozytoriów i wznów projekt."
                ) from None
            raise

    def set_env(self, project_id: str, values: dict[str, str]) -> None:
        if not values:
            return
        result = self._call("POST", f"/v10/projects/{project_id}/env", [
            {"key": key, "value": value, "type": "encrypted", "target": ["production", "preview"]}
            for key, value in values.items()
        ], upsert="true")
        if result.get("failed"):
            raise FactoryError("Vercel odrzucił część zmiennych środowiskowych.")

    def upload(self, data: bytes) -> str:
        digest = hashlib.sha1(data).hexdigest()
        self._call("POST", "/v2/files", data, {
            "Content-Type": "application/octet-stream", "x-vercel-digest": digest,
        })
        return digest

    def deploy(self, name: str, project_id: str, source: dict) -> str:
        return self._call("POST", "/v13/deployments", {
            "name": name, "project": project_id, "target": "production", **source,
        }, skipAutoDetectionConfirmation=1)["id"]

    def wait(self, deployment_id: str, checkpoint: Callable[[], None], redact) -> dict:
        deadline = time.monotonic() + DEPLOY_TIMEOUT_S
        while time.monotonic() < deadline:
            checkpoint()
            deployment = self._call("GET", f"/v13/deployments/{deployment_id}")
            state = deployment.get("readyState")
            if state == "READY":
                return deployment
            if state == "ERROR":
                raise DeploymentFailed(
                    "Budowanie na Vercelu nie powiodło się.",
                    redact(f"{deployment.get('errorMessage') or ''}\n{self.build_log(deployment_id)}"),
                )
            if state in ("CANCELED", "BLOCKED"):
                raise FactoryError(
                    f"Vercel zatrzymał wdrożenie ({state}): "
                    f"{deployment.get('errorMessage') or 'sprawdź panel Vercela'}."
                )
            time.sleep(POLL_S)
        raise FactoryError("Wdrożenie na Vercelu trwa zbyt długo. Wznów projekt, aby spróbować ponownie.")

    def build_log(self, deployment_id: str) -> str:
        try:
            events = self._call("GET", f"/v3/deployments/{deployment_id}/events",
                                builds=1, direction="backward", limit=300)
        except FactoryError:
            return ""
        if not isinstance(events, list):
            return ""
        events.sort(key=lambda e: e.get("created") or 0)
        lines = [e.get("text") or (e.get("payload") or {}).get("text") or "" for e in events]
        return "\n".join(line for line in lines if line)[-8000:]

    def public_url(self, project_id: str, deployment: dict) -> str:
        domains = self._call("GET", f"/v9/projects/{project_id}/domains").get("domains", [])
        names = [d["name"] for d in domains if d.get("verified") and not d.get("redirect")]
        names += deployment.get("alias") or []
        if not names:
            raise FactoryError("Vercel nie przypisał publicznego adresu do projektu.")
        return f"https://{names[0]}"


class Netlify:
    def __init__(self, token: str):
        self.token = token

    def _call(self, method: str, path: str, body=None, headers=None):
        return _request("Netlify", method, NETLIFY_API + path, self.token, body, headers)

    def check(self) -> None:
        try:
            self._call("GET", "/user")
        except ApiError as error:
            if error.status in (401, 403):
                raise FactoryError("NETLIFY_TOKEN jest nieprawidłowy lub wygasł.") from None
            raise

    def create(self, name: str) -> dict:
        try:
            site = self._call("POST", "/sites", {"name": name})
        except ApiError as error:
            if error.status != 422:
                raise
            # Names are shared by all Netlify users, so a taken one is normal.
            site = self._call("POST", "/sites", {"name": f"{name[:50]}-{random.token_hex(3)}"})
        return {"id": site["id"], "url": site.get("ssl_url") or site["url"]}

    def deploy(self, site: dict, files: dict[str, bytes], checkpoint: Callable[[], None]) -> str:
        digests = {path: hashlib.sha1(data).hexdigest() for path, data in files.items()}
        deploy = self._call("POST", f"/sites/{site['id']}/deploys", {"files": digests})
        required = set(deploy.get("required") or [])
        for path, digest in digests.items():
            if digest in required:
                checkpoint()
                required.discard(digest)
                self._call("PUT", f"/deploys/{deploy['id']}/files{urllib.parse.quote(path)}", files[path],
                           {"Content-Type": "application/octet-stream"})
        deadline = time.monotonic() + DEPLOY_TIMEOUT_S
        while time.monotonic() < deadline:
            checkpoint()
            state = self._call("GET", f"/deploys/{deploy['id']}")
            if state.get("state") == "ready":
                return site["url"]
            if state.get("state") == "error":
                raise FactoryError(f"Netlify odrzucił wdrożenie: {state.get('error_message') or 'sprawdź panel Netlify'}.")
            time.sleep(POLL_S)
        raise FactoryError("Wdrożenie na Netlify trwa zbyt długo. Wznów projekt, aby spróbować ponownie.")


class Cloudflare:
    """Publishes static files as a Worker without code, through the direct upload API."""

    def __init__(self, token: str, account_id: str | None = None):
        self.token, self.account_id = token, account_id

    def _call(self, method: str, path: str, body=None, headers=None, token: str | None = None):
        return _request("Cloudflare", method, CLOUDFLARE_API + path, token or self.token, body, headers).get("result")

    def _account(self) -> str:
        if not self.account_id:
            accounts = self._call("GET", "/accounts") or []
            if len(accounts) != 1:
                raise FactoryError(
                    ("CLOUDFLARE_API_TOKEN ma dostęp do kilku kont." if accounts
                     else "CLOUDFLARE_API_TOKEN nie pozwala odczytać konta.")
                    + " Dodaj zmienną CLOUDFLARE_ACCOUNT_ID z identyfikatorem konta.")
            self.account_id = accounts[0]["id"]
        return f"/accounts/{urllib.parse.quote(self.account_id, safe='')}/workers"

    def _subdomain(self) -> str:
        try:
            name = (self._call("GET", f"{self._account()}/subdomain") or {}).get("subdomain")
        except ApiError as error:
            if error.status != 404:
                raise
            name = None
        if not name:
            raise FactoryError(
                "Twoje konto Cloudflare nie ma jeszcze adresu workers.dev. Otwórz raz „Workers & Pages” "
                "w panelu Cloudflare, ustaw go i spróbuj ponownie.")
        return name

    def check(self) -> None:
        try:
            self._subdomain()
            self._call("GET", f"{self._account()}/scripts")
        except ApiError as error:
            if error.status in (400, 401, 403):
                raise FactoryError(
                    "CLOUDFLARE_API_TOKEN jest nieprawidłowy albo nie ma uprawnień. "
                    "Utwórz go z szablonu „Edit Cloudflare Workers”.") from None
            raise

    def create(self, name: str) -> dict:
        # Uploading replaces a Worker of the same name, so a name in use is never taken.
        taken = {script["id"] for script in self._call("GET", f"{self._account()}/scripts") or []}
        if name in taken:
            name = f"{name[:50]}-{random.token_hex(3)}"
        return {"id": name, "url": f"https://{name}.{self._subdomain()}.workers.dev"}

    def deploy(self, site: dict, files: dict[str, bytes], checkpoint: Callable[[], None]) -> str:
        base = self._account()
        script = f"{base}/scripts/{site['id']}"
        manifest, by_hash = {}, {}
        for path, data in files.items():
            digest = hashlib.sha256(data + Path(path).suffix.encode()).hexdigest()[:32]
            manifest[path] = {"hash": digest, "size": len(data)}
            by_hash[digest] = (path, data)
        session = self._call("POST", f"{script}/assets-upload-session", {"manifest": manifest})
        completion = session["jwt"]
        for bucket in session.get("buckets") or []:
            checkpoint()
            parts = []
            for digest in bucket:
                path, data = by_hash[digest]
                parts.append((digest, digest, _content_type(path), base64.b64encode(data)))
            body, content_type = _multipart(parts)
            result = self._call("POST", f"{base}/assets/upload?base64=true", body, {"Content-Type": content_type},
                                token=session["jwt"])
            completion = (result or {}).get("jwt") or completion
        metadata = {"assets": {"jwt": completion, "config": {"html_handling": "auto-trailing-slash"}},
                    "compatibility_date": "2026-01-01"}
        body, content_type = _multipart([("metadata", None, "application/json", json.dumps(metadata).encode())])
        self._call("PUT", script, body, {"Content-Type": content_type})
        self._call("POST", f"{script}/subdomain", {"enabled": True})
        return site["url"]


def _content_type(path: str) -> str:
    kind = mimetypes.guess_type(path)[0] or "application/octet-stream"
    return f"{kind}; charset=utf-8" if kind.startswith("text/") else kind


def _multipart(parts: list[tuple[str, str | None, str, bytes]]) -> tuple[bytes, str]:
    boundary = random.token_hex(16)
    body = b""
    for name, filename, content_type, data in parts:
        file = f'; filename="{filename}"' if filename else ""
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"{file}\r\n'
                 f"Content-Type: {content_type}\r\n\r\n").encode() + data + b"\r\n"
    return body + f"--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


@contextmanager
def static_site(repo: Path, checkpoint: Callable[[], None]) -> Iterator[Path]:
    """Build the committed code in a throwaway folder and yield the folder with the finished site.

    The app's own scripts run here, so they get the agent's account and none of the keys.
    """
    with tempfile.TemporaryDirectory(prefix="faustyna-build-") as name:
        folder = Path(name).resolve()
        for path in tracked_files(repo):
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(repo / path, folder / path)
        try:
            scripts = json.loads((folder / "package.json").read_text()).get("scripts") or {}
        except (OSError, ValueError, AttributeError):
            scripts = {}
        if "build" in scripts:
            account = agent_account()
            if account:
                for path in (folder, *folder.rglob("*")):
                    os.chown(path, account.pw_uid, account.pw_gid)
            install = "ci" if (folder / "package-lock.json").exists() else "install"
            for command in (["npm", install, "--no-audit", "--no-fund"], ["npm", "run", "build"]):
                _run_build(command, folder, account, checkpoint)
            candidates = [folder / output for output in ("dist", "build", "out")]
        else:
            candidates = [folder]
        site = next((c for c in candidates if (c / "index.html").is_file() and not c.is_symlink()), None)
        if not site:
            raise DeploymentFailed("Budowanie nie utworzyło gotowej strony.",
                                   "`npm run build` must write a static site with `index.html` to `dist`.")
        yield site


def _run_build(command: list[str], folder: Path, account, checkpoint: Callable[[], None]) -> None:
    env = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TZ") if k in os.environ}
    env.update(HOME=account.pw_dir if account else os.environ.get("HOME", "/"), CI="1")
    identity = {"user": account.pw_uid, "group": account.pw_gid, "extra_groups": []} if account else {}
    with tempfile.TemporaryFile() as output:
        process = subprocess.Popen(command, cwd=folder, env=env, stdin=subprocess.DEVNULL, stdout=output,
                                   stderr=subprocess.STDOUT, start_new_session=True, **identity)
        deadline = time.monotonic() + BUILD_TIMEOUT_S
        try:
            while True:
                try:
                    code = process.wait(1)
                    break
                except subprocess.TimeoutExpired:
                    checkpoint()
                    if time.monotonic() > deadline:
                        raise FactoryError("Budowanie wersji produkcyjnej trwa zbyt długo.") from None
        finally:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            process.wait()
        if code:
            output.seek(0)
            raise DeploymentFailed("Budowanie wersji produkcyjnej nie powiodło się.",
                                   f"$ {' '.join(command)}\n" + output.read()[-8000:].decode(errors="replace"))


def site_files(site: Path, secrets: Secrets) -> dict[str, bytes]:
    files = {f"/{relative.as_posix()}": source.read_bytes() for source, relative in app_files(site)}
    for path, data in files.items():
        if secrets.found_in(data):
            raise FactoryError(f"Plik {path} zawiera wartość sekretu. Publikacja wstrzymana.")
    return files


def archive(repo: Path) -> bytes:
    """The committed code as a ZIP file."""
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "archive", "--format=zip", "HEAD"], cwd=repo,
                          capture_output=True, check=True).stdout


def detect_framework(app: Path) -> str | None:
    try:
        manifest = json.loads((app / "package.json").read_text())
        packages = {**manifest.get("dependencies", {}), **manifest.get("devDependencies", {})}
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return next((slug for package, slug in FRAMEWORKS if package in packages), None)


def _git(repo: Path, *args: str, env: dict | None = None, identity: dict | None = None) -> str:
    config = ["-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false"]
    for key, value in (identity or {}).items():
        config += ["-c", f"user.{key}={value}"]
    result = subprocess.run(
        ["git", *config, *args], cwd=repo, capture_output=True, text=True,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})},
    )
    if result.returncode:
        raise FactoryError(f"git {args[0]} nie powiódł się: {result.stderr.strip()[-500:]}")
    return result.stdout


def app_files(app: Path) -> Iterator[tuple[Path, Path]]:
    """Publishable files as (absolute, relative): no symlinks, build output or .env files."""
    for folder, dirs, files in os.walk(app):
        dirs[:] = [d for d in dirs if d not in SKIPPED_DIRS and not Path(folder, d).is_symlink()]
        for name in files:
            source = Path(folder, name)
            is_env = name == ".env" or (name.startswith(".env.") and not name.endswith((".example", ".sample")))
            if not is_env and not source.is_symlink() and source.is_file():
                yield source, source.relative_to(app)


def snapshot(app: Path, repo: Path, secrets: Secrets, identity: dict[str, str]) -> str:
    """Copy the app into a clean, factory-owned repository and commit it. Returns the commit SHA.

    The agent's own .git directory is never used: its hooks and config are untrusted here.
    """
    repo.mkdir(parents=True, exist_ok=True)
    if not (repo / ".git").exists():
        _git(repo, "init", "-q", "-b", BRANCH)
    for entry in repo.iterdir():
        if entry.name != ".git":
            shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
    for source, relative in app_files(app):
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        target.chmod(0o755 if source.stat().st_mode & 0o100 else 0o644)
    _git(repo, "add", "-A")
    for path in tracked_files(repo):
        if secrets.found_in((repo / path).read_bytes()):
            raise FactoryError(f"Plik {path} zawiera wartość sekretu. Publikacja wstrzymana.")
    if _git(repo, "status", "--porcelain"):
        _git(repo, "commit", "-q", "-m", "Build app", identity=identity)
    return _git(repo, "rev-parse", "HEAD").strip()


def tracked_files(repo: Path) -> list[str]:
    return [p for p in _git(repo, "ls-files", "-z").split("\0") if p]


def push(repo: Path, clone_url: str, token: str) -> None:
    # Passed through the environment so the token appears neither in argv nor in .git/config.
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    try:
        _git(repo, "push", "-q", clone_url, f"HEAD:refs/heads/{BRANCH}", env={
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {basic}",
        })
    except FactoryError as error:
        if "workflow" in str(error):
            raise FactoryError(
                "Projekt zawiera GitHub Actions, a GITHUB_TOKEN nie ma uprawnienia `workflow`. "
                "Podaj token z tym uprawnieniem i wznów projekt.") from None
        if "[rejected]" in str(error):
            raise FactoryError(
                "Repozytorium na GitHubie zawiera zmiany wprowadzone poza fabryką. Niczego nie "
                "nadpisano. Cofnij je na GitHubie i wznów projekt.") from None
        raise


def health_check(url: str, checkpoint: Callable[[], None]) -> int:
    problem = ""
    for _ in range(HEALTH_ATTEMPTS):
        checkpoint()
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "app-factory"})
            with urllib.request.urlopen(request, timeout=30) as response:
                if urllib.parse.urlparse(response.url).hostname == "vercel.com":
                    raise FactoryError(
                        "Aplikacja działa, ale Vercel wymaga logowania. Wyłącz Deployment Protection "
                        "dla domeny produkcyjnej w ustawieniach projektu i wznów."
                    )
                return response.status
        except urllib.error.HTTPError as error:
            if error.code == 401:
                raise FactoryError(
                    "Aplikacja jest wdrożona, ale chroniona hasłem (HTTP 401). Sprawdź Deployment "
                    "Protection w ustawieniach projektu na Vercelu i wznów."
                ) from None
            problem = f"HTTP {error.code}"
        except (urllib.error.URLError, TimeoutError) as error:
            problem = str(error)
        time.sleep(POLL_S)
    raise DeploymentFailed("Wdrożona aplikacja nie odpowiada poprawnie.", f"GET {url} -> {problem}")


def valid_name(name: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,60}[a-z0-9])?", name)) and "---" not in name
