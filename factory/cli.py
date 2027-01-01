"""Command line front end: describe a project, answer a few questions, get a link."""

from __future__ import annotations

import argparse
import getpass
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

from factory import FactoryError
from factory import secrets as secret_store
from factory.agent import has_model_access
from factory import publish
from factory.engine import Engine, Store
from factory.secrets import KEY_HELP, Secrets, parse_env

MIN_NODE = 22
STATUS = {
    "ready": "wstrzymany", "running": "w toku", "waiting": "czeka na Ciebie",
    "failed": "zatrzymany", "done": "gotowy",
}


def ask(prompt: str) -> str:
    return input(prompt).strip()


def load_secrets(args) -> Secrets:
    values: dict[str, str] = {}
    if args.env_file:
        try:
            values = parse_env(Path(args.env_file).read_text())
        except OSError as error:
            raise FactoryError(f"Nie można odczytać {args.env_file}: {error.strerror}") from None
        except ValueError as error:
            raise FactoryError(f"{args.env_file}: {error}") from None
    return Secrets(values)


def ask_missing(engine: Engine, job: dict, secrets: Secrets) -> None:
    described = {e["name"]: e["description"] for e in job["brief"]["env"]}
    described.update(KEY_HELP)
    for name in engine.missing_env(job, secrets):
        print(f"\n{name}: {described.get(name, '')}")
        while not (value := getpass.getpass("  wartość (niewidoczna): ").strip()):
            pass
        secrets.user[name] = value


def show_brief(brief: dict) -> None:
    print(f"\n=== {brief['title']} ===\n{brief['summary']}")
    for heading, items in (
        ("Jak to działa", brief["user_flow"]), ("Funkcje", brief["features"]),
        ("Poza zakresem", brief["non_goals"]),
    ):
        if items:
            print(f"\n{heading}:")
            print("\n".join(f"  - {item}" for item in items))
    hosting = brief["hosting"]
    print(f"\nWygląd: {brief['design']}\nTechnologia: {brief['stack']}")
    if brief["env"]:
        print("\nZmienne środowiskowe:")
        for entry in brief["env"]:
            optional = "" if entry["required"] else " (opcjonalna)"
            print(f"  - {entry['name']}{optional}: {entry['description']}")
    provider = hosting["provider"]
    print("\nCo powstanie:")
    if "GITHUB_TOKEN" in publish.PROVIDER_KEYS[provider]:
        kind = "prywatne" if hosting["repo_private"] else "PUBLICZNE"
        print(f"  - nowe {kind} repozytorium GitHub: {hosting['project_name']}")
    if provider in publish.SELF_PUBLISHED:
        print("  - gotowy kod z instrukcją; aplikację publikujesz samodzielnie")
    else:
        print(f"  - nowy projekt {provider.split('-')[0].capitalize()}: {hosting['project_name']}, z publicznym linkiem")
        print(f"  - koszt hostingu: {hosting['monthly_cost']}")


def choose_design(engine: Engine, job: dict) -> None:
    options = engine.store.mockups(job["id"])
    print("\nPropozycje głównego ekranu (otwórz pliki w przeglądarce):")
    for option in options:
        # Opened outside the factory page, so the file carries its own restrictions.
        path = engine.store.path(job["id"]) / f"makieta-{option['id']}.html"
        path.write_text(
            "<!doctype html><meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; img-src data:; "
            "style-src 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com\">"
            + option["html"])
        print(f"\n{option['id']}. {option['name']}: {option['description']}\n   {path.as_uri()}")
    print("\nElementy możesz poprzestawiać w wersji przeglądarkowej (polecenie `faustyna`).")
    reply = ask("Wpisz numer, aby wybrać, albo napisz, jakie propozycje wolisz: ")
    if reply in {option["id"] for option in options}:
        engine.choose_design(job, reply)
    elif reply:
        engine.redesign(job, reply)


def interact(engine: Engine, job: dict, secrets: Secrets) -> None:
    """Handle one point where the project waits for the user."""
    if job["phase"] == "deploy":
        ask_missing(engine, job, secrets)
        engine.supply(job, secrets)
        return
    if job["phase"] == "design":
        choose_design(engine, job)
        return
    if job["phase"] == "approval":
        show_brief(job["brief"])
        reply = ask("\nWpisz `tak`, aby zbudować, albo napisz, co zmienić: ")
        if reply.lower() == "tak":
            ask_missing(engine, job, secrets)
            engine.approve(job, secrets)
        elif reply:
            engine.revise(job, reply)
        return
    answers = {}
    print("\nKilka pytań (Enter = propozycja):")
    for number, question in enumerate(job["questions"], 1):
        print(f"\n{number}. {question['question']}")
        for index, option in enumerate(question["options"], 1):
            print(f"   {index}) {option}")
        reply = ask(f"   [{question['suggestion']}] > ")
        if reply.isdigit() and 1 <= int(reply) <= len(question["options"]):
            reply = question["options"][int(reply) - 1]
        answers[question["id"]] = reply
    engine.answer(job, answers)


def drive(engine: Engine, job: dict, secrets: Secrets) -> int:
    signal.signal(signal.SIGTERM, lambda *_: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        while job["status"] in ("ready", "waiting"):
            if job["status"] == "ready":
                engine.advance(job, secrets)
                continue
            try:
                interact(engine, job, secrets)
            except FactoryError as error:
                print(f"\n{error}", file=sys.stderr)
                if job["phase"] != "approval":
                    return 1
                # Most likely a bad credential: ask for the delivery tokens again.
                for name in publish.PROVIDER_KEYS[job["brief"]["hosting"]["provider"]]:
                    secrets.user.pop(name, None)
    except (KeyboardInterrupt, EOFError):
        if job["status"] == "running":
            job.update(status="failed", error="Przerwano.")
            engine.store.save(job)
        print(f"\nWstrzymano. Aby wrócić: faustyna resume {job['id']}", file=sys.stderr)
        return 130
    if job["status"] == "done":
        folder = engine.store.path(job["id"]) / "repo"
        print(f"\nGotowe: {job['url'] or folder}\n{job['summary'] or ''}".rstrip())
        if job["repo_url"]:
            print(f"Kod:    {job['repo_url']}")
        return 0
    print(f"\n{job['error']}\nAby wznowić: faustyna resume {job['id']}", file=sys.stderr)
    return 1


def node_major() -> int:
    try:
        version = subprocess.run(["node", "--version"], capture_output=True, text=True, timeout=20).stdout
        return int(version.strip().lstrip("v").split(".")[0])
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0


def prepare_path() -> None:
    """Find Claude Code before the shell is reloaded, and use our own Node.js if the computer has none or an old one."""
    path = os.environ.get("PATH", os.defpath)
    own = Path(sys.prefix) / "bin"
    if (own / "node").exists() and node_major() < MIN_NODE:
        path = f"{own}{os.pathsep}{path}"
    os.environ["PATH"] = f"{path}{os.pathsep}{Path.home() / '.local/bin'}"


def log_in() -> None:
    """Offer the Claude login on first start. Declining is fine: the page also takes an API key."""
    if sys.stdin.isatty() and not has_model_access(Secrets({})):
        print("Zaloguj się na swoje konto Claude. Zaraz otworzy się przeglądarka.", flush=True)
        try:
            subprocess.run(["claude", "auth", "login"])
        except KeyboardInterrupt:
            print()


def preflight() -> None:
    prepare_path()
    missing = [name for name in ("claude", "git", "node", "npm") if not shutil.which(name)]
    if missing:
        raise FactoryError(
            f"Brakuje programów: {', '.join(missing)}. Zainstaluj je i spróbuj ponownie.")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="faustyna", description="Od pomysłu do działającej aplikacji z linkiem.")
    commands = parser.add_subparsers(
        dest="command", title="polecenia", description="Bez polecenia otwiera fabrykę w przeglądarce.")
    new = commands.add_parser("new", help="zbuduj nowy projekt")
    new.add_argument("idea", nargs="?", help="co chcesz zbudować")
    resume = commands.add_parser("resume", help="wróć do wstrzymanego projektu")
    resume.add_argument("id")
    change = commands.add_parser("change", help="zmień opublikowaną aplikację")
    change.add_argument("id")
    change.add_argument("request", nargs="?", help="co zmienić")
    for command in (new, resume, change):
        command.add_argument("--env-file", help="plik .env ze zmiennymi środowiskowymi")
        command.add_argument("--max-usd", type=float, help="limit kosztu modelu w USD")
    commands.add_parser("list", help="pokaż projekty")
    serve = commands.add_parser("serve", help="uruchom aplikację webową na serwerze")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command is None:
            preflight()
            secret_store.open_vault()
            log_in()
            from factory.server import open_local
            open_local()
            return 0
        if args.command == "serve":
            preflight()
            from factory.server import serve
            serve(args.host, args.port)
            return 0
        store = Store()
        if args.command == "list":
            for job in store.all():
                print(f"{job['id']}  {STATUS[job['status']]}  {job['url'] or ''}".rstrip())
            return 0
        preflight()
        secret_store.open_vault()
        seen = 0

        def report(job: dict) -> None:
            nonlocal seen
            for entry in job["timeline"][seen:]:
                if entry["kind"] == "step":
                    print(f"• {entry['text']}...", flush=True)
            seen = len(job["timeline"])

        engine = Engine(store, report)
        secrets = load_secrets(args)
        if not has_model_access(secrets):
            print("Brak dostępu do Claude. Zaloguj się (`claude auth login`) albo podaj klucz API.")
            secrets.user["ANTHROPIC_API_KEY"] = getpass.getpass("ANTHROPIC_API_KEY (niewidoczny): ").strip()
        if args.command == "new":
            job = engine.create(args.idea or ask("Co chcesz zbudować? "), secrets, args.max_usd)
            print(f"Projekt {job['id']}")
        else:
            try:
                job = store.load(args.id)
            except KeyError:
                raise FactoryError(f"Nie ma projektu {args.id}.") from None
            seen = len(job["timeline"])
            if job["status"] == "running":  # left behind by a killed process
                job["status"] = "failed"
            if args.command == "change":
                engine.change(job, args.request or ask("Co zmienić? "))
            elif job["status"] == "failed":
                engine.resume(job, args.max_usd)
        return drive(engine, job, secrets)
    except FactoryError as error:
        print(error, file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        return 130
