"""M0: ApprovalGate human approval red lines (publish/install/spend/delete)."""

from __future__ import annotations

import json

import pytest

from ais.approval import (
    RED_LINE_ACTIONS,
    ApprovalError,
    ApprovalGate,
    ApprovalStatus,
    NotApprovedError,
    UnknownActionError,
)


@pytest.fixture()
def gate(tmp_path):
    return ApprovalGate(audit_path=tmp_path / "audit" / "approvals.jsonl")


def test_four_red_lines_registered(gate):
    assert RED_LINE_ACTIONS == {"publish_github", "install_software", "spend_money", "delete_file"}
    lines = gate.red_lines()
    assert set(lines) == RED_LINE_ACTIONS
    for action in RED_LINE_ACTIONS:
        assert gate.is_red_line(action)
    assert not gate.is_red_line("read_file")


@pytest.mark.parametrize(
    "action,payload",
    [
        ("publish_github", {"cmd": "git push origin main"}),
        ("install_software", {"cmd": "pip install jsonschema"}),
        ("spend_money", {"amount_usd": 12.5, "vendor": "example"}),
        ("delete_file", {"paths": ["data/projects/prj_1/versions/v1"]}),
    ],
)
def test_pending_request_has_no_side_effect_and_is_audited(gate, action, payload):
    calls = []

    def side_effect(req):
        calls.append(req.request_id)
        return "executed"

    req, result = gate.guard(action, payload, "test reason", side_effect)
    assert req.status == ApprovalStatus.PENDING.value
    assert result is None
    assert calls == []  # NOTHING ran before approval

    # executing a pending request is refused and audited as blocked
    with pytest.raises(NotApprovedError):
        gate.execute(req.request_id, side_effect)
    assert calls == []

    audit = gate.read_audit()
    assert audit[0]["event"] == "request"
    assert audit[0]["action"] == action
    assert audit[0]["status"] == "pending"
    assert len(audit[0]["payload_sha256"]) == 64
    assert any(r["event"] == "blocked" for r in audit)


def test_approve_then_execute_runs_once_and_audits(gate):
    calls = []
    req = gate.request("spend_money", {"amount_usd": 3}, "buy API credits")
    gate.approve(req.request_id, decided_by="user")
    out = gate.execute(req.request_id, lambda r: calls.append(r.request_id) or "done")
    assert out == "done"
    assert calls == [req.request_id]

    events = [r["event"] for r in gate.read_audit()]
    assert events == ["request", "decision", "executed"]
    decision = gate.read_audit()[1]
    assert decision["status"] == "approved" and decision["decided_by"] == "user"

    # a decided request cannot be decided again
    with pytest.raises(ApprovalError):
        gate.approve(req.request_id)


def test_reject_then_execute_refused(gate):
    calls = []
    req = gate.request("delete_file", {"paths": ["data/x.step"]}, "cleanup")
    gate.reject(req.request_id)
    with pytest.raises(NotApprovedError):
        gate.execute(req.request_id, lambda r: calls.append(1))
    assert calls == []
    assert gate.get(req.request_id).status == ApprovalStatus.REJECTED.value
    assert [r["event"] for r in gate.read_audit()] == ["request", "decision", "blocked"]


def test_unknown_action_rejected(gate):
    with pytest.raises(UnknownActionError):
        gate.request("launch_missiles", {}, "nope")


def test_audit_file_is_append_only_jsonl(gate):
    r1 = gate.request("install_software", {"cmd": "pip install foo"}, "need package")
    gate.approve(r1.request_id)
    gate.execute(r1.request_id, lambda r: None)
    path = gate.audit_path
    assert path.exists()
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 3
    # hashes are stable across lines for the same payload
    assert len({line["payload_sha256"] for line in lines}) == 1


def test_registered_handler_only_runs_after_approval(gate):
    calls = []
    gate.register_handler("publish_github", lambda r: calls.append("pushed"))
    req = gate.request("publish_github", {"cmd": "git push"}, "publish")
    assert calls == []
    gate.approve(req.request_id)
    gate.execute(req.request_id)
    assert calls == ["pushed"]
