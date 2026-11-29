"""Trusted-backend authorization composition; not identity verification or execution."""
from garcar_policy import Request, evaluate
from approval_ledger import fingerprint


def authorize(ledger, *, actor, scope, target, action, payload, resource_scope,
              classification, authorized=False, paused=True, legal_hold=False,
              approval_id=None):
    if authorized is not True or paused is not False:
        return False
    try:
        fingerprint(actor, scope, target, action, payload)
        decision = evaluate(Request(scope, resource_scope, action, classification,
                                    authorized=True, paused=False, legal_hold=legal_hold))
        if decision == 'deny':
            return False
        if decision == 'allow':
            return True
        if decision != 'require_review' or not approval_id:
            return False
        return ledger.consume(approval_id, actor=actor, scope=scope, target=target,
                              action=action, payload=payload, paused=False)
    except (TypeError, ValueError):
        return False
