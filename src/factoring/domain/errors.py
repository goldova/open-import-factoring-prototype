from __future__ import annotations


class DomainError(Exception):
    """Base error for all factoring domain rule violations."""


class InvariantViolationError(DomainError):
    """Raised when an entity or financial invariant would be broken."""


class InvalidStateTransitionError(DomainError):
    """Raised when an entity cannot transition from its current state."""


class NotEligibleForPugError(DomainError):
    """Raised when Payment Under Guarantee fails one or more mandatory conditions."""


class DuplicateResourceError(DomainError):
    """Raised on duplicate idempotency key or active invoice."""
