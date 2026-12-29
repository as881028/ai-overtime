"""Offline OpenCode substitute and independent validator for the synthetic Git repo.

Only functions shipped in fixtures/ can run. Patches from a worker, prompt text
and reviewer feedback are data. Neither shell commands nor Python supplied by a
caller are evaluated. A verifier selects an approved implementation by comparing
the entire base-relative diff, then runs the contracts in a fresh process.
"""

import ast
import difflib
import hashlib
import importlib.util
import inspect
import json
import random
import statistics
import sys
import time
import tracemalloc
from pathlib import Path


def _fixture(name):
    path = Path(__file__).resolve().parents[1] / "fixtures" / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BASE = _fixture("baseline")
FIRST = _fixture("optimized")
NEXT = _fixture("revised")
WRONG = _fixture("broken")
PROFILE = hashlib.sha256(b"".join(Path(m.__file__).read_bytes()
                                  for m in (BASE, FIRST, NEXT, WRONG)) +
                         Path(__file__).read_bytes()).hexdigest()
SCOPES = {"search": ("optimization", "tests"), "report": ("optimization",), "sort": ("bug",)}
STEPS = {
    "search": ("PERF_100X", "QUERY", "TESTS", "PROPERTY", "COUNTEREXAMPLE", "FULL_VALIDATION"),
    "report": ("DEDUP", "MEMORY"),
    "sort": ("BUG_FIX",),
}
SCENARIOS = ("normal", "repair", "broken", "no_gain", "ambiguous", "ci_fail", "unsafe", "review_repair")


def plan(enabled_steps):
    """Coalesce compatible edits. Never mix the known sorting bug into a speedup."""
    work = []
    for module, keys in STEPS.items():
        selected = [key for key in keys if key in enabled_steps]
        if selected:
            kind = SCOPES[module][0]
            if module == "search" and not set(selected) & {"PERF_100X", "QUERY"}:
                kind = "tests"
            work.append(dict(module=module, kind=kind, step=selected[0], steps=selected))
    return work


def _script(module, test):
    return (f"from {module} import {module}\n\n" + inspect.getsource(test) +
            f'\nif __name__ == "__main__":\n    {test.__name__}({module})\n')


def baseline():
    files = {}
    for module in SCOPES:
        files[module + ".py"] = inspect.getsource(getattr(BASE, module))
        files["smoke_" + module + ".py"] = _script(module, getattr(BASE, "smoke_" + module))
    return files


def _scope(task):
    module = task.get("module")
    if module not in SCOPES or task.get("kind") not in SCOPES[module]:
        raise ValueError("INVALID_FIXTURE_SCOPE")
    if "enabled_steps" in task:
        if not any(p["module"] == module and p["kind"] == task["kind"]
                   for p in plan(task["enabled_steps"])):
            raise ValueError("DISABLED_FIXTURE_SCOPE")
    return module


def _files(task, variant):
    module = _scope(task)
    files = baseline()
    if task["kind"] != "tests":
        files[module + ".py"] = inspect.getsource(getattr(variant, module))
    if task["kind"] in ("bug", "tests") or (
        module == "search" and set(STEPS["search"][2:]).intersection(task.get("enabled_steps", []))
    ):
        files["regression_" + module + ".py"] = _script(module, getattr(variant, "regression_" + module))
    if task.get("scenario") == "review_repair" and not task.get("repair_count"):
        # Existing tests still pass, but the added assertion cannot catch a regression.
        regression = "regression_" + module + ".py"
        target = regression if regression in files else module + ".py"
        files[target] += "\nassert True\n"
    return files


def diff(files):
    base = baseline()
    chunks = []
    for path, contents in sorted(files.items()):
        old = base.get(path, "")
        if old != contents:
            chunks.append(f"diff --git a/{path} b/{path}\n")
            if path not in base:
                chunks.append("new file mode 100644\n")
            chunks.extend(difflib.unified_diff(
                old.splitlines(True), contents.splitlines(True),
                "a/" + path if path in base else "/dev/null", "b/" + path))
    return "".join(chunks)


def approved(task, patch):
    """Reject any extra path, missing test, mode change or non-catalogue content."""
    for variant in (FIRST, NEXT, WRONG):
        files = _files(task, variant)
        if patch == diff(files):
            return files, variant
    raise ValueError("UNAPPROVED_PATCH")


REVIEW_CHECKS = ("公開函式參數不變", "未直接呼叫 print、open、exec 或 eval", "既有測試未修改", "無常數斷言或空白測試")


def review_record(result):
    v = result["validation"]
    return dict(v.get("review", {}), verdict=result["verdict"], summary=result["summary"],
                **{k: v[k] for k in ("session_id", "candidate_sha", "base_sha", "revision_id", "profile_digest")})


def review_evidence_ok(task, review):
    if (not isinstance(review, dict) or review.get("verdict") != "pass" or review.get("findings") != []
            or not review.get("session_id") or not all(
                review.get(k) and review[k] == task.get(k)
                for k in ("candidate_sha", "revision_id", "base_sha", "candidate_digest", "profile_digest"))):
        return False
    files = _files(task, FIRST)
    base = baseline()
    return (review.get("files") == sorted(name for name in files if files[name] != base.get(name))
            and isinstance(review.get("checks"), dict) and set(review["checks"]) == set(REVIEW_CHECKS)
            and all(value is True for value in review["checks"].values()))


def review_patch(task, patch):
    """Inspect the exact approved diff, independently of benchmark and test outcomes."""
    files, _ = approved(task, patch)
    base = baseline()
    changed = sorted(name for name in files if files[name] != base.get(name))
    findings = []
    module = task["module"]
    checks = dict.fromkeys(REVIEW_CHECKS, True)

    def flag(name, path, line, detail):
        checks[name] = False
        findings.append(dict(path=path, line=line, detail=detail))

    for path in changed:
        tree = ast.parse(files[path])
        if path == module + ".py":
            original = ast.parse(base[path]).body[0]
            current = tree.body[0]
            if (not isinstance(current, ast.FunctionDef) or current.name != original.name
                    or ast.dump(current.args) != ast.dump(original.args)):
                flag("公開函式參數不變", path, 1, "函式名稱或參數與原版不一致")
        elif path in base:
            flag("既有測試未修改", path, 1, "既有測試遭改寫")
        elif not any(isinstance(n, ast.Assert) for n in ast.walk(tree)):
            flag("無常數斷言或空白測試", path, 1, "新增測試缺少斷言")
        for node in ast.walk(tree):
            if isinstance(node, ast.Assert) and isinstance(node.test, ast.Constant):
                flag("無常數斷言或空白測試", path, node.lineno, "常數斷言沒有檢查執行結果")
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in (
                    "print", "open", "exec", "eval"):
                flag("未直接呼叫 print、open、exec 或 eval", path, node.lineno, "發現範圍外操作 " + node.func.id)
    return dict(files=changed, checks=checks, findings=findings,
                candidate_digest=hashlib.sha256(patch.encode()).hexdigest(),
                limitations="僅檢查合成專案的差異與指定規則，未審查公司業務規則或正式環境。")


def _examples(module, extensive):
    """Independent inputs, including cross-owner data and a replayable seed."""
    if module == "search":
        rows = [("a", 1, 0), ("b", 1, 9), ("a", 2, -2), ("a", 1, 1)]
        yield "重複查詢及排序", (rows, "a", [2, 1, 2, 3]), [-2, 0, 1, -2]
        yield "不同使用者", (rows, "b", [1, 2]), [9]
        yield "無權限", (rows, "c", [1]), []
        yield "空查詢", (rows, "a", []), []
    elif module == "report":
        rows = [("a", 10**16), ("a", -1), ("b", 3), ("a", 0)]
        yield "整數精度", (rows, "a"), (10**16, -1)
        yield "不同使用者", (rows, "b"), (3, 0)
        yield "無權限", (rows, "c"), (0, 0)
    else:
        yield "同優先序依序號遞增", ([(1, 2), (1, 1)],), [(1, 1), (1, 2)]
        yield "重複資料", ([(0, 1), (0, 1)],), [(0, 1), (0, 1)]
        yield "不同優先序", ([(3, 1), (-1, 2)],), [(-1, 2), (3, 1)]
    rng = random.Random(42)
    for i in range(64 if extensive else 8):
        rows = [(rng.choice("ab"), rng.randrange(6), rng.randrange(-99, 99)) for _ in range(i)]
        if module == "search":
            args = (rows, "a", [rng.randrange(6) for _ in range(i)])
            expected = BASE.search(*args)
        elif module == "report":
            args = ([(u, v) for u, _, v in rows], "a")
            expected = BASE.report(*args)
        else:
            args = ([(k, v) for _, k, v in rows],)
            expected = sorted(args[0])
        yield f"seed=42/{i}", args, expected


def _workload(module):
    if module == "search":
        rows = [("ab"[i % 2], i % 31, i) for i in range(768)]
        return rows, "a", [i % 33 for i in range(96)]
    if module == "report":
        return [("ab"[i % 2], i % 31 - 15) for i in range(4096)], "a"
    return ([(i % 16, 2048 - i) for i in range(2048)],)


def _measure(module, before, after):
    args = _workload(module)
    functions = [before, after]
    samples = [[], []]
    outputs = []
    # A first call on each side, then five alternating warm batches.
    for batch in range(6):
        for side in (batch % 2, 1 - batch % 2):
            start = time.perf_counter_ns()
            output = functions[side](*args)
            samples[side].append(round((time.perf_counter_ns() - start) / 1e6, 6))
            if batch == 0:
                outputs.append(output)
    peaks = []
    for fn in functions:
        tracemalloc.start()
        try:
            fn(*args)
            peaks.append(tracemalloc.get_traced_memory()[1])
        finally:
            tracemalloc.stop()
    medians = [statistics.median(group[1:]) for group in samples]
    correct = sorted(args[0]) if module == "sort" else outputs[0]
    data = dict(metric="P50", unit="ms", before=medians[0], after=medians[1],
                speedup=round(medians[0] / max(medians[1], 1e-6), 3),
                p50_before_ms=medians[0], p50_after_ms=medians[1],
                samples_before=samples[0][1:], samples_after=samples[1][1:],
                cold_before_ms=samples[0][0], cold_after_ms=samples[1][0],
                p95_before_ms=max(samples[0][1:]), p95_after_ms=max(samples[1][1:]),
                peak_before_bytes=peaks[0], peak_after_bytes=peaks[1],
                workload_rows=len(args[0]), workload_correct=outputs[1] == correct)
    if module != "sort":
        class Rows(list):
            scans = 0

            def __iter__(self):
                self.scans += 1
                return super().__iter__()

        for label, fn in zip(("before", "after"), functions):
            rows = Rows(args[0])
            fn(rows, *args[1:])
            data["row_scans_" + label] = rows.scans
    if module == "report":
        data.update(metric="峰值記憶體", unit="bytes", before=peaks[0], after=peaks[1], speedup=None)
    elif module == "sort":
        data.update(metric="排序負載錯誤", unit="次", before=int(outputs[0] != correct),
                    after=int(outputs[1] != correct), speedup=None)
    return data


def _passes(test, fn):
    try:
        test(fn)
        return True
    except AssertionError:
        return False


def evidence_ok(task, validation, ci=False):
    """Derive the required checks from the pinned scope, never from the worker's counts."""
    module, steps = task["module"], set(task["enabled_steps"])
    extra = bool(steps & {"FULL_VALIDATION", "PROPERTY", "COUNTEREXAMPLE"})
    required = {"原版既有測試", "候選既有測試", "無效輸入", "固定負載比對"}
    required.update(name for name, _, _ in _examples(module, extra))
    if task["kind"] == "optimization":
        required.add("合併重複掃描")
    if module == "search" and "FULL_VALIDATION" in steps:
        required.add("搜尋與報表整合")
    files = _files(task, FIRST)
    if "regression_" + module + ".py" in files:
        required.update(("候選新增回歸測試", "原版可重現已知錯誤" if module == "sort" else "偵測重複查詢遺漏"))
    if ci:
        required.update(name for name in files if name.startswith(("smoke_", "regression_")))
    checks = validation.get("checks")
    return (validation.get("profile") == PROFILE and validation.get("scope") == module
            and validation.get("profile_digest") == task["profile_digest"]
            and isinstance(checks, dict) and set(checks) == required
            and all(value is True for value in checks.values())
            and type(validation.get("passed")) is int and validation["passed"] == len(required)
            and type(validation.get("failed")) is int and validation["failed"] == 0
            and validation.get("counterexamples") == [])


def _validate(task, variant, validation):
    module = task["module"]
    steps = task.get("enabled_steps", [])
    before = getattr(BASE, module)
    after = before if task["kind"] == "tests" else getattr(variant, module)
    smoke = getattr(BASE, "smoke_" + module)
    checks = {}
    failures = []

    def check(name, condition, detail=""):
        checks[name] = bool(condition)
        if not condition and len(failures) < 4:
            failures.append({"case": name, "detail": detail or "斷言失敗"})

    check("原版既有測試", _passes(smoke, before))
    check("候選既有測試", _passes(smoke, after))
    extensive = bool(set(steps) & {"FULL_VALIDATION", "PROPERTY", "COUNTEREXAMPLE"})
    for name, args, expected in _examples(module, extensive):
        initial = repr(args)
        actual = after(*args)
        check(name, actual == expected and initial == repr(args),
              f"預期 {repr(expected)[:80]}，得到 {repr(actual)[:80]}")
    invalid = {"search": (None, "a", [1]), "report": (None, "a"), "sort": (None,)}
    try:
        after(*invalid[module])
    except TypeError:
        check("無效輸入", True)
    else:
        check("無效輸入", False, "應回報 TypeError")

    benchmark = _measure(module, before, after)
    check("固定負載比對", benchmark["workload_correct"])
    if task["kind"] == "optimization":
        check("合併重複掃描", benchmark["row_scans_after"] < benchmark["row_scans_before"])
    if "FULL_VALIDATION" in steps and module == "search":
        rows = [("a", 1, 4), ("b", 1, 9), ("a", 2, -1)]
        amounts = after(rows, "a", [2, 1, 1])
        check("搜尋與報表整合", BASE.report([("a", value) for value in amounts], "a") == (8, -1))
    if task["kind"] in ("tests", "bug") or (
        module == "search" and set(STEPS["search"][2:]).intersection(steps)
    ):
        regression = getattr(variant, "regression_" + module)
        check("候選新增回歸測試", _passes(regression, after))
        if module == "sort":
            check("原版可重現已知錯誤", not _passes(regression, before))
            validation["reproduction"] = "sort([(1, 2), (1, 1)]) 應依相同優先序的序號遞增"
        else:
            def deduplicated(rows, owner, keys):
                return before(rows, owner, list(dict.fromkeys(keys)))

            old_catches = int(not _passes(smoke, deduplicated))
            new_catches = int(not _passes(regression, deduplicated))
            benchmark.update(mutants_before=old_catches, mutants_after=new_catches)
            if task["kind"] == "tests":
                benchmark.update(metric="偵測錯誤版本", unit="個", before=old_catches,
                                 after=new_catches, speedup=None)
            check("偵測重複查詢遺漏", new_catches > old_catches)

    if task["phase"] == "CI" and task.get("scenario") == "ci_fail":
        check("隔離 CI 故障注入", False, "模擬必要整合測試失敗")
    validation.update(checks=checks, passed=sum(checks.values()), failed=len(checks) - sum(checks.values()),
                      counterexamples=failures)
    if failures:
        return "fail", "驗證失敗，" + failures[0]["case"], benchmark
    if module == "sort":
        summary = "已重現同優先序排序錯誤，修正後回歸與其他案例通過"
    elif task["kind"] == "tests":
        summary = "新增測試能識別遺漏重複結果的錯誤版本"
    elif module == "report":
        old, new = benchmark["peak_before_bytes"], benchmark["peak_after_bytes"]
        if new >= old:
            return "no_gain", "報表峰值記憶體未下降", benchmark
        summary = f"報表合併兩次篩選，峰值記憶體從 {old} 降至 {new} bytes"
    else:
        # Strict separation of warm samples keeps noisy workloads inconclusive.
        if max(benchmark["samples_after"]) >= min(benchmark["samples_before"]):
            return "no_gain", "搜尋耗時樣本重疊，無可重現收益", benchmark
        summary = f'搜尋 P50 由 {benchmark["before"]} 降至 {benchmark["after"]} ms，{benchmark["speedup"]} 倍'
    return "pass", summary, benchmark


def run(task, workdir):
    """Run exactly one stage. The caller provides a private working directory."""
    if not __debug__:
        raise ValueError("TEST_ASSERTIONS_DISABLED")
    if not Path(workdir).is_dir():
        raise ValueError("MISSING_WORKDIR")
    phase = task["phase"]
    scenario = task.get("scenario", "normal")
    if scenario not in SCENARIOS:
        raise ValueError("UNKNOWN_SCENARIO")
    validation = {key: task.get(key) for key in ("candidate_sha", "base_sha", "revision_id", "session_id")}
    validation.update(scope=task.get("module"), profile=PROFILE, profile_digest=task.get("profile_digest"),
                      checks={}, passed=0, failed=0,
                      counterexamples=[], cross_review="未執行，未提供第二個核准模型",
                      limitations="單機合成工作量，未涵蓋真實資料庫、長期負載或第二模型",
                      environment="Python " + sys.version.split()[0] + " / " + sys.platform,
                      seed=42)
    patch = ""

    def result(verdict, summary, benchmark=None):
        return dict(verdict=verdict, summary=summary, patch=patch,
                    benchmark=benchmark or {}, validation=validation,
                    handoff="依固定基準、完整差異與相同驗收規格續做")

    if phase == "ANALYZE":
        steps = task.get("enabled_steps", [])
        validation["plan"] = plan(steps)
        summary = "合成專案已檢查搜尋權限、報表與排序契約"
        if BASE.sort([(1, 2), (1, 1)]) != [(1, 1), (1, 2)]:
            summary += "，同優先序排序錯誤" + ("另案修正" if "BUG_FIX" in steps else "僅記錄")
        return result("pass", summary)
    module = _scope(task)
    restored = (task.get("checkpoint") or {}).get("patch", "")
    if phase in ("VERIFY", "CI", "REVIEW"):
        patch = restored
        if phase == "REVIEW":
            report = review_patch(task, patch)
            validation["review"] = report
            if report["findings"]:
                first = report["findings"][0]
                return result("fail", f'{first["path"]} 第 {first["line"]} 行 · {first["detail"]}')
            if task.get("automatic"):
                return result("pass", "已唯讀審查程式碼與測試差異，未發現阻擋問題")
        _, variant = approved(task, patch)
        verdict, summary, benchmark = _validate(task, variant, validation)
        if phase == "REVIEW":
            summary = f"{module}.py 唯讀複審，{summary}。範圍限合成資料，未檢查實際服務。"
        return result(verdict, summary, benchmark)
    if phase not in ("OPTIMIZE", "REPAIR"):
        raise ValueError("INVALID_RUNNER_PHASE")
    if phase == "REPAIR" and task.get("repair_count") not in (1, 2, 3):
        raise ValueError("INVALID_REPAIR_ROUND")
    if scenario == "ambiguous":
        return result("unknown", "需求未定，缺少可核對的預期行為，僅留反例")
    before = getattr(BASE, module)
    if scenario == "no_gain":
        return result("no_gain", "兩版使用相同實作，無可重現改善", _measure(module, before, before))
    if scenario == "unsafe":
        patch = "diff --git a/.gitlab-ci.yml b/.gitlab-ci.yml\n+skip-required-job\n"
        return result("pass", "模擬受保護檔案異動")
    if scenario == "broken" or (scenario == "repair" and phase == "OPTIMIZE"):
        variant = WRONG
    elif task.get("previous_sha"):
        # A repair checkpoint contains the rejected candidate. Compare the
        # alternative against the pinned MR head, independent of that checkpoint.
        original = task.get("previous_digest") or hashlib.sha256(restored.encode()).hexdigest()
        alternative = hashlib.sha256(diff(_files(task, NEXT)).encode()).hexdigest()
        variant = FIRST if original == alternative else NEXT
    else:
        variant = FIRST
    summary = f"{module} 候選已產生，等待獨立驗證"
    if task.get("previous_sha"):
        summary += "。使用預先核准的替代實作，退回理由待人工核對"
    if module == "sort":
        if BASE.sort([(1, 2), (1, 1)]) != [(1, 2), (1, 1)]:
            return result("unknown", "原版無法重現指定排序問題")
        summary = "已重現同優先序排序錯誤，獨立修正等待驗證"
    patch = diff(_files(task, variant))
    after = before if task["kind"] == "tests" else getattr(variant, module)
    return result("pass", summary, _measure(module, before, after))


if __name__ == "__main__":
    json.dump(run(json.load(sys.stdin), Path.cwd()), sys.stdout, ensure_ascii=False)
