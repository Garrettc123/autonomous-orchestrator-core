"""Development approval ledger. Trusted backend use only; no action execution."""
import hashlib
import json
import math
import sqlite3
import time
import uuid


def fingerprint(actor, scope, target, action, payload):
    if not all(isinstance(v, str) and v.strip() for v in (actor, scope, target, action)):
        raise ValueError('Nonempty identity, scope, target and action required')
    raw = json.dumps([actor, scope, target, action, payload], sort_keys=True,
                     separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


class ApprovalLedger:
    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.execute('CREATE TABLE IF NOT EXISTS approvals (id TEXT PRIMARY KEY, digest TEXT NOT NULL, approver TEXT NOT NULL, expires REAL NOT NULL, used INTEGER NOT NULL DEFAULT 0)')

    def close(self):
        self.db.close()

    def issue(self, *, approver, actor, scope, target, action, payload, ttl=300):
        # Caller must authenticate and authorize the approver outside this library.
        if not isinstance(approver, str) or not approver.strip():
            raise ValueError('Approver required')
        if not isinstance(ttl, (int, float)) or not math.isfinite(ttl) or not 0 < ttl <= 900:
            raise ValueError('TTL must be between 0 and 900 seconds')
        digest = fingerprint(actor, scope, target, action, payload)
        approval_id = str(uuid.uuid4())
        self.db.execute('INSERT INTO approvals(id,digest,approver,expires) VALUES (?,?,?,?)',
                        (approval_id, digest, approver, time.time() + ttl))
        return approval_id

    def consume(self, approval_id, *, actor, scope, target, action, payload, paused=True):
        if paused is not False:
            return False
        digest = fingerprint(actor, scope, target, action, payload)
        cursor = self.db.execute('UPDATE approvals SET used=1 WHERE id=? AND digest=? AND used=0 AND expires>?',
                                 (approval_id, digest, time.time()))
        return cursor.rowcount == 1
