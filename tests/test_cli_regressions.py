"""One regression per defect found in the 0.3.7 review, through the CLI."""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from helpers import ProbeServer, commit_all, git, head, run  # noqa: E402
from galadon.util import run_shell  # noqa: E402

KEPT = {
    "README.md": "# MY README\n\nreal content\n",
    "AGENTS.md": "# MY AGENT RULES\n\n- never touch prod\n",
    ".gitignore": "secrets/\n",
    "spec/spec.md": (
        "# my real spec\n\n## Problem\n\nthe real problem\n\n"
        "## Acceptance\n\n- [x] done\n\n## Non-goals\n\nnone\n"
    ),
    "galadon.yaml": "project: mine\ntemplate: api\nrole: six-ring\n",
}


class InitIntoAnExistingProjectTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="galadon-init-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.project = self.tmp / "existing"
        for relative, text in KEPT.items():
            path = self.project / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def assert_kept(self) -> None:
        for relative, text in KEPT.items():
            now = (self.project / relative).read_text(encoding="utf-8")
            if relative == "AGENTS.md":
                # The loop reports the phase in a managed block it appends;
                # the rules that were there are untouched, byte for byte.
                self.assertTrue(now.startswith(text), relative)
                tail = now[len(text):]
                self.assertTrue(
                    tail == "" or re.fullmatch(r"\n*<!-- galadon:begin -->.*<!-- galadon:end -->\n", tail, re.DOTALL),
                    f"only the managed block may follow the rules, got {tail!r}",
                )
            else:
                self.assertEqual(now, text, relative)

    def test_without_force_nothing_is_added(self) -> None:
        code, _out, err = run("init", "--path", str(self.project))

        self.assertEqual(code, 2)
        self.assertIn("not empty", err)
        self.assertIn("the files already there are kept", err)
        self.assertFalse((self.project / "verify").exists())
        self.assert_kept()

    def test_force_adds_the_missing_files_and_keeps_the_rest(self) -> None:
        # --force used to overwrite every one of these with a template.
        code, out, err = run("init", "--path", str(self.project), "--force")

        self.assertEqual(code, 0, out + err)
        self.assert_kept()
        self.assertTrue((self.project / "verify" / "README.md").is_file())
        self.assertIn("kept 5 existing file(s), none overwritten:", out)
        self.assertIn("  spec/spec.md", out)
        # The existing configuration is the one that is honoured.
        self.assertIn("template: api", out)
        self.assertIn("role:     six-ring", out)

    def test_force_renders_the_profile_and_role_the_config_names(self) -> None:
        # The missing files were rendered from the command-line defaults, web
        # and solo, whatever the kept `galadon.yaml` said.
        code, out, err = run("init", "--path", str(self.project), "--force")

        self.assertEqual(code, 0, out + err)
        profile = (self.project / "docs" / "profile.md").read_text(encoding="utf-8")
        self.assertTrue(profile.startswith("# API profile\n"), profile)
        self.assertNotIn("# Web profile", profile)

        code, out, err = run(
            "init", "--path", str(self.project), "--force", "--template", "api", "--role", "six-ring"
        )

        self.assertEqual(code, 0, out + err)

    def test_force_refuses_a_profile_or_role_the_config_does_not_name(self) -> None:
        # It used to advise editing the kept file to match the request instead.
        for flag, value, kept in (("--template", "web", "template api"), ("--role", "solo", "role six-ring")):
            with self.subTest(flag=flag):
                code, _out, err = run("init", "--path", str(self.project), "--force", flag, value)

                self.assertEqual(code, 2)
                self.assertIn(f"already has a galadon.yaml with {kept}", err)
                self.assertIn("init keeps that file", err)
                self.assertIn(f"run again with --{flag[2:]} {kept.split()[1]}", err)
                self.assertNotIn("in that file", err)
        self.assertFalse((self.project / "verify").exists(), "nothing was added")

    def test_force_reports_what_the_config_names_instead_of_editing_it(self) -> None:
        code, _out, err = run("init", "--path", str(self.project), "--force", "--layout", "webapp")

        self.assertEqual(code, 2)
        self.assertIn("init keeps that file", err)
        self.assertIn("run again with --layout none", err)
        self.assertNotIn("in that file", err)

    def test_force_reports_what_it_kept_as_json(self) -> None:
        code, out, err = run("init", "--path", str(self.project), "--force", "--json")

        self.assertEqual(code, 0, out + err)
        result = json.loads(out)
        self.assertEqual(sorted(result["skipped"]), sorted(KEPT))
        self.assertNotIn("galadon.yaml", result["written"])
        self.assertIn("verify/README.md", result["written"])
        self.assert_kept()

    def test_a_layout_the_config_does_not_name_is_refused(self) -> None:
        code, _out, err = run("init", "--path", str(self.project), "--force", "--layout", "webapp")

        self.assertEqual(code, 2)
        self.assertIn("already has a galadon.yaml with layout none / none", err)
        self.assertFalse((self.project / "openspec").exists(), "nothing was added")

    def test_the_same_layout_may_be_re_run_to_restore_missing_files(self) -> None:
        (self.project / "galadon.yaml").write_text(
            "project: mine\ntemplate: api\nrole: solo\nlayout: webapp\nstack: python\n"
            'checks:\n  build: "true"\n  test: "true"\n',
            encoding="utf-8",
        )
        code, out, err = run("init", "--path", str(self.project), "--force", "--layout", "webapp", "--stack", "python")

        self.assertEqual(code, 0, out + err)
        self.assertTrue((self.project / "server" / "app.py").is_file())
        self.assertEqual((self.project / "README.md").read_text(encoding="utf-8"), KEPT["README.md"])


class FreshCloneTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="galadon-clone-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def clone(self, layout: str) -> Path:
        source = self.tmp / f"src-{layout}"
        code, out, err = run("init", "--path", str(source), "--layout", layout, "--stack", "python", "--name", "demo")
        self.assertEqual(code, 0, out + err)
        git(source, "init")
        commit_all(source, "init")
        clone = self.tmp / f"clone-{layout}"
        git(self.tmp, "clone", "-q", str(source), str(clone))
        return clone

    def test_a_fresh_clone_is_green_for_every_layout(self) -> None:
        # `.agents/` is gitignored, so every clone starts without the slots the
        # layout contract asks for; `check` used to fail on all of them.
        for layout in ("webapp", "service", "plugin"):
            with self.subTest(layout=layout):
                clone = self.clone(layout)
                self.assertFalse((clone / ".agents").exists(), "the slots never reach a clone")

                code, out, err = run("check", "--path", str(clone), "--json")

                self.assertEqual(code, 0, out + err)
                self.assertTrue(json.loads(out)["ok"])
                for slot in ("plans", "evidence", "archive", "skills", "tmp", "wiki"):
                    self.assertTrue((clone / ".agents" / slot).is_dir(), slot)
                self.assertIn(
                    "recreated 6 missing local slot(s) under .agents/ "
                    "(plans, evidence, archive, skills, tmp, wiki)",
                    err,
                )

    def test_restoring_the_slots_adds_nothing_to_the_repository(self) -> None:
        clone = self.clone("webapp")
        run("next", "--path", str(clone))
        status = git(clone, "status", "--porcelain", "--untracked-files=all").stdout
        self.assertNotIn(".agents", status)


class CheckOutputTests(unittest.TestCase):
    def test_a_failure_that_only_went_to_stderr_is_shown(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="galadon-check-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        project = tmp / "demo"
        code, out, err = run("init", "--path", str(project), "--layout", "webapp", "--stack", "python")
        self.assertEqual(code, 0, out + err)
        (project / "tests" / "test_red.py").write_text(
            "import unittest\n\n\nclass Red(unittest.TestCase):\n"
            "    def test_red(self):\n        self.fail('this exact reason')\n",
            encoding="utf-8",
        )

        code, out, _err = run("check", "--path", str(project))

        self.assertEqual(code, 1)
        self.assertIn("[1] test:", out)
        self.assertIn("this exact reason", out)
        self.assertIn("AssertionError", out)

    def test_check_survives_a_command_that_prints_something_that_is_not_utf8(self) -> None:
        # The strict decode raised UnicodeDecodeError: exit 1, a traceback, and
        # neither the check record nor the evidence was written.
        tmp = Path(tempfile.mkdtemp(prefix="galadon-check-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        project = tmp / "demo"
        code, out, err = run("init", "--path", str(project))
        self.assertEqual(code, 0, out + err)
        (project / "spec" / "spec.md").write_text(
            "# spec\n\n## Problem\n\np\n\n## Acceptance\n\n- [x] a\n\n## Non-goals\n\nn\n", encoding="utf-8"
        )
        (project / "galadon.yaml").write_text(
            "project: demo\ntemplate: web\nchecks:\n"
            "  build: \"printf 'ok\\\\377\\\\377\\\\n'\"\n"
            "  test: 'true'\n",
            encoding="utf-8",
        )

        code, out, err = run("check", "--path", str(project))

        self.assertEqual(code, 0, out + err)
        self.assertIn("[0] build: ok\ufffd\ufffd", out)
        self.assertNotIn("Traceback", err)
        self.assertTrue((project / ".galadon" / "checks.json").is_file())
        self.assertIn("ok\ufffd\ufffd", (project / "verify" / "evidence.md").read_text(encoding="utf-8"))


class RunShellTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="galadon-shell-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_output_that_is_not_utf8_is_replaced_not_raised(self) -> None:
        code, stdout, stderr = run_shell("printf 'ok\\377\\377\\n'; printf 'bad\\377\\n' >&2", self.tmp)

        self.assertEqual(code, 0)
        self.assertEqual(stdout, "ok\ufffd\ufffd\n")
        self.assertEqual(stderr, "bad\ufffd\n")

    def test_a_timed_out_command_takes_its_children_with_it(self) -> None:
        # Only `/bin/sh` itself was killed, so what the command had started
        # went on running and writing into the project after ship moved on.
        marker = self.tmp / "marker"

        code, _stdout, _stderr = run_shell(f"( sleep 1.5; touch {marker} ) & wait", self.tmp, timeout=1)

        self.assertEqual(code, 124)
        self.assertFalse(marker.exists())
        time.sleep(1.5)
        self.assertFalse(marker.exists(), "the command's children outlived the timeout")

    def test_a_timed_out_command_returns_124_with_the_output_it_had_produced(self) -> None:
        code, stdout, stderr = run_shell("echo started; sleep 3", self.tmp, timeout=1)

        self.assertEqual(code, 124)
        self.assertEqual(stdout, "started\n")
        self.assertEqual(stderr.strip(), "command timed out after 1s")

    def test_an_interrupted_command_is_taken_down_with_it(self) -> None:
        # The command runs in a session of its own, so a Ctrl-C in the terminal
        # no longer reaches it: run_shell has to end it itself, at once — not
        # merely wait until it finishes.
        pid_file = self.tmp / "child.pid"
        timer = threading.Timer(0.5, os.kill, [os.getpid(), signal.SIGINT])
        started = time.monotonic()
        timer.start()
        try:
            with self.assertRaises(KeyboardInterrupt):
                run_shell(f"sh -c 'echo $$ > {pid_file}; sleep 5' & wait", self.tmp, timeout=60)
        finally:
            timer.cancel()
        self.assertLess(time.monotonic() - started, 3, "the command outlived the interrupt")

        pid = int(pid_file.read_text(encoding="utf-8"))
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


class BadValuesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="galadon-bad-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.project = self.tmp / "demo"
        code, out, err = run("init", "--path", str(self.project), "--layout", "webapp", "--stack", "python")
        self.assertEqual(code, 0, out + err)

    def edit(self, old: str, new: str) -> None:
        path = self.project / "galadon.yaml"
        text = path.read_text(encoding="utf-8")
        assert text.count(old) == 1, (old, text)
        path.write_text(text.replace(old, new), encoding="utf-8")

    def test_a_bad_timeout_is_reported_not_crashed(self) -> None:
        self.edit("timeout: 300", "timeout: abc")
        code, _out, err = run("next", "--path", str(self.project))
        self.assertEqual(code, 2)
        self.assertIn("checks.timeout must be a positive whole number", err)
        self.assertNotIn("Traceback", err)

    def test_a_negative_timeout_is_refused(self) -> None:
        self.edit("timeout: 300", "timeout: -5")
        code, _out, err = run("check", "--path", str(self.project))
        self.assertEqual(code, 2)
        self.assertIn("checks.timeout", err)

    def test_a_truncated_check_record_names_the_way_out(self) -> None:
        (self.project / ".galadon" / "checks.json").write_text("{ truncated", encoding="utf-8")
        code, _out, err = run("next", "--path", str(self.project))
        self.assertEqual(code, 2)
        self.assertIn("checks.json is not valid JSON", err)
        self.assertIn("delete it and run the command again", err)
        self.assertNotIn("Traceback", err)

    def test_a_project_key_left_empty_is_required(self) -> None:
        self.edit("project: demo", "project:")
        code, _out, err = run("next", "--path", str(self.project))
        self.assertEqual(code, 2)
        self.assertIn("project is required", err)

    def test_a_layout_key_left_empty_is_not_none(self) -> None:
        self.edit("layout: webapp", "layout:")
        code, _out, err = run("next", "--path", str(self.project))
        self.assertEqual(code, 2)
        self.assertIn("layout must be none, webapp, service, plugin", err)

    def assert_single_line_error(self, code: int, err: str) -> None:
        self.assertEqual(code, 2)
        self.assertTrue(err.startswith("galadon: "), err)
        self.assertEqual(len(err.strip().splitlines()), 1, err)
        self.assertIn("codec can't decode", err)

    def test_a_spec_that_is_not_utf8_is_reported_not_crashed(self) -> None:
        (self.project / "spec" / "spec.md").write_bytes(b"# demo spec\n\n\xff\xfe\n")

        code, _out, err = run("next", "--path", str(self.project))

        self.assert_single_line_error(code, err)

    def test_a_config_that_is_not_utf8_is_reported_not_crashed(self) -> None:
        (self.project / "galadon.yaml").write_bytes(b"project: \xff\xfe\n")

        code, _out, err = run("next", "--path", str(self.project))

        self.assert_single_line_error(code, err)


class VerificationBindingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="galadon-bind-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.project = self.tmp / "demo"
        code, out, err = run("init", "--path", str(self.project), "--layout", "webapp", "--stack", "python")
        self.assertEqual(code, 0, out + err)
        git(self.project, "init")
        commit_all(self.project, "init")
        self.app = self.project / "src" / "demo" / "app.py"
        self.original = self.app.read_text(encoding="utf-8")

    def phase_and_next(self) -> tuple[str, str]:
        code, out, err = run("next", "--path", str(self.project), "--json")
        assert code == 0, err
        payload = json.loads(out)
        return payload["phase"], payload["next"]

    def test_a_green_check_goes_stale_when_the_code_changes(self) -> None:
        self.assertEqual(run("check", "--path", str(self.project))[0], 0)
        self.assertEqual(self.phase_and_next()[0], "ship")

        self.app.write_text(self.original + "# a change nobody checked\n", encoding="utf-8")

        phase, action = self.phase_and_next()
        self.assertEqual(phase, "verify")
        self.assertIn("changed after the last green check", action)

    def test_a_check_with_uncommitted_work_stays_current_while_it_is_unchanged(self) -> None:
        self.app.write_text(self.original + "# a change\n", encoding="utf-8")
        self.assertEqual(run("check", "--path", str(self.project))[0], 0)
        self.assertEqual(self.phase_and_next()[0], "ship")

    def test_committing_exactly_what_was_checked_does_not_make_it_stale(self) -> None:
        # "check, then commit" is the normal order; it must not send the agent
        # back to verify the same tree again.
        self.app.write_text(self.original + "# a change\n", encoding="utf-8")
        self.assertEqual(run("check", "--path", str(self.project))[0], 0)
        commit_all(self.project, "the checked change")
        self.assertEqual(self.phase_and_next()[0], "ship")

    def test_a_commit_of_something_else_does_make_it_stale(self) -> None:
        self.assertEqual(run("check", "--path", str(self.project))[0], 0)
        (self.project / "server" / "app.py").write_text("raise SystemExit('untested')\n", encoding="utf-8")
        commit_all(self.project, "untested change")
        self.assertEqual(self.phase_and_next()[0], "verify")

    def test_editing_an_uncommitted_file_again_is_detected(self) -> None:
        self.app.write_text(self.original + "# first edit\n", encoding="utf-8")
        self.assertEqual(run("check", "--path", str(self.project))[0], 0)
        self.app.write_text(self.original + "# second edit\n", encoding="utf-8")
        self.assertEqual(self.phase_and_next()[0], "verify")

    def test_an_edit_outside_the_managed_block_makes_a_green_check_stale(self) -> None:
        # `AGENTS.md` was exempt as a whole, so a changed rule left the green
        # check current and the loop in `ship`.
        self.assertEqual(run("check", "--path", str(self.project))[0], 0)
        self.assertEqual(self.phase_and_next()[0], "ship")
        agents = self.project / "AGENTS.md"
        agents.write_text(agents.read_text(encoding="utf-8") + "- a rule nobody checked\n", encoding="utf-8")

        self.assertEqual(self.phase_and_next()[0], "verify")

    def test_a_committed_edit_outside_the_managed_block_makes_a_green_check_stale(self) -> None:
        self.assertEqual(run("check", "--path", str(self.project))[0], 0)
        agents = self.project / "AGENTS.md"
        agents.write_text(agents.read_text(encoding="utf-8") + "- a rule nobody checked\n", encoding="utf-8")
        commit_all(self.project, "a new rule")

        self.assertEqual(self.phase_and_next()[0], "verify")

    def test_a_subproject_stays_green_after_next_rewrites_the_managed_block(self) -> None:
        outer = self.tmp / "monorepo"
        outer.mkdir()
        project = outer / "services" / "demo"
        code, out, err = run("init", "--path", str(project), "--layout", "webapp", "--stack", "python")
        self.assertEqual(code, 0, out + err)
        git(outer, "init")
        commit_all(outer, "init")

        self.assertEqual(run("check", "--path", str(project))[0], 0)
        self.assertEqual(run("next", "--path", str(project))[0], 0)
        code, out, err = run("next", "--path", str(project), "--json")
        self.assertEqual(code, 0, out + err)
        self.assertEqual(json.loads(out)["phase"], "ship")

        code, out, err = run("ship", "--path", str(project), "--dry-run", "--json")
        self.assertEqual(code, 0, out + err)
        refusals = json.loads(out).get("would_refuse", [])
        self.assertFalse(any("AGENTS.md" in item for item in refusals), refusals)

    def test_deleting_a_checked_file_is_detected(self) -> None:
        extra = self.project / "src" / "demo" / "extra.py"
        extra.write_text("X = 1\n", encoding="utf-8")
        self.assertEqual(run("check", "--path", str(self.project))[0], 0)
        extra.unlink()
        self.assertEqual(self.phase_and_next()[0], "verify")

    def test_the_evidence_records_which_commit_was_checked(self) -> None:
        commit = head(self.project)
        run("check", "--path", str(self.project))
        self.assertIn(f"- commit: {commit}", (self.project / "verify" / "evidence.md").read_text(encoding="utf-8"))

    def test_without_git_there_is_nothing_to_bind_to(self) -> None:
        shutil.rmtree(self.project / ".git")
        self.assertEqual(run("check", "--path", str(self.project))[0], 0)
        self.app.write_text("BROKEN = (((\n", encoding="utf-8")
        self.assertEqual(self.phase_and_next()[0], "ship", "ship re-runs the checks either way")
        evidence = (self.project / "verify" / "evidence.md").read_text(encoding="utf-8")
        self.assertIn("- commit: (project is not tracked by git)", evidence)


class QuietCommandsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="galadon-quiet-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.project = self.tmp / "demo"
        code, out, err = run("init", "--path", str(self.project), "--layout", "webapp", "--stack", "python")
        self.assertEqual(code, 0, out + err)

    def test_next_does_not_rewrite_files_when_nothing_changed(self) -> None:
        agents = self.project / "AGENTS.md"
        run("next", "--path", str(self.project))
        before = agents.stat().st_mtime_ns
        time.sleep(0.05)

        run("next", "--path", str(self.project))
        run("next", "--path", str(self.project))

        self.assertEqual(agents.stat().st_mtime_ns, before)

    def test_the_managed_block_does_follow_the_phase(self) -> None:
        run("check", "--path", str(self.project), "--json")
        code, out, err = run("next", "--path", str(self.project))
        self.assertEqual(code, 0, err)
        self.assertIn("phase: ship", (self.project / "AGENTS.md").read_text(encoding="utf-8"))
        self.assertIn("demo: ship / agent", out)

    def test_no_state_file_is_written_for_nobody_to_read(self) -> None:
        run("next", "--path", str(self.project))
        self.assertFalse((self.project / ".galadon" / "state.json").exists())


class AcceptanceScopeTests(unittest.TestCase):
    def test_only_the_acceptance_section_counts(self) -> None:
        from galadon.config import load_config
        from galadon.loop import unchecked_acceptance

        tmp = Path(tempfile.mkdtemp(prefix="galadon-accept-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        project = tmp / "demo"
        (project / "spec").mkdir(parents=True)
        (project / "spec" / "spec.md").write_text(
            "# spec\n\n## Problem\n\np\n\n## Acceptance\n\n- [x] a\n- [X] b\n\n"
            "### Later\n- [x] c\n\n## Non-goals\n\nn\n\n"
            "## Open questions\n\n- [ ] something for another day\n",
            encoding="utf-8",
        )
        (project / "galadon.yaml").write_text("project: demo\ntemplate: web\n", encoding="utf-8")
        self.assertEqual(unchecked_acceptance(project, load_config(project)), 0)

        (project / "spec" / "spec.md").write_text(
            "# spec\n\n## Problem\n\np\n\n## Acceptance\n\n- [x] a\n- [ ] b\n",
            encoding="utf-8",
        )
        self.assertEqual(unchecked_acceptance(project, load_config(project)), 1)

    def ship_project(self, spec: str) -> Path:
        tmp = Path(tempfile.mkdtemp(prefix="galadon-accept-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        project = tmp / "demo"
        (project / "spec").mkdir(parents=True)
        (project / "spec" / "spec.md").write_text(spec, encoding="utf-8")
        server = ProbeServer()
        self.addCleanup(server.stop)
        (project / "galadon.yaml").write_text(
            "project: demo\ntemplate: web\n"
            "deploy:\n"
            f"  probe_url: '{server.url}'\n"
            "  probe_expect: abc1234\n"
            "checks:\n"
            "  build: 'true'\n"
            "  test: 'true'\n",
            encoding="utf-8",
        )
        return project

    def assert_gate_holds(self, project: Path, detail: str) -> None:
        code, out, _err = run("check", "--path", str(project))
        self.assertEqual(code, 1)
        self.assertIn(f"[1] spec: spec/spec.md {detail}", out)

        code, out, err = run("ship", "--path", str(project), "--json")

        self.assertNotEqual(code, 0, out)
        self.assertNotIn("Traceback", err)
        self.assertFalse((project / "release" / "release.json").exists(), "nothing was released")

    def test_an_h3_acceptance_heading_does_not_pass_the_gate(self) -> None:
        # "## Acceptance" is a substring of "### Acceptance", so unticked boxes
        # under the smaller heading read as a complete spec with nothing open.
        project = self.ship_project(
            "# spec\n\n## Problem\n\np\n\n### Acceptance\n\n- [ ] a\n\n## Non-goals\n\nn\n"
        )

        self.assert_gate_holds(project, "is missing ## Acceptance")

    def test_an_acceptance_section_without_a_checkbox_does_not_pass_the_gate(self) -> None:
        # The spec's only checkbox sat under Non-goals, so "at least one
        # checkbox" held while the acceptance section had nothing to tick.
        project = self.ship_project(
            "# spec\n\n## Problem\n\np\n\n## Acceptance\n\nIt works.\n\n"
            "## Non-goals\n\n- [x] nothing else\n"
        )

        self.assert_gate_holds(project, "has no checkbox under ## Acceptance")


class DoneActionTests(unittest.TestCase):
    def test_done_names_how_to_start_the_next_loop(self) -> None:
        from galadon.loop import ACTIONS

        self.assertEqual(ACTIONS["done"], "Loop complete. Update the spec for the next loop, then run `galadon new`.")


if __name__ == "__main__":
    unittest.main()
