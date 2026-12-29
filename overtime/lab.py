"""Local-only GitLab adapter. No remotes, checkout hooks or user git identity.

Each mock project has a private bare repository. The commit, branch and MR use
real Git object IDs. A refs/mock/state blob stores simulated receipts and MR
metadata. CAS updates that blob and the bot branch in one Git transaction.
"""

import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

from . import runner


ZERO = "0" * 40
MAIN = "refs/heads/main"
STATE = "refs/mock/state"
BOT = "AI Overtime Bot"
REQUIRED_JOBS = ("contracts", "benchmark", "fixture-tests")
ENV = dict(PATH=os.defpath, HOME="/nonexistent", LANG="C", GIT_CONFIG_GLOBAL=os.devnull,
           GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="",
           GIT_NO_REPLACE_OBJECTS="1", GIT_AUTHOR_NAME=BOT, GIT_COMMITTER_NAME=BOT,
           GIT_AUTHOR_EMAIL="bot@mock.invalid", GIT_COMMITTER_EMAIL="bot@mock.invalid",
           GIT_AUTHOR_DATE="2000-01-01T00:00:00Z", GIT_COMMITTER_DATE="2000-01-01T00:00:00Z")


def _json(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _require(ok, code="VERSION_MISMATCH"):
    if not ok:
        raise ValueError(code)


def _id(value):
    _require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", value),
             "INVALID_IDENTIFIER")
    return value


def _run(command, **options):
    try:
        return subprocess.run(command, capture_output=True, timeout=15, **options)
    except subprocess.TimeoutExpired:
        raise TimeoutError("ISOLATED_PROCESS_TIMEOUT") from None


class _Project:
    def __init__(self, path):
        self.path = path
        fresh = all(child.name == "lab.lock" for child in path.iterdir())
        if fresh:
            self.git("init", "-q", "--bare", "--template=", "--initial-branch=main")
            self.base = self.commit(runner.baseline(), None, "Synthetic fixture v1")
            self.git("update-ref", MAIN, self.base, ZERO)
        else:
            self.base = self.head(MAIN)
            _require(self.base, "TARGET_BRANCH_MISSING")
        self.version = self.head(STATE)
        self.state = json.loads(self.git("cat-file", "blob", self.version)) if self.version else {
            "mrs": {}, "candidates": {}, "validations": {}, "batches": {}, "revisions": {}}

    def git(self, *args, data="", missing=False, binary=False):
        response = _run(
            ["git", "--git-dir=" + str(self.path), "-c", "core.hooksPath=" + os.devnull, *args],
            cwd=self.path, env=ENV, input=data.encode())
        if missing and response.returncode == 1:
            return ""
        _require(response.returncode == 0, "GIT_OPERATION_REJECTED")
        return response.stdout if binary else response.stdout.decode().rstrip("\n")

    def head(self, ref):
        return self.git("rev-parse", "--verify", "--quiet", ref, missing=True)

    def commit(self, files, parent, message):
        # Only trusted fixture paths/bytes reach Git. No patch parser or user command.
        names = sorted(files)
        with tempfile.TemporaryDirectory() as temp:
            paths = [Path(temp) / name for name in names]
            for path, name in zip(paths, names):
                path.write_bytes(files[name].encode())
            ids = self.git("hash-object", "-w", "--no-filters", "--", *map(str, paths)).splitlines()
        tree = self.git("mktree", data="".join(
            f"100644 blob {oid}\t{name}\n" for name, oid in zip(names, ids)))
        parents = ("-p", parent) if parent else ()
        return self.git("commit-tree", tree, *parents, "-m", message)

    def materialize(self, sha):
        # Cross-check names, modes and all bytes from the frozen commit, never
        # extracting files from an untrusted repository into a working tree.
        names, blobs = [], []
        for line in self.git("ls-tree", sha).splitlines():
            meta, name = line.split("\t", 1)
            mode, kind, blob = meta.split(" ")
            _require(mode == "100644" and kind == "blob", "UNAPPROVED_FILE_TYPE")
            names.append(name)
            blobs.append(blob)
        raw = self.git("cat-file", "--batch", data="\n".join(blobs) + "\n", binary=True)
        files = {}
        for name, blob in zip(names, blobs):
            header, _, raw = raw.partition(b"\n")
            oid, kind, count = header.decode().split(" ")
            _require(kind == "blob" and oid == blob)
            files[name], raw = raw[:int(count)].decode(), raw[int(count)+1:]
        return files

    def save(self, commands=""):
        oid = self.git("hash-object", "-w", "--stdin", data=_json(self.state))
        self.git("update-ref", "--stdin", data=(
            f"verify {MAIN} {self.base}\n{commands}update {STATE} {oid} {self.version or ZERO}\n"))
        self.version = oid

    def lookup(self, change):
        mr = self.state["mrs"].get(change)
        if mr:
            head = self.head("refs/heads/" + mr["branch"])
            return dict(mr, head_sha=head, external=head != mr["head_sha"])

    def current(self, expected):
        cid = expected["id"]
        remote = self.lookup(cid)
        receipt = self.state["validations"].get(cid, {})
        return bool(remote and remote["state"] == "opened" and not remote["external"]
                    and self.base == expected["base_sha"]
                    and all(remote[k] == expected[k] for k in
                            ("head_sha", "base_sha", "revision_id", "validation_id"))
                    and receipt.get("passed") and receipt.get("id") == expected["validation_id"]
                    and receipt.get("result", {}).get("validation") == expected["ci"])

    def check_source(self, task):
        existing = self.lookup(task["change_id"])
        if existing:
            _require(existing["state"] == "opened" and not existing["external"]
                     and existing["head_sha"] == task.get("previous_sha")
                     and existing["module"] == task["module"] and existing["kind"] == task["kind"],
                     "SOURCE_BRANCH_CHANGED")
        else:
            _require(not task.get("previous_sha"), "MR_NOT_FOUND")
        return existing


def _binding(task):
    return {k: task.get(k) for k in ("repo_id", "job_id", "change_id", "base_sha", "previous_sha", "module", "kind",
                                    "revision_id", "enabled_steps", "rules_version", "profile_digest",
                                    "scenario", "candidate_digest", "repair_count")}


def _validate_version(project, task):
    cid = _id(task["change_id"])
    _require(project.base == task["base_sha"])
    frozen = project.state["candidates"].get(cid)
    _require(frozen and frozen["sha"] == task["candidate_sha"] and frozen["binding"] == _binding(task)
             and frozen["profile"] == runner.PROFILE)
    return cid


def _isolated_ci(task, patch, expected):
    body = {k: v for k, v in _binding(task).items() if v is not None}
    body.update(phase="CI", checkpoint={"patch": patch}, candidate_sha=task["candidate_sha"],
                session_id=task.get("session_id") or "ci-" + task["validation_id"])
    environment = {"PATH": os.defpath, "LANG": "C"}
    with tempfile.TemporaryDirectory() as temp:
        response = _run(
            [sys.executable, "-I", "-B", str(Path(runner.__file__).resolve())],
            input=_json(body).encode(), cwd=temp, env=environment)
        # Replay the standalone programs as well as the runner's independent
        # tests. Only write our own matched catalogue bytes, never a supplied file.
        for name, contents in expected.items():
            (Path(temp) / name).write_bytes(contents.encode())
        scripts = {}
        for name in sorted(expected):
            if name.startswith(("smoke_", "regression_")):
                check = _run([sys.executable, "-B", "-S", name], cwd=temp, env=environment)
                scripts[name] = check.returncode == 0
    if response.returncode:
        raise OSError("CI_UNAVAILABLE")
    result = json.loads(response.stdout)
    validation = result["validation"]
    validation["checks"].update(scripts)
    validation["passed"] += sum(scripts.values())
    validation["failed"] += len(scripts) - sum(scripts.values())
    if not all(scripts.values()):
        result.update(verdict="fail", summary="隔離 CI 的可重跑專案測試失敗")
    batch = task["validation_id"]
    status = "success" if result["verdict"] == "pass" else "failed"
    jobs = [dict(id=batch + "-" + name, name=name, status=status)
            for name in REQUIRED_JOBS]
    validation.update(project_id="mock-isolated-ci", pipeline_id="pipeline-" + batch,
                      validation_id=batch, jobs=jobs)
    return result


class Lab:
    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    @contextmanager
    def _project(self, repo_id):
        _require(isinstance(repo_id, str)
                 and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@:-]{0,127}", repo_id), "INVALID_REPO")
        path = self.root / (_digest(repo_id) + ".git")
        _require(not path.is_symlink(), "INVALID_REPO")
        path.mkdir(mode=0o700, exist_ok=True)
        with (path / "lab.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield _Project(path)

    def base(self, repo_id):
        with self._project(repo_id) as project:
            return project.base

    def freeze(self, task, result):
        cid = _id(task["change_id"])
        revision = _id(task["revision_id"])
        files, _ = runner.approved(task, result["patch"])
        if task.get("candidate_digest"):
            _require(task["candidate_digest"] == _digest(result["patch"]))
        with self._project(task["repo_id"]) as project:
            _require(task["base_sha"] == project.base and project.materialize(project.base) == runner.baseline())
            project.check_source(task)
            parent = task.get("previous_sha") or project.base
            _require(files != project.materialize(parent), "UNCHANGED_CANDIDATE")
            state = project.state
            candidate = project.commit(files, parent, "Synthetic candidate " + revision)
            record = dict(binding=_binding(task), sha=candidate, profile=runner.PROFILE)
            if revision in state["revisions"]:
                _require(state["candidates"].get(cid) == record)
                return candidate
            state["candidates"][cid] = record
            state["revisions"][revision] = candidate
            state["validations"].pop(cid, None)
            project.save(f"create refs/mock/candidates/{revision} {candidate}\n")
            return candidate

    def ci(self, task):
        batch = _id(task["validation_id"])
        with self._project(task["repo_id"]) as project:
            cid = _validate_version(project, task)
            state = project.state
            if batch in state["batches"]:
                previous = state["validations"].get(cid)
                _require(previous and previous["id"] == batch, "STALE_VALIDATION")
                if "result" not in previous:
                    raise OSError("CI_UNCONFIRMED")
                return previous["result"]
            project.check_source(task)
            state["batches"][batch] = cid
            state["validations"][cid] = dict(id=batch, passed=False)
            project.save()  # A failed/unknown rerun must never restore earlier green evidence.
            files = project.materialize(task["candidate_sha"])
            patch = runner.diff(files)
            expected, _ = runner.approved(task, patch)
            _require(files == expected)
            result = _isolated_ci(task, patch, expected)
            v = result["validation"]
            _require(v["profile"] == runner.PROFILE and v["candidate_sha"] == task["candidate_sha"]
                     and v["base_sha"] == task["base_sha"] and v["revision_id"] == task["revision_id"])
            state["validations"][cid].update(passed=result["verdict"] == "pass", result=result)
            project.save()
            return result

    def publish(self, task, result):
        _require(runner.review_evidence_ok(task, task.get("auto_review")), "INVALID_REVIEW")
        with self._project(task["repo_id"]) as project:
            cid = _validate_version(project, task)
            state = project.state
            receipt = state["validations"].get(cid)
            _require(receipt and receipt["passed"] and receipt["id"] == task["validation_id"]
                     and _json(receipt["result"]) == _json(result), "INVALID_CI_RECEIPT")
            sha = task["candidate_sha"]
            current = project.lookup(cid)
            if current and current["head_sha"] == sha and not current["external"]:
                _require(current["state"] == "opened", "CLOSED_MR")
                return current
            existing = project.check_source(task)
            if not existing:
                _require(not any(m["module"] == task["module"] and m["state"] == "opened"
                                 for m in state["mrs"].values()), "OPEN_MR_ALREADY_COVERS_MODULE")
                iid = len(state["mrs"]) + 1
                branch = f'ai-overtime/{_id(task["job_id"])}/{cid}'
                module = task["module"]
                category = {"optimization": "優化", "bug": "Bug Fix", "tests": "補足測試"}[task["kind"]]
                detail = result["validation"].get("reproduction", "")
                description = (
                    f'原始基準 {project.base}，原始候選 {sha}。\n'
                    f'{module}.py · {result["summary"]}。{detail}\n'
                    f'合成資料 seed=42，{result["validation"]["environment"]}。'
                    '只驗證本機範例，未連公司服務。\n'
                    f'此版已通過自動程式碼審查及獨立 CI {task["validation_id"]}。各版證據請在管理後台依 SHA 查看。'
                    '重跑 python3 -B -m unittest discover -s tests -p test_lab.py。'
                    '人工審查合併後如需撤回，請另開反向變更。')
                state["mrs"][cid] = dict(
                    repo_id=task["repo_id"], change_id=cid, iid=iid, state="opened",
                    branch=branch, target_branch="main", author=BOT, module=module, kind=task["kind"],
                    title=f"{module} · {category}", description=description,
                    url=f'/mock-gitlab/{task["repo_id"]}/{iid}')
            mr = state["mrs"][cid]
            mr.update(base_sha=project.base, head_sha=sha, revision_id=task["revision_id"],
                      validation_id=task["validation_id"])
            # Git checks the exact old SHA of both main and the source branch
            # at the same instant the mock MR is created/advanced.
            ref = "refs/heads/" + mr["branch"]
            parent = project.git("rev-parse", sha + "^")
            _require(parent == (task.get("previous_sha") or project.base))
            project.save(f'update {ref} {sha} {task.get("previous_sha") or ZERO}\n')
            observed = project.lookup(cid)
            _require(observed["head_sha"] == sha)
            return observed

    def lookup(self, repo_id, change_id):
        with self._project(repo_id) as project:
            return project.lookup(change_id)

    def list_mrs(self, repo_id):
        with self._project(repo_id) as project:
            return sorted((project.lookup(cid) for cid in project.state["mrs"]), key=lambda m: m["iid"])

    def current(self, mr):
        with self._project(mr["repo_id"]) as project:
            return project.current(mr)

    def set_state(self, repo_id, change_id, state, expected=None):
        """Simulate an external human decision. Never write to the target branch."""
        _require(state in ("opened", "closed", "merged"), "INVALID_MR_STATE")
        with self._project(repo_id) as project:
            mr = project.state["mrs"].get(change_id)
            _require(mr, "MR_NOT_FOUND")
            _require(mr["state"] == "opened" or mr["state"] == state, "CLOSED_MR")
            if state == "merged":
                _require(expected and expected["id"] == change_id and project.current(expected))
            mr.update(state=state)
            project.save(f'verify refs/heads/{mr["branch"]} {mr["head_sha"]}\n')
            return project.lookup(change_id)
