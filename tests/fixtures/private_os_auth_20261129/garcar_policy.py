"""Fail-closed local policy contracts; not authentication or execution."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal, Mapping, NotRequired, TypedDict, cast

Decision = Literal['allow', 'deny', 'require_review']
Classification = Literal['internal', 'confidential', 'restricted']
READ_ACTIONS: Final[frozenset[str]] = frozenset({'metadata.read', 'health.read'})
CLASSIFICATIONS: Final[frozenset[str]] = frozenset({'internal', 'confidential', 'restricted'})


class PolicyRequestInput(TypedDict):
    actor_scope: str
    resource_scope: str
    action: str
    classification: Classification
    authorized: NotRequired[bool]
    paused: NotRequired[bool]
    legal_hold: NotRequired[bool]


@dataclass(frozen=True, slots=True)
class Request:
    actor_scope: str
    resource_scope: str
    action: str
    classification: Classification
    authorized: bool = False
    paused: bool = True
    legal_hold: bool = False


def parse_request(raw: Mapping[str, object]) -> Request:
    """Validate a runtime mapping before constructing the typed policy request.

    Unknown keys, non-booleans, and invalid classifications are rejected.
    Approval is never inferred from a truthy value such as the string 'false'.
    """
    required = {'actor_scope', 'resource_scope', 'action', 'classification'}
    allowed = required | {'authorized', 'paused', 'legal_hold'}
    if not required.issubset(raw) or not set(raw).issubset(allowed):
        raise ValueError('missing or unknown policy fields')
    values: dict[str, str] = {}
    for key in required:
        value = raw[key]
        if not isinstance(value, str) or not value.strip() or value.strip() != value:
            raise ValueError(f'invalid policy field: {key}')
        values[key] = value
    if values['classification'] not in CLASSIFICATIONS:
        raise ValueError('unknown classification')
    flags: dict[str, bool] = {}
    for key, default in (('authorized', False), ('paused', True), ('legal_hold', False)):
        value = raw.get(key, default)
        if type(value) is not bool:
            raise ValueError(f'invalid boolean: {key}')
        flags[key] = value
    return Request(
        actor_scope=values['actor_scope'],
        resource_scope=values['resource_scope'],
        action=values['action'],
        classification=cast(Classification, values['classification']),
        authorized=flags['authorized'],
        paused=flags['paused'],
        legal_hold=flags['legal_hold'],
    )


def evaluate(request: Request) -> Decision:
    """Deterministic authorization decision: malformed runtime values deny."""
    if any(type(flag) is not bool for flag in
           (request.paused, request.authorized, request.legal_hold)):
        return 'deny'
    if request.paused or not request.authorized:
        return 'deny'
    if not all(isinstance(value, str) and value and value.strip() == value
               for value in (request.actor_scope, request.resource_scope,
                             request.action, request.classification)):
        return 'deny'
    if request.actor_scope != request.resource_scope:
        return 'deny'
    if request.classification not in CLASSIFICATIONS:
        return 'deny'
    if request.legal_hold and request.action == 'record.delete':
        return 'deny'
    if request.classification == 'restricted':
        return 'require_review'
    if request.action in READ_ACTIONS:
        return 'allow'
    return 'require_review'
