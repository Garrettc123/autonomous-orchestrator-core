"""Network-free provider reconciliation tests with exact source provenance."""
import base64
import hashlib
import json
import sqlite3
from pathlib import Path

from core.github_workflow_verifier import GitHubWorkflowVerifier
from core.workflow_receipts import WorkflowReceiptLedger


PIN = "eebfcd53046b32092644fc1e95ab2d63e5f0e665"
WORKFLOW_PATH = (
    Path(__file__).resolve().parent / "fixtures"
    / "defender_status_report_nonnotifying_20261129.yml"
)


class Reply:
    def __init__(self, value):
        self.value = value

    def raise_for_status(self):
        return None

    def json(self):
        return self.value


class HTTP:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return Reply(self.replies.pop(0))


def provider_source(**overrides):
    content = WORKFLOW_PATH.read_bytes()
    sha = hashlib.sha1(
        ("blob %d\\0" % len(content)).encode("ascii") + content
    ).hexdigest()
    assert sha == PIN
    encoded = base64.b64encode(content).decode("ascii")
    # GitHub Contents API may wrap base64 content on multiple lines.
    wrapped = "\\n".join(encoded[i:i + 60] for i in range(0, len(encoded), 60))
    return {"sha": PIN, "content": wrapped, **overrides}


def make_ledger(tmp_path, pin=PIN):
    ledger = WorkflowReceiptLedger(tmp_path / "runs.db")
    ledger.reserve(
        "opaque-123", "tenant-a", "Garrettc123/defender-os",
        "status-report.yml", "main", "request-123",
        workflow_blob_sha=pin,
    )
    ledger.mark_accepted("opaque-123")
    return ledger


def provider_run(conclusion=None, status="in_progress"):
    return {
        "id": 221,
        "display_title": "RHNS/opaque-123",
        "event": "workflow_dispatch",
        "head_branch": "main",
        "head_sha": "f" * 40,
        "path": ".github/workflows/status-report.yml@refs/heads/main",
        "repository": {"full_name": "Garrettc123/defender-os"},
        "run_attempt": 1,
        "created_at": "2099-01-01T00:00:00Z",
        "status": status,
        "conclusion": conclusion,
        "html_url": "https://github.com/Garrettc123/defender-os/actions/runs/221",
    }


def test_acceptance_cannot_count_as_completion(tmp_path):
    ledger = make_ledger(tmp_path)
    verifier = GitHubWorkflowVerifier(ledger, HTTP([{"workflow_runs": []}]))
    result = verifier.reconcile("opaque-123", "token-only-in-test")
    assert result["status"] == "unverified"
    assert ledger.read("opaque-123")["state"] == "accepted"


def test_correlated_terminal_success_is_workflow_only(tmp_path):
    ledger = make_ledger(tmp_path)
    run = provider_run("success", "completed")
    http = HTTP([{"workflow_runs": [run]}, run, provider_source()])
    result = GitHubWorkflowVerifier(ledger, http).reconcile(
        "opaque-123", "token-only-in-test"
    )
    assert result["status"] == "completed"
    assert result["scope"] == "github_workflow"
    assert result["business_outcome"] == "unverified"
    stored = ledger.read("opaque-123")
    assert stored["provider_run_id"] == 221
    evidence = json.loads(stored["evidence_json"])
    assert evidence["head_sha"] == run["head_sha"]
    assert evidence["workflow_blob_sha"] == PIN
    assert len(http.calls) == 3
    assert all("Authorization" in kwargs["headers"]
               for _, kwargs in http.calls)
    assert "/contents/.github/workflows/status-report.yml" in http.calls[-1][0]
    assert http.calls[-1][1]["params"]["ref"] == run["head_sha"]


def test_terminal_failure_remains_failure(tmp_path):
    ledger = make_ledger(tmp_path)
    run = provider_run("failure", "completed")
    responses = [{"workflow_runs": [run]}, run, provider_source()]
    result = GitHubWorkflowVerifier(ledger, HTTP(responses)).reconcile(
        "opaque-123", "token-only-in-test",
    )
    assert result["status"] == "failed"
    assert ledger.read("opaque-123")["state"] == "failed"


def test_rejects_uncorrelated_or_replayed_provider_run(tmp_path):
    ledger = make_ledger(tmp_path)
    wrong = provider_run("success", "completed")
    wrong["display_title"] = "RHNS/some-other-id"
    result = GitHubWorkflowVerifier(
        ledger, HTTP([{"workflow_runs": [wrong]}])
    ).reconcile("opaque-123", "token-only-in-test")
    assert result["status"] == "unverified"
    assert ledger.read("opaque-123")["provider_run_id"] is None


def test_rejects_rerun_attempt_and_wrong_branch(tmp_path):
    ledger = make_ledger(tmp_path)
    wrong = provider_run("success", "completed")
    wrong["run_attempt"] = 2
    assert GitHubWorkflowVerifier(
        ledger, HTTP([{"workflow_runs": [wrong]}])
    ).reconcile("opaque-123", "token-only-in-test")["status"] == "unverified"
    wrong["run_attempt"] = 1
    wrong["head_branch"] = "other"
    assert GitHubWorkflowVerifier(
        ledger, HTTP([{"workflow_runs": [wrong]}])
    ).reconcile("opaque-123", "token-only-in-test")["status"] == "unverified"


def test_running_receipt_survives_process_restart(tmp_path):
    ledger = make_ledger(tmp_path)
    running = provider_run()
    first = GitHubWorkflowVerifier(ledger, HTTP([
        {"workflow_runs": [running]}, running, provider_source(),
    ])).reconcile("opaque-123", "token-only-in-test")
    assert first["status"] == "unverified"
    assert ledger.read("opaque-123")["state"] == "running"

    terminal = provider_run("success", "completed")
    recovered = WorkflowReceiptLedger(tmp_path / "runs.db")
    final = GitHubWorkflowVerifier(
        recovered, HTTP([terminal, provider_source()])
    ).reconcile("opaque-123", "token-only-in-test")
    assert final["status"] == "completed"
    assert recovered.unresolved() == []


def test_missing_workflow_source_pin_cannot_be_certified(tmp_path):
    ledger = make_ledger(tmp_path, pin=None)
    run = provider_run("success", "completed")
    http = HTTP([{"workflow_runs": [run]}, run])
    result = GitHubWorkflowVerifier(ledger, http).reconcile(
        "opaque-123", "token-only-in-test"
    )
    assert result == {
        "status": "unverified", "reason": "workflow_source_pin_missing"
    }
    assert len(http.calls) == 2
    assert ledger.read("opaque-123")["state"] == "accepted"


def test_changed_workflow_at_run_commit_prevents_success(tmp_path):
    ledger = make_ledger(tmp_path)
    run = provider_run("success", "completed")
    source = provider_source(sha="b" * 40)
    result = GitHubWorkflowVerifier(
        ledger, HTTP([{"workflow_runs": [run]}, run, source])
    ).reconcile("opaque-123", "token-only-in-test")
    assert result["reason"] == "workflow_source_mismatch"
    assert ledger.read("opaque-123")["state"] == "accepted"


def test_false_source_sha_with_tampered_bytes_prevents_success(tmp_path):
    ledger = make_ledger(tmp_path)
    run = provider_run("success", "completed")
    source = provider_source(content=base64.b64encode(
        WORKFLOW_PATH.read_bytes() + b"# tampered"
    ).decode())
    result = GitHubWorkflowVerifier(
        ledger, HTTP([{"workflow_runs": [run]}, run, source])
    ).reconcile("opaque-123", "token-only-in-test")
    assert result["reason"] == "workflow_source_mismatch"
    assert ledger.read("opaque-123")["state"] == "accepted"


def test_source_data_missing_does_not_finalize(tmp_path):
    ledger = make_ledger(tmp_path)
    run = provider_run("success", "completed")
    source = provider_source(content=None)
    result = GitHubWorkflowVerifier(
        ledger, HTTP([{"workflow_runs": [run]}, run, source])
    ).reconcile("opaque-123", "token-only-in-test")
    assert result["reason"] == "workflow_source_unavailable"
    assert ledger.read("opaque-123")["state"] == "accepted"


def test_legacy_sqlite_ledger_is_migrated_without_rewriting_receipts(tmp_path):
    db_path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(db_path) as db:
        db.execute("""CREATE TABLE workflow_receipts (
            dispatch_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL,
            repo TEXT NOT NULL, workflow TEXT NOT NULL, ref TEXT NOT NULL,
            request_key TEXT NOT NULL, provider_run_id INTEGER UNIQUE,
            head_sha TEXT, state TEXT NOT NULL, conclusion TEXT,
            evidence_json TEXT NOT NULL, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL, UNIQUE(tenant_id, request_key)
        )""")
        db.execute("""INSERT INTO workflow_receipts
            (dispatch_id,tenant_id,repo,workflow,ref,request_key,state,
             evidence_json,created_at,updated_at)
            VALUES ('legacy','t','r','w','main','k','accepted','{}',
                    '2026-01-01T00:00:00+00:00','2026-01-01T00:00:00+00:00')""")
    ledger = WorkflowReceiptLedger(db_path)
    assert ledger.read("legacy")["state"] == "accepted"
    assert ledger.read("legacy")["workflow_blob_sha"] is None
    assert WorkflowReceiptLedger(db_path).read("legacy")["dispatch_id"] == "legacy"
