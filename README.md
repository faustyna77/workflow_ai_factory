# Faustyna Project Workflow

Project-local, portable workflow for turning either a public product inspiration or a guided discovery interview into an original product, verified implementation, and deployment record.

The portable source of truth is `.agents/skills/faustyna-workflow/SKILL.md`; `WORKFLOW.md` documents its lifecycle. Hermes-specific skill adapters live in `.hermes/skills/`.

## Fabryka: od pomysłu do linku

`faustyna` zamyka cały workflow w czarnej skrzynce. Podajesz pomysł i zmienne środowiskowe, odpowiadasz na kilka pytań (w tym: gdzie hostować), zatwierdzasz opis i dostajesz link do działającej aplikacji. Etapy workflow, prompty i artefakty zostają w środku.

```text
pomysł + zmienne → pytania → makieta → akceptacja → budowa i testy → publikacja → link
```

Przed budową dostajesz trzy makiety głównego ekranu. Wybierasz jedną, przeciągasz elementy, zmieniasz teksty i kolory, a potem zatwierdzasz. Fabryka buduje według tej makiety. Edytor jest częścią programu: nie wymaga Figmy, wtyczki ani serwera MCP.

### Czego potrzebujesz

| Zmienna | Skąd |
| --- | --- |
| Dostęp do Claude | **Subskrypcja:** lokalnie wystarczy zalogowany Claude Code (`claude auth login`), w Dockerze `CLAUDE_CODE_OAUTH_TOKEN` z `claude setup-token`. **Albo** `ANTHROPIC_API_KEY` z [Claude Console](https://platform.claude.com); ustawiony klucz ma pierwszeństwo przed subskrypcją. |

Miejsce publikacji wybierasz w pytaniach. Fabryka prosi potem tylko o klucze do niego:

| Wybór | Wynik | Klucze |
| --- | --- | --- |
| Vercel przez GitHuba | link i repozytorium | `GITHUB_TOKEN`, `VERCEL_TOKEN` |
| Vercel | link | `VERCEL_TOKEN` |
| Netlify | link; tylko aplikacje bez części serwerowej | `NETLIFY_TOKEN` |
| Cloudflare | link; tylko aplikacje bez części serwerowej | `CLOUDFLARE_API_TOKEN` |
| Tylko GitHub | repozytorium z instrukcją; publikujesz samodzielnie | `GITHUB_TOKEN` |
| Tylko kod | folder i ZIP z instrukcją; publikujesz samodzielnie | żadne |

- `GITHUB_TOKEN`: [token classic](https://github.com/settings/tokens) z `repo`.
- `VERCEL_TOKEN`: [Vercel → Tokens](https://vercel.com/account/tokens). Dla zespołu dodaj `VERCEL_TEAM_ID`.
- `NETLIFY_TOKEN`: [Netlify → Personal access tokens](https://app.netlify.com/user/applications).
- `CLOUDFLARE_API_TOKEN`: [Cloudflare → API Tokens](https://dash.cloudflare.com/profile/api-tokens), szablon „Edit Cloudflare Workers”. Przy kilku kontach dodaj `CLOUDFLARE_ACCOUNT_ID`.

Przy publikacji na Vercelu przez GitHuba zainstaluj raz [aplikację Vercel na GitHubie](https://github.com/apps/vercel) z dostępem do wszystkich repozytoriów. Bez niej Vercel nie zobaczy nowego repozytorium.

### Na swoim komputerze

```bash
pip install -e .          # wymaga: Python 3.11+, claude, git, node, npm
faustyna
```

`faustyna` otwiera fabrykę w przeglądarce. Wpisujesz pomysł i zmienne, raz odpowiadasz na pytania, zatwierdzasz i czekasz na link. Gotową aplikację możesz później zmienić przyciskiem na ekranie z linkiem; adres zostaje ten sam.

- Klucze podajesz raz. Trafiają do magazynu haseł systemu (Pęk kluczy, Menedżer poświadczeń, Secret Service). Bez takiego magazynu fabryka pamięta je do zamknięcia.
- Zamknięcie fabryki zatrzymuje budowę. Projekt można potem wznowić.

To samo z terminala:

```bash
faustyna new "Strona do rezerwacji wizyt w salonie" --env-file moje.env
faustyna change <id> "Dodaj przypomnienia SMS"
faustyna resume <id> --env-file moje.env
faustyna list
```

### Strona pobierania i instalator

```bash
python scripts/build_site.py https://twoj-adres
```

W `dist/site` powstaje statyczna strona z komendą `curl -fsSL https://twoj-adres/install.sh | bash` i paczką programu. Instalator nie korzysta z tego repozytorium. Sam pobiera Pythona, Node.js i Claude Code, jeśli ich brakuje; wymaga tylko `git`. Nową wersję wydajesz, budując stronę i publikując ją ponownie.

Paczka zawiera pliki workflow w czytelnej postaci. Na stronie ich nie widać, ale osoba techniczna znajdzie je na swoim dysku. Pełne ukrycie daje tylko wersja na serwerze.

### Na serwerze

Potrzebny jest serwer z Dockerem (VPS) albo platforma, która uruchamia `Dockerfile` ze stałymi dyskami na `/data` i `/home/agent`. Sama fabryka nie zadziała na Vercelu, bo agent pracuje dłużej, niż pozwalają jego funkcje.

```bash
cp .env.example .env      # ustaw FACTORY_ACCESS_TOKEN
docker compose up -d --build
```

Aplikacja słucha na `127.0.0.1:8000`. Wystaw ją przez reverse proxy z HTTPS, bo przesyłasz przez nią klucze. W tej wersji klucze nie są zapisywane. CLI bez instalowania Node i Claude Code:

```bash
docker compose run --rm factory faustyna new "Strona do rezerwacji wizyt w salonie"
```

### Co warto wiedzieć

- **Sekrety** nie trafiają do plików projektu ani do logów. Agent zna nazwy zmiennych, ale nie wartości; wyjątkiem jest klucz do modelu, bo na nim pracuje. Użyj osobnego klucza z limitem wydatków. Zmienne aplikacji są tylko w pamięci, więc po restarcie w trakcie budowy trzeba podać je ponownie.
- **Publikację** wykonuje zwykły kod, nie agent, i dopiero po udanej weryfikacji. Istniejące repozytoria i projekty nie są nadpisywane.
- **Subskrypcja** jest do własnego użytku. Jeśli fabryki używają inne osoby, ustaw klucz API. Po wyczerpaniu limitu subskrypcji projekt się zatrzyma i można go później wznowić.
- **Koszt** modelu ogranicza `FACTORY_MAX_USD` (domyślnie 25 USD na projekt i tyle samo na każdą późniejszą zmianę). Model zmienisz przez `FACTORY_MODEL`.
- **Dostęp** do wersji na serwerze daje jeden wspólny kod. Każdy, kto go zna, widzi wszystkie projekty i może wydawać środki z kluczy ustawionych na serwerze. To narzędzie dla Ciebie lub zaufanego zespołu, nie publiczny serwis.
- **Wersja lokalna** uruchamia agenta na Twoim koncie systemowym w trybie `auto`. Pełną izolację daje obraz Docker.

Testy: `pip install -e '.[test]' && python -m unittest discover tests`

## Portable flow

1. `start`
2. `research`
3. `shape`
4. `design`
5. `stack`
6. `plan`
7. `bootstrap`
8. `implement`
9. `verify`
10. `deploy`

In a skills-compatible host, invoke the portable skill with a stage and project ID, for example `faustyna-workflow start my-product https://example.com`.

## Hermes adapters

Hermes has a project skill for every workflow stage:

1. `faustyna-start <project-id> [public-url]`
2. `faustyna-research <project-id>`
3. `faustyna-shape <project-id>`
4. `faustyna-design <project-id>`
5. `faustyna-stack <project-id>`
6. `faustyna-plan <project-id>`
7. `faustyna-bootstrap <project-id> [application-workspace]`
8. `faustyna-implement <project-id> [phase]`
9. `faustyna-verify <project-id>`
10. `faustyna-deploy <project-id>`
11. `faustyna-autopilot <project-id> [input-file]` — orchestrator, not a lifecycle stage
12. `faustyna-interview <project-id>` — single entry point: interview, input contract, and workflow orchestration

The portable `/faustyna-workflow` skill uses the same ten stages.

Each project has durable artifacts in `context/projects/<project-id>/`. The workflow stops after every normal stage so the user can review and approve the next decision.

## Quick start — one command

From the root of a project, install the complete workflow for Hermes with one command:

```bash
npx skills add faustyna77/faustyna_workflow_v3 --skill 'faustyna-*' --agent hermes-agent --copy -y
```

It installs all 13 skills, including `faustyna-interview`, `faustyna-autopilot`, and every lifecycle stage. Trust the project once, then start a fresh Hermes session:

```bash
hermes skills trust .
```

In Hermes, project skills are not custom slash commands: slash completion only lists Hermes built-ins. Send this normal message instead:

```text
Use the faustyna-interview skill for project <project-id>. Start the full interview now.
```

The command uses the open `skills` CLI and requires Node.js 22.20 or later. For another supported host, replace `hermes-agent` with its agent ID, for example `claude-code`, `opencode`, `cursor`, or `codex`.

## Manual installation in an existing project

From the root of the project where you want to use the workflow, install the portable core, the input template, and every native adapter:

```bash
WORKFLOW_TMP="$(mktemp -d)"
git clone --depth 1 https://github.com/faustyna77/faustyna_workflow_v3.git "$WORKFLOW_TMP"

mkdir -p .hermes .claude .opencode .cursor .agents/skills context/templates
cp -R "$WORKFLOW_TMP/.hermes/skills" .hermes/
cp -R "$WORKFLOW_TMP/.claude/skills" .claude/
cp -R "$WORKFLOW_TMP/.opencode/commands" .opencode/
cp -R "$WORKFLOW_TMP/.cursor/skills" .cursor/
cp -R "$WORKFLOW_TMP/.agents/skills/faustyna-workflow" .agents/skills/
cp "$WORKFLOW_TMP/context/templates/workflow-input.md" context/templates/

rm -rf "$WORKFLOW_TMP"
```

Do not copy secrets into the workflow files. Configure credentials with each host's secure mechanism or deployment provider vault.

### Agent-specific invocation

| Agent | Native installation | Start the workflow |
|---|---|---|
| Hermes | `.hermes/skills/` | Run `hermes skills trust .`, start a fresh session, then send `Use the faustyna-interview skill for project <project-id>. Start the full interview now.` Hermes does not expose project skills as custom `/faustyna-*` commands. |
| Claude Code | `.claude/skills/` | Start or restart Claude Code, then run `/faustyna-interview <project-id>`. Every `/faustyna-*` stage is also available. |
| OpenCode | `.opencode/commands/` plus `.agents/skills/faustyna-workflow/` | Start or reload OpenCode, then run `/faustyna-interview <project-id>`. The command loads the portable workflow skill; every stage command is also available. |
| Cursor | `.cursor/skills/` plus `.agents/skills/faustyna-workflow/` | In Agent chat type `/`, search for `faustyna-interview`, select it, and provide the project ID. The other `faustyna-*` skills appear the same way. |
| Codex CLI / ChatGPT Codex | `.agents/skills/faustyna-workflow/` | Use `/skills` to select `faustyna-workflow`, then request `interview <project-id>`. Codex uses its own skill selector rather than a guaranteed custom slash-command. |

## Recommended: full-interview entry point

For a new product, send this message:

`Use the faustyna-interview skill for project <project-id>. Start the full interview now.`

This is the single entry point. It asks one complete, structured interview; generates `context/projects/<project-id>/workflow-input.md` and `interview.md`; then runs autopilot through the normal contracts: intake, research, product brief, design brief, technical foundation, plan, bootstrap, implementation, verification, and deployment. It does not repeat answered questions. It stops only for a missing or contradictory required decision, a failed quality gate, or a deployment target that is not an exact authorized test/staging match.

## Brief-first autopilot

To bypass the interview only when the complete input is already known, copy `context/templates/workflow-input.md` to `context/projects/<project-id>/workflow-input.md`, fill it with the product decisions, then send:

`Use the faustyna-autopilot skill for project <project-id>.`

The autopilot creates the usual artifacts from `start` through `plan` without repeating answered questions. With `scope: through-verify` plus explicit bootstrap and implementation authorization in the input, it can continue through tests and verification. With `scope: through-deploy`, it auto-deploys only an exact authorized test/staging target; production, a mismatch, missing data, or a new paid service require a current confirmation. Its run record is `autopilot-log.md`.

## Complete `workflow-input.md` contract

The input must be complete for the requested scope. Every field below needs a concrete answer or an explicit `not-applicable` / `null` value; do not leave template placeholders, write vague goals such as “modern UI”, or put credentials in the file. If a required decision is absent or contradicts another answer, autopilot stops, writes the blocker to `autopilot-log.md`, and asks only for that decision.

Use this structure:

```text
FAUSTYNA WORKFLOW INPUT

## Source
source_mode: guided-interview | inspiration-link
source_url: <literal public URL or null>
initial_intent: <one-sentence product goal>

## Product and user
Target user: <specific user or role>
Problem: <specific problem>
Current alternative and cost: <how it is solved now and the cost>
Product premise: <what the product does>
Domain decision: <key decision the product makes>

## MVP
Main user flow: <first complete flow, step by step>
Functional requirements: <testable requirements>
Non-goals: <explicitly excluded scope>
Adapted patterns and deliberate differences: <only when using an inspiration>

## Design
Screens and navigation: <required screens and movement between them>
Components and UI states: <components; loading, error, empty, success states>
Responsive and accessibility requirements: <mobile/desktop and accessibility decisions>
Visual direction or Figma URL: <approved direction or literal Figma URL>

## Technical foundation
Frontend and runtime: <selected framework/runtime>
Backend/API and background work: <or not-applicable>
Data, auth, files, and integrations: <selected services or not-applicable>
Tests and quality gates: <commands and acceptance gates>
CI/CD and monitoring: <selected approach or not-applicable>
Hosting, region, budget, and deployment target: <all required deployment decisions>

## Autopilot scope
scope: planning | through-verify | through-deploy

## Execution authorization
bootstrap: yes | no
implementation: yes | no
application_workspace: <literal path or null>

## Test deployment authorization
deployment_environment: test | staging | production
auto_deploy: yes | no
deployment_provider: <exact provider or null>
deployment_project: <exact app/project/service identifier or null>
deployment_branch: <exact Git branch or null>
deployment_region: <exact region or null>
deployment_cost_limit: <maximum cost or null>
expected_deployment_url: <expected test/staging URL or null>
on_deployment_mismatch: stop

## Open questions and constraints
<only known open decisions, legal constraints, deadline, budget, or integrations>
```

`scope: planning` requires the discovery, product, design, and technical sections, and ends after `plan`. `scope: through-verify` additionally requires a concrete `application_workspace`, `bootstrap: yes`, `implementation: yes`, and enough technical detail to create and test the application. For `scope: through-deploy`, set `auto_deploy: yes` only for an exact test/staging target with every deployment field completed and `on_deployment_mismatch: stop`; production, a mismatch, missing data, or a new paid service require a fresh confirmation in the current conversation.

## First use

Run Hermes from this directory and trust the repository skills once:

`hermes skills trust .`

Then start a fresh Hermes session. Project-local skills are discovered from `.hermes/skills/`; request them by name in a normal message, not as a custom slash command.
