import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import run_harness as rh


class FakeIO:
    def __init__(self, answers=None, multiline_answers=None):
        self.answers = list(answers or [])
        self.multiline_answers = list(multiline_answers or [])
        self.messages = []

    def say(self, message=""):
        self.messages.append(message)

    def ask(self, prompt):
        self.messages.append(prompt)
        if not self.answers:
            raise AssertionError(f"No fake answer available for prompt: {prompt}")
        return self.answers.pop(0)

    def multiline(self, prompt):
        self.messages.append(prompt)
        if not self.multiline_answers:
            raise AssertionError(f"No fake multiline answer available for prompt: {prompt}")
        return self.multiline_answers.pop(0)


class FakeRunner:
    def __init__(self, outputs_by_role):
        self.outputs_by_role = {k: list(v) for k, v in outputs_by_role.items()}
        self.calls = []

    def run(self, role, prompt_text):
        self.calls.append((role.name, role, prompt_text))
        outputs = self.outputs_by_role.get(role.name)
        if not outputs:
            raise AssertionError(f"No fake output available for role {role.name}")
        return outputs.pop(0)


class HarnessTestCase(unittest.TestCase):
    def make_harness_dir(self, max_cycles=8):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        harness = root / "agent_harness"
        roles = harness / "roles"
        roles.mkdir(parents=True)
        (harness / "config.json").write_text(
            '{\n'
            '  "pi_command": "pi",\n'
            '  "default_model": "gpt-5.6-luna",\n'
            '  "default_thinking": "medium",\n'
            f'  "max_dev_review_cycles": {max_cycles},\n'
            '  "runs_dir": "runs"\n'
            '}\n',
            encoding="utf-8",
        )
        (roles / "common.md").write_text("# Common\n", encoding="utf-8")
        role_specs = {
            "interview": "thinking: medium\ntools: read",
            "planner": "thinking: high\ntools: read,bash",
            "developer": "thinking: medium\ntools: read,bash,edit,write",
            "reviewer": "thinking: medium\ntools: read,bash",
            "validator": "thinking: medium\ntools: read",
        }
        for name, frontmatter in role_specs.items():
            (roles / f"{name}.md").write_text(
                f"---\nmodel: gpt-5.6-luna\n{frontmatter}\n---\n# {name}\n",
                encoding="utf-8",
            )
        return tmp, harness

    def make_controller(self, outputs, answers, multiline_answers=None, max_cycles=8):
        tmp, harness = self.make_harness_dir(max_cycles=max_cycles)
        self.addCleanup(tmp.cleanup)
        runner = FakeRunner(outputs)
        io = FakeIO(answers=answers, multiline_answers=multiline_answers)
        controller = rh.HarnessController(
            harness_dir=harness,
            workspace=harness.parent,
            runner=runner,
            io=io,
            run_id_factory=lambda request: "test-run",
        )
        return controller, runner, io, harness


class ParsingTests(unittest.TestCase):
    def test_parse_validation_decision_spacing_and_case(self):
        output = "# Validation Decision\n\n## Decision\n\nRevise\n\n## Rationale\nBecause.\n"
        self.assertEqual(rh.parse_validation_decision(output), "revise")

    def test_parse_interview_status(self):
        output = "# Interview Output\n\n## Status\n\nquestions\n\n## Questions For User\n1. Q?\n"
        self.assertEqual(rh.parse_interview_status(output), "questions")

    def test_parse_frontmatter(self):
        data, body = rh.parse_frontmatter("---\nmodel: chat\nthinking: high\ntools: read,bash\n---\n# Body\n")
        self.assertEqual(data["model"], "chat")
        self.assertEqual(data["thinking"], "high")
        self.assertEqual(data["tools"], "read,bash")
        self.assertIn("# Body", body)


class CommandTests(HarnessTestCase):
    def test_subprocess_runner_builds_role_command(self):
        tmp, harness = self.make_harness_dir()
        self.addCleanup(tmp.cleanup)
        config = rh.load_harness_config(harness / "config.json", harness)
        role = rh.load_role_config(harness / "roles" / "validator.md", config)
        runner = rh.SubprocessPiRunner("pi", harness / "roles" / "common.md", harness.parent)
        cmd = runner.build_command(role)
        self.assertIn("--print", cmd)
        self.assertIn("--no-session", cmd)
        self.assertIn("--model", cmd)
        self.assertIn("gpt-5.6-luna", cmd)
        self.assertIn("--tools", cmd)
        self.assertIn("read", cmd)


class FlowTests(HarnessTestCase):
    def test_happy_path_finishes(self):
        controller, runner, _io, harness = self.make_controller(
            outputs={
                "interview": ["# Interview Output\n\n## Status\n\nrequirements_draft\n\n## Scratchpad Updates\nDone."],
                "planner": ["# Implementation Plan\nPlan."],
                "developer": ["# Dev Notes\nBuilt."],
                "reviewer": ["# Review Report\nLooks good."],
                "validator": ["# Validation Decision\n\n## Decision\n\nfinish\n\n## Rationale\nGood."],
            },
            answers=["y", "y"],
        )
        run_dir = controller.run("Build a todo app")
        self.assertTrue((run_dir / "final.md").exists())
        self.assertEqual([call[0] for call in runner.calls], ["interview", "planner", "developer", "reviewer", "validator"])
        self.assertTrue((run_dir / "prompts" / "developer-pass-1.md").exists())

    def test_interview_question_loop(self):
        controller, runner, _io, _harness = self.make_controller(
            outputs={
                "interview": [
                    "# Interview Output\n\n## Status\n\nquestions\n\n## Questions For User\n1. Persist data?\n\n## Scratchpad Updates\nDeferred styling.",
                    "# Interview Output\n\n## Status\n\nrequirements_draft\n\n## Scratchpad Updates\nReady.",
                ],
                "planner": ["# Implementation Plan\nPlan."],
                "developer": ["# Dev Notes\nBuilt."],
                "reviewer": ["# Review Report\nLooks good."],
                "validator": ["# Validation Decision\n\n## Decision\n\nfinish\n"],
            },
            answers=["y", "y"],
            multiline_answers=["Yes, use localStorage."],
        )
        run_dir = controller.run("Build a todo app")
        self.assertEqual([call[0] for call in runner.calls].count("interview"), 2)
        scratchpad = (run_dir / "scratchpad" / "interview.md").read_text(encoding="utf-8")
        self.assertIn("Yes, use localStorage", scratchpad)
        self.assertIn("Deferred styling", scratchpad)

    def test_validator_revise_loop(self):
        controller, runner, _io, _harness = self.make_controller(
            outputs={
                "interview": ["# Interview Output\n\n## Status\n\nrequirements_draft\n\n## Scratchpad Updates\nDone."],
                "planner": ["# Implementation Plan\nPlan."],
                "developer": ["# Dev Notes\nPass 1.", "# Dev Notes\nPass 2."],
                "reviewer": ["# Review Report\nNeed persistence fix.", "# Review Report\nLooks good."],
                "validator": [
                    "# Validation Decision\n\n## Decision\n\nrevise\n\n## Accepted Review Items\nFix persistence.",
                    "# Validation Decision\n\n## Decision\n\nfinish\n",
                ],
            },
            answers=["y", "y"],
        )
        run_dir = controller.run("Build a todo app")
        self.assertEqual([call[0] for call in runner.calls].count("developer"), 2)
        dev2_prompt = (run_dir / "prompts" / "developer-pass-2.md").read_text(encoding="utf-8")
        self.assertIn("Fix persistence", dev2_prompt)
        self.assertIn("Previous Review Report", dev2_prompt)

    def test_cycle_cap_stops_revisions(self):
        controller, runner, _io, _harness = self.make_controller(
            outputs={
                "interview": ["# Interview Output\n\n## Status\n\nrequirements_draft\n\n## Scratchpad Updates\nDone."],
                "planner": ["# Implementation Plan\nPlan."],
                "developer": ["# Dev Notes\nPass 1.", "# Dev Notes\nPass 2."],
                "reviewer": ["# Review Report\nIssue 1.", "# Review Report\nIssue 2."],
                "validator": [
                    "# Validation Decision\n\n## Decision\n\nrevise\n",
                    "# Validation Decision\n\n## Decision\n\nrevise\n",
                ],
            },
            answers=["y", "y"],
            max_cycles=2,
        )
        run_dir = controller.run("Build a todo app")
        self.assertEqual([call[0] for call in runner.calls].count("developer"), 2)
        final = (run_dir / "final.md").read_text(encoding="utf-8")
        self.assertIn("max dev/review cycles reached (2)", final)


if __name__ == "__main__":
    unittest.main()
