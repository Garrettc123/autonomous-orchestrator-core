"""Trusted backend bridge from Garcar Private OS approvals to RHNS dispatch.

Does not authenticate callers, operate a public endpoint, send HTTP requests,
dispatch workflows, or enable execution. Only a trusted server component with
verified identity/pause state may call this internal library.
"""
import hashlib
import hmac
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone

from approval_ledger import ApprovalLedger
from authorization_gate import authorize


REPO = "Garrettc123/defender-os"
WORKFLOW = "status-report.yml"
REF = "main"
TARGET = REPO + "/.github/workflows/" + WORKFLOW
ACTION = "workflow.dispatch"
ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{12,80}$")
SHA_PATTERN = re.compile(r"^[a-f0-9]{40}$")


def canonical(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def request_payload(*, tenant_id, dispatch_id, request_key, workflow_blob_sha):
    """Return the exact workflow target and payload requiring operator review."""
    if not all(isinstance(value, str) and value.strip() == value and value
               for value in (tenant_id, request_key)):
        raise ValueError("Tenant and idempotency key are required")
    if not isinstance(dispatch_id, str) or not ID_PATTERN.fullmatch(dispatch_id):
        raise ValueError("Invalid dispatch ID")
    if not isinstance(workflow_blob_sha, str) or not SHA_PATTERN.fullmatch(workflow_blob_sha):
        raise ValueError("Workflow source SHA is required")
    return {
        "tenant_id": tenant_id,
        "dispatch_id": dispatch_id,
        "request_key": request_key,
        "repo": REPO,
        "workflow": WORKFLOW,
        "ref": REF,
        "workflow_blob_sha": workflow_blob_sha,
        "workflow_payload": {
            "ref": REF,
            "inputs": {"rhns_dispatch_id": dispatch_id},
        },
    }


def issue_signed_dispatch(ledger, *, approval_id, actor, tenant_id, dispatch_id,
                          request_key, workflow_blob_sha, policy_version,
                          signing_secret, authorized=False, paused=True,
                          resource_scope=None):
    """Consume a matching single-use approval, then emit an exact signed grant.

    The caller MUST provide trusted identity, authorization and live pause
    state from its server-side authentication system, never request arguments.
    """
    if not isinstance(ledger, ApprovalLedger):
        raise TypeError("ApprovalLedger is required")
    if not isinstance(signing_secret, bytes) or len(signing_secret) < 32:
        raise ValueError("Strong signing secret is required")
    if not isinstance(policy_version, str) or not policy_version.strip():
        raise ValueError("Policy version is required")
    if not isinstance(approval_id, str) or not approval_id:
        raise ValueError("A matching single-use approval is required")
    request = request_payload(
        tenant_id=tenant_id,
        dispatch_id=dispatch_id,
        request_key=request_key,
        workflow_blob_sha=workflow_blob_sha,
    )
    # One transaction covers approval consumption and durable grant evidence.
    ledger.db.execute("BEGIN IMMEDIATE")
    try:
        row = ledger.db.execute(
            "SELECT approver FROM approvals WHERE id=?", (approval_id,),
        ).fetchone()
        if row is None:
            raise PermissionError("Approval does not exist")
        if not authorize(
            ledger, actor=actor, scope=tenant_id, target=TARGET, action=ACTION,
            payload=request, resource_scope=resource_scope, classification="restricted",
            authorized=authorized, paused=paused, approval_id=approval_id,
        ):
            raise PermissionError("Action denied by Garcar policy or operator approval")
        now = datetime.now(timezone.utc)
        workflow_payload = request["workflow_payload"]
        claims = {
            "approval_id": approval_id,
            "approved_by": row[0],
            "policy_version": policy_version,
            "tenant_id": tenant_id,
            "dispatch_id": dispatch_id,
            "request_key": request_key,
            "repo": REPO,
            "workflow": WORKFLOW,
            "ref": REF,
            "issued_at": now.isoformat(),
            "expires_at": (now + timedelta(minutes=5)).isoformat(),
            "intent_hash": hashlib.sha256(canonical(workflow_payload)).hexdigest(),
            "workflow_blob_sha": workflow_blob_sha,
        }
        signature = hmac.new(signing_secret, canonical(claims), hashlib.sha256).hexdigest()
        # Persist evidence of issuance without storing shared secrets or network
        # credentials. A failure here aborts external execution by not returning.
        ledger.db.execute(
            """CREATE TABLE IF NOT EXISTS signed_dispatch_envelopes (
                approval_id TEXT PRIMARY KEY,
                dispatch_id TEXT NOT NULL UNIQUE,
                tenant_id TEXT NOT NULL,
                claims_digest TEXT NOT NULL,
                created_at TEXT NOT NULL
            )"""
        )
        ledger.db.execute(
            """INSERT INTO signed_dispatch_envelopes
            (approval_id,dispatch_id,tenant_id,claims_digest,created_at)
            VALUES (?,?,?,?,?)""",
            (approval_id, dispatch_id, tenant_id, hashlib.sha256(canonical(claims)).hexdigest(),
             now.isoformat()),
        )
        ledger.db.execute("COMMIT")
    except BaseException:
        if ledger.db.in_transaction:
            ledger.db.execute("ROLLBACK")
        raise
    return {"claims": claims, "signature": signature}
