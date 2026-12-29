"""The black box: a resumable state machine from an idea to a live URL.

Phases: interview -> approval -> build -> deploy -> done.
Status: ready (work to do), running, waiting (needs the user), failed (resumable), done.
"""

from __future__ import annotations

import json
import os
import re
import secrets as random
import shutil
import threading
import time
import unicodedata
from pathlib import Path
from typing import Callable

from factory import FactoryError, prompts, publish
from factory.agent import DEFAULT_MODEL, Agent, AgentFailed, Cancelled, agent_account
from factory.secrets import Secrets

# The installed package carries its own copy; a checkout uses the files next to it.
_BUNDLE = Path(__file__).resolve().parent / "bundle"
SOURCE = _BUNDLE if _BUNDLE.is_dir() else Path(__file__).resolve().parents[1]
WORKFLOW_FILES = (".agents/skills", ".claude/skills", "context/templates")
MAX_VERIFY_NUDGES = 3
MAX_REPAIRS = 3
MIN_TURN_USD = 0.10

# Artifact that appears when a stage finishes -> what the user is told is happening next.
MILESTONES = (
    ("intake.md", "Analizuję pomysł"),
    ("research.md", "Układam zakres produktu"),
    ("product-brief.md", "Projektuję wygląd"),
    ("design-brief.md", "Dobieram technologię"),
    ("technical-foundation.md", "Planuję budowę"),
    ("implementation-plan.md", "Przygotowuję szkielet aplikacji"),
    ("bootstrap.md", "Buduję funkcje"),
    ("verification.md", "Sprawdzam jakość"),
)
CHANGE_MILESTONES = (("implementation-plan.md", "Wprowadzam zmianę"),)
RESERVED = {"GITHUB_TOKEN", "VERCEL_TOKEN", "VERCEL_TEAM_ID", "CLAUDE_CODE_OAUTH_TOKEN"}
CLOCK_SLACK_S = 0.05
PUBLIC_FIELDS = (
    "id", "idea", "phase", "status", "questions", "brief", "url", "repo_url", "error",
    "cost_usd", "max_usd", "timeline", "summary", "created", "updated",
)


class MissingEnv(FactoryError):
    def __init__(self, names: list[str]):
        super().__init__("Brakuje zmiennych: " + ", ".join(names))
        self.names = names


def data_dir() -> Path:
    return Path(os.environ.get("FACTORY_DATA_DIR") or Path.home() / ".faustyna").resolve()


def make_id(idea: str) -> str:
    text = unicodedata.normalize("NFKD", idea.lower().replace("ł", "l"))
    text = text.encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-z0-9]+", "-", text).strip("-")[:28].strip("-")
    if not slug or not slug[0].isalpha():
        slug = f"app-{slug}".strip("-")
    return f"{slug}-{random.token_hex(3)}"


def default_limit() -> float:
    return float(os.environ.get("FACTORY_MAX_USD") or 25)


class Store:
    def __init__(self, root: Path | None = None):
        self.root = root or data_dir()
        self.root.mkdir(parents=True, exist_ok=True)

    def path(self, project_id: str) -> Path:
        if not re.fullmatch(r"[a-z][a-z0-9]*(-[a-z0-9]+)*", project_id):
            raise KeyError(project_id)
        return self.root / project_id

    def load(self, project_id: str) -> dict:
        try:
            job = json.loads((self.path(project_id) / "job.json").read_text())
        except FileNotFoundError:
            raise KeyError(project_id) from None
        # Projects created before the conversation view existed.
        return {"timeline": [], "round_started": 0, **job}

    def save(self, job: dict) -> None:
        job["updated"] = time.time()
        target = self.path(job["id"]) / "job.json"
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(job, ensure_ascii=False, indent=2))
        temporary.replace(target)

    def all(self) -> list[dict]:
        jobs = [json.loads(p.read_text()) for p in self.root.glob("*/job.json")]
        return sorted(jobs, key=lambda job: job["created"], reverse=True)


class Engine:
    def __init__(self, store: Store, on_change: Callable[[dict], None] = lambda job: None):
        self.store = store
        self.on_change = on_change
        self._agents: dict[str, Agent] = {}
        self._lock = threading.Lock()

    # ---- user actions -------------------------------------------------

    def create(self, idea: str, secrets: Secrets, max_usd: float | None = None) -> dict:
        idea = idea.strip()
        if not idea:
            raise FactoryError("Opisz, jaki projekt chcesz zbudować.")
        limit = max_usd or default_limit()
        job = {
            "id": make_id(idea), "idea": idea, "phase": "interview", "status": "ready",
            "created": time.time(), "questions": [], "brief": None, "url": None, "repo_url": None,
            "error": None, "summary": None, "timeline": [], "round_started": time.time(), "cost_usd": 0.0, "max_usd": limit,
            "session_id": None, "inbox": None, "nudges": 0, "repairs": 0, "delivery": {},
        }
        job["inbox"] = prompts.interview(job["id"], idea, sorted(secrets.for_app(set())))
        self._say(job, "user", idea)
        work = self._work(job)
        (work / "app").mkdir(parents=True)
        for relative in WORKFLOW_FILES:
            shutil.copytree(SOURCE / relative, work / relative)
        account = agent_account()
        if account:
            for path in (work, *work.rglob("*")):
                os.chown(path, account.pw_uid, account.pw_gid)
        self.store.save(job)
        return job

    def answer(self, job: dict, answers: dict[str, str]) -> None:
        self._expect(job, "waiting", "interview", "build")
        pairs = [
            (q["question"], (answers.get(q["id"]) or "").strip() or q["suggestion"])
            for q in job["questions"]
        ]
        self._say(job, "answers", items=[{"question": q, "answer": a} for q, a in pairs])
        self._queue(job, prompts.answers(pairs))

    def revise(self, job: dict, feedback: str) -> None:
        self._expect(job, "waiting", "approval")
        if not feedback.strip():
            raise FactoryError("Napisz, co zmienić.")
        job["phase"] = "interview"
        self._say(job, "user", feedback.strip())
        self._queue(job, prompts.revision(feedback.strip()))

    def approve(self, job: dict, secrets: Secrets) -> None:
        self._expect(job, "waiting", "approval")
        missing = self.missing_env(job, secrets)
        if missing:
            raise MissingEnv(missing)
        # Fail on bad credentials now rather than after an expensive build.
        github, vercel = self._clients(job, secrets)
        if github:
            github.user()
        vercel.check()
        job.update(phase="build", round_started=time.time())
        self._say(job, "user", "Zatwierdzam, buduj i opublikuj.")
        names = sorted(secrets.for_app(self._declared(job)))
        self._queue(job, prompts.build(job["id"], job["brief"], names))

    def change(self, job: dict, request: str) -> None:
        """Reopen a live app. The published version stays up until the new one replaces it."""
        if not job["url"] or job["status"] not in ("done", "failed"):
            raise FactoryError("Zmiany można zlecić, gdy aplikacja jest już opublikowana.")
        if not request.strip():
            raise FactoryError("Napisz, co zmienić.")
        job.update(phase="build", error=None, nudges=0, repairs=0, round_started=time.time(),
                   max_usd=max(job["max_usd"], job["cost_usd"] + default_limit()))
        self._say(job, "user", request.strip())
        self._queue(job, prompts.change(request.strip()))

    def supply(self, job: dict, secrets: Secrets) -> None:
        """Continue a deployment that was waiting for variables."""
        self._expect(job, "waiting", "deploy")
        missing = self.missing_env(job, secrets)
        if missing:
            raise MissingEnv(missing)
        job["status"] = "ready"
        self._say(job, "user", "Podaję potrzebne wartości.")
        self.store.save(job)

    def resume(self, job: dict, max_usd: float | None = None) -> None:
        self._expect(job, "failed", "interview", "build", "deploy")
        if max_usd:
            job["max_usd"] = max_usd
        job.update(status="ready", error=None, nudges=0, repairs=0)
        self._say(job, "user", "Wznów.")
        self.store.save(job)

    def cancel(self, project_id: str) -> None:
        with self._lock:
            agent = self._agents.get(project_id)
        if agent:
            agent.cancel()

    def missing_env(self, job: dict, secrets: Secrets) -> list[str]:
        brief = job["brief"]
        needed = ["VERCEL_TOKEN"]
        if brief["hosting"]["provider"] == "vercel-github":
            needed.insert(0, "GITHUB_TOKEN")
        missing = [name for name in needed if not secrets.platform(name)]
        # Variables set by an earlier deployment are still in place on the hosted project.
        present = set(secrets.user) | set(job["delivery"].get("env", ()))
        return missing + [e["name"] for e in brief["env"] if e["required"] and e["name"] not in present]

    # ---- work ---------------------------------------------------------

    def advance(self, job: dict, secrets: Secrets) -> dict:
        """Work until the project needs the user, fails, or is live."""
        agent = Agent()
        with self._lock:
            if job["id"] in self._agents:
                raise FactoryError("Ten projekt jest już w trakcie pracy.")
            self._agents[job["id"]] = agent
        steps = {"interview": self._interview, "build": self._build, "deploy": self._deploy}
        try:
            job.update(status="running", error=None)
            self._changed(job)
            while job["status"] == "running":
                if agent.cancelled.is_set():
                    raise Cancelled()
                steps[job["phase"]](job, secrets, agent)
        except FactoryError as error:
            job.update(status="failed", error=secrets.redact(str(error)))
            self._say(job, "error", job["error"])
        except Exception as error:
            job.update(status="failed", error=f"Błąd wewnętrzny ({type(error).__name__}).")
            self._say(job, "error", job["error"])
            raise
        finally:
            self._changed(job)
            with self._lock:
                del self._agents[job["id"]]
        return job

    def _interview(self, job: dict, secrets: Secrets, agent: Agent) -> None:
        self._note(job, "Przygotowuję pytania i opis projektu")
        output = self._turn(job, secrets, agent, prompts.INTERVIEW_SCHEMA,
                            "Read,Write,Edit,WebFetch,WebSearch")
        brief = output.get("brief")
        if output["status"] == "questions" and output.get("questions"):
            job.update(status="waiting", questions=output["questions"])
            return
        if output["status"] != "ready" or not brief:
            job["inbox"] = "Return either non-empty `questions` or status `ready` with the full `brief`."
            self._nudge(job, "Nie udało się ukończyć wywiadu.")
            return
        problem = self._brief_problem(brief)
        if problem:
            job["inbox"] = f"The brief is not usable: {problem} Fix it and return the full brief again."
            self._nudge(job, "Nie udało się przygotować opisu projektu.")
            return
        job.update(phase="approval", status="waiting", questions=[], brief=brief, nudges=0)

    def _build(self, job: dict, secrets: Secrets, agent: Agent) -> None:
        self._note(job, "Planuję zmianę" if job["url"] else "Rozpoczynam budowę")
        output = self._turn(job, secrets, agent, prompts.BUILD_SCHEMA, "default")
        job["summary"] = output["summary"]
        if output["status"] == "blocked" and output.get("questions"):
            job.update(status="waiting", questions=output["questions"])
            return
        problem = self._verification_problem(job)
        if problem:
            job["inbox"] = prompts.not_verified(problem)
            self._nudge(job, "Aplikacja nie przeszła testów jakości.")
            return
        known = self._declared(job) | RESERVED
        job["brief"]["env"] += [e for e in output.get("new_env") or [] if e["name"] not in known]
        waiting = bool(self.missing_env(job, secrets))
        job.update(phase="deploy", nudges=0, status="waiting" if waiting else "running")
        self._changed(job)

    def _deploy(self, job: dict, secrets: Secrets, agent: Agent) -> None:
        missing = self.missing_env(job, secrets)
        if missing:
            raise MissingEnv(missing)
        try:
            self._publish(job, secrets, agent)
        except publish.DeploymentFailed as error:
            if job["repairs"] >= MAX_REPAIRS:
                raise
            job["repairs"] += 1
            job.update(phase="build", round_started=time.time(), inbox=prompts.repair(str(error), secrets.redact(error.log)))
            self._note(job, "Wdrożenie nie powiodło się, naprawiam przyczynę")

    def _publish(self, job: dict, secrets: Secrets, agent: Agent) -> None:
        def checkpoint():
            if agent.cancelled.is_set():
                raise Cancelled()

        github, vercel = self._clients(job, secrets)
        name, delivery = job["brief"]["hosting"]["project_name"], job["delivery"]
        identity = {"name": "App Factory", "email": "app-factory@users.noreply.github.com"}
        if github:
            user = github.user()
            # Vercel's Hobby plan deploys private repositories only for the owner's own commits.
            identity = {
                "name": user["login"],
                "email": f"{user['id']}+{user['login']}@users.noreply.github.com",
            }
        repo = self.store.path(job["id"]) / "repo"
        sha = publish.snapshot(self._work(job) / "app", repo, secrets, identity)
        checkpoint()

        # Every created resource is recorded at once, so a resume reuses it and never
        # touches a repository or project this job did not create.
        if github:
            self._note(job, "Zapisuję kod na GitHubie")
            if "repo" not in delivery:
                created = github.create_repo(
                    name, job["brief"]["hosting"]["repo_private"], job["brief"]["title"])
                delivery["repo"] = {k: created[k] for k in ("id", "full_name", "clone_url")}
                job["repo_url"] = created["html_url"]
                self.store.save(job)
            publish.push(repo, delivery["repo"]["clone_url"], github.token)
        checkpoint()

        self._note(job, "Uruchamiam aplikację na Vercelu")
        if "project_id" not in delivery:
            delivery["project_id"] = vercel.create_project(
                name, publish.detect_framework(repo), delivery["repo"]["full_name"] if github else None
            )["id"]
            self.store.save(job)
        values = secrets.for_app(self._declared(job))
        vercel.set_env(delivery["project_id"], values)
        delivery["env"] = sorted({*delivery.get("env", ()), *values})
        if github:
            source = {"gitSource": {
                "type": "github", "repoId": delivery["repo"]["id"], "ref": publish.BRANCH, "sha": sha,
            }}
        else:
            files = []
            for path in publish.tracked_files(repo):
                checkpoint()
                data = (repo / path).read_bytes()
                files.append({"file": path, "sha": vercel.upload(data), "size": len(data)})
            source = {"files": files}
        deployment_id = vercel.deploy(name, delivery["project_id"], source)
        deployment = vercel.wait(deployment_id, checkpoint, secrets.redact)
        url = vercel.public_url(delivery["project_id"], deployment)
        self._note(job, "Sprawdzam działanie pod publicznym adresem")
        status = publish.health_check(url, checkpoint)
        self._record_deployment(job, url, sha, status)
        job.update(phase="done", status="done", url=url)
        self._say(job, "live", job["summary"] or "", url=url)

    # ---- helpers ------------------------------------------------------

    def _turn(self, job: dict, secrets: Secrets, agent: Agent, schema: dict, tools: str) -> dict:
        remaining = job["max_usd"] - job["cost_usd"]
        if remaining < MIN_TURN_USD:
            raise FactoryError("Osiągnięto limit kosztów projektu. Wznów z wyższym limitem.")
        prompt = job["inbox"] or "Continue the interrupted work from its current state."
        try:
            turn = agent.run(
                cwd=self._work(job), prompt=prompt, schema=schema, secrets=secrets,
                session_id=job["session_id"], model=os.environ.get("FACTORY_MODEL") or DEFAULT_MODEL,
                max_usd=remaining, tools=tools, on_activity=lambda: self._track(job),
            )
        except AgentFailed as error:
            self._account(job, error.turn)
            raise
        self._account(job, turn)
        job["inbox"] = None
        return turn.output

    @staticmethod
    def _account(job: dict, turn) -> None:
        # A resumed session reports its running total; if an interrupted process lost
        # that total, the report starts over and has to be added instead.
        cost = turn.session_cost_usd
        job["cost_usd"] = round(cost if cost >= job["cost_usd"] else job["cost_usd"] + cost, 4)
        job["session_id"] = turn.session_id

    def _nudge(self, job: dict, message: str) -> None:
        job["nudges"] += 1
        if job["nudges"] > MAX_VERIFY_NUDGES:
            raise FactoryError(message)
        self._changed(job)

    def _track(self, job: dict) -> None:
        if job["phase"] != "build":
            return
        folder = self._work(job) / "context/projects" / job["id"]
        for artifact, message in CHANGE_MILESTONES if job["url"] else MILESTONES:
            if self._fresh(job, folder / artifact):
                self._note(job, message)

    @staticmethod
    def _fresh(job: dict, path: Path) -> bool:
        """The artifact was written in this round, not left over from an earlier one."""
        return path.is_file() and path.stat().st_mtime >= job["round_started"] - CLOCK_SLACK_S

    @staticmethod
    def _say(job: dict, kind: str, text: str = "", **extra) -> None:
        job["timeline"].append({"time": time.time(), "kind": kind, "text": text, **extra})

    def _note(self, job: dict, message: str) -> None:
        """Report a step, once per round of work."""
        for entry in reversed(job["timeline"]):
            if entry["kind"] != "step":
                break
            if entry["text"] == message:
                return
        self._say(job, "step", message)
        self._changed(job)

    def _changed(self, job: dict) -> None:
        self.store.save(job)
        self.on_change(job)

    def _queue(self, job: dict, message: str) -> None:
        job.update(status="ready", questions=[], inbox=message)
        self.store.save(job)

    @staticmethod
    def _expect(job: dict, status: str, *phases: str) -> None:
        if job["status"] != status or job["phase"] not in phases:
            raise FactoryError("Ta czynność nie jest teraz dostępna dla tego projektu.")

    def _work(self, job: dict) -> Path:
        return self.store.path(job["id"]) / "work"

    @staticmethod
    def _declared(job: dict) -> set[str]:
        return {e["name"] for e in job["brief"]["env"]}

    @staticmethod
    def _clients(job: dict, secrets: Secrets):
        github = None
        if job["brief"]["hosting"]["provider"] == "vercel-github":
            github = publish.GitHub(secrets.platform("GITHUB_TOKEN"))
        return github, publish.Vercel(
            secrets.platform("VERCEL_TOKEN"), secrets.platform("VERCEL_TEAM_ID"))

    @staticmethod
    def _brief_problem(brief: dict) -> str | None:
        if not publish.valid_name(brief["hosting"]["project_name"]):
            return "`hosting.project_name` must be lowercase kebab-case, at most 60 characters."
        used = RESERVED & {e["name"] for e in brief["env"]}
        if used:
            return f"`env` uses reserved names: {', '.join(sorted(used))}. Rename them."
        return None

    def _verification_problem(self, job: dict) -> str | None:
        work = self._work(job)
        report = work / "context/projects" / job["id"] / "verification.md"
        if not report.is_file():
            return "`verification.md` does not exist."
        if not self._fresh(job, report):
            return "`verification.md` is stale: verify the current state again and rewrite it."
        head = report.read_text(errors="replace").split("\n---", 1)[0]
        if not re.search(r"^status:\s*[\"'`]?verified[\"'`]?\s*$", head, re.MULTILINE):
            return "`verification.md` does not have `status: verified`."
        if not any((work / "app").iterdir()):
            return "`./app` is empty."
        return None

    def _record_deployment(self, job: dict, url: str, sha: str, status: int) -> None:
        """Complete the workflow's own artifacts, replacing files rather than following links."""
        folder = self._work(job) / "context/projects" / job["id"]
        if not folder.resolve().is_relative_to(self._work(job).resolve()):
            return
        today = time.strftime("%Y-%m-%d")
        hosting = job["brief"]["hosting"]
        documents = {"deployment.md": f"""---
project_id: {job['id']}
status: deployed
provider: vercel
url: {url}
revision: {sha}
updated: {today}
---

## Deployment target

Vercel project `{hosting['project_name']}` ({hosting['provider']}), branch `{publish.BRANCH}`, production.

## Approved action

The user approved this target together with the brief.

## Deployment result

Vercel reported READY for revision `{sha}`.

## Health evidence

GET {url} returned HTTP {status}.

## Follow-up work

None recorded.
"""}
        intake = folder / "intake.md"
        if intake.is_file() and not intake.is_symlink():
            documents["intake.md"] = re.sub(
                r"^status:.*$", "status: deployed", intake.read_text(errors="replace"),
                count=1, flags=re.MULTILINE)
        for name, content in documents.items():
            temporary = folder / f".{name}.{random.token_hex(4)}"
            temporary.write_text(content)
            account = agent_account()
            if account:
                os.chown(temporary, account.pw_uid, account.pw_gid)
            temporary.replace(folder / name)


def public_view(job: dict) -> dict:
    return {field: job.get(field) for field in PUBLIC_FIELDS}
