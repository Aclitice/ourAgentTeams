# ourAgentTeams

A local-first, single-user assistant team. Give it a goal; a Leader chooses workers,
checks the actual deliverable, and keeps a checkpoint for interrupted work.

[Step-by-step installation and first file task (Chinese)](https://github.com/Aclitice/ourAgentTeams/blob/feature/evidence-driven-team/docs/first-task.md)

## Start

Requires Python 3.11+ and a model server or API account. For local use, install
[Ollama](https://ollama.com/download), start it, and download a model that fits your machine.
The first-delivery example has been tested with `qwen3.5:4b`.

The 0.3.0 release is prepared but has not yet been uploaded to PyPI. Install the feature branch with Git and pipx available:

```sh
pipx install "git+https://github.com/Aclitice/ourAgentTeams.git@feature/evidence-driven-team"
ouragentteams web
```

Alternatively, use `python -m pip install "git+https://github.com/Aclitice/ourAgentTeams.git@feature/evidence-driven-team"` in a virtual environment. After the release is uploaded, new installations can use `pipx install "ouragentteams>=0.3.0"`.
The local Web workbench provides setup, model/team configuration, goals, progress, clarification, recovery and verified artifacts. It shares the CLI engine and binds only to loopback. Prefer the terminal? Run `ouragentteams init`.

`init` discovers local services, recommends a small starting team, verifies generation,
and runs a real file task with acceptance checks. It prints the file path only after
verified delivery. Repeat `init` to continue interrupted setup; use `--recheck` for an
explicit new attempt after failure. No model weights are bundled or downloaded silently.

```sh
ouragentteams chat
ouragentteams ask "Help me plan my week"
```

Ollama, OpenAI-compatible endpoints and optional LiteLLM providers share the same adapter
boundary. Remote services require explicit configuration, pricing and credentials via
environment variable names. `OURAGENTTEAMS_LOCAL_ONLY=1` prevents direct remote dispatch.

Basic local use does not install Chroma, Presidio or LiteLLM. Optional extras are `rag`,
`privacy` and `cloud`. State is stored in `~/.ouragentteams` by default; set
`OURAGENTTEAMS_HOME` before launch to isolate an installation.

This is a beta. A successful connection test does not establish a model's task quality.
Published project/operation/deployment evidence remains separate from setup sample results.
File tools require explicit workspace and draft authorization.

[Setup and model configuration](https://github.com/Aclitice/ourAgentTeams/blob/feature/evidence-driven-team/docs/getting-started.md)
· [Issues](https://github.com/Aclitice/ourAgentTeams/issues)
· [Source](https://github.com/Aclitice/ourAgentTeams)

The local Web workbench also supports drag-and-drop workflow nodes, dependencies, Worker selection, acceptance checks and versioned templates. See the [visual workflow guide](https://github.com/Aclitice/ourAgentTeams/blob/feature/evidence-driven-team/docs/visual-workflows.md).
