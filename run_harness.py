#!/usr/bin/env python3
"""Markdown-driven Pi agent harness.

This harness runs Pi multiple times with isolated role prompts and passes state
between roles through markdown artifacts in a per-run folder.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

VALID_DECISIONS = {"finish", "revise", "escalate_to_user"}
VALID_INTERVIEW_STATUSES = {"questions", "requirements_draft"}


@dataclass(frozen=True)
class RoleConfig:
    name: str
    path: Path
    model: str
    thinking: str
    tools: str


@dataclass(frozen=True)
class HarnessConfig:
    pi_command: str
    default_model: str
    default_thinking: str
    max_dev_review_cycles: int
    runs_dir: Path


class ConsoleIO:
    def say(self, message: str = "") -> None:
        print(message)

    def ask(self, prompt: str) -> str:
        return input(prompt)

    def multiline(self, prompt: str) -> str:
        self.say(prompt)
        self.say("Finish with a line containing only END.")
        lines: list[str] = []
        while True:
            line = input()
            if line.strip() == "END":
                break
            lines.append(line)
        return "\n".join(lines).strip()


class SubprocessPiRunner:
    def __init__(self, pi_command: str, common_prompt: Path, workspace: Path):
        self.pi_command = resolve_pi_command(pi_command)
        self.common_prompt = common_prompt
        self.workspace = workspace

    def build_command(self, role: RoleConfig) -> list[str]:
        cmd = [
            self.pi_command,
            "--print",
            "--no-session",
            "--model",
            role.model,
            "--thinking",
            role.thinking,
        ]
        if role.tools:
            cmd.extend(["--tools", role.tools])
        cmd.extend(
            [
                "--append-system-prompt",
                str(self.common_prompt),
                "--append-system-prompt",
                str(role.path),
            ]
        )
        return cmd

    def run(self, role: RoleConfig, prompt_text: str) -> str:
        cmd = self.build_command(role)
        result = subprocess.run(
            cmd,
            input=prompt_text,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            cwd=self.workspace,
        )
        if result.returncode != 0:
            printable = " ".join(shlex.quote(part) for part in cmd)
            raise RuntimeError(
                f"Pi command failed with exit code {result.returncode}:\n"
                f"{printable}\n\nSTDERR:\n{result.stderr}\n\nSTDOUT:\n{result.stdout}"
            )
        return result.stdout.strip()


class HarnessController:
    def __init__(
        self,
        harness_dir: Path,
        workspace: Path,
        runner: Optional[SubprocessPiRunner] = None,
        io: Optional[ConsoleIO] = None,
        run_id_factory: Optional[Callable[[str], str]] = None,
    ):
        self.harness_dir = harness_dir.resolve()
        self.workspace = workspace.resolve()
        self.io = io or ConsoleIO()
        self.config = load_harness_config(self.harness_dir / "config.json", self.harness_dir)
        self.roles_dir = self.harness_dir / "roles"
        self.common_prompt = self.roles_dir / "common.md"
        self.runner = runner or SubprocessPiRunner(
            self.config.pi_command,
            self.common_prompt,
            self.workspace,
        )
        self.run_id_factory = run_id_factory or make_run_id

    def run(self, initial_request: str) -> Path:
        run_dir = self._create_run_dir(initial_request)
        self._write(run_dir / "original-request.md", initial_request + "\n")
        self._ensure_dirs(run_dir)

        self.io.say(f"Run directory: {run_dir}")
        self.io.say()

        requirements = self._interview_until_requirements(run_dir, initial_request)
        plan = self._plan_until_approved(run_dir, initial_request, requirements)
        stop_reason = self._dev_review_validate_loop(run_dir, initial_request, requirements, plan)
        self._write_final(run_dir, stop_reason)
        self.io.say(f"Harness finished: {stop_reason}")
        self.io.say(f"Artifacts saved in: {run_dir}")
        return run_dir

    def _create_run_dir(self, initial_request: str) -> Path:
        run_id = self.run_id_factory(initial_request)
        run_dir = self.config.runs_dir / run_id
        suffix = 2
        original = run_dir
        while run_dir.exists():
            run_dir = original.with_name(f"{original.name}-{suffix}")
            suffix += 1
        run_dir.mkdir(parents=True)
        return run_dir

    def _ensure_dirs(self, run_dir: Path) -> None:
        for name in ["scratchpad", "prompts", "interview", "plan", "dev", "review", "validate"]:
            (run_dir / name).mkdir(parents=True, exist_ok=True)
        for role in ["interview", "planner", "developer", "reviewer", "validator"]:
            path = run_dir / "scratchpad" / f"{role}.md"
            if not path.exists():
                self._write(path, f"# {role.title()} Scratchpad\n\n")

    def _call_role(self, role_name: str, prompt_path: Path, prompt_text: str) -> str:
        role = load_role_config(self.roles_dir / f"{role_name}.md", self.config)
        self._write(prompt_path, prompt_text)
        self.io.say(f"Calling {role_name} role...")
        return self.runner.run(role, prompt_text)

    def _interview_until_requirements(self, run_dir: Path, initial_request: str) -> str:
        answers: list[str] = []
        round_num = 1
        while True:
            scratchpad = self._read(run_dir / "scratchpad" / "interview.md")
            task = build_interview_task(initial_request, scratchpad, answers)
            output = self._call_role(
                "interview",
                run_dir / "prompts" / f"interview-round-{round_num}.md",
                task,
            )
            self._write(run_dir / "interview" / f"round-{round_num}-output.md", output + "\n")
            self._append_interview_scratchpad(run_dir, round_num, output)

            status = parse_interview_status(output)
            if status == "questions":
                self.io.say("\nInterview questions:\n")
                questions = extract_section(output, "Questions For User") or output
                self.io.say(questions.strip())
                answer = self.io.multiline("\nEnter your answers for the Interview role.")
                answers.append(f"## Round {round_num} User Answers\n\n{answer}\n")
                self._write(run_dir / "interview" / f"round-{round_num}-user-answers.md", answer + "\n")
                self._append(
                    run_dir / "scratchpad" / "interview.md",
                    f"\n## Round {round_num} User Answers\n\n{answer}\n",
                )
                round_num += 1
                continue

            if status == "requirements_draft":
                self.io.say("\nRequirements draft:\n")
                self.io.say(output)
                decision, feedback = self._approval_prompt("Approve requirements?")
                approval_text = f"# Requirements Approval\n\nDecision: {decision}\n\nFeedback:\n{feedback or 'None.'}\n"
                self._write(run_dir / "interview" / f"requirements-approval-round-{round_num}.md", approval_text)
                if decision == "approve":
                    self._write(run_dir / "interview" / "requirements.md", output + "\n")
                    return output
                if decision == "abort":
                    raise KeyboardInterrupt("User aborted during requirements approval.")
                answers.append(f"## Requirements Feedback Round {round_num}\n\n{feedback}\n")
                self._append(
                    run_dir / "scratchpad" / "interview.md",
                    f"\n## Requirements Feedback Round {round_num}\n\n{feedback}\n",
                )
                round_num += 1
                continue

            raise ValueError(f"Unsupported interview status: {status}")

    def _plan_until_approved(self, run_dir: Path, initial_request: str, requirements: str) -> str:
        attempt = 1
        feedback_history: list[str] = []
        while True:
            task = build_plan_task(initial_request, requirements, feedback_history)
            output = self._call_role(
                "planner",
                run_dir / "prompts" / f"planner-attempt-{attempt}.md",
                task,
            )
            self._write(run_dir / "plan" / f"plan-attempt-{attempt}.md", output + "\n")
            self.io.say("\nImplementation plan:\n")
            self.io.say(output)
            decision, feedback = self._approval_prompt("Approve plan?")
            approval_text = f"# Plan Approval\n\nDecision: {decision}\n\nFeedback:\n{feedback or 'None.'}\n"
            self._write(run_dir / "plan" / f"plan-approval-attempt-{attempt}.md", approval_text)
            if decision == "approve":
                self._write(run_dir / "plan" / "plan.md", output + "\n")
                return output
            if decision == "abort":
                raise KeyboardInterrupt("User aborted during plan approval.")
            feedback_history.append(f"## Plan Feedback Attempt {attempt}\n\n{feedback}\n")
            attempt += 1

    def _dev_review_validate_loop(
        self,
        run_dir: Path,
        initial_request: str,
        requirements: str,
        plan: str,
    ) -> str:
        pass_num = 1
        previous_dev = ""
        previous_review = ""
        validation = ""
        user_escalation_guidance = ""

        while pass_num <= self.config.max_dev_review_cycles:
            dev_task = build_dev_task(
                initial_request,
                requirements,
                plan,
                pass_num,
                previous_dev,
                previous_review,
                validation,
                user_escalation_guidance,
            )
            dev_output = self._call_role(
                "developer",
                run_dir / "prompts" / f"developer-pass-{pass_num}.md",
                dev_task,
            )
            self._write(run_dir / "dev" / f"pass-{pass_num}.md", dev_output + "\n")

            review_task = build_review_task(initial_request, requirements, plan, dev_output, pass_num)
            review_output = self._call_role(
                "reviewer",
                run_dir / "prompts" / f"reviewer-pass-{pass_num}.md",
                review_task,
            )
            self._write(run_dir / "review" / f"pass-{pass_num}.md", review_output + "\n")

            validate_task = build_validate_task(initial_request, requirements, plan, dev_output, review_output, pass_num)
            validation = self._call_role(
                "validator",
                run_dir / "prompts" / f"validator-pass-{pass_num}.md",
                validate_task,
            )
            self._write(run_dir / "validate" / f"pass-{pass_num}.md", validation + "\n")

            decision = parse_validation_decision(validation)
            self.io.say(f"\nValidator decision for pass {pass_num}: {decision}\n")
            self.io.say(validation)

            if decision == "finish":
                return f"validator finished after pass {pass_num}"

            if decision == "revise":
                if pass_num >= self.config.max_dev_review_cycles:
                    return f"max dev/review cycles reached ({self.config.max_dev_review_cycles})"
                previous_dev = dev_output
                previous_review = review_output
                user_escalation_guidance = ""
                pass_num += 1
                continue

            if decision == "escalate_to_user":
                choice = self._ask_escalation()
                if choice == "finish":
                    return f"user stopped after validator escalation on pass {pass_num}"
                if choice == "abort":
                    raise KeyboardInterrupt("User aborted after validator escalation.")
                guidance = self.io.multiline("Enter guidance for the next Developer pass.")
                self._write(run_dir / "validate" / f"pass-{pass_num}-user-guidance.md", guidance + "\n")
                if pass_num >= self.config.max_dev_review_cycles:
                    return f"max dev/review cycles reached ({self.config.max_dev_review_cycles})"
                previous_dev = dev_output
                previous_review = review_output
                user_escalation_guidance = guidance
                pass_num += 1
                continue

            raise ValueError(f"Unsupported validator decision: {decision}")

        return f"max dev/review cycles reached ({self.config.max_dev_review_cycles})"

    def _approval_prompt(self, label: str) -> tuple[str, str]:
        while True:
            raw = self.io.ask(f"{label} [y/n/edit/abort]: ").strip().lower()
            if raw in {"y", "yes"}:
                return "approve", ""
            if raw in {"n", "no"}:
                feedback = self.io.multiline("Enter feedback for revision.")
                return "reject", feedback
            if raw in {"e", "edit"}:
                feedback = self.io.multiline("Enter edits/feedback for revision.")
                return "edit", feedback
            if raw in {"a", "abort", "q", "quit"}:
                return "abort", ""
            self.io.say("Please enter y, n, edit, or abort.")

    def _ask_escalation(self) -> str:
        while True:
            raw = self.io.ask("Validator escalated. Continue with user guidance? [revise/finish/abort]: ").strip().lower()
            if raw in {"r", "revise", "continue", "c"}:
                return "revise"
            if raw in {"f", "finish", "stop", "s"}:
                return "finish"
            if raw in {"a", "abort", "q", "quit"}:
                return "abort"
            self.io.say("Please enter revise, finish, or abort.")

    def _append_interview_scratchpad(self, run_dir: Path, round_num: int, output: str) -> None:
        updates = extract_section(output, "Scratchpad Updates") or "No scratchpad updates found."
        self._append(
            run_dir / "scratchpad" / "interview.md",
            f"\n## Round {round_num} Scratchpad Updates\n\n{updates.strip()}\n",
        )

    def _write_final(self, run_dir: Path, stop_reason: str) -> None:
        self._write(
            run_dir / "final.md",
            f"# Harness Final State\n\nStop reason: {stop_reason}\n\nRun directory: {run_dir}\n",
        )

    @staticmethod
    def _read(path: Path) -> str:
        return path.read_text(encoding="utf-8") if path.exists() else ""

    @staticmethod
    def _write(path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    @staticmethod
    def _append(path: Path, content: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(content)


def resolve_pi_command(pi_command: str) -> str:
    """Resolve the Pi executable in a way that works from venvs on Windows too."""
    expanded = Path(pi_command).expanduser()
    if expanded.exists():
        return str(expanded)

    found = shutil.which(pi_command)
    if found:
        return found

    # The Pi installer commonly places sh/cmd launchers here. PowerShell may find
    # them even when a Python venv subprocess does not inherit that PATH entry.
    candidates = [
        Path.home() / ".pi" / "agent" / "bin" / "pi.cmd",
        Path.home() / ".pi" / "agent" / "bin" / "pi.exe",
        Path.home() / ".pi" / "agent" / "bin" / "pi",
    ]
    for candidate in candidates:
        if candidate.exists():
            return str(candidate)

    return pi_command


def load_harness_config(path: Path, harness_dir: Path) -> HarnessConfig:
    data = json.loads(path.read_text(encoding="utf-8"))
    runs_dir = Path(data.get("runs_dir", "runs"))
    if not runs_dir.is_absolute():
        runs_dir = harness_dir / runs_dir
    return HarnessConfig(
        pi_command=data.get("pi_command", "pi"),
        default_model=data.get("default_model", "gpt-5.6-luna"),
        default_thinking=data.get("default_thinking", "medium"),
        max_dev_review_cycles=int(data.get("max_dev_review_cycles", 8)),
        runs_dir=runs_dir,
    )


def load_role_config(path: Path, config: HarnessConfig) -> RoleConfig:
    frontmatter, _body = parse_frontmatter(path.read_text(encoding="utf-8"))
    return RoleConfig(
        name=path.stem,
        path=path.resolve(),
        model=frontmatter.get("model", config.default_model),
        thinking=frontmatter.get("thinking", config.default_thinking),
        tools=frontmatter.get("tools", ""),
    )


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---", 4)
    if end == -1:
        return {}, text
    raw = text[4:end].strip()
    body = text[end + len("\n---") :].lstrip("\n")
    data: dict[str, str] = {}
    for line in raw.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or ":" not in line:
            continue
        key, value = line.split(":", 1)
        data[key.strip()] = value.strip().strip('"').strip("'")
    return data, body


def extract_section(markdown: str, heading: str) -> str:
    # Finds a level-2 heading and returns content until the next level-2 heading.
    pattern = re.compile(
        rf"^##\s+{re.escape(heading)}\s*$\n?(.*?)(?=^##\s+|\Z)",
        flags=re.IGNORECASE | re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(markdown)
    return match.group(1).strip() if match else ""


def parse_interview_status(output: str) -> str:
    status = extract_section(output, "Status").strip().lower()
    match = re.search(r"\b(questions|requirements_draft)\b", status)
    if not match:
        raise ValueError(f"Could not parse interview status from output. Found: {status!r}")
    return match.group(1)


def parse_validation_decision(output: str) -> str:
    decision = extract_section(output, "Decision").strip().lower()
    match = re.search(r"\b(finish|revise|escalate_to_user)\b", decision)
    if not match:
        raise ValueError(f"Could not parse validation decision from output. Found: {decision!r}")
    return match.group(1)


def make_run_id(initial_request: str) -> str:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    words = re.findall(r"[a-zA-Z0-9]+", initial_request.lower())[:6]
    slug = "-".join(words) or "run"
    return f"{timestamp}-{slug}"


def build_interview_task(initial_request: str, scratchpad: str, answer_history: Iterable[str]) -> str:
    answers = "\n".join(answer_history).strip() or "No user answers yet."
    return f"""# Interview Task Packet

## Original User Request

{initial_request}

## Existing Interview Scratchpad

{scratchpad}

## User Answer / Feedback History

{answers}

## Your Task

Continue the interactive interview. Ask only the next 1-3 highest-value questions, or produce a requirements draft if enough information is available. Do not convert unanswered questions into assumptions; defer them if they should be asked later.
"""


def build_plan_task(initial_request: str, requirements: str, feedback_history: Iterable[str]) -> str:
    feedback = "\n".join(feedback_history).strip() or "No prior plan feedback."
    return f"""# Planner Task Packet

## Original User Request

{initial_request}

## Approved Requirements

{requirements}

## Plan Feedback History

{feedback}

## Your Task

Create or revise the implementation plan. You may inspect the project, but do not edit files or implement code.
"""


def build_dev_task(
    initial_request: str,
    requirements: str,
    plan: str,
    pass_num: int,
    previous_dev: str,
    previous_review: str,
    validation: str,
    user_escalation_guidance: str,
) -> str:
    if pass_num == 1:
        revision_context = "This is the first development pass. Implement the approved plan."
    else:
        revision_context = f"""This is development pass {pass_num}.

## Previous Dev Notes

{previous_dev}

## Previous Review Report

{previous_review}

## Validation Decision

{validation}

## User Escalation Guidance

{user_escalation_guidance or 'None.'}

Implement only validator-accepted items and any explicit user guidance. Do not implement rejected review items or unrelated cleanup.
"""
    return f"""# Developer Task Packet

## Original User Request

{initial_request}

## Approved Requirements

{requirements}

## Approved Plan

{plan}

## Revision Context

{revision_context}

## Your Task

Make the necessary code changes in the project. Run appropriate checks when practical. Finish with Dev Notes in the required format.
"""


def build_review_task(initial_request: str, requirements: str, plan: str, dev_output: str, pass_num: int) -> str:
    return f"""# Reviewer Task Packet

## Original User Request

{initial_request}

## Approved Requirements

{requirements}

## Approved Plan

{plan}

## Dev Notes For Pass {pass_num}

{dev_output}

## Your Task

Review the implementation. You may inspect files and run tests/checks, but do not edit files. Categorize issues by importance.
"""


def build_validate_task(initial_request: str, requirements: str, plan: str, dev_output: str, review_output: str, pass_num: int) -> str:
    return f"""# Validator Task Packet

## Original User Request

{initial_request}

## Approved Requirements

{requirements}

## Approved Plan

{plan}

## Dev Notes For Pass {pass_num}

{dev_output}

## Review Report For Pass {pass_num}

{review_output}

## Your Task

Decide whether the review feedback is worth another Developer pass. Choose exactly one decision: finish, revise, or escalate_to_user.
"""


def read_initial_request_from_args_or_stdin(argv: list[str], io: ConsoleIO) -> str:
    if argv:
        return " ".join(argv).strip()
    text = io.multiline("Enter the initial app/task request for the harness.")
    if not text:
        raise SystemExit("No initial request provided.")
    return text


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Run the local Pi markdown agent harness.")
    parser.add_argument("request", nargs="*", help="Initial request. If omitted, you will be prompted for multiline input.")
    parser.add_argument(
        "--workspace",
        default=None,
        help="Workspace where Pi should run and where app files may be modified. Defaults to the parent of agent_harness.",
    )
    args = parser.parse_args(argv)

    harness_dir = Path(__file__).resolve().parent
    workspace = Path(args.workspace).resolve() if args.workspace else harness_dir.parent
    io = ConsoleIO()
    initial_request = read_initial_request_from_args_or_stdin(args.request, io)
    controller = HarnessController(harness_dir=harness_dir, workspace=workspace, io=io)
    try:
        controller.run(initial_request)
    except KeyboardInterrupt as exc:
        print(f"\nHarness aborted. {exc}", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
