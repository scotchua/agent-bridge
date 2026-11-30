"""Stable refusal codes for the standing-authority data layer."""


class AuthorityError(ValueError):
    code = "authority_error"


class InvalidEnvelopeError(AuthorityError):
    code = "invalid_envelope"


class PolicyDirtyError(AuthorityError):
    code = "policy_dirty"


class StageConflictError(AuthorityError):
    code = "stage_conflict"


class ActionNotFoundError(AuthorityError):
    code = "action_not_found"


class InvalidStateError(AuthorityError):
    code = "invalid_state"


class StaleGenerationError(AuthorityError):
    code = "stale_generation"


class ExpiredEnvelopeError(AuthorityError):
    code = "expired_envelope"


class AttemptExistsError(AuthorityError):
    code = "attempt_exists"


class AttemptNotFoundError(AuthorityError):
    code = "attempt_not_found"


class ApprovalBindingError(AuthorityError):
    code = "approval_binding"


class BatchConflictError(AuthorityError):
    code = "batch_conflict"


class ApprovalConsumptionError(AuthorityError):
    code = "approval_consumption"


class GrantSchemaError(AuthorityError):
    code = "grant_schema"


class GrantAssociationError(AuthorityError):
    code = "grant_association"


class GrantRevocationError(AuthorityError):
    code = "grant_revocation"


class ReservedListError(AuthorityError):
    code = "reserved_list"


class ActionGateError(AuthorityError):
    """Execution refusal with a closed code supplied by the gate."""

    code = "action_gate_refused"

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)
