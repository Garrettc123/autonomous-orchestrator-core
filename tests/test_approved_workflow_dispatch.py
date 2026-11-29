"""Safety tests for authorized RHNS workflow dispatch. No network calls."""
import base64
import hashlib
from pathlib import Path
import hmac
from datetime import datetime, timedelta, timezone

import requests

from core.approved_workflow_dispatch import (
    AuthorizedWorkflowDispatcher, canonical, workflow_payload,
)
from core.workflow_receipts import WorkflowReceiptLedger


SECRET = b"verified-approval-signing-key-for-tests-only"
BLOB = "eebfcd53046b32092644fc1e95ab2d63e5f0e665"
SOURCE = (
    Path(__file__).resolve().parent / "fixtures"
    / "defender_status_report_nonnotifying_20261129.yml"
).read_text(encoding="utf-8")


class Reply:
    def __init__(self, code=204, data=None):
        self.status_code = code
        self.data = data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError("Provider unavailable")

    def json(self):
        return self.data


class HTTP:
    def __init__(self, code=204, source=SOURCE, blob=BLOB, timeout=False):
        self.posts = []
        self.gets = []
        self.code = code
        self.source = source
        self.blob = blob
        self.timeout = timeout

    def get(self, url, **kwargs):
        self.gets.append((url, kwargs))
        return Reply(200, {
            "sha": self.blob,
            "content": base64.b64encode(self.source.encode()).decode(),
        })

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        if self.timeout:
            raise requests.Timeout("Unknown provider outcome")
        return Reply(self.code)


def approval(now=None, **overrides):
    now = now or datetime.now(timezone.utc)
    claims = {
        "approval_id": "one-authority-record",
        "approved_by": "garcar-private-control-os",
        "policy_version": "rhns-v1",
        "tenant_id": "tenant-a",
        "dispatch_id": "approvedrun12345",
        "request_key": "tenant-a:defender:one",
        "repo": "Garrettc123/defender-os",
        "workflow": "status-report.yml",
        "ref": "main",
        "issued_at": (now - timedelta(minutes=1)).isoformat(),
        "expires_at": (now + timedelta(minutes=5)).isoformat(),
        "workflow_blob_sha": BLOB,
        "intent_hash": "",
    }
    claims.update(overrides)
    claims["intent_hash"] = hashlib.sha256(canonical(workflow_payload(claims))).hexdigest()
    return claims


def signature(claims):
    return hmac.new(SECRET, canonical(claims), hashlib.sha256).hexdigest()


def gateway(tmp_path, http=None, enabled=True):
    ledger = WorkflowReceiptLedger(tmp_path / "approved-receipts.sqlite")
    http = http or HTTP()
    return AuthorizedWorkflowDispatcher(ledger, SECRET, enabled=enabled, http=http), http


def test_disabled_gate_never_reads_or_dispatches(tmp_path):
    system, http = gateway(tmp_path, enabled=False)
    claims = approval()
    assert system.dispatch(claims, signature(claims), "provider-token")["status"] == "denied"
    assert not http.gets and not http.posts
    assert system.ledger.unresolved() == []


def test_invalid_signature_and_expired_approval_do_not_dispatch(tmp_path):
    system, http = gateway(tmp_path)
    claims = approval()
    assert system.dispatch(claims, "0" * 64, "provider-token")["status"] == "denied"
    expired = approval(expires_at=(datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat())
    assert system.dispatch(expired, signature(expired), "provider-token")["status"] == "denied"
    assert not http.gets and not http.posts


def test_unauthorized_workflow_rejected(tmp_path):
    system, http = gateway(tmp_path)
    claims = approval(repo="Garrettc123/revenue-intelligence-engine",
                      workflow="revenue-intelligence.yml")
    result = system.dispatch(claims, signature(claims), "provider-token")
    assert result["status"] == "denied"
    assert not http.posts


def test_approved_dispatch_stays_unverified_and_is_idempotent(tmp_path):
    system, http = gateway(tmp_path)
    claims = approval()
    first = system.dispatch(claims, signature(claims), "provider-token")
    assert first["status"] == "unverified"
    assert first["reason"] == "dispatch_accepted_completion_pending"
    assert system.ledger.read(claims["dispatch_id"])["state"] == "accepted"
    assert len(http.posts) == 1
    assert http.posts[0][1]["json"] == workflow_payload(claims)
    again = system.dispatch(claims, signature(claims), "provider-token")
    assert again["reason"] == "duplicate_or_existing_dispatch"
    assert len(http.posts) == 1


def test_workflow_change_prevents_dispatch(tmp_path):
    system, http = gateway(tmp_path, HTTP(blob="b" * 40))
    claims = approval()
    result = system.dispatch(claims, signature(claims), "provider-token")
    assert result["status"] == "denied"
    assert not http.posts
    assert system.ledger.read(claims["dispatch_id"]) is None


def test_uninstrumented_workflow_prevents_dispatch(tmp_path):
    system, http = gateway(tmp_path, HTTP(source="on: workflow_dispatch"))
    claims = approval()
    result = system.dispatch(claims, signature(claims), "provider-token")
    assert result["status"] == "denied"
    assert not http.posts


def test_network_timeout_is_held_without_replay(tmp_path):
    system, http = gateway(tmp_path, HTTP(timeout=True))
    claims = approval()
    first = system.dispatch(claims, signature(claims), "provider-token")
    assert first["reason"] == "dispatch_outcome_unknown"
    assert system.ledger.read(claims["dispatch_id"])["state"] == "reserved"
    second = system.dispatch(claims, signature(claims), "provider-token")
    assert second["reason"] == "duplicate_or_existing_dispatch"
    assert len(http.posts) == 1


def test_same_approval_cannot_authorize_two_dispatches(tmp_path):
    system, http = gateway(tmp_path)
    claims = approval()
    system.dispatch(claims, signature(claims), "provider-token")
    different = approval(dispatch_id="approvedrun67890", request_key="tenant-a:defender:two")
    result = system.dispatch(different, signature(different), "provider-token")
    assert result["reason"] == "duplicate_or_existing_dispatch"
    assert len(http.posts) == 1


def test_http_failure_never_fakes_completion(tmp_path):
    system, http = gateway(tmp_path, HTTP(code=503))
    claims = approval()
    result = system.dispatch(claims, signature(claims), "provider-token")
    assert result["status"] == "unverified"
    assert result["reason"] == "dispatch_not_confirmed"
    assert system.ledger.read(claims["dispatch_id"])["state"] == "reserved"


def test_duplicate_approval_rolls_back_second_reservation(tmp_path):
    system, http = gateway(tmp_path)
    first = approval()
    system.dispatch(first, signature(first), "provider-token")
    second = approval(dispatch_id="approvedrun67890", request_key="tenant-a:defender:two")
    result = system.dispatch(second, signature(second), "provider-token")
    assert result["reason"] == "duplicate_or_existing_dispatch"
    assert system.ledger.read(second["dispatch_id"]) is None
    assert len(system.ledger.unresolved()) == 1
    assert len(http.posts) == 1


def test_expiry_rechecked_after_reservation(tmp_path, monkeypatch):
    from core import approved_workflow_dispatch as module
    system, http = gateway(tmp_path)
    claims = approval()
    original = module.verify_approval
    calls = []

    def verify(*args, **kwargs):
        calls.append(True)
        if len(calls) == 2:
            kwargs["now"] = datetime.now(timezone.utc) + timedelta(minutes=10)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, "verify_approval", verify)
    result = system.dispatch(claims, signature(claims), "provider-token")
    assert result["reason"] == "approval_expired_before_dispatch"
    assert not http.posts
    receipt = system.ledger.read(claims["dispatch_id"])
    assert receipt["state"] == "denied"
    assert receipt["provider_run_id"] is None
    assert '"external_dispatch_attempted": false' in receipt["evidence_json"]
    assert system.ledger.unresolved() == []
    assert system.dispatch(claims, signature(claims), "provider-token")["reason"] == (
        "duplicate_or_existing_dispatch"
    )
    assert not http.posts


def test_offline_dispatch_receipt_lifecycle_is_persisted(tmp_path):
    """No external requests: fake GitHub acceptance and independently applied receipt."""
    import sqlite3

    system, http = gateway(tmp_path)
    claims = approval()
    result = system.dispatch(claims, signature(claims), "test-only-provider-token")
    assert result["reason"] == "dispatch_accepted_completion_pending"
    assert system.ledger.read(claims["dispatch_id"])["state"] == "accepted"
    with sqlite3.connect(system.ledger.path) as db:
        row = db.execute(
            "SELECT approval_id,approval_digest FROM workflow_dispatch_approvals "
            "WHERE dispatch_id=?", (claims["dispatch_id"],)
        ).fetchone()
    assert row == (claims["approval_id"], hashlib.sha256(canonical(claims)).hexdigest())

    run_id, head_sha = 123456789, "f" * 40
    system.ledger.bind_run(claims["dispatch_id"], run_id, head_sha)
    receipt = system.ledger.reconcile(
        claims["dispatch_id"], run_id, head_sha, "completed", "success",
        {"provider_run_id": run_id, "head_sha": head_sha, "source": "offline-test"},
    )
    assert receipt["state"] == "completed"
    assert receipt["conclusion"] == "success"
    again = system.dispatch(claims, signature(claims), "test-only-provider-token")
    assert again["reason"] == "duplicate_or_existing_dispatch"
    assert len(http.posts) == 1


def test_concurrent_reservations_same_tenant_request_key_post_only_once(tmp_path):
    """Concurrent independent approvals cannot double-dispatch one logical request."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    system, http = gateway(tmp_path)
    first = approval()
    second = approval(
        approval_id="second-approved-record",
        dispatch_id="approvedrun67890",
    )
    barrier = Barrier(2)

    def submit(claims):
        barrier.wait(timeout=5)
        return system.dispatch(claims, signature(claims), "test-only-provider-token")

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(submit, first)
        b = pool.submit(submit, second)
        results = [a.result(), b.result()]
    assert sorted(result["reason"] for result in results) == [
        "dispatch_accepted_completion_pending", "duplicate_or_existing_dispatch",
    ]
    assert len(http.posts) == 1
    assert len(system.ledger.unresolved()) == 1


def test_changed_workflow_between_preflight_and_post_is_denied(tmp_path):
    """A changed blob after reservation never receives a dispatch POST."""
    class ChangeAfterFirstRead(HTTP):
        def get(self, url, **kwargs):
            if self.gets:
                self.blob = "b" * 40
            return super().get(url, **kwargs)

    system, http = gateway(tmp_path, ChangeAfterFirstRead())
    claims = approval()
    result = system.dispatch(claims, signature(claims), "provider-token")
    assert result["status"] == "denied"
    assert result["reason"] == "workflow_changed_before_dispatch"
    assert len(http.gets) == 2
    assert http.posts == []
    receipt = system.ledger.read(claims["dispatch_id"])
    assert receipt["state"] == "denied"
    assert '"external_dispatch_attempted": false' in receipt["evidence_json"]
    assert system.ledger.unresolved() == []


def test_workflow_source_outage_after_reservation_denies_without_post(tmp_path):
    class LoseSourceAfterFirstRead(HTTP):
        def get(self, url, **kwargs):
            if self.gets:
                raise requests.Timeout("GitHub source preflight unavailable")
            return super().get(url, **kwargs)

    system, http = gateway(tmp_path, LoseSourceAfterFirstRead())
    claims = approval()
    result = system.dispatch(claims, signature(claims), "provider-token")
    assert result["reason"] == "workflow_unavailable_before_dispatch"
    assert result["status"] == "denied"
    assert len(http.gets) == 1
    assert http.posts == []
    assert system.ledger.read(claims["dispatch_id"])["state"] == "denied"


def test_slack_notification_on_manual_dispatch_is_rejected(tmp_path):
    unsafe_source = (
        SOURCE + "      - name: Post Slack Status Report\n"
        "        if: env.DEFENDER_SLACK_WEBHOOK != ''\n"
        "        run: curl -X POST\n"
    )
    system, http = gateway(tmp_path, HTTP(source=unsafe_source))
    claims = approval()
    result = system.dispatch(claims, signature(claims), "provider-token")
    assert result["reason"] == "approved_workflow_not_live"
    assert http.posts == []
    assert system.ledger.read(claims["dispatch_id"]) is None


def test_unreviewed_schedule_only_change_does_not_bypass_release_pin(tmp_path):
    safe_source = (
        SOURCE + "      - name: Post Slack Status Report\n"
        "        if: github.event_name == 'schedule' && "
        "env.DEFENDER_SLACK_WEBHOOK != ''\n"
        "        run: curl -X POST\n"
    )
    system, http = gateway(tmp_path, HTTP(source=safe_source))
    claims = approval()
    result = system.dispatch(claims, signature(claims), "provider-token")
    assert result["reason"] == "approved_workflow_not_live"
    assert len(http.gets) == 1
    assert http.posts == []


def test_invalid_workflow_base64_returns_unverified_without_post(tmp_path):
    class InvalidContent(HTTP):
        def get(self, url, **kwargs):
            self.gets.append((url, kwargs))
            return Reply(200, {"sha": BLOB, "content": "!not-base64!"})

    system, http = gateway(tmp_path, InvalidContent())
    claims = approval()
    result = system.dispatch(claims, signature(claims), "provider-token")
    assert result["reason"] == "workflow_contract_unavailable"
    assert http.posts == []
    assert system.ledger.read(claims["dispatch_id"]) is None


def test_slack_comment_cannot_spoof_the_structured_event_gate(tmp_path):
    source = (
        SOURCE + "      - name: Post Slack Status Report\\n"
        "        if: env.DEFENDER_SLACK_WEBHOOK != ''\\n"
        "        run: |\\n"
        "          echo if: github.event_name == 'schedule'\n"
    )
    system, http = gateway(tmp_path, HTTP(source=source))
    claims = approval()
    result = system.dispatch(claims, signature(claims), "provider-token")
    assert result["reason"] == "approved_workflow_not_live"
    assert http.posts == []


def test_unreviewed_notification_step_is_denied(tmp_path):
    source = (
        SOURCE + "      - name: Notify Customer\\n"
        "        run: curl https://example.invalid\\n"
    )
    system, http = gateway(tmp_path, HTTP(source=source))
    claims = approval()
    result = system.dispatch(claims, signature(claims), "provider-token")
    assert result["reason"] == "approved_workflow_not_live"
    assert http.posts == []


def test_exact_defender_pr4_source_contract_offline(tmp_path):
    """Verify actual reviewed Defender bytes, SHA and no-outbound parser.

    Uses a fake in-process HTTP transport; this does not start GitHub Actions.
    """
    from pathlib import Path

    fixture = (
        Path(__file__).resolve().parent / "fixtures"
        / "defender_status_report_nonnotifying_20261129.yml"
    )
    raw = fixture.read_bytes()
    blob = hashlib.sha1(
        ("blob %d\0" % len(raw)).encode("ascii") + raw
    ).hexdigest()
    assert blob == "eebfcd53046b32092644fc1e95ab2d63e5f0e665"
    system, http = gateway(
        tmp_path, HTTP(source=raw.decode("utf-8"), blob=blob)
    )
    claims = approval(workflow_blob_sha=blob)
    result = system.dispatch(claims, signature(claims), "test-only-provider-token")
    assert result["reason"] == "dispatch_accepted_completion_pending"
    assert len(http.gets) == 2
    assert len(http.posts) == 1
    assert system.ledger.read(claims["dispatch_id"])["state"] == "accepted"


def test_signed_unreviewed_blob_is_rejected_without_provider_read(tmp_path):
    system, http = gateway(tmp_path)
    claims = approval(workflow_blob_sha="a" * 40)
    result = system.dispatch(claims, signature(claims), "provider-token")
    assert result["reason"] == "approval_invalid"
    assert http.gets == [] and http.posts == []


def test_provider_reported_blob_must_match_returned_bytes(tmp_path):
    system, http = gateway(tmp_path, HTTP(
        source=SOURCE + "# modified, even with reviewed sha metadata\n",
        blob=BLOB,
    ))
    claims = approval()
    result = system.dispatch(claims, signature(claims), "provider-token")
    assert result["reason"] == "approved_workflow_not_live"
    assert len(http.gets) == 1
    assert http.posts == []


def test_exact_reviewed_workflow_is_required_for_run(tmp_path):
    system, http = gateway(tmp_path)
    claims = approval()
    result = system.dispatch(claims, signature(claims), "provider-token")
    assert result["reason"] == "dispatch_accepted_completion_pending"
    assert len(http.gets) == 2
    assert len(http.posts) == 1
