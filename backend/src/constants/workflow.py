from enum import StrEnum


class Role(StrEnum):
    OPERATOR = 'operator'
    REVIEWER = 'reviewer'
    VIEWER = 'viewer'


class Status(StrEnum):
    QUEUED = 'queued'
    RUNNING = 'running'
    COMPLETE = 'complete'
    FAILED = 'failed'


class VoucherStatus(StrEnum):
    SIGNED = 'signed'
    REVOKED = 'revoked'


class BookingStatus(StrEnum):
    CONFIRMED = 'confirmed'
    REJECTED = 'rejected'
    RELEASED = 'released'


class RejectReason(StrEnum):
    CAPACITY = 'capacity_exceeded'
    VOUCHER_REVOKED = 'voucher_revoked'
