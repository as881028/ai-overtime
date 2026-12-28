"""Offline contract examples. Each model transition represents one atomic decision."""

from dataclasses import dataclass, replace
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

    def authorize(self, owner, call_id):
        if not self.active(owner) or self.pending or call_id in self.seen:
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

    def claim(self, action, verified, ci_passed):
        if self.pending or not (self.current == verified == ci_passed):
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


class ExecutionTests(unittest.TestCase):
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


class PublicationTests(unittest.TestCase):
    def test_each_evidence_field_must_match_both_reports(self):
        current = from_spec(Candidate)
        pub = Publication(current)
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
        self.assertFalse(pub.claim("create", first, first))
        for action in ("push", "create"):
            self.assertTrue(pub.claim(action, first, first))
            self.assertFalse(pub.claim(action, first, first))  # timeout, then another sender
            self.assertFalse(pub.reconcile(("old", action)))
            key = (first.revision_id, action)
            self.assertTrue(pub.reconcile(key, iid=17 if action == "create" else None))
            self.assertFalse(pub.claim(action, first, first))
        pub.current = second
        self.assertTrue(pub.claim("push", second, second))
        self.assertTrue(pub.reconcile((second.revision_id, "push")))
        self.assertFalse(pub.claim("create", second, second))
        self.assertEqual(pub.iid, 17)
