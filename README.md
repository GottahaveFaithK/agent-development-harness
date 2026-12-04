# Agent Development Harness

A Python command-line harness that coordinates several Pi agent roles to work through a software task in stages. It uses role-specific Markdown instructions and saves each run's artifacts as Markdown files.

I designed this harness and have used it for months to guide software tasks through a structured, multi-role workflow. It uses Pi for specialized interview, planning, development, review, and validation roles, with human approval after requirements and planning, and escalation when an issue needs the user’s judgment. I’m sharing it after a friend asked to use it. AI tools assisted with implementation; I designed the workflow and reviewed and edited the role prompts.
 
## Workflow

The harness runs a human-in-the-loop workflow:

1. **Interview** — clarifies the request and drafts requirements. You answer questions and approve the requirements.
2. **Planner** — proposes an implementation plan for your approval.
3. **Developer** — implements the approved plan in the selected workspace.
4. **Reviewer** — reviews the implementation against the request, requirements, and plan.
5. **Validator** — decides whether review feedback warrants another developer pass. The developer/reviewer/validator cycle is capped by configuration. The validator role can escalate a decision to the user if there is conflict between what the project requirements are and what is possible. It has done this for me before, and it provides the opportunity to end the cycle or to provide direction and continue the development.

The prompts for these roles are in `roles/`. The harness records prompts, role outputs, approvals, and other run artifacts under `runs/`.

## Requirements

- Python 3.10 or newer
- [Pi](https://github.com/badlogic/pi-mono) installed and configured so the `pi` command works in your terminal
- Access to a model supported by your Pi setup

The harness itself uses only the Python standard library. Pi is a separate dependency and is responsible for model access and agent execution.

## Setup

Clone this repository, then check that Python and Pi are available:

```bash
python --version
pi --help
```

If your Pi command is not named `pi`, change `pi_command` in `config.json` to the command you use.

## Choose a model

Each role's Markdown file has YAML-style frontmatter near the top. For example:

```yaml
---
model: gpt-5.6-luna
thinking: medium
tools: read
---
```

Change the `model:` value in each `roles/*.md` file to a model available in your Pi setup. The current role files each specify a model explicitly, so changing only `default_model` in `config.json` will not override those per-role values. `config.json` also contains defaults for roles that do not specify those settings, plus the maximum number of developer/review cycles and the run-artifact directory.

The `tools:` frontmatter controls which Pi tools are enabled for each role. Review these permissions before use, especially the Developer role, which can modify files using its enabled tools.

## Run the harness

Run from this directory:

```bash
python run_harness.py
```

Enter a request when prompted, and finish the request with a line containing only `END`. You can also pass the request as an argument:

```bash
python run_harness.py "Build a small task tracker"
```

By default, the workspace is the parent directory of this repository. To select a different project directory, pass `--workspace`:

```bash
python run_harness.py "Add input validation" --workspace /path/to/project
```

The Developer role may modify files in the workspace. Use a test project or a clean Git working tree, inspect the role permissions, and review changes before relying on them. The harness invokes Pi as a subprocess; it does not provide a separate sandbox around the workspace.

## Run tests

```bash
python -m unittest -v
```

The tests use fake role outputs and do not require a live model/API call.

## Run artifacts and privacy

Run output is written to `runs/`. These artifacts can include your original request, your interview answers, prompts, model responses, and summaries of code changes. The repository ignores run contents by default; do not force-add them unless you have reviewed them and intend to publish them. Keep secrets and private project data out of prompts and committed files.

If a run terminates due to the max validator limit and you wish to continue that line of development you can point the new harness session at the old artifact and it will pick up where the last session left off.

## Development note

AI coding tools assisted with implementation and README documentation. I designed the harness architecture, role responsibilities, workflow/state transitions, and human-in-the-loop approval points. I also reviewed and edited the role prompts and tested the workflow.
