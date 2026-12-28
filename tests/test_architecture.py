"""Offline contract examples. Each model transition represents one atomic decision."""

from dataclasses import dataclass, replace
from decimal import Decimal
from itertools import permutations
import json
from pathlib import Path
import re
import unittest


def verify_example():
    spec = Path(__file__).resolve().parents[1] / "docs/04-api-spec.md"
    blocks = re.findall(r"```json\n(.*?)\n```", spec.read_text(encoding="utf-8"), re.S)
    return next(obj for obj in map(json.loads, blocks) if obj.get("phase") == "VERIFY")


@dataclass(frozen=True)
class Execution:
    generation: str
    epoch: int
    attempt_id: str
    run_id: str


@dataclass(frozen=True)
class Candidate:
    revision_id: str
    base_sha: str
    candidate_sha: str
    candidate_digest: str
    rules_version: int
    profile_digest: str


def from_spec(record):
    example = verify_example()
    return record(**{key: example[key] for key in record.__annotations__})


class Phase:
    """One worker, one active phase. A timeout leaves the call unresolved."""

    def __init__(self):
        self.owner = from_spec(Execution)
        self.open = True
        self.stop = False
        self.pending = None
        self.seen = set()
        self.sequence = 0

    def active(self, owner):
        return self.open and not self.stop and self.owner == owner

    def authorize(self, owner, call_id, *, trusted_client=True):
        if not trusted_client or not self.active(owner) or self.pending or call_id in self.seen:
            return False
        self.seen.add(call_id)
        self.pending = call_id
        return True

    def confirm_ended(self, call_id):
        if self.pending == call_id:
            self.pending = None

    def checkpoint(self, owner, sequence):
        if not self.active(owner) or sequence <= self.sequence:
            return False
        self.sequence = sequence
        return True

    def finish(self, owner):
        if not self.active(owner) or self.pending:
            return False
        self.open = False
        return True

    def handoff(self):
        if self.open or self.pending or self.stop:
            return False
        self.owner = replace(self.owner, epoch=self.owner.epoch + 1,
                             attempt_id="next-attempt", run_id="next-run")
        self.open = True
        return True


class Publication:
    """One stable publication with a succession of candidate revisions."""

    def __init__(self, candidate):
        self.current = candidate
        self.pending = None
        self.receipts = set()
        self.iid = None
        self.validation_id = 1
        self.ci_result = None

    def rerun(self):
        if self.pending:
            return False
        self.validation_id += 1
        self.ci_result = None
        return True

    def report(self, validation_id, passed):
        if validation_id != self.validation_id or self.ci_result is not None:
            return False
        self.ci_result = passed
        return True

    def claim(self, action, verified, ci_passed, *, isolated=True):
        if self.ci_result is not True:
            return False
        if isolated is not True or self.pending or not (self.current == verified == ci_passed):
            return False
        key = (self.current.revision_id, action)
        if key in self.receipts:
            return False
        if action == "create":
            if self.iid is not None or (self.current.revision_id, "push") not in self.receipts:
                return False
        elif action != "push":
            return False
        self.pending = key
        return True

    def reconcile(self, key, iid=None):
        if self.pending != key or (key[1] == "create" and iid is None):
            return False
        self.receipts.add(key)
        if key[1] == "create":
            self.iid = iid
        self.pending = None
        return True


@dataclass(frozen=True)
class Window:
    cycle_id: str
    period: str
    payer: str
    deadline: int
    worker: str

    def allows(self, now, worker, payer, period, snapshot, expires, lease, auth, idle=True):
        # A snapshot is bound to the same worker/account/period as the request.
        subject = (worker, payer, period)
        return (subject == (self.worker, self.payer, self.period)
                and snapshot == subject and idle
                and now < min(self.deadline, expires, lease, auth))


class WindowTests(unittest.TestCase):
    def test_new_week_needs_new_assignment_and_snapshot(self):
        first = Window("fri-a", "week1", "person1", 80, "host1")
        later = Window("fri-b", "week2", "person2", 200, "host2")
        old = ("host1", "person1", "week1")
        fresh = ("host2", "person2", "week2")
        self.assertTrue(first.allows(79, *old, old, 150, 150, 150))
        self.assertFalse(first.allows(80, *old, old, 150, 150, 150))
        self.assertFalse(first.allows(81, *fresh, fresh, 150, 150, 150))
        self.assertFalse(later.allows(81, *fresh, old, 150, 150, 150))
        self.assertTrue(later.allows(81, *fresh, fresh, 150, 150, 150))

    def test_review_never_falls_back_to_a_colleague(self):
        review = Window("manual", "week1", "me", 100, "mine")
        owner = ("mine", "me", "week1")
        other = ("theirs", "colleague", "week1")
        self.assertFalse(review.allows(50, *other, other, 90, 90, 90))
        self.assertFalse(review.allows(50, *owner, owner, 90, 90, 90, idle=False))
        for bounds in [(50, 90, 90), (90, 50, 90), (90, 90, 50)]:
            self.assertFalse(review.allows(50, *owner, owner, *bounds))
        self.assertTrue(review.allows(50, *owner, owner, 90, 90, 90))


    def test_resumed_job_reports_by_execution_cycle(self):
        # One job, charged in different cycles. The first receipt arrives late and twice.
        attempts = {"a": Window("fri-a", "w1", "p1", 80, "host1"),
                    "b": Window("fri-b", "w2", "p2", 180, "host2")}
        receipts = [("r2", "b", "70"), ("r1", "a", "60"), ("r1", "a", "60")]
        totals = {}
        seen = set()
        for receipt, attempt, amount in receipts:
            if receipt not in seen:
                cycle = attempts[attempt].cycle_id
                totals[cycle] = totals.get(cycle, 0) + Decimal(amount)
                seen.add(receipt)
        self.assertEqual(totals, {"fri-a": 60, "fri-b": 70})
        self.assertEqual(sum(totals.values()), 130)


class DelayedRequestTests(unittest.TestCase):
    def test_first_delivery_cannot_roll_forward(self):
        accepted = {}

        def submit(preview, now, current_period, requested_cycle):
            key, original_period, original_cycle, expires = preview
            if key in accepted:
                return accepted[key]
            if now >= expires or (current_period, requested_cycle) != (original_period, original_cycle):
                return None
            accepted[key] = len(accepted) + 1
            return accepted[key]

        review = ("review", "week1", None, 90)
        scheduled = ("revise", None, "friday", 100)
        self.assertIsNone(submit(review, 80, "week2", None))
        self.assertIsNone(submit(scheduled, 100, None, "friday"))
        self.assertIsNone(submit(scheduled, 99, None, "later"))
        self.assertEqual(accepted, {})
        self.assertEqual(submit(("new", "week2", None, 190), 120, "week2", None), 1)
        self.assertEqual(submit(("new", "week2", None, 190), 121, "week2", None), 1)
        self.assertEqual(len(accepted), 1)

    def test_stale_resume_cannot_clear_a_new_stop_or_employee_pause(self):
        stops = {"global": "S1", "employee": "P1"}

        def resume(scope, expected):
            if stops.get(scope) != expected:
                return False
            del stops[scope]
            return True

        self.assertTrue(resume("global", "S1"))
        stops["global"] = "S2"
        self.assertFalse(resume("global", "S1"))
        self.assertTrue(resume("global", "S2"))
        self.assertEqual(stops, {"employee": "P1"})

    def test_report_cannot_reconstruct_a_single_person_balance(self):
        def report(subjects, *, expired=False, persistent=False, identifiable=False):
            data = {"jobs": 2}
            if len(set(subjects)) > 1 and not (expired or persistent or identifiable):
                data.update(cost=20, usage=0.25)
            return data

        self.assertEqual(report(["a", "a"]), {"jobs": 2})
        self.assertEqual(report(["a", "b"], identifiable=True), {"jobs": 2})
        self.assertEqual(report(["a", "b"], expired=True), {"jobs": 2})
        self.assertEqual(report(["a", "b"], persistent=True), {"jobs": 2})
        self.assertIn("usage", report(["a", "b"]))


class RecoveryTests(unittest.TestCase):
    def test_restore_invalidates_unused_and_previously_consumed_codes(self):
        codes = {"unused": "old", "used-after-backup": "old", "new": "restored"}

        def register(code):
            if codes.get(code) != "restored":
                return False
            del codes[code]
            return True

        self.assertFalse(register("unused"))
        self.assertFalse(register("used-after-backup"))
        self.assertTrue(register("new"))
        self.assertFalse(register("new"))

    def test_repair_limit_is_per_issue_across_jobs(self):
        # Same issue under different job IDs, including a repeated delivery.
        chains = {"issue": set(), "independent": set()}

        def grant(issue, round_id):
            rounds = chains.get(issue)
            if rounds is None or len(rounds) >= 3 or round_id in rounds:
                return False
            rounds.add(round_id)
            return True

        self.assertTrue(grant("issue", "r1"))
        self.assertFalse(grant("issue", "r1"))
        self.assertTrue(grant("issue", "r2"))
        self.assertTrue(grant("issue", "r3"))
        self.assertFalse(grant("issue", "new-job"))
        self.assertFalse(grant("unreconciled", "after-restore"))
        self.assertTrue(grant("independent", "r1"))


class ExecutionTests(unittest.TestCase):
    def test_build_is_not_an_authorized_model_client(self):
        phase = Phase()
        self.assertFalse(phase.authorize(phase.owner, "build", trusted_client=False))
        self.assertTrue(phase.authorize(phase.owner, "agent", trusted_client=True))

    def test_stop_and_duplicate_permits_in_every_order(self):
        for trace in permutations(["first", "retry", "stop"]):
            with self.subTest(trace=trace):
                phase = Phase()
                grants = 0
                for event in trace:
                    if event == "stop":
                        phase.stop = True
                    else:
                        grants += phase.authorize(phase.owner, "one-call")
                self.assertEqual(grants, int(trace[0] != "stop"))
                self.assertEqual(phase.pending is not None, bool(grants))

    def test_lost_response_and_lease_expiry_do_not_release_a_call(self):
        phase = Phase()
        old = phase.owner
        self.assertTrue(phase.authorize(old, "a"))
        self.assertFalse(phase.authorize(old, "b"))
        phase.open = False  # lease expires
        phase.confirm_ended("unrelated")
        self.assertFalse(phase.handoff())
        phase.confirm_ended("a")
        self.assertTrue(phase.handoff())
        self.assertFalse(phase.authorize(phase.owner, "a"))
        self.assertTrue(phase.authorize(phase.owner, "b"))
        phase.confirm_ended("a")
        self.assertFalse(phase.finish(phase.owner))
        self.assertFalse(phase.checkpoint(old, 10))

    def test_stale_execution_and_out_of_order_delivery(self):
        phase = Phase()
        owner = phase.owner
        for field in Execution.__annotations__:
            stale = replace(owner, **{field: 0 if field == "epoch" else "old"})
            self.assertFalse(phase.checkpoint(stale, 99))
            self.assertFalse(phase.authorize(stale, "a"))
            self.assertFalse(phase.finish(stale))
        self.assertTrue(phase.checkpoint(owner, 2))
        self.assertFalse(phase.checkpoint(owner, 1))
        self.assertTrue(phase.finish(owner))
        self.assertFalse(phase.finish(owner))
        self.assertFalse(phase.checkpoint(owner, 3))
        self.assertEqual(phase.sequence, 2)


@dataclass
class SourceBranch:
    """Synthetic GitLab boundary. One method call models one server-side action."""

    head: str
    protection: str

    def external_write(self, head):
        if self.protection != "exclusive":
            self.head = head

    def create_mr(self, expected):
        if self.protection not in ("exclusive", "conditional"):
            return None
        if self.head != expected:
            return None
        return self.head


class PublicationTests(unittest.TestCase):
    def test_rerun_and_delayed_green_response(self):
        current = from_spec(Candidate)
        pub = Publication(current)
        old = pub.validation_id
        self.assertTrue(pub.report(old, True))
        self.assertTrue(pub.claim("push", current, current))
        self.assertFalse(pub.rerun())  # remote write unresolved
        self.assertTrue(pub.reconcile((current.revision_id, "push")))
        self.assertTrue(pub.rerun())
        self.assertFalse(pub.claim("create", current, current))
        self.assertTrue(pub.report(pub.validation_id, False))
        self.assertFalse(pub.report(old, True))
        self.assertFalse(pub.report(pub.validation_id, True))
        self.assertFalse(pub.claim("create", current, current))
        self.assertTrue(pub.rerun())
        self.assertTrue(pub.report(pub.validation_id, True))
        self.assertTrue(pub.claim("create", current, current))


    def test_source_changes_after_bot_read_before_mr_creation(self):
        approved = from_spec(Candidate).candidate_sha
        for mode in ("exclusive", "conditional", "unknown"):
            for update in ("external", "delete-and-recreate", "unchanged"):
                with self.subTest(mode=mode, update=update):
                    branch = SourceBranch(approved, mode)
                    checked = branch.head
                    if update == "delete-and-recreate":
                        branch.external_write("")
                    if update != "unchanged":
                        branch.external_write("unverified")
                    created = branch.create_mr(checked)
                    safe = mode == "exclusive" or (mode == "conditional" and update == "unchanged")
                    self.assertEqual(created, approved if safe else None)

    def test_unsafe_or_unknown_downstream_blocks_each_write(self):
        current = from_spec(Candidate)
        pub = Publication(current)
        self.assertTrue(pub.report(pub.validation_id, True))
        self.assertFalse(pub.claim("push", current, current, isolated=False))
        self.assertTrue(pub.claim("push", current, current, isolated=True))
        self.assertTrue(pub.reconcile((current.revision_id, "push")))
        self.assertFalse(pub.claim("create", current, current, isolated=None))
        self.assertIsNone(pub.iid)

    def test_each_evidence_field_must_match_both_reports(self):
        current = from_spec(Candidate)
        pub = Publication(current)
        self.assertTrue(pub.report(pub.validation_id, True))
        for field in Candidate.__annotations__:
            old = replace(current, **{field: 0 if field == "rules_version" else "old"})
            self.assertFalse(pub.claim("push", old, current))
            self.assertFalse(pub.claim("push", current, old))
            self.assertFalse(pub.claim("push", old, old))
        self.assertFalse(pub.claim("push", current, None))  # latest CI no longer green
        self.assertTrue(pub.claim("push", current, current))

    def test_lost_receipts_and_revision_on_same_mr(self):
        first = from_spec(Candidate)
        second = replace(first, revision_id="rev-4", candidate_sha="second",
                         candidate_digest="second-digest")
        pub = Publication(first)
        self.assertTrue(pub.report(pub.validation_id, True))
        self.assertFalse(pub.claim("create", first, first))
        for action in ("push", "create"):
            self.assertTrue(pub.claim(action, first, first))
            self.assertFalse(pub.claim(action, first, first))  # timeout, then another sender
            self.assertFalse(pub.reconcile(("old", action)))
            key = (first.revision_id, action)
            self.assertTrue(pub.reconcile(key, iid=17 if action == "create" else None))
            self.assertFalse(pub.claim(action, first, first))
        pub.current = second
        self.assertTrue(pub.rerun())
        self.assertTrue(pub.report(pub.validation_id, True))
        self.assertTrue(pub.claim("push", second, second))
        self.assertTrue(pub.reconcile((second.revision_id, "push")))
        self.assertFalse(pub.claim("edit_description", second, second))
        self.assertFalse(pub.claim("create", second, second))
        self.assertEqual(pub.iid, 17)
