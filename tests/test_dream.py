"""The dream cycle: what counts as a recurring correction, when a group of
corrections is proposed again, how a candidate is worded, and whose
corrections may be used."""

import pytest

from brevet.consent import allowed, withdraw
from brevet.delta import _shorten, dream_cycle, load_overrides, overlapping
from brevet.ledger import Ledger
from brevet.lifecycle import CapabilityStore, dawn_decide, recall
from brevet.models import AgentManifest, OverrideRecord

QA = "human:qa@example.org"


class Workspace:
    def __init__(self, tmp_path):
        self.path = tmp_path
        self.ledger = Ledger(tmp_path / "ledger.jsonl")
        self.store = CapabilityStore(tmp_path / "capabilities.jsonl")

    def correct(self, n=1, *, task=None, who=QA, tag="seal-wear", final="severity: major",
                rationale="seal wear", **fields):
        """``n`` corrections, each on a task of its own unless ``task`` is given."""
        for _ in range(n):
            task_id = task or self.ledger.append("brevet.task", {"task": "t",
                                                                 "task_family": "triage"})
            self.ledger.append("brevet.override", OverrideRecord(**{
                "task_id": task_id, "participant": who, "intent_preserved": False,
                "draft": "severity: minor", "final": final, "rationale": rationale,
                "tags": [tag] if tag else [], "task_family": "triage", **fields}).model_dump())

    def dream(self, **options):
        return dream_cycle(self.ledger, self.store, **options)

    def rules(self, state=None):
        return [c for c in self.store.all().values() if c.kind.value == "prompt_rule"
                and state in (None, c.validation_state.value)]

    def decide(self, cap, outcome):
        return dawn_decide(self.store, self.ledger, cap.capability_id, outcome, approver=QA)


@pytest.fixture
def ws(tmp_path):
    return Workspace(tmp_path)


# ------------------------------------------------------------- what counts

def test_a_final_saved_again_is_one_correction(ws):
    task = ws.ledger.append("brevet.task", {"task": "t", "task_family": "triage"})
    for final in ("major", "major.", "severity: major"):
        ws.correct(task=task, final=final)
    assert len(load_overrides(ws.ledger)) == 3
    assert ws.dream()["candidates"] == 0
    ws.correct(2)
    assert ws.dream()["candidates"] == 1
    cases = [c for c in ws.store.all().values() if c.kind.value == "eval_case"]
    assert len(cases) == 3   # one for the task saved three times, with its last final
    assert sum('"expected_final": "severity: major"' in c.content for c in cases) == 3


def test_two_people_correcting_one_task_are_two_judgements(ws):
    task = ws.ledger.append("brevet.task", {"task": "t", "task_family": "triage"})
    for who in ("human:a@example.org", "human:b@example.org", "human:c@example.org"):
        ws.correct(task=task, who=who)
    assert ws.dream()["candidates"] == 1


def test_a_session_record_and_an_older_chap_import_of_one_task_count_once(ws):
    for n in range(2):
        ws.correct(chap_task_id=f"tsk_{n}")
        imported = ws.ledger.append("brevet.task", {   # as 0.4.0 imported it
            "task": "t", "task_family": "triage", "source": "chap", "chap_task_id": f"tsk_{n}"})
        ws.correct(task=imported)
    assert ws.dream()["candidates"] == 0
    ws.correct()
    assert ws.dream()["candidates"] == 1


def test_a_new_final_for_a_task_replaces_its_eval_case(ws):
    task = ws.ledger.append("brevet.task", {"task": "t", "task_family": "triage"})
    ws.correct(task=task, final="severity: major")
    assert ws.dream()["eval_cases"] == 1
    ws.correct(task=task, final="severity: major", rationale="saved again as it was")
    assert ws.dream()["eval_cases"] == 0
    first = next(iter(ws.store.pending()))
    ws.correct(task=task, final="severity: critical")
    assert ws.dream()["eval_cases"] == 1
    (case,) = ws.store.pending()
    assert "critical" in case.content
    assert ws.store.all()[first.capability_id].validation_state.value == "superseded"
    ws.decide(case, "promote")
    ws.correct(task=task, final="severity: minor, monitor")
    ws.dream()
    (newer,) = ws.store.pending()
    assert newer.supersedes == [case.capability_id]


# ------------------------------------------------------------- when it proposes again

def test_a_promoted_rule_is_replaced_only_after_as_many_corrections_as_it_took(ws):
    ws.correct(3)
    ws.dream()
    (first,) = ws.rules()
    ws.decide(first, "promote")
    ws.correct(2)
    assert ws.dream()["candidates"] == 0
    ws.correct(1)
    assert ws.dream()["candidates"] == 1
    (second,) = ws.rules("captured")
    assert second.supersedes == [first.capability_id]
    assert second.evidence.recurrence_count == 6
    entry = list(ws.ledger.read("brevet.candidate"))[-1]["body"]
    assert entry["supersedes"] == [first.capability_id]
    assert entry["content_hash"] == second.content_hash
    ws.correct(1)   # nobody has decided on the second one yet
    assert ws.dream()["superseded"] == 1
    (third,) = ws.rules("captured")
    assert third.supersedes == [first.capability_id] and third.evidence.recurrence_count == 7


@pytest.mark.parametrize("decision", ["reject", "recall"])
def test_a_rejected_or_recalled_rule_needs_new_corrections(ws, decision):
    ws.correct(4)
    ws.dream()
    (rule,) = ws.rules()
    if decision == "reject":
        ws.decide(rule, "reject")
    else:
        ws.decide(rule, "promote")
        recall(ws.store, ws.ledger, rule.capability_id, reason="wrong", reason_class="incorrect",
               severity="high", issued_by=QA, releases=[])
    ws.correct(2)
    assert ws.dream()["candidates"] == 0
    ws.correct(1)
    assert ws.dream()["candidates"] == 1
    assert ws.rules("captured")[0].supersedes == []


@pytest.mark.parametrize("outcome", ["hold", "re_elicit"])
def test_a_candidate_set_aside_returns_with_the_next_correction(ws, outcome):
    ws.correct(3)
    ws.dream()
    (rule,) = ws.rules()
    ws.decide(rule, outcome)
    assert ws.dream()["candidates"] == 0
    ws.correct(1)
    out = ws.dream()
    assert out["candidates"] == 1 and out["superseded"] == 1
    assert ws.store.all()[rule.capability_id].validation_state.value == "superseded"
    assert ws.rules("captured")[0].evidence.recurrence_count == 4


def test_overlapping_rules_are_named(ws):
    ws.correct(3)
    ws.dream()
    (first,) = ws.rules()
    ws.correct(1)
    ws.dream()
    (second,) = ws.rules("captured")
    ws.decide(second, "promote")
    assert overlapping(ws.ledger, ws.store) == {}
    # 0.4.0 could leave both promoted
    ws.store.add(type(first)(**{**first.model_dump(mode="json"), "authority_layer": "advisory",
                                "validation_state": "promoted_to_advisory"}))
    assert overlapping(ws.ledger, ws.store) == {first.capability_id: second.capability_id}


# ------------------------------------------------------------- the wording

def test_a_candidate_quotes_the_newest_reasons_whole(ws):
    for n in range(7):
        ws.correct(rationale=f"Reason {n}. " + "The cleaning log shows the same pattern "
                                               "every week. " * 8)
    ws.dream()
    (rule,) = ws.rules()
    assert "Reason 6." in rule.content and "Reason 2." in rule.content
    assert "Reason 1." not in rule.content and rule.content.index("Reason 6.") \
        < rule.content.index("Reason 2.")
    assert rule.content.endswith("every week.")   # no reason breaks off in a word
    assert "\n" not in rule.content


def test_reasons_are_cut_between_words():
    text = "word " * 100
    assert _shorten(text).endswith("word ...") and len(_shorten(text)) <= 240
    assert _shorten("x" * 500).endswith("x ...") and len(_shorten("x" * 500)) <= 240
    assert _shorten("  a\n  short   reason ") == "a short reason"


def test_an_untagged_group_says_what_it_is(ws):
    ws.correct(3, tag="", rationale="")
    ws.dream()
    (rule,) = ws.rules()
    assert "untagged" not in rule.content and "They recorded no reason." in rule.content
    assert "different things" in rule.evidence.uncertainty


# ------------------------------------------------------------- the manifest's switches

def _manifest(**dream):
    return AgentManifest(agent="a", identity_policy={"owner": "human:owner@example.com"},
                         runtime_safety={"dream": dream})


def test_the_manifest_switches_the_cycle_and_its_eval_cases(ws):
    ws.correct(3)
    off = ws.dream(manifest=_manifest(enabled=False))
    assert off["candidates"] == off["overrides"] == 0 and "switched off" in off["note"]
    out = ws.dream(manifest=_manifest(eval_cases=False))
    assert out["candidates"] == 1 and out["eval_cases"] == 0
    assert ws.dream(manifest=_manifest())["eval_cases"] == 3


def test_consent_that_names_nobody_lets_the_cycle_learn_from_nobody(ws):
    ws.correct(3)
    strict = _manifest(consent_scope="consented_sources_only")
    out = ws.dream(manifest=strict)
    assert out["candidates"] == 0 and out["without_consent"] == 3
    assert "identity_policy.owner" in out["note"]
    strict.runtime_safety["dream"]["consented"] = "QA@example.org"
    assert allowed(strict, ws.ledger)(QA)
    out = ws.dream(manifest=strict)
    assert out["candidates"] == 1 and "note" not in out


# ------------------------------------------------------------- withdrawal

def test_withdrawn_consent_leaves_what_the_others_showed(ws):
    ws.correct(3, who="human:leaver@example.org")
    ws.correct(3)
    ws.dream()
    (rule,) = ws.rules()
    ws.decide(rule, "promote")
    out = withdraw(ws.path, ws.ledger, ws.store, "leaver@example.org", issued_by=QA)
    assert rule.capability_id in out["derived"] and len(out["derived"]) == 4
    assert len(out["recalled"]) == 4 and out["requested"] == []
    assert ws.dream()["candidates"] == 1   # three corrections by others stand on their own
    (again,) = ws.rules("captured")
    assert again.evidence.recurrence_count == 3 and again.supersedes == []


def test_withdrawal_asks_for_signatures_where_they_are_required(ws, tmp_path, monkeypatch):
    from brevet.approvals import (
        PendingRequests,
        apply_if_ready,
        create_key,
        request_register_add,
    )
    monkeypatch.setenv("BREVET_APPROVER_DIR", str(tmp_path / "approver-keys"))
    ws.correct(3)
    ws.dream()
    key = create_key(QA, "a passphrase")
    apply_if_ready(ws.path, request_register_add(ws.path, key)["request_id"])
    out = withdraw(ws.path, ws.ledger, ws.store, QA, issued_by=QA)
    assert out["recalled"] == [] and len(out["requested"]) == len(out["derived"]) == 4
    assert {r["request_id"] for r in PendingRequests(ws.path).pending()} == set(out["requested"])
