# ourAgentTeams

**0.3.0 Beta** · [First task guide (Chinese)](docs/first-task.md) · [Worker evaluation and evidence](docs/evidence-release.md)

My blog : [https://aclitice.com](https://aclitice.com)

**Run a local AI “team” from your terminal**  
[中文](README_CN.md) | **English**

---

## What it is

**ourAgentTeams** is a command-line assistant for **multi-step work**: you describe what you want once; the app breaks it into pieces, routes each piece to a suitable model, tracks progress, and returns a **single final answer** — without you managing prompts for every sub-step.

The orchestration runs on your machine. The **leader**, workers and evaluation roles share configurable Ollama, OpenAI-compatible or LiteLLM model adapters. You can stay **fully local**, or **add cloud API models** when you need stronger or specialized workers. Orchestration stays on your side; remote calls require explicitly configured API models, including a remote Leader, and pass through privacy and budget controls.

---

## What you can use it for

- **Software & writing** — specs, refactors, docs, API design, boilerplate in chunks the system merges for you  
- **Research-style tasks** — breakdowns, comparisons, structured reports (with optional retrieval from past runs)  
- **Day-to-day questions** — interactive **Single** mode routes each message to a configured model; **Team** mode is for bigger jobs you want planned and executed step-by-step
- **Cost-aware workflows** — mix **free local** models with **paid APIs** only where it matters; budget caps in config

---

## What you get

- **Interactive CLI** — default session: chat with routing, or type `/team …` for full team planning + execution  
- **One-shot tasks** — `ouragentteams ask "…"` for non-interactive runs (scripts, CI, automation)
- **Privacy helpers** — scan for common secrets before sending text to external providers  
- **Model memory & reports** — learn which models pay off; optional savings hints  
- **Bounded tools** — read project files, inspect Git history, and create an explicitly authorized draft; **RAG** over past task text when enabled

---

## Local Web workbench

After installing the feature branch, run:

```sh
ouragentteams web
```

Use the browser for guided setup, model/team configuration, task submission, progress, clarification, pause/resume, and verified file delivery. Refreshing the page does not cancel background work. The workbench shares the CLI's configuration, sessions, budgets, and quality gates. It binds only to loopback; no npm installation or frontend build is needed.

[Web workbench guide (Chinese)](docs/web-workbench.md) · Automatic plans are visible; drag-and-drop editing is not included yet.

## Start here

**[Step-by-step first task guide (Chinese): install → connect a model → build a team → deliver a file](docs/first-task.md)**

The guide includes macOS/Linux and Windows cmd instructions, virtual environment installation without pipx, model/API setup, input files, acceptance checks, and interruption recovery.

## Install the current version

**0.3.0 is a development version and has not been uploaded to PyPI.** Install the feature branch for this workflow; the older PyPI package does not provide these steps.

Requires Python 3.11+, Git, and a model service. The tested local example uses [Ollama](https://ollama.com/download). Your own OpenAI-compatible service or API is also supported; Ollama is optional. Model weights are not bundled.

If pipx and Ollama are already installed, start the Ollama service, then run:

```sh
pipx install "git+https://github.com/Aclitice/ourAgentTeams.git@feature/evidence-driven-team"
ouragentteams --version
ollama pull qwen3.5:4b
ouragentteams init
```

Without pipx, follow the [virtual environment installation steps](docs/first-task.md). Only after the PyPI release is available should new users switch to `pipx install "ouragentteams>=0.3.0"`.

`init` discovers models, recommends a small team, verifies generation, and runs a real file task with acceptance checks. It reports completion and prints the artifact path only after verified delivery. One model can initially fill several roles. Model servers and weights are not installed automatically.

## From setup to everyday use

1. Run `ouragentteams init`, choose a model or accept the recommendation, and wait for the sample delivery to pass.
2. Run `ouragentteams config list-workers` to inspect registered models. The Leader plans; roles define each step's responsibility and tools.
3. Follow [the first file task](docs/first-task.md#5-完成自己的第一个真实文件任务) to create input and acceptance files, then use `start` with `--workspace`, `--draft`, and `--acceptance`.
4. Check the `delivered` status and actual file. Use `chat` for everyday conversation and add more Workers when needed.

```text
ouragentteams chat
ouragentteams ask "Help me outline a weekly review"
ouragentteams sessions list
ouragentteams doctor
```

For a venv installation, reactivate the same environment when opening a new terminal. Keep your model server running. In chat, use `/help`, `/workspace PATH`, `/draft FILE`, and `/exit`.

Repeat `init` to continue interrupted setup. Use `resume SESSION_ID` for interrupted tasks, adding `--answer "missing information"` for clarification. Successful setup is checked without generating again; `init --recheck` explicitly starts a fresh sample. Existing drafts are preserved, and a new `.v2` file may be created: use the final reported path.

## Bring your own team

- **Local Ollama:** first initialize with `init --provider ollama --model YOUR_MODEL_ID`, using the exact installed model name.
- **Local compatible service:** supply `--provider openai-compatible --base-url URL --model MODEL`.
- **Remote API or LAN server:** explicitly use `--remote` during setup, provide credentials through an environment variable, configure actual prices and budgets, and disable LOCAL_ONLY for remote calls.
- **Additional Workers:** use `config add-worker` with optional `--roles` and `--strengths`. These labels are not verified capability scores. Register a model before selecting it with `leader use MODEL`.

MODEL/URL above are placeholders. [Complete commands and role examples](docs/first-task.md) · [Model and configuration reference](docs/getting-started.md)

## Visual workflows

Build reusable workflows in the local Web workbench: drag nodes, connect dependencies, select Workers, and define node and final acceptance. Versioned templates run on the existing engine with live node progress and checkpoint recovery. [Workflow guide](docs/visual-workflows.md).

## Validation and limits

196 offline regression tests pass. Linux/macOS/Windows isolated installation and container CI pass. Local Ollama with qwen3.5:4b has completed initialization, real file delivery, and interruption recovery. Real model tasks on Windows/Linux and paid cloud APIs have not been individually verified.

This is a beta: connectivity is not a guarantee of task quality. Setup samples do not publish capability scores. Routing evidence is scoped to project, operation, and deployment version; writes still require tool authorization and any published quality gates.

[Validation record](docs/validation-workflows-2026-12-07.md) · [Worker evaluation and evidence](docs/evidence-release.md) · [Goal execution and recovery](docs/goal-execution.md) · [PyPI release preparation](docs/publishing.md)

---

## Project layout (quick map)

Installed configuration and state default to `~/.ouragentteams`; a source checkout defaults to the repository. Set `OURAGENTTEAMS_HOME` to use a separate home.


| Path                 | Purpose                                              |
| -------------------- | ---------------------------------------------------- |
| `config/config.yaml` | Leader model, workers, budget, privacy               |
| `data/`              | Sessions, history, vector store (created at runtime) |
| `DEVELOPER_GUIDE.md` | Deep docs for developers                             |


---

## Developer tests

Run inside a cloned source checkout and virtual environment:

```bash
python -m pip install ".[dev]"
python -m pytest -q
```

---

## License

[MIT](LICENSE) — see the `LICENSE` file in the repository root.
## Persistent goals

`start` and delegated/team tasks now support acceptance checks, bounded repairs, and checkpoint recovery. See the [goal execution guide](docs/goal-execution.md) for runnable examples, budgets, clarification, and file recovery guarantees.
