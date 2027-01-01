"""The black box: a resumable state machine from an idea to a live URL.

Phases: interview -> design -> approval -> build -> deploy -> done.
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
from factory.secrets import PLATFORM, Secrets

# The installed package carries its own copy; a checkout uses the files next to it.
_BUNDLE = Path(__file__).resolve().parent / "bundle"
SOURCE = _BUNDLE if _BUNDLE.is_dir() else Path(__file__).resolve().parents[1]
WORKFLOW_FILES = (".agents/skills", ".claude/skills", "context/templates")
MAX_VERIFY_NUDGES = 3
MAX_REPAIRS = 3
MIN_TURN_USD = 0.10
MAX_MOCKUP_CHARS = 200_000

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
RESERVED = set(PLATFORM) - {"ANTHROPIC_API_KEY"}
CLOCK_SLACK_S = 0.05
PUBLIC_FIELDS = (
    "id", "idea", "phase", "status", "questions", "brief", "url", "repo_url", "error",
    "cost_usd", "max_usd", "timeline", "summary", "created", "updated", "design",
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
        return {"timeline": [], "round_started": 0, "design": None, **job}

    def save(self, job: dict) -> None:
        job["updated"] = time.time()
        target = self.path(job["id"]) / "job.json"
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(job, ensure_ascii=False, indent=2))
        temporary.replace(target)

    def mockups(self, project_id: str) -> list[dict]:
        try:
            return json.loads((self.path(project_id) / "mockups.json").read_text())
        except FileNotFoundError:
            return []

    def save_mockups(self, project_id: str, options: list[dict]) -> None:
        target = self.path(project_id) / "mockups.json"
        temporary = target.with_suffix(".tmp")
        temporary.write_text(json.dumps(options, ensure_ascii=False))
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
            "session_id": None, "inbox": None, "nudges": 0, "repairs": 0, "delivery": {}, "design": None,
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

    def choose_design(self, job: dict, option: str, html: str | None = None) -> None:
        """Accept one mockup, as proposed or as rearranged by the user."""
        self._expect(job, "waiting", "design")
        options, chosen = self._option(job, option)
        if html is not None:
            if self._mockup_problem(html):
                raise FactoryError("Tej makiety nie da się zapisać. Cofnij ostatnią zmianę i spróbuj ponownie.")
            chosen["html"] = html
        self.store.save_mockups(job["id"], options)
        job["design"]["chosen"] = option
        job.update(phase="approval")
        self._say(job, "user", f"Wybieram wygląd: {chosen['name']}.")
        self.store.save(job)

    def reopen_design(self, job: dict) -> None:
        self._expect(job, "waiting", "approval")
        if job["design"]:
            job.update(phase="design")
            self.store.save(job)
        else:  # described before mockups existed
            job.update(phase="design")
            self._queue(job, prompts.mockups(job["brief"]))

    def redesign(self, job: dict, feedback: str, option: str | None = None, html: str | None = None) -> None:
        """Have one mockup changed or, without `option`, get three new ones."""
        self._expect(job, "waiting", "design")
        feedback = feedback.strip()
        if option is None:
            message = prompts.other_mockups(feedback)
        else:
            if not feedback:
                raise FactoryError("Napisz, co zmienić.")
            _, current = self._option(job, option)
            if html is not None and self._mockup_problem(html):
                raise FactoryError("Tej makiety nie da się zapisać. Cofnij ostatnią zmianę i spróbuj ponownie.")
            message = prompts.adjust_mockup(current["name"], html or current["html"], feedback)
        job["design"]["adjusting"] = option
        self._say(job, "user", feedback or "Pokaż inne propozycje.")
        self._queue(job, message)

    def approve(self, job: dict, secrets: Secrets) -> None:
        self._expect(job, "waiting", "approval")
        missing = self.missing_env(job, secrets)
        if missing:
            raise MissingEnv(missing)
        # Fail on bad credentials now rather than after an expensive build.
        github, host = self._clients(job, secrets)
        if github:
            github.user()
        if host:
            host.check()
        design = None
        if job["design"] and job["design"]["chosen"]:
            _, chosen = self._option(job, job["design"]["chosen"])
            if not self._write_records(job, {"approved-mockup.html": chosen["html"]}):
                raise FactoryError("Nie udało się zapisać makiety w folderze projektu.")
            design = f"context/projects/{job['id']}/approved-mockup.html"
        job.update(phase="build", round_started=time.time())
        self._say(job, "user", "Zatwierdzam, buduj i opublikuj.")
        own = self._provider(job) in publish.SELF_PUBLISHED
        names = sorted(self._declared(job) if own else secrets.for_app(self._declared(job)))
        self._queue(job, prompts.build(job["id"], job["brief"], names, design))

    def change(self, job: dict, request: str) -> None:
        """Reopen a live app. The published version stays up until the new one replaces it."""
        if not self._delivered(job) or job["status"] not in ("done", "failed"):
            raise FactoryError("Zmiany można zlecić, gdy aplikacja jest już gotowa.")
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
        self._expect(job, "failed", "interview", "design", "build", "deploy")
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
        """Keys for the hosting the user chose, plus the app's own variables when the factory sets them."""
        brief, provider = job["brief"], self._provider(job)
        missing = [name for name in publish.PROVIDER_KEYS[provider] if not secrets.platform(name)]
        if provider in publish.SELF_PUBLISHED:
            return missing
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
        steps = {"interview": self._interview, "design": self._design, "build": self._build, "deploy": self._deploy}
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
        job.update(questions=[], brief=brief, nudges=0)
        if job["design"] and job["design"]["chosen"]:
            # A corrected description keeps the look the user already arranged.
            job.update(phase="approval", status="waiting")
        else:
            job.update(phase="design", inbox=prompts.mockups(brief))
            self._changed(job)

    def _design(self, job: dict, secrets: Secrets, agent: Agent) -> None:
        self._note(job, "Przygotowuję makiety wyglądu")
        adjusting = (job["design"] or {}).get("adjusting")
        received = self._turn(job, secrets, agent, prompts.DESIGN_SCHEMA, "Read").get("options") or []
        wanted = 1 if adjusting else 3
        problem = next(filter(None, (self._mockup_problem(o["html"], proposed=True) for o in received)), None)
        if len(received) != wanted:
            problem = f"Expected {wanted} entries in `options`, got {len(received)}."
        if problem:
            job["inbox"] = f"The mockups are not usable: {problem} Return all requested documents again."
            self._nudge(job, "Nie udało się przygotować makiet.")
            return
        if adjusting:
            options, current = self._option(job, adjusting)
            current["html"] = received[0]["html"]
        else:
            options = [{"id": str(number), **option} for number, option in enumerate(received, 1)]
        self.store.save_mockups(job["id"], options)
        job["design"] = {
            "chosen": adjusting, "adjusting": None, "round": ((job["design"] or {}).get("round") or 0) + 1}
        job.update(status="waiting", nudges=0)

    def _build(self, job: dict, secrets: Secrets, agent: Agent) -> None:
        self._note(job, "Planuję zmianę" if self._delivered(job) else "Rozpoczynam budowę")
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
        added = [e for e in output.get("new_env") or [] if e["name"] not in known]
        if added and self._provider(job) in publish.STATIC_PROVIDERS:
            job["inbox"] = prompts.not_verified("The hosting serves static files only, so runtime variables are impossible.")
            self._nudge(job, "Ta zmiana wymaga hostingu z częścią serwerową.")
            return
        job["brief"]["env"] += added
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

        github, host = self._clients(job, secrets)
        provider = self._provider(job)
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

        if provider in publish.SELF_PUBLISHED:
            url = None
        elif provider in publish.STATIC_PROVIDERS:
            url = self._publish_static(job, host, repo, secrets, checkpoint)
        else:
            url = self._publish_vercel(job, host, github, repo, sha, secrets, checkpoint)
        if url:
            self._note(job, "Sprawdzam działanie pod publicznym adresem")
            status = publish.health_check(url, checkpoint)
            self._record_deployment(job, url, sha, status)
        delivery["done"] = True
        job.update(phase="done", status="done", url=url)
        self._say(job, "live", job["summary"] or "", url=url)

    def _publish_static(self, job: dict, host, repo: Path, secrets: Secrets, checkpoint) -> str:
        delivery = job["delivery"]
        self._note(job, "Buduję wersję produkcyjną")
        with publish.static_site(repo, checkpoint) as folder:
            files = publish.site_files(folder, secrets)
        checkpoint()
        self._note(job, f"Publikuję na {type(host).__name__}")
        if "site" not in delivery:
            delivery["site"] = host.create(job["brief"]["hosting"]["project_name"])
            self.store.save(job)
        return host.deploy(delivery["site"], files, checkpoint)

    def _publish_vercel(self, job, vercel, github, repo: Path, sha: str, secrets: Secrets, checkpoint) -> str:
        name, delivery = job["brief"]["hosting"]["project_name"], job["delivery"]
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
        return vercel.public_url(delivery["project_id"], deployment)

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
        for artifact, message in CHANGE_MILESTONES if self._delivered(job) else MILESTONES:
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
    def _provider(job: dict) -> str:
        return job["brief"]["hosting"]["provider"]

    @staticmethod
    def _delivered(job: dict) -> bool:
        return bool(job["url"] or job["delivery"].get("done"))

    def _clients(self, job: dict, secrets: Secrets):
        """The GitHub client and the hosting client, each None when the chosen hosting does not use it."""
        provider, key = self._provider(job), secrets.platform
        github = publish.GitHub(key("GITHUB_TOKEN")) if "GITHUB_TOKEN" in publish.PROVIDER_KEYS[provider] else None
        host = None
        if provider.startswith("vercel"):
            host = publish.Vercel(key("VERCEL_TOKEN"), key("VERCEL_TEAM_ID"))
        elif provider == "netlify":
            host = publish.Netlify(key("NETLIFY_TOKEN"))
        elif provider == "cloudflare":
            host = publish.Cloudflare(key("CLOUDFLARE_API_TOKEN"), key("CLOUDFLARE_ACCOUNT_ID"))
        return github, host

    def _option(self, job: dict, option: str) -> tuple[list[dict], dict]:
        options = self.store.mockups(job["id"])
        for entry in options:
            if entry["id"] == option:
                return options, entry
        raise FactoryError("Nie ma takiej makiety.")

    @staticmethod
    def _mockup_problem(html: str, proposed: bool = False) -> str | None:
        if len(html) > MAX_MOCKUP_CHARS:
            return "A document is too long."
        if re.search(r"<\s*(script|iframe|object|embed)\b", html, re.IGNORECASE):
            return "A document contains scripts or embedded content."
        if proposed and ("</html>" not in html.lower() or html.count("data-block=") < 3):
            return "A document is incomplete or its elements are not marked with `data-block`."
        return None

    @staticmethod
    def _brief_problem(brief: dict) -> str | None:
        if not publish.valid_name(brief["hosting"]["project_name"]):
            return "`hosting.project_name` must be lowercase kebab-case, at most 60 characters."
        used = RESERVED & {e["name"] for e in brief["env"]}
        if used:
            return f"`env` uses reserved names: {', '.join(sorted(used))}. Rename them."
        if brief["hosting"]["provider"] in publish.STATIC_PROVIDERS and brief["env"]:
            return ("this hosting serves static files only, so there are no runtime variables. Either redesign the app "
                    "to work without them or ask the user to choose other hosting.")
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
        """Complete the workflow's own artifacts."""
        folder = self._work(job) / "context/projects" / job["id"]
        if not folder.resolve().is_relative_to(self._work(job).resolve()):
            return
        today = time.strftime("%Y-%m-%d")
        hosting = job["brief"]["hosting"]
        documents = {"deployment.md": f"""---
project_id: {job['id']}
status: deployed
provider: {hosting['provider']}
url: {url}
revision: {sha}
updated: {today}
---

## Deployment target

Project `{hosting['project_name']}` on `{hosting['provider']}`, production.

## Approved action

The user approved this target together with the brief.

## Deployment result

The provider accepted revision `{sha}`.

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
        self._write_records(job, documents)

    def _write_records(self, job: dict, documents: dict[str, str]) -> bool:
        """Put files next to the workflow's artifacts, replacing them rather than following links."""
        folder = self._work(job) / "context/projects" / job["id"]
        if not folder.is_dir() or not folder.resolve().is_relative_to(self._work(job).resolve()):
            return False
        for name, content in documents.items():
            temporary = folder / f".{name}.{random.token_hex(4)}"
            temporary.write_text(content)
            account = agent_account()
            if account:
                os.chown(temporary, account.pw_uid, account.pw_gid)
            temporary.replace(folder / name)
        return True


def public_view(job: dict) -> dict:
    return {field: job.get(field) for field in PUBLIC_FIELDS}
