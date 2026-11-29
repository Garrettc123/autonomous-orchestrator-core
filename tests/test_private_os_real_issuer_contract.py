"""Cross-repository source-pinned integration: real Private OS issuer, fake provider.

No HTTP network calls, persistent production data, or actual dispatches.
"""
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import importlib
import sqlite3
import sys
from pathlib import Path

import pytest

from core.approved_workflow_dispatch import AuthorizedWorkflowDispatcher, verify_approval
from core.workflow_receipts import WorkflowReceiptLedger
from core.github_workflow_verifier import GitHubWorkflowVerifier


ROOT = Path(__file__).resolve().parent / "fixtures" / "private_os_auth_20261129"
DEFENDER = (Path(__file__).resolve().parent / "fixtures"
            / "defender_status_report_nonnotifying_20261129.yml")
EXPECTED = {
    "approval_ledger.py": "bfef1fe1bebe083c1032919bc095ce56db995329",
    "authorization_gate.py": "618d90c7e2b5340788966b4701c48d2df5676e5f",
    "garcar_policy.py": "b2888693061cfd33ea83995501034a8748f661ab",
    "rhns_dispatch_authority.py": "2b8a30a8b1f439e2aa8a2209c0fe686c2b837298",
}
DEFENDER_SHA = "eebfcd53046b32092644fc1e95ab2d63e5f0e665"
SECRET = b"offline-cross-repo-only-signing-key-not-for-production"


def blob_sha(data):
    return hashlib.sha1(
        ("blob %d\0" % len(data)).encode("ascii") + data
    ).hexdigest()


def actual_private_os(tmp_path):
    if sys.version_info < (3, 11):
        pytest.skip("Private OS source requires Python 3.11+ for typing.NotRequired")
    for filename, sha in EXPECTED.items():
        contents = (ROOT / (filename + ".txt")).read_bytes()
        assert blob_sha(contents) == sha
        (tmp_path / filename).write_bytes(contents)
    sys.path.insert(0, str(tmp_path))
    try:
        ledger_module = importlib.import_module("approval_ledger")
        authority = importlib.import_module("rhns_dispatch_authority")
        return ledger_module.ApprovalLedger, authority
    finally:
        sys.path.remove(str(tmp_path))


class Reply:
    def __init__(self, code, data=None):
        self.status_code = code
        self.data = data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("Unexpected HTTP rejection")

    def json(self):
        return self.data


class InProcessGitHub:
    def __init__(self):
        self.gets = []
        self.posts = []
        self.source = DEFENDER.read_bytes()
        assert blob_sha(self.source) == DEFENDER_SHA

    def get(self, url, **kwargs):
        self.gets.append((url, kwargs))
        return Reply(200, {
            "sha": DEFENDER_SHA,
            "content": base64.b64encode(self.source).decode("ascii"),
        })

    def post(self, url, **kwargs):
        self.posts.append((url, kwargs))
        return Reply(204)


def authorized_issuer(tmp_path):
    ApprovalLedger, authority = actual_private_os(tmp_path)
    ledger = ApprovalLedger(str(tmp_path / "private-os-approvals.db"))
    request = authority.request_payload(
        tenant_id="tenant-test", dispatch_id="approvedrun12345",
        request_key="tenant-test:defender:one",
        workflow_blob_sha=DEFENDER_SHA,
    )
    approval_id = ledger.issue(
        approver="offline-test-approver", actor="trusted-test-backend",
        scope="tenant-test", target=authority.TARGET,
        action=authority.ACTION, payload=request, ttl=300,
    )
    return ledger, authority, approval_id


def emit(ledger, authority, approval_id):
    return authority.issue_signed_dispatch(
        ledger, approval_id=approval_id, actor="trusted-test-backend",
        tenant_id="tenant-test", dispatch_id="approvedrun12345",
        request_key="tenant-test:defender:one",
        workflow_blob_sha=DEFENDER_SHA,
        policy_version="rhns-v1", signing_secret=SECRET,
        authorized=True, paused=False, resource_scope="tenant-test",
    )


def test_real_private_os_approval_to_rhns_receipt_offline(tmp_path):
    ledger, authority, approval_id = authorized_issuer(tmp_path)
    envelope = emit(ledger, authority, approval_id)
    claims, signature = envelope["claims"], envelope["signature"]
    assert verify_approval(claims, signature, SECRET)
    assert claims["workflow_blob_sha"] == DEFENDER_SHA
    provider = InProcessGitHub()
    receipt_ledger = WorkflowReceiptLedger(tmp_path / "rhns-receipts.db")
    dispatcher = AuthorizedWorkflowDispatcher(
        receipt_ledger, SECRET, enabled=True, http=provider
    )
    result = dispatcher.dispatch(claims, signature, "test-only-token")
    assert result["reason"] == "dispatch_accepted_completion_pending"
    assert len(provider.gets) == 2
    assert len(provider.posts) == 1
    assert receipt_ledger.read(claims["dispatch_id"])["state"] == "accepted"
    assert dispatcher.dispatch(claims, signature, "test-only-token")[
        "reason"
    ] == "duplicate_or_existing_dispatch"
    assert len(provider.posts) == 1
    with sqlite3.connect(str(tmp_path / "private-os-approvals.db")) as db:
        assert db.execute(
            "SELECT used FROM approvals WHERE id=?", (approval_id,)
        ).fetchone()[0] == 1
        assert db.execute(
            "SELECT COUNT(*) FROM signed_dispatch_envelopes WHERE approval_id=?",
            (approval_id,),
        ).fetchone()[0] == 1
    ledger.close()


def test_private_os_issuer_refuses_reused_approval(tmp_path):
    ledger, authority, approval_id = authorized_issuer(tmp_path)
    emit(ledger, authority, approval_id)
    with pytest.raises(PermissionError):
        emit(ledger, authority, approval_id)
    ledger.close()


def test_tampered_tenant_grant_cannot_reach_provider(tmp_path):
    ledger, authority, approval_id = authorized_issuer(tmp_path)
    envelope = emit(ledger, authority, approval_id)
    claims = dict(envelope["claims"])
    claims["tenant_id"] = "other-tenant"
    provider = InProcessGitHub()
    dispatcher = AuthorizedWorkflowDispatcher(
        WorkflowReceiptLedger(tmp_path / "rhns-receipts.db"),
        SECRET, enabled=True, http=provider,
    )
    assert dispatcher.dispatch(
        claims, envelope["signature"], "test-only-token"
    )["reason"] == "approval_invalid"
    assert provider.gets == [] and provider.posts == []
    ledger.close()


def test_private_os_scope_mismatch_preserves_approval(tmp_path):
    ledger, authority, approval_id = authorized_issuer(tmp_path)
    with pytest.raises(PermissionError):
        authority.issue_signed_dispatch(
            ledger, approval_id=approval_id, actor="trusted-test-backend",
            tenant_id="another-tenant", dispatch_id="approvedrun12345",
            request_key="tenant-test:defender:one",
            workflow_blob_sha=DEFENDER_SHA, policy_version="rhns-v1",
            signing_secret=SECRET, authorized=True, paused=False,
            resource_scope="another-tenant",
        )
    with sqlite3.connect(str(tmp_path / "private-os-approvals.db")) as db:
        assert db.execute(
            "SELECT used FROM approvals WHERE id=?", (approval_id,)
        ).fetchone()[0] == 0
    ledger.close()


class ObservedGitHub(InProcessGitHub):
    """In-process provider with a correlated terminal run, never a network call."""

    def __init__(self):
        super().__init__()
        self.run = None
        self.tamper_run_source = False

    def get(self, url, **kwargs):
        if url.endswith("/actions/workflows/status-report.yml/runs"):
            self.gets.append((url, kwargs))
            return Reply(200, {"workflow_runs": [self.run]})
        if url.endswith("/actions/runs/246810"):
            self.gets.append((url, kwargs))
            return Reply(200, self.run)
        if (
            self.tamper_run_source
            and self.run is not None
            and kwargs.get("params", {}).get("ref") == self.run["head_sha"]
        ):
            self.gets.append((url, kwargs))
            return Reply(200, {
                "sha": "d" * 40,
                "content": base64.b64encode(self.source).decode("ascii"),
            })
        return super().get(url, **kwargs)


@pytest.mark.parametrize("source_changed", [False, True])
def test_real_private_os_to_terminal_provider_receipt_offline(
    tmp_path, source_changed
):
    ledger, authority, approval_id = authorized_issuer(tmp_path)
    envelope = emit(ledger, authority, approval_id)
    claims = envelope["claims"]
    provider = ObservedGitHub()
    receipt_ledger = WorkflowReceiptLedger(tmp_path / "reconciliation.db")
    dispatcher = AuthorizedWorkflowDispatcher(
        receipt_ledger, SECRET, enabled=True, http=provider
    )
    accepted = dispatcher.dispatch(
        claims, envelope["signature"], "test-only-provider-token"
    )
    assert accepted["reason"] == "dispatch_accepted_completion_pending"
    assert receipt_ledger.read(claims["dispatch_id"])["workflow_blob_sha"] == DEFENDER_SHA

    # Fake run metadata is accepted as test data only. In production the
    # verifier requires authenticated responses from the GitHub Actions API.
    provider.run = {
        "id": 246810,
        "display_title": "RHNS/" + claims["dispatch_id"],
        "event": "workflow_dispatch",
        "head_branch": "main",
        "head_sha": "f" * 40,
        "path": ".github/workflows/status-report.yml@refs/heads/main",
        "repository": {"full_name": "Garrettc123/defender-os"},
        "run_attempt": 1,
        "created_at": (
            datetime.now(timezone.utc) + timedelta(seconds=1)
        ).isoformat(),
        "status": "completed",
        "conclusion": "success",
        "html_url": "https://github.com/Garrettc123/defender-os/actions/runs/246810",
    }
    provider.tamper_run_source = source_changed
    result = GitHubWorkflowVerifier(receipt_ledger, provider).reconcile(
        claims["dispatch_id"], "test-only-provider-token"
    )
    if source_changed:
        assert result["reason"] == "workflow_source_mismatch"
        assert receipt_ledger.read(claims["dispatch_id"])["state"] == "accepted"
    else:
        assert result["status"] == "completed"
        assert result["business_outcome"] == "unverified"
        saved = receipt_ledger.read(claims["dispatch_id"])
        assert saved["state"] == "completed"
        assert saved["workflow_blob_sha"] == DEFENDER_SHA
        assert saved["provider_run_id"] == 246810
    assert len(provider.posts) == 1
    assert dispatcher.dispatch(
        claims, envelope["signature"], "test-only-provider-token"
    )["reason"] == "duplicate_or_existing_dispatch"
    assert len(provider.posts) == 1
    ledger.close()
