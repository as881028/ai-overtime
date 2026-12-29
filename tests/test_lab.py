"""Offline R06–R09 acceptance paths. Only temporary Git repositories are mutated."""

import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from overtime import lab, runner


ALL = ["PERF_100X", "DEDUP", "MEMORY", "QUERY", "TESTS", "PROPERTY",
       "COUNTEREXAMPLE", "BUG_FIX", "FULL_VALIDATION"]


def stage(task, phase, number=0):
    request = dict(task, phase=phase, session_id=f"session-{phase}-{number}")
    with tempfile.TemporaryDirectory() as work:
        proc = subprocess.run([sys.executable, "-I", "-B", str(Path(runner.__file__).resolve())],
                              input=json.dumps(request).encode(), capture_output=True, cwd=work,
                              env={"PATH": "/usr/bin:/bin", "LANG": "C"}, check=True, timeout=15)
        if list(Path(work).iterdir()):
            raise AssertionError("Session wrote files")
    return json.loads(proc.stdout)


class RunnerTests(unittest.TestCase):
    def test_selected_steps_and_optional_checks(self):
        self.assertEqual(runner.plan([]), [])
        scopes = runner.plan(ALL)
        self.assertEqual([s["module"] for s in scopes], ["search", "report", "sort"])
        self.assertCountEqual([step for scope in scopes for step in scope["steps"]], ALL)
        analyze = stage(dict(enabled_steps=["TESTS"]), "ANALYZE")
        self.assertIn("僅記錄", analyze["summary"])
        for key in ALL:
            with self.subTest(key=key):
                task = dict(runner.plan([key])[0], enabled_steps=[key], phase="OPTIMIZE")
                result = runner.run(task, ".")
                task.update(checkpoint={"patch": result["patch"]}, phase="VERIFY")
                checked = runner.run(task, ".")
                self.assertEqual(checked["verdict"], "pass")
                self.assertGreater(checked["validation"]["passed"], 10)
                if task["kind"] == "tests":
                    self.assertNotIn("+++ b/search.py", result["patch"])
                    self.assertEqual(checked["benchmark"]["mutants_after"], 1)

    def test_required_checks_survive_disabling_extended_validation(self):
        t = dict(module="search", kind="optimization", enabled_steps=["PERF_100X"], scenario="repair")
        first = stage(t, "OPTIMIZE")
        t.update(checkpoint={"patch": first["patch"]})
        failure = stage(t, "VERIFY")
        self.assertEqual(failure["verdict"], "fail")
        self.assertFalse(failure["benchmark"]["workload_correct"])
        self.assertGreater(failure["validation"]["failed"], 0)
        self.assertTrue(failure["validation"]["counterexamples"])
        repaired = stage(dict(t, repair_count=1), "REPAIR")
        self.assertNotEqual(first["patch"], repaired["patch"])
        passed = stage(dict(t, checkpoint={"patch": repaired["patch"]}), "VERIFY", 1)
        self.assertEqual(passed["verdict"], "pass")
        self.assertEqual(len(passed["benchmark"]["samples_before"]), 5)
        self.assertGreater(passed["benchmark"]["row_scans_before"], passed["benchmark"]["row_scans_after"])

    def test_no_gain_and_ambiguous_are_distinct(self):
        for scenario, verdict in (("no_gain", "no_gain"), ("ambiguous", "unknown")):
            result = stage(dict(scenario=scenario, module="search", kind="optimization"), "OPTIMIZE")
            self.assertEqual(result["verdict"], verdict)
            self.assertFalse(result["patch"])


class LabTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.lab = lab.Lab(self.root)
        self.base = self.lab.base("project")

    def git(self, *args):
        directory, = self.root.glob("*.git")
        return subprocess.check_output(
            ["git", "--git-dir=" + str(directory), *args], cwd=directory, env=lab.ENV,
            timeout=15, text=True, stderr=subprocess.PIPE).strip()

    def task(self, scope=None, **changes):
        task = dict(scope or runner.plan(ALL)[0])
        key = task["module"]
        task.update(repo_id="project", job_id="job", enabled_steps=ALL, scenario="normal",
                    base_sha=self.base, previous_sha="", revision_id="revision-" + key,
                    validation_id="ci-" + key, change_id="change-" + key, repair_count=0,
                    profile_digest="rules-v1")
        task.update(changes)
        return task

    def candidate(self, task):
        n = task["repair_count"]
        proposal = stage(task, "REPAIR" if n else "OPTIMIZE", n)
        task["candidate_digest"] = hashlib.sha256(proposal["patch"].encode()).hexdigest()
        task["candidate_sha"] = self.lab.freeze(task, proposal)
        task["checkpoint"] = {"patch": proposal["patch"]}
        verified = stage(task, "VERIFY", n)
        self.assertNotEqual(verified["validation"]["session_id"], proposal["validation"]["session_id"])
        self.assertEqual(verified["validation"]["candidate_sha"], task["candidate_sha"])
        return verified

    def reviewed(self, task):
        checked = self.candidate(task)
        self.assertEqual(checked["verdict"], "pass")
        review = stage(dict(task, automatic=True), "REVIEW")
        self.assertNotEqual(review["validation"]["session_id"], checked["validation"]["session_id"])
        task["auto_review"] = runner.review_record(review)
        return checked

    def passed(self, task):
        checked = self.reviewed(task)
        evidence = self.lab.ci(task)
        self.assertNotEqual(evidence["validation"]["session_id"], checked["validation"]["session_id"])
        self.assertEqual(evidence["verdict"], "pass")
        return evidence

    def test_three_independent_actual_git_changes(self):
        for scope in runner.plan(ALL):
            task = self.task(scope)
            evidence = self.passed(task)
            mr = self.lab.publish(task, evidence)
            sha = mr["head_sha"]
            self.assertEqual(self.git("rev-parse", mr["branch"]), sha)
            self.assertEqual(self.git("rev-parse", sha + "^"), self.base)
            self.assertEqual(self.git("show", "-s", "--format=%ae", sha), "bot@mock.invalid")
            paths = self.git("diff", "--name-only", self.base, sha).splitlines()
            self.assertIn(scope["module"] + ".py", paths)
            self.assertTrue(all(scope["module"] in name for name in paths))
            self.assertIn("smoke_search.py", evidence["validation"]["checks"])
            if scope["module"] == "report":
                b = evidence["benchmark"]
                self.assertLess(b["peak_after_bytes"], b["peak_before_bytes"])
            if scope["kind"] == "bug":
                self.assertIn("regression_sort.py", paths)
                self.assertIn("Bug Fix", mr["title"])
                self.assertIn("同優先序", mr["description"])
        self.assertEqual(self.git("rev-parse", "main"), self.base)
        self.assertEqual(self.git("remote"), "")
        self.assertEqual([m["iid"] for m in self.lab.list_mrs("project")], [1, 2, 3])

    def test_bad_candidates_and_three_repairs_cannot_publish(self):
        task = self.task(scenario="broken")
        shas = set()
        for n in range(4):
            task.update(repair_count=n, revision_id=f"rev-{n}", validation_id=f"ci-{n}")
            result = self.candidate(task)
            self.assertEqual(result["verdict"], "fail")
            shas.add(task["candidate_sha"])
            with self.assertRaises(ValueError):
                self.lab.publish(task, result)
        self.assertEqual(len(shas), 4)
        with self.assertRaisesRegex(ValueError, "INVALID_REPAIR_ROUND"):
            runner.run(dict(task, phase="REPAIR", repair_count=4), self.root)
        self.assertEqual(self.lab.list_mrs("project"), [])

    def test_protected_paths_and_untrusted_data_never_run(self):
        task = self.task()
        marker = self.root / "must-not-exist"
        payload = f'open("{marker}", "w").close()'
        unsafe = stage(dict(task, scenario="unsafe"), "OPTIMIZE")
        good = stage(dict(task, prompt=payload, reason=payload), "OPTIMIZE")
        self.assertNotIn(payload, good["patch"])
        for candidate in (unsafe["patch"], good["patch"] + payload,
                          good["patch"].replace("assert ", "pass # "), "diff --git a/../x b/../x"):
            with self.assertRaisesRegex(ValueError, "UNAPPROVED_PATCH"):
                self.lab.freeze(task, {"patch": candidate})
        with self.assertRaises(ValueError):
            self.lab.base("../project")
        self.assertFalse(marker.exists())
        self.assertEqual(self.git("rev-parse", "main"), self.base)
        self.assertEqual(self.lab.list_mrs("project"), [])

    def test_ci_rejects_spliced_versions_and_older_batches(self):
        task = self.task()
        first = self.passed(task)
        for review in (None, dict(task["auto_review"], candidate_sha="old"),
                       dict(task["auto_review"], findings=[{"path":"search.py"}])):
            with self.assertRaisesRegex(ValueError, "INVALID_REVIEW"):
                self.lab.publish(dict(task, auto_review=review), first)
        self.assertEqual(self.lab.ci(task), first)
        for field in ("revision_id", "candidate_sha", "base_sha", "profile_digest", "validation_id"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.lab.publish(dict(task, **{field: "unexpected"}), first)
        with self.assertRaises(ValueError):
            self.lab.publish(task, dict(first, validation=dict(first["validation"], jobs=[])))
        newer = dict(task, validation_id="ci-rerun")
        with patch.object(lab, "_isolated_ci", side_effect=OSError("simulated outage")):
            with self.assertRaises(OSError):
                self.lab.ci(newer)
        with self.assertRaises(ValueError):
            self.lab.publish(task, first)
        with self.assertRaises(ValueError):
            self.lab.ci(task)
        self.assertEqual(self.lab.list_mrs("project"), [])

    def test_failed_required_ci_blocks_a_verified_candidate(self):
        task = self.task(scenario="ci_fail")
        self.reviewed(task)
        evidence = self.lab.ci(task)
        self.assertEqual(evidence["verdict"], "fail")
        with self.assertRaisesRegex(ValueError, "INVALID_CI_RECEIPT"):
            self.lab.publish(task, evidence)
        self.assertEqual(self.lab.list_mrs("project"), [])

    def test_concurrent_replay_and_update_preserve_original_mr(self):
        first = self.task()
        evidence = self.passed(first)
        with ThreadPoolExecutor(2) as pool:
            def replay(_):
                return lab.Lab(self.root).publish(first, evidence)
            original, duplicate = pool.map(replay, range(2))
        self.assertEqual(original, duplicate)
        review = stage(first, "REVIEW")
        self.assertIn("唯讀", review["summary"])
        self.assertEqual(self.lab.lookup("project", first["change_id"]), original)
        revised = self.task(job_id="job2", revision_id="v2", previous_sha=original["head_sha"],
                            validation_id="ci-v2", checkpoint=first["checkpoint"])
        result = self.passed(revised)
        # T45. The reviewer changed metadata after the revision was requested.
        edits = dict(description="人工補充風險", title="審查者更新", labels=["waiting"], reviewers=["owner"])
        with self.lab._project("project") as external:
            external.state["mrs"][first["change_id"]].update(edits)
            external.save()
        second = self.lab.publish(revised, result)
        self.assertEqual(len(self.lab.list_mrs("project")), 1)
        self.assertEqual(self.git("rev-parse", second["head_sha"] + "^"), original["head_sha"])
        self.assertNotEqual(second["head_sha"], original["head_sha"])
        for key in ("iid", "branch", "url"):
            self.assertEqual(second[key], original[key])
        for key, value in edits.items():
            self.assertEqual(second[key], value)
        with self.assertRaises(ValueError):
            self.lab.publish(first, evidence)
        self.lab.set_state("project", first["change_id"], "closed")
        with self.assertRaises(ValueError):
            self.lab.publish(revised, result)
        self.assertEqual(self.lab.lookup("project", first["change_id"])["state"], "closed")

    def test_missing_target_cannot_be_silently_recreated(self):
        task = self.task()
        evidence = self.passed(task)
        self.git("update-ref", "-d", "refs/heads/main", self.base)
        with self.assertRaises(ValueError):
            self.lab.publish(task, evidence)
        self.assertEqual(self.git("for-each-ref", "refs/heads/main"), "")

    def test_moved_source_or_target_cannot_create_mr(self):
        task = self.task()
        evidence = self.passed(task)
        ref = "refs/heads/ai-overtime/job/" + task["change_id"]
        self.git("update-ref", ref, self.base)
        with self.assertRaises(ValueError):
            self.lab.publish(task, evidence)
        self.assertEqual(self.git("rev-parse", ref), self.base)
        # An independent human target move also invalidates the old check.
        self.git("update-ref", "-d", ref, self.base)
        self.git("update-ref", "refs/heads/main", task["candidate_sha"], self.base)
        with self.assertRaises(ValueError):
            self.lab.publish(task, evidence)
        self.assertEqual(self.lab.list_mrs("project"), [])


if __name__ == "__main__":
    unittest.main()
