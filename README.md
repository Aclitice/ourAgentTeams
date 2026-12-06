# ourAgentTeams

**0.2** · [Worker evaluation, evidence routing and release guide (Chinese)](docs/evidence-release.md). Start with `ouragentteams eval --help`.

My blog : [https://aclitice.com](https://aclitice.com)

**Run a local AI “team” from your terminal**  
[中文](README_CN.md) | **English**

---

## What it is

**ourAgentTeams** is a command-line assistant for **multi-step work**: you describe what you want once; the app breaks it into pieces, routes each piece to a suitable model, tracks progress, and returns a **single final answer** — without you managing prompts for every sub-step.

The orchestration runs on your machine. The **leader**, workers and evaluation roles share configurable Ollama, OpenAI-compatible or LiteLLM model adapters. You can stay **fully local**, or **add cloud API models** when you need stronger or specialized workers. Orchestration stays on your side; sensitive text is not sent to the cloud until you choose API workers (and even then optional redaction helps).

---

## What you can use it for

- **Software & writing** — specs, refactors, docs, API design, boilerplate in chunks the system merges for you  
- **Research-style tasks** — breakdowns, comparisons, structured reports (with optional retrieval from past runs)  
- **Day-to-day questions** — interactive **Single** mode routes each message to a reasonable local model; **Team** mode is for bigger jobs you want planned and executed step-by-step  
- **Cost-aware workflows** — mix **free local** models with **paid APIs** only where it matters; budget caps in config

---

## What you get

- **Interactive CLI** — default session: chat with routing, or type `/team …` for full team planning + execution  
- **One-shot tasks** — `ouragentteams ask "…"` for non-interactive runs (scripts, CI, automation)
- **Privacy helpers** — scan for common secrets before sending text to external providers  
- **Model memory & reports** — learn which models pay off; optional savings hints  
- **Bounded tools** — read project files, inspect Git history, and create an explicitly authorized draft; **RAG** over past task text when enabled

---

## Requirements


|            |                                                                                                                            |
| ---------- | -------------------------------------------------------------------------------------------------------------------------- |
| **Ollama** | Install and run on the same machine you use the CLI; pull at least the model set in `config/config.yaml` as `leader.model` |
| **Python** | 3.11+                                                                                                                      |


---

## Install and initialize

Python 3.11+ and a running model server are required. A single model is enough.
Install this development branch in an isolated environment (not yet a stable release):

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install "git+https://github.com/Aclitice/ourAgentTeams.git@feature/evidence-driven-team"
export OURAGENTTEAMS_LOCAL_ONLY=1
ouragentteams init
ouragentteams doctor --infer
ouragentteams ask "Introduce your team in three sentences"
```

`init` discovers local model IDs and lets you choose a Leader and additional workers.
It never downloads models or overwrites an existing configuration silently. Default installed
state is `~/.ouragentteams`; set `OURAGENTTEAMS_HOME` before any command to isolate teams.
For a source checkout: `pip install -e .`, then use a separate `OURAGENTTEAMS_HOME`.
On Windows activate `.venv\Scripts\Activate.ps1` and set environment variables with `$env:NAME="value"`.

The core install does not include model weights, LiteLLM, Chroma or Presidio. See
[setup, model adapters, team roles and first file task](docs/getting-started.md) for
non-interactive initialization, OpenAI-compatible servers, remote API credentials,
optional extras and diagnostics. [Goal execution and resume](docs/goal-execution.md)
describes bounded continuous work and acceptance.

---

## How to use

After install, the `ouragentteams` command is on your `PATH` (same environment where you ran `pip install -e .`).

### Start with one task

```bash
ouragentteams status
ouragentteams config verify --infer
ouragentteams ask "Read facts.txt and write a release draft" --workspace . --draft release.md
```

`ask` chooses a direct answer, clarification (exit 2), delegation, or a team plan.
File delivery is checked against an actual write receipt. An existing draft is kept and a new `.v2` file is created.
Use `chat` for multi-turn clarification. In chat, `/status`, `/workspace PATH`, `/draft FILE`, `/leader MODEL`,
`/remember TEXT`, `/preferences`, `/confirm ID`, and `/forget ID` expose the current scope and controls.
Use `sessions list` to find paused work and `resume ID --retry-failed` to retry failures while preserving successful steps.

### Step 1: Start interactive session

```bash
ouragentteams
```

- **Single mode (default)** — normal chat; leader routes each turn to a suitable model.
- **Team mode** — type `/team <task>` for plan + multi-worker execution.
- In-session helpers: `/help`, `/mode`, `/clear`, `/exit`.

Equivalent command:

```bash
ouragentteams chat
```

### Step 2: Run explicit team tasks (non-interactive)

```bash
ouragentteams start "Your task in natural language"
```

Useful for scripts/automation or non-TTY environments.

### Step 3: Manage Leader model

List local models (from Ollama):

```bash
ouragentteams leader list
```

Set Leader model and persist to config:

```bash
ouragentteams leader use qwen3.5:4b
```

Quick switch via option-style command:

```bash
ouragentteams leader switch --model qwen3.5:4b --persist
# Inside chat, use /leader qwen3.5:4b for an actual session-only switch.
```

### Step 4: Manage workers (CRUD-style)

List workers:

```bash
ouragentteams config list-workers
```

Add a local worker:

```bash
ouragentteams config add-worker --model gemma4:e2b --local
```

Add an API worker:

```bash
ouragentteams config add-worker --model gpt-4o --key-env OPENAI_API_KEY --strengths "coding,analysis"
```

Remove a worker:

```bash
ouragentteams config remove-worker --model gpt-4o
```

> Update without removing a worker: `ouragentteams config update-worker gemma4:e2b --detect-revision --strengths writing`.
> A changed deployment revision invalidates its old evidence; rerun evaluations before publishing its capability profile.

Verify connectivity for leader + all workers:

```bash
ouragentteams config verify
```

### Step 5: Useful ops

```bash
ouragentteams reload    # reload config.yaml
ouragentteams report    # model performance summary
ouragentteams --help    # all commands
```

---

## Project layout (quick map)


| Path                 | Purpose                                              |
| -------------------- | ---------------------------------------------------- |
| `config/config.yaml` | Leader model, workers, budget, privacy               |
| `data/`              | Sessions, history, vector store (created at runtime) |
| `DEVELOPER_GUIDE.md` | Deep docs for developers                             |


---

## Tests

```bash
pip install pytest
pytest -q
```

---

## License

[MIT](LICENSE) — see the `LICENSE` file in the repository root.
## Persistent goals

`start` and delegated/team tasks now support acceptance checks, bounded repairs, and checkpoint recovery. See the [goal execution guide](docs/goal-execution.md) for runnable examples, budgets, clarification, and file recovery guarantees.
