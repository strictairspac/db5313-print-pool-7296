"""连接预订的功能测试：用 SQLite 文件库隔离运行，不依赖 Docker。

运行（在 backend 目录）：
    AUTH_KEY=test-key python -I -m pytest tests/test_booking_service.py -q
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.exc import IntegrityError

from src.constants.workflow import BookingStatus, RejectReason, VoucherStatus
from src.models.tables import booking_locks, capacity_settings, connection_bookings, schema, vouchers
from src.services import booking, workflow

UTC = timezone.utc


def iso(minute, second=0):
    base = datetime(2026, 11, 28, 9, 0, 0, tzinfo=UTC)
    return (base + timedelta(minutes=minute, seconds=second)).isoformat()


def form(**overrides):
    data = dict(request_no='REQ-1', voucher_code='RV-1', start_time=iso(0),
                end_time=iso(10), connections=3)
    data.update(overrides)
    return SimpleNamespace(**data)


@pytest.fixture()
def db():
    import os
    path = '/tmp/booking_test.sqlite'
    if os.path.exists(path):
        os.remove(path)
    engine = create_engine(f'sqlite:///{path}', future=True)
    schema.create_all(engine)
    booking.engine = engine
    workflow.engine = engine
    yield engine
    engine.dispose()
    if os.path.exists(path):
        os.remove(path)


def sign(conn, code='RV-1', status=VoucherStatus.SIGNED):
    result = conn.execute(vouchers.insert().values(
        voucher_code=code, summary='测试凭证', status=status,
        created_by='tester', created_at='2026-11-28T09:00:00Z'))
    return result.inserted_primary_key[0]


def test_confirmed_booking_within_headroom(db):
    with db.begin() as conn:
        sign(conn)
    result = booking.request_booking(form(), 'operator')
    assert result['status'] == BookingStatus.CONFIRMED
    assert result['reason'] is None
    assert result['voucher_code'] == 'RV-1'
    assert result['start_time'].endswith('Z')


def test_capacity_rejected_when_overlapping_exceeds_headroom(db):
    with db.begin() as conn:
        sign(conn)
        conn.execute(capacity_settings.insert().values(
            id=1, headroom=5, updated_by='duty', updated_at='now'))
    booking.request_booking(form(request_no='A', connections=3), 'operator')
    rejected = booking.request_booking(form(request_no='B', connections=3), 'operator')
    assert rejected['status'] == BookingStatus.REJECTED
    assert rejected['reason'] == RejectReason.CAPACITY
    # 被拒申请不占位：随后一个 2 连接的申请可以通过（3+2=5）。
    ok = booking.request_booking(form(request_no='C', connections=2), 'operator')
    assert ok['status'] == BookingStatus.CONFIRMED


def test_idempotent_retry_returns_original_and_does_not_double_hold(db):
    with db.begin() as conn:
        sign(conn)
        conn.execute(capacity_settings.insert().values(
            id=1, headroom=5, updated_by='duty', updated_at='now'))
    first = booking.request_booking(form(request_no='DUP', connections=4), 'operator')
    second = booking.request_booking(form(request_no='DUP', connections=4), 'operator')
    assert first['id'] == second['id']
    assert second['status'] == BookingStatus.CONFIRMED
    with db.connect() as conn:
        count = conn.execute(select(connection_bookings).where(
            connection_bookings.c.request_no == 'DUP')).all()
        assert len(count) == 1


def test_rejected_request_retry_keeps_rejected_without_reoccupying(db):
    with db.begin() as conn:
        sign(conn)
        conn.execute(capacity_settings.insert().values(
            id=1, headroom=2, updated_by='duty', updated_at='now'))
    rejected = booking.request_booking(form(request_no='BIG', connections=3), 'operator')
    assert rejected['status'] == BookingStatus.REJECTED
    retry = booking.request_booking(form(request_no='BIG', connections=3), 'operator')
    assert retry['id'] == rejected['id']
    assert retry['status'] == BookingStatus.REJECTED
    assert retry['reason'] == RejectReason.CAPACITY


def test_disjoint_windows_do_not_block_each_other(db):
    with db.begin() as conn:
        sign(conn)
        conn.execute(capacity_settings.insert().values(
            id=1, headroom=5, updated_by='duty', updated_at='now'))
    first = booking.request_booking(
        form(request_no='W1', start_time=iso(0), end_time=iso(10), connections=5), 'operator')
    second = booking.request_booking(
        form(request_no='W2', start_time=iso(20), end_time=iso(30), connections=5), 'operator')
    assert first['status'] == BookingStatus.CONFIRMED
    assert second['status'] == BookingStatus.CONFIRMED


def test_adjacent_half_open_windows_do_not_overlap(db):
    with db.begin() as conn:
        sign(conn)
        conn.execute(capacity_settings.insert().values(
            id=1, headroom=5, updated_by='duty', updated_at='now'))
    first = booking.request_booking(
        form(request_no='ADJ1', start_time=iso(0), end_time=iso(10), connections=5), 'operator')
    # 与上一个首尾相接：[0,10) 与 [10,20) 不重叠。
    second = booking.request_booking(
        form(request_no='ADJ2', start_time=iso(10), end_time=iso(20), connections=5), 'operator')
    assert first['status'] == BookingStatus.CONFIRMED
    assert second['status'] == BookingStatus.CONFIRMED


def test_partial_overlap_counts_peak(db):
    with db.begin() as conn:
        sign(conn)
        conn.execute(capacity_settings.insert().values(
            id=1, headroom=10, updated_by='duty', updated_at='now'))
    booking.request_booking(form(request_no='P1', start_time=iso(0), end_time=iso(10), connections=8), 'operator')
    # 部分重叠区间内峰值 8，再加 3 超过 10。
    rejected = booking.request_booking(
        form(request_no='P2', start_time=iso(5), end_time=iso(15), connections=3), 'operator')
    assert rejected['status'] == BookingStatus.REJECTED
    # 与 P1 不相交的窗口仍可订满。
    ok = booking.request_booking(
        form(request_no='P3', start_time=iso(10), end_time=iso(20), connections=10), 'operator')
    assert ok['status'] == BookingStatus.CONFIRMED


def test_revoke_releases_confirmed_bookings_and_blocks_new(db):
    with db.begin() as conn:
        sign(conn)
    booking.request_booking(form(request_no='R1', connections=2), 'operator')
    booking.request_booking(form(request_no='R2', start_time=iso(20), end_time=iso(30), connections=2), 'operator')
    outcome = booking.revoke_voucher('RV-1', 'reviewer')
    assert outcome['status'] == VoucherStatus.REVOKED
    assert outcome['released_bookings'] == 2
    with db.connect() as conn:
        rows = conn.execute(select(connection_bookings).where(
            connection_bookings.c.voucher_id == outcome['id'])).all()
        assert all(row.status == BookingStatus.RELEASED for row in rows)
        assert all(row.reason == RejectReason.VOUCHER_REVOKED for row in rows)
    # 撤回后同凭证的新申请直接拒绝，且不占位。
    later = booking.request_booking(form(request_no='R3', connections=1), 'operator')
    assert later['status'] == BookingStatus.REJECTED
    assert later['reason'] == RejectReason.VOUCHER_REVOKED


def test_released_bookings_free_capacity(db):
    with db.begin() as conn:
        sign(conn)
        conn.execute(capacity_settings.insert().values(
            id=1, headroom=4, updated_by='duty', updated_at='now'))
    booking.request_booking(form(request_no='OCC', start_time=iso(0), end_time=iso(10), connections=4), 'operator')
    blocked = booking.request_booking(form(request_no='WAIT', connections=1), 'operator')
    assert blocked['status'] == BookingStatus.REJECTED
    booking.revoke_voucher('RV-1', 'reviewer')
    # 释放后同窗口可重新订满。
    with db.begin() as conn:
        sign(conn, code='RV-2')
    freed = booking.request_booking(
        form(request_no='AFTER', voucher_code='RV-2', connections=4), 'operator')
    assert freed['status'] == BookingStatus.CONFIRMED


def test_unknown_voucher_and_bad_time_rejected(db):
    with pytest.raises(booking.HTTPException) as exc:
        booking.request_booking(form(voucher_code='NOPE'), 'operator')
    assert exc.value.status_code == 404
    with pytest.raises(booking.HTTPException) as exc:
        booking.request_booking(form(start_time=iso(10), end_time=iso(10)), 'operator')
    assert exc.value.status_code == 422
    with pytest.raises(booking.HTTPException) as exc:
        booking.request_booking(form(start_time='2026-11-28T09:00:00', end_time=iso(10)), 'operator')
    assert exc.value.status_code == 422


def test_lookup_by_request_no_and_duplicate_request_unique(db):
    with db.begin() as conn:
        sign(conn)
    booking.request_booking(form(request_no='QRY'), 'operator')
    found = booking.get_booking('QRY')
    assert found['request_no'] == 'QRY'
    with pytest.raises(booking.HTTPException) as exc:
        booking.get_booking('MISSING')
    assert exc.value.status_code == 404
    # 唯一约束兜底，防止绕过服务层写入重复申请号。
    with pytest.raises(IntegrityError):
        with db.begin() as conn:
            vid = conn.execute(select(vouchers.c.id)).scalar_one()
            conn.execute(connection_bookings.insert().values(
                request_no='QRY', voucher_id=vid, start_time=iso(0), end_time=iso(1),
                connections=1, status=BookingStatus.CONFIRMED, reason=None,
                created_by='x', created_at='t', updated_at='t'))


def test_bucket_rows_created_and_capacity_settings(db):
    with db.begin() as conn:
        sign(conn)
    booking.request_booking(form(request_no='BK', start_time=iso(0), end_time=iso(3), connections=1), 'operator')
    with db.connect() as conn:
        keys = sorted(row[0] for row in conn.execute(select(booking_locks.c.bucket_key)).all())
        assert keys  # 覆盖窗口的桶已落库
    cap = booking.set_capacity(7, 'reviewer')
    assert cap['headroom'] == 7
    again = booking.set_capacity(9, 'reviewer')
    assert again['headroom'] == 9
    with db.connect() as conn:
        assert conn.execute(select(capacity_settings)).all().__len__() == 1


def test_revoke_idempotent_guard(db):
    with db.begin() as conn:
        sign(conn)
    booking.revoke_voucher('RV-1', 'reviewer')
    with pytest.raises(booking.HTTPException) as exc:
        booking.revoke_voucher('RV-1', 'reviewer')
    assert exc.value.status_code == 409
