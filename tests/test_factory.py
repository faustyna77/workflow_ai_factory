import hashlib
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from factory import FactoryError, prompts, publish
from factory.vault import Vault
from factory.engine import Engine, MissingEnv, Store, make_id, public_view
from factory import secrets as secret_store
from factory.secrets import Secrets, parse_env

FAKE_CLAUDE = r'''#!/usr/bin/env python3
import json, os, pathlib, sys
if sys.argv[1:] == ["auth", "status"]:
    print(json.dumps({"loggedIn": (pathlib.Path(os.environ["HOME"]) / "logged-in").exists()}))
    sys.exit()
prompt = sys.stdin.read()
root = pathlib.Path(os.environ["HOME"])
with (root / "calls.jsonl").open("a") as f:
    f.write(json.dumps({"argv": sys.argv[1:], "env": dict(os.environ), "prompt": prompt}) + "\n")
steps = json.loads((root / "script.json").read_text())
step = steps.pop(0)
(root / "script.json").write_text(json.dumps(steps))
for name, content in step.get("files", {}).items():
    path = pathlib.Path(name.replace("PROJECT", next(iter(root.glob("data/*"))).name))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
result = {"type": "result", "subtype": "success", "session_id": "s1", "total_cost_usd": step.get("cost", 1)}
if "output" in step:
    result["structured_output"] = step["output"]
result.update(step.get("result", {}))
print(json.dumps({"type": "system"}))
print(json.dumps(result), flush=True)
if step.get("hang"):
    import time; time.sleep(60)
'''


def brief(provider="vercel-github", env=()):
    return {
        "title": "Kawa", "summary": "s", "user_flow": ["a"], "features": ["b"], "non_goals": ["c"],
        "design": "d", "stack": "Vite", "env": list(env),
        "hosting": {"provider": provider, "project_name": "kawa", "repo_private": True,
                    "region": "fra1", "monthly_cost": "0"},
    }


ASK = {"output": {"status": "questions", "questions": [
    {"id": "q1", "question": "Hosting?", "options": ["Vercel"], "suggestion": "Vercel przez GitHub"}]}}
PAGE = "<!doctype html><html><head></head><body><h1 data-block='a'>A</h1><p data-block='b'>B</p><p data-block='c'>C</p></body></html>"


def looks(*pages):
    return {"output": {"options": [{"name": f"W{i}", "description": "d", "html": page} for i, page in enumerate(pages, 1)]}}


LOOKS = looks(PAGE, PAGE, PAGE)
VERIFIED = {
    "files": {
        "app/package.json": '{"devDependencies": {"vite": "1"}}', "app/index.html": "<h1>ok</h1>",
        "app/.env": "X=1", "app/node_modules/x/index.js": "x",
        "context/projects/PROJECT/intake.md": "---\nproject_id: x\nstatus: verified\n---\n",
        "context/projects/PROJECT/verification.md": "---\nproject_id: x\nstatus: verified\n---\n",
    },
    "output": {"status": "verified", "summary": "Działa."},
}


class Cloud(BaseHTTPRequestHandler):
    """Stands in for GitHub, Vercel and the deployed site."""

    def log_message(self, *args):
        pass

    def do_PUT(self):
        self._handle()

    def _handle(self):
        state = self.server.state
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        path, method = self.path.split("?")[0], self.command
        body = json.loads(raw) if raw and self.headers.get("Content-Type") == "application/json" else raw
        state["calls"].append((method, path, body))
        code, reply = 200, {}
        if path == "/user":
            reply = {"login": "ala", "id": 7}
        elif path == "/user/repos":
            if state.get("repo_exists"):
                code, reply = 422, {"message": "exists"}
            else:
                reply = {"id": 42, "full_name": "ala/kawa", "clone_url": state["remote"],
                         "html_url": "https://github.com/ala/kawa"}
        elif path == "/v11/projects":
            reply = {"id": "prj"}
        elif path == "/v13/deployments":
            reply = {"id": "dpl"}
        elif path == "/v13/deployments/dpl":
            reply = {"readyState": state["states"].pop(0), "alias": []}
        elif path == "/v3/deployments/dpl/events":
            reply = [{"created": 1, "text": "Error: boom vercel-token-123"}]
        elif path == "/v9/projects/prj/domains":
            reply = {"domains": [{"name": "kawa.vercel.app", "verified": True}]}
        elif path == "/sites":
            if body["name"] == state.get("taken"):
                code, reply = 422, {"errors": {"name": ["taken"]}}
            else:
                reply = {"id": "site", "ssl_url": f"https://{body['name']}.netlify.app"}
        elif path == "/sites/site/deploys":
            reply = {"id": "d1", "required": sorted(set(body["files"].values()))}
        elif path == "/deploys/d1":
            reply = {"state": "ready"}
        elif path == "/accounts":
            reply = {"result": [{"id": "acc"}]}
        elif path == "/accounts/acc/workers/subdomain":
            reply = {"result": {"subdomain": "ala"}}
        elif path == "/accounts/acc/workers/scripts":
            reply = {"result": [{"id": state.get("taken")}]}
        elif path.endswith("/assets-upload-session"):
            reply = {"result": {"jwt": "session-jwt", "buckets": [[f["hash"]] for f in body["manifest"].values()]}}
        elif path.endswith("/assets/upload"):
            state["uploads"] = state.get("uploads", 0) + 1
            state["upload_token"] = self.headers["Authorization"]
            reply = {"result": {"jwt": "done-jwt"} if state["uploads"] == 2 else {}}
        data = json.dumps(reply).encode()
        self.send_response(code)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = _handle


class FactoryCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "bin").mkdir()
        (self.root / "bin/claude").write_text(FAKE_CLAUDE)
        (self.root / "bin/claude").chmod(0o755)
        self.remote = self.root / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.remote], check=True)

        server = ThreadingHTTPServer(("127.0.0.1", 0), Cloud)
        self.cloud = server.state = {"calls": [], "remote": str(self.remote), "states": ["BUILDING", "READY"]}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_port}"

        environment = {"HOME": str(self.root), "PATH": f"{self.root}/bin:{os.environ['PATH']}"}
        for patch in (
            mock.patch.dict(os.environ, environment),
            mock.patch.multiple(publish, GITHUB_API=base, VERCEL_API=base, NETLIFY_API=base,
                                CLOUDFLARE_API=base, POLL_S=0),
            mock.patch.object(publish, "health_check", return_value=200),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        for name in ("ANTHROPIC_API_KEY", "GITHUB_TOKEN", "VERCEL_TOKEN", "FACTORY_AGENT_USER"):
            os.environ.pop(name, None)
        self.engine = Engine(Store(self.root / "data"))
        self.secrets = Secrets({"GITHUB_TOKEN": "github-token-123", "VERCEL_TOKEN": "vercel-token-123",
                                "ANTHROPIC_API_KEY": "anthropic-key-123", "DATABASE_URL": "postgres://secret"})

    def script(self, *steps):
        (self.root / "script.json").write_text(json.dumps(steps))

    def agent_calls(self):
        return [json.loads(line) for line in (self.root / "calls.jsonl").read_text().splitlines()]

    def ready(self, **kwargs):
        return {"output": {"status": "ready", "brief": brief(**kwargs)}}

    def approved(self, *steps, **kwargs):
        self.script(self.ready(**kwargs), LOOKS, *steps)
        job = self.engine.create("Apka o kawie", self.secrets)
        self.engine.advance(job, self.secrets)
        self.assertEqual((job["phase"], job["status"]), ("design", "waiting"), job["error"])
        (self.root / "data" / job["id"] / "work/context/projects" / job["id"]).mkdir(parents=True, exist_ok=True)
        self.engine.choose_design(job, "1")
        self.assertEqual((job["phase"], job["status"]), ("approval", "waiting"), job["error"])
        self.engine.approve(job, self.secrets)
        return job


class EngineTests(FactoryCase):
    def test_idea_to_live_link_through_github(self):
        self.script(ASK, self.ready(), {**LOOKS, "files": {"context/projects/PROJECT/interview.md": "x"}}, {**VERIFIED, "cost": 3})
        job = self.engine.create("Apka o kawie", self.secrets)
        self.engine.advance(job, self.secrets)
        self.assertEqual((job["phase"], job["status"]), ("interview", "waiting"))
        self.engine.answer(job, {"q1": ""})
        self.engine.advance(job, self.secrets)
        arranged = PAGE.replace("<h1 data-block='a'>A</h1>", "")
        self.engine.choose_design(job, "2", arranged)
        self.engine.approve(job, self.secrets)
        self.engine.advance(job, self.secrets)

        self.assertEqual(job["status"], "done", job["error"])
        self.assertEqual(job["url"], "https://kawa.vercel.app")
        self.assertEqual(job["cost_usd"], 3)
        self.assertIn("Vercel przez GitHub", self.agent_calls()[1]["prompt"])
        self.assertIn("--resume", self.agent_calls()[1]["argv"])
        files = subprocess.run(["git", "ls-tree", "-r", "--name-only", "main"], cwd=self.remote,
                               capture_output=True, text=True).stdout.split()
        self.assertEqual(files, ["index.html", "package.json"])
        calls = {path: body for _, path, body in self.cloud["calls"]}
        self.assertEqual(calls["/v11/projects"]["framework"], "vite")
        self.assertEqual(calls["/v13/deployments"]["gitSource"]["repoId"], 42)
        self.assertEqual([e["key"] for e in calls["/v10/projects/prj/env"]], ["DATABASE_URL"])
        records = self.root / "data" / job["id"] / "work/context/projects" / job["id"]
        self.assertIn("status: deployed", (records / "deployment.md").read_text())
        self.assertEqual((records / "approved-mockup.html").read_text(), arranged)
        self.assertIn("approved-mockup.html", self.agent_calls()[3]["prompt"])
        self.assertIn("status: deployed", (records / "intake.md").read_text())

    def test_secrets_reach_neither_agent_nor_disk(self):
        job = self.approved(VERIFIED)
        self.engine.advance(job, self.secrets)
        self.assertEqual(job["status"], "done", job["error"])
        for call in self.agent_calls():
            self.assertEqual(call["env"]["ANTHROPIC_API_KEY"], "anthropic-key-123")
            text = json.dumps(call)
            for value in ("github-token-123", "vercel-token-123", "postgres://secret"):
                self.assertNotIn(value, text)
        for path in (self.root / "data").rglob("*"):
            if path.is_file():
                self.assertFalse(self.secrets.found_in(path.read_bytes()), path)

    def test_direct_upload_needs_no_github(self):
        del self.secrets.user["GITHUB_TOKEN"]
        job = self.approved(VERIFIED, provider="vercel")
        self.engine.advance(job, self.secrets)
        self.assertEqual(job["status"], "done", job["error"])
        calls = {path: body for _, path, body in self.cloud["calls"]}
        self.assertNotIn("/user/repos", calls)
        self.assertIn({"file": "index.html", "sha": hashlib.sha1(b"<h1>ok</h1>").hexdigest(), "size": 11},
                      calls["/v13/deployments"]["files"])

    STATIC = {**VERIFIED, "files": {**VERIFIED["files"], "app/package.json": json.dumps({"scripts": {
        "build": "node -e \"const f=require('fs');f.mkdirSync('dist/a',{recursive:true});"
                 "f.writeFileSync('dist/index.html','<h1>gotowe</h1>');"
                 "f.writeFileSync('dist/a/x.js',JSON.stringify(process.env))\""}})}}

    def test_only_the_chosen_provider_asks_for_keys(self):
        env = [{"name": "API_KEY", "description": "x", "required": True}]
        for provider, expected in {
            "vercel-github": ["GITHUB_TOKEN", "VERCEL_TOKEN", "API_KEY"], "vercel": ["VERCEL_TOKEN", "API_KEY"],
            "netlify": ["NETLIFY_TOKEN"], "cloudflare": ["CLOUDFLARE_API_TOKEN"], "github": ["GITHUB_TOKEN"], "none": [],
        }.items():
            static = provider in publish.STATIC_PROVIDERS
            job = {"brief": brief(provider, () if static else env), "delivery": {}}
            self.assertEqual(self.engine.missing_env(job, Secrets()), expected, provider)
        self.assertEqual(set(publish.PROVIDER_KEYS), set(prompts.BRIEF["properties"]["hosting"]["properties"]["provider"]["enum"]))

    def test_netlify_gets_the_built_site(self):
        self.cloud["taken"] = "kawa"
        self.secrets = Secrets({"NETLIFY_TOKEN": "netlify-token-123"})
        job = self.approved(self.STATIC, provider="netlify")
        self.engine.advance(job, self.secrets)
        self.assertEqual(job["status"], "done", job["error"])
        self.assertRegex(job["url"], r"^https://kawa-[0-9a-f]{6}\.netlify\.app$")
        calls = {path: body for _, path, body in self.cloud["calls"]}
        self.assertEqual(sorted(calls["/sites/site/deploys"]["files"]), ["/a/x.js", "/index.html"])
        self.assertEqual(calls["/deploys/d1/files/index.html"], b"<h1>gotowe</h1>")
        self.assertNotIn(b"netlify-token-123", calls["/deploys/d1/files/a/x.js"])
        self.assertNotIn("/user/repos", calls)

    def test_cloudflare_gets_the_built_site_without_replacing_a_worker(self):
        self.cloud["taken"] = "kawa"
        self.secrets = Secrets({"CLOUDFLARE_API_TOKEN": "cloudflare-token-123"})
        job = self.approved(self.STATIC, provider="cloudflare")
        self.engine.advance(job, self.secrets)
        self.assertEqual(job["status"], "done", job["error"])
        self.assertRegex(job["url"], r"^https://kawa-[0-9a-f]{6}\.ala\.workers\.dev$")
        self.assertEqual(self.cloud["upload_token"], "Bearer session-jwt")
        script = f"/accounts/acc/workers/scripts/{job['delivery']['site']['id']}"
        put = next(body for method, path, body in self.cloud["calls"] if (method, path) == ("PUT", script))
        self.assertIn(b'"jwt": "done-jwt"', put)
        self.assertIn(("POST", script + "/subdomain", {"enabled": True}), self.cloud["calls"])

    def test_failed_production_build_goes_back_to_the_agent(self):
        self.secrets = Secrets({"NETLIFY_TOKEN": "netlify-token-123"})
        broken = {**VERIFIED, "files": {**VERIFIED["files"], "app/package.json": '{"scripts": {"build": "echo zepsute && exit 1"}}'}}
        job = self.approved(broken, self.STATIC, provider="netlify")
        self.engine.advance(job, self.secrets)
        self.assertEqual(job["status"], "done", job["error"])
        self.assertIn("zepsute", self.agent_calls()[-1]["prompt"])

    def test_code_only_needs_no_keys_and_can_be_changed(self):
        self.secrets = Secrets()
        env = [{"name": "API_KEY", "description": "x", "required": True}]
        job = self.approved(VERIFIED, {**VERIFIED, "files": {**VERIFIED["files"], "app/index.html": "nowe"}}, provider="none", env=env)
        self.assertIn("API_KEY", self.engine.store.load(job["id"])["inbox"])
        self.engine.advance(job, self.secrets)
        self.assertEqual((job["status"], job["url"], self.cloud["calls"]), ("done", None, []), job["error"])
        repo = self.root / "data" / job["id"] / "repo"
        self.assertTrue(publish.archive(repo).startswith(b"PK"))
        self.engine.change(job, "zmień")
        self.engine.advance(job, self.secrets)
        self.assertEqual((job["status"], (repo / "index.html").read_text()), ("done", "nowe"), job["error"])

    def test_github_only_pushes_the_code_and_deploys_nothing(self):
        self.secrets = Secrets({"GITHUB_TOKEN": "github-token-123"})
        job = self.approved(VERIFIED, provider="github")
        self.engine.advance(job, self.secrets)
        self.assertEqual((job["status"], job["url"], job["repo_url"]), ("done", None, "https://github.com/ala/kawa"), job["error"])
        self.assertEqual({path for _, path, _ in self.cloud["calls"]}, {"/user", "/user/repos"})

    def test_failed_deployment_goes_back_to_the_agent_with_redacted_log(self):
        self.cloud["states"] = ["ERROR", "READY"]
        job = self.approved(VERIFIED, VERIFIED)
        self.engine.advance(job, self.secrets)
        self.assertEqual(job["status"], "done", job["error"])
        prompt = self.agent_calls()[-1]["prompt"]
        self.assertIn("boom", prompt)
        self.assertNotIn("vercel-token-123", prompt)
        created = [path for _, path, _ in self.cloud["calls"]]
        self.assertEqual((created.count("/user/repos"), created.count("/v11/projects")), (1, 1))

    def test_unverified_work_is_never_deployed(self):
        claim = {"output": {"status": "verified", "summary": "trust me"}}
        job = self.approved(claim, claim, claim, claim)
        self.engine.advance(job, self.secrets)
        self.assertEqual((job["phase"], job["status"]), ("build", "failed"))
        self.assertNotIn("/user/repos", [path for _, path, _ in self.cloud["calls"]])

    def test_existing_repository_is_not_overwritten(self):
        self.cloud["repo_exists"] = True
        job = self.approved(VERIFIED)
        self.engine.advance(job, self.secrets)
        self.assertEqual((job["phase"], job["status"]), ("deploy", "failed"))
        self.cloud["repo_exists"] = False
        self.engine.resume(job)
        self.engine.advance(job, self.secrets)
        self.assertEqual(job["status"], "done", job["error"])

    def test_leaked_secret_blocks_publication(self):
        leak = {**VERIFIED, "files": {**VERIFIED["files"], "app/config.js": "github-token-123"}}
        job = self.approved(leak)
        self.engine.advance(job, self.secrets)
        self.assertIn("config.js", job["error"])
        self.assertNotIn("/user/repos", [path for _, path, _ in self.cloud["calls"]])

    def test_approval_requires_declared_variables(self):
        self.script(self.ready(env=[{"name": "API_KEY", "description": "x", "required": True}]), LOOKS)
        job = self.engine.create("x", self.secrets)
        self.engine.advance(job, self.secrets)
        self.engine.choose_design(job, "1")
        with self.assertRaises(MissingEnv) as caught:
            self.engine.approve(job, self.secrets)
        self.assertEqual(caught.exception.names, ["API_KEY"])
        self.assertEqual(job["phase"], "approval")

    def test_agent_failure_keeps_session_and_cost(self):
        self.script({"result": {"subtype": "error_max_budget_usd", "is_error": True}, "cost": 24.95})
        job = self.engine.create("x", self.secrets)
        self.engine.advance(job, self.secrets)
        self.assertEqual((job["status"], job["session_id"], job["cost_usd"]), ("failed", "s1", 24.95))
        self.engine.resume(job)
        self.engine.advance(job, self.secrets)
        self.assertIn("limit", job["error"])
        self.assertEqual(len(self.agent_calls()), 1)

    def test_cancel_stops_a_running_agent(self):
        self.script({**ASK, "hang": True, "result": {"type": "ignored"}})
        job = self.engine.create("x", self.secrets)
        worker = threading.Thread(target=self.engine.advance, args=(job, self.secrets))
        started = time.monotonic()
        worker.start()
        while not (self.root / "calls.jsonl").exists():
            time.sleep(0.02)
        self.engine.cancel(job["id"])
        worker.join(10)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(job["status"], "failed")

    def live(self, *later):
        job = self.approved(VERIFIED, *later)
        self.engine.advance(job, self.secrets)
        self.assertEqual(job["status"], "done", job["error"])
        self.cloud["states"] = ["READY"]
        return job

    def test_change_reuses_the_repository_and_project(self):
        changed = {**VERIFIED, "files": {**VERIFIED["files"], "app/index.html": "<h1>nowe</h1>"},
                   "output": {"status": "verified", "summary": "Dodano logowanie."}}
        job = self.live(changed)
        self.engine.change(job, "dodaj logowanie")
        # Values from the first deployment are already on the project.
        secrets = Secrets({k: v for k, v in self.secrets.user.items() if k != "DATABASE_URL"})
        self.engine.advance(job, secrets)
        self.assertEqual(job["status"], "done", job["error"])
        created = [path for _, path, _ in self.cloud["calls"]]
        self.assertEqual((created.count("/user/repos"), created.count("/v11/projects")), (1, 1))
        self.assertEqual(created.count("/v13/deployments"), 2)
        page = subprocess.run(["git", "show", "main:index.html"], cwd=self.remote, capture_output=True, text=True).stdout
        self.assertEqual(page, "<h1>nowe</h1>")
        self.assertIn("dodaj logowanie", self.agent_calls()[-1]["prompt"])
        self.assertEqual([e["text"] for e in job["timeline"] if e["kind"] == "live"], ["Działa.", "Dodano logowanie."])

    def test_change_needs_a_new_verification(self):
        claim = {"output": {"status": "verified", "summary": "ok"}}
        job = self.live(claim, claim, claim, claim)
        time.sleep(0.1)
        self.engine.change(job, "zmień kolor")
        self.engine.advance(job, self.secrets)
        self.assertEqual((job["status"], job["url"]), ("failed", "https://kawa.vercel.app"))
        self.assertEqual([path for _, path, _ in self.cloud["calls"]].count("/v13/deployments"), 1)

    def test_change_that_needs_a_variable_waits_for_it(self):
        new = {"name": "MAIL_KEY", "description": "x", "required": True}
        stolen = {"name": "GITHUB_TOKEN", "description": "x", "required": True}
        job = self.live({**VERIFIED, "output": {"status": "verified", "summary": "s", "new_env": [new, stolen]}})
        self.engine.change(job, "wysyłaj maile")
        self.engine.advance(job, self.secrets)
        self.assertEqual((job["phase"], job["status"]), ("deploy", "waiting"))
        self.assertEqual(self.engine.missing_env(job, self.secrets), ["MAIL_KEY"])
        with self.assertRaises(MissingEnv):
            self.engine.supply(job, self.secrets)
        self.secrets.user["MAIL_KEY"] = "m"
        self.engine.supply(job, self.secrets)
        self.engine.advance(job, self.secrets)
        self.assertEqual(job["status"], "done", job["error"])

    def test_edits_made_on_github_are_not_overwritten(self):
        job = self.live({**VERIFIED, "files": {**VERIFIED["files"], "app/index.html": "x"}})
        clone = self.root / "clone"
        subprocess.run(["git", "clone", "-q", self.remote, clone], check=True)
        subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@b", "commit", "-q", "--allow-empty", "-m", "moje"], cwd=clone, check=True)
        subprocess.run(["git", "push", "-q"], cwd=clone, check=True)
        self.engine.change(job, "x")
        self.engine.advance(job, self.secrets)
        self.assertIn("poza fabryką", job["error"])

    def test_mockup_is_adjusted_from_the_users_arrangement_and_survives_a_new_description(self):
        changed = PAGE.replace("C", "Nowe")
        self.script(self.ready(), looks(PAGE, PAGE + "<script>x</script>", PAGE), LOOKS, looks(changed), self.ready())
        job = self.engine.create("x", self.secrets)
        self.engine.advance(job, self.secrets)  # the version with a script is sent back
        self.assertEqual((job["phase"], job["status"]), ("design", "waiting"), job["error"])
        self.assertNotIn("<script", json.dumps(self.engine.store.mockups(job["id"])))
        with self.assertRaises(FactoryError):
            self.engine.choose_design(job, "1", PAGE + "<script>x</script>")
        self.engine.redesign(job, "większy przycisk", "2", PAGE.replace("A", "Moje"))
        self.engine.advance(job, self.secrets)
        self.assertIn("Moje", self.agent_calls()[-1]["prompt"])
        self.assertEqual([o["html"] for o in self.engine.store.mockups(job["id"])], [PAGE, changed, PAGE])
        self.engine.choose_design(job, "2")
        self.engine.revise(job, "inna nazwa")
        self.engine.advance(job, self.secrets)
        self.assertEqual((job["phase"], job["design"]["chosen"]), ("approval", "2"), job["error"])
        self.engine.reopen_design(job)
        self.assertEqual((job["phase"], job["status"]), ("design", "waiting"))

    def test_public_view_hides_the_inside(self):
        job = self.engine.create("x", self.secrets)
        self.assertFalse({"inbox", "session_id", "delivery"} & set(public_view(job)))


class SecretsTests(unittest.TestCase):
    def test_parse_env(self):
        self.assertEqual(
            parse_env("# c\nexport A=1\nB = 'x # y'\nC=a=b # note\nD=\n"),
            {"A": "1", "B": "x # y", "C": "a=b"})
        with self.assertRaises(ValueError) as caught:
            parse_env("A=1\nhunter2")
        self.assertNotIn("hunter2", str(caught.exception))

    def test_platform_credentials_stay_out_of_the_app(self):
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "operator"}):
            self.assertEqual(Secrets({"GITHUB_TOKEN": "g", "A": "1"}).for_app({"ANTHROPIC_API_KEY", "GITHUB_TOKEN"}),
                             {"A": "1"})
        self.assertEqual(Secrets({"ANTHROPIC_API_KEY": "u"}).for_app(set()), {})
        self.assertEqual(Secrets({"ANTHROPIC_API_KEY": "u"}).for_app({"ANTHROPIC_API_KEY"}), {"ANTHROPIC_API_KEY": "u"})

    def test_ids_are_kebab_case(self):
        for idea in ("Żółta łódź!", "3 kotki", "日本語", "a" * 90):
            self.assertRegex(make_id(idea), r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")


try:
    from fastapi.testclient import TestClient
    from factory.server import create_app
except ImportError:
    TestClient = None


@unittest.skipUnless(TestClient, "server extras are not installed")
class ServerTests(FactoryCase):
    TOKEN = "kod-dostepu-do-testow"

    def client(self):
        client = TestClient(create_app(self.TOKEN, Store(self.root / "data")))
        client.headers["Authorization"] = f"Bearer {self.TOKEN}"
        return client

    def wait(self, client, project_id):
        for _ in range(500):
            job = client.get(f"/api/projects/{project_id}").json()
            if job["status"] not in ("ready", "running"):
                return job
            time.sleep(0.02)
        self.fail("timed out")

    def test_full_flow_over_http(self):
        self.script(ASK, self.ready(), {**LOOKS, "files": {"context/projects/PROJECT/interview.md": "x"}}, VERIFIED)
        client = self.client()
        created = client.post("/api/projects", json={"idea": "Apka o kawie", "env": "ANTHROPIC_API_KEY=anthropic-key-123"})
        self.assertEqual(created.status_code, 201, created.text)
        path = f"/api/projects/{created.json()['id']}"
        self.wait(client, created.json()["id"])
        client.post(path + "/answers", json={"answers": {"q1": "Vercel"}})
        self.assertEqual(self.wait(client, created.json()["id"])["phase"], "design")
        self.assertEqual(len(client.get(path + "/mockups").json()), 3)
        self.assertEqual(client.post(path + "/design", json={"option": "9"}).status_code, 409)
        job = client.post(path + "/design", json={"option": "1"}).json()
        self.assertEqual((job["phase"], job["status"]), ("approval", "waiting"))
        self.assertEqual(job["missing_env"], ["GITHUB_TOKEN", "VERCEL_TOKEN"])
        self.assertEqual(client.post(path + "/approve", json={}).status_code, 409)
        reply = client.post(path + "/approve", json={"env": "GITHUB_TOKEN=github-token-123\nVERCEL_TOKEN=vercel-token-123"})
        self.assertEqual(reply.status_code, 200, reply.text)
        job = self.wait(client, created.json()["id"])
        self.assertEqual(job["url"], "https://kawa.vercel.app", job["error"])

    def test_local_claude_login_replaces_the_api_key(self):
        self.script(ASK)
        client = self.client()
        os.environ.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
        self.assertFalse(client.get("/api/projects").json()["model_ready"])
        self.assertEqual(client.post("/api/projects", json={"idea": "Apka"}).json()["missing_env"], ["ANTHROPIC_API_KEY"])
        (self.root / "logged-in").touch()
        self.assertTrue(client.get("/api/projects").json()["model_ready"])
        created = client.post("/api/projects", json={"idea": "Apka"})
        self.assertEqual(created.status_code, 201, created.text)
        self.assertEqual(self.wait(client, created.json()["id"])["status"], "waiting")

    def test_keys_are_stored_only_locally(self):
        self.assertEqual(self.client().post("/api/keys", json={"values": {}}).status_code, 404)
        vault = Vault.__new__(Vault)
        vault.names, vault.values, vault._backend = secret_store.PLATFORM, {}, None
        with mock.patch.object(secret_store, "vault", vault):
            app = create_app(self.TOKEN, Store(self.root / "data"), local=True)
            client = TestClient(app, headers={"Authorization": f"Bearer {self.TOKEN}"})
            self.assertEqual(client.post("/api/keys", json={"values": {"PATH": "x"}}).status_code, 422)
            client.post("/api/keys", json={"values": {"VERCEL_TOKEN": "z-magazynu"}})
            self.assertEqual(Secrets().platform("VERCEL_TOKEN"), "z-magazynu")
            listing = client.get("/api/projects")
            self.assertIn("VERCEL_TOKEN", listing.json()["preset"])
            self.assertNotIn("z-magazynu", listing.text)

    def test_access_token_is_required(self):
        client = self.client()
        client.headers["Authorization"] = "Bearer nie"
        self.assertEqual(client.get("/api/projects").status_code, 401)
        self.assertEqual(client.post("/api/projects", json={"idea": "abc"}).status_code, 401)
        self.assertEqual(client.get("/").status_code, 200)
        with self.assertRaises(FactoryError):
            create_app("krotki")

    def test_restart_marks_unfinished_work_as_resumable(self):
        job = self.engine.create("x", self.secrets)
        client = self.client()
        self.assertEqual(client.get(f"/api/projects/{job['id']}").json()["status"], "failed")
        self.assertEqual(client.get("/api/projects/..%2F..").status_code, 404)


if __name__ == "__main__":
    unittest.main()
