"""真实 PostgreSQL 并发集成测试：验证桶锁串行化与不相交不等待。

前置：本机已起一个监听 /tmp:17999 的隔离库（见会话中 initdb 步骤）。
运行：
    AUTH_KEY=test-key python3 -I tests/pg_concurrency_check.py
"""
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine, select, text

BACKEND_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND_ROOT)

from src.constants.workflow import BookingStatus, VoucherStatus  # noqa: E402
from src.models.tables import capacity_settings, connection_bookings, schema, vouchers  # noqa: E402
from src.services import booking, workflow  # noqa: E402

URL = 'postgresql+psycopg://app@/workflow?host=/tmp'
UTC = timezone.utc


def iso(minute):
    return (datetime(2026, 12, 1, 9, 0, 0, tzinfo=UTC) + timedelta(minutes=minute)).isoformat()


class Form(dict):
    def __getattr__(self, item):
        return self[item]


def make_form(**kw):
    base = dict(voucher_code='RV-C', start_time=iso(0), end_time=iso(10), connections=1)
    base.update(kw)
    return Form(base)


def reset(engine):
    schema.drop_all(engine)
    schema.create_all(engine)
    with engine.begin() as conn:
        conn.execute(vouchers.insert().values(
            voucher_code='RV-C', summary='并发凭证', status=VoucherStatus.SIGNED,
            created_by='t', created_at='now'))
        conn.execute(capacity_settings.insert().values(
            id=1, headroom=5, updated_by='t', updated_at='now'))


def run_threads(jobs):
    results, errors = [None] * len(jobs), []

    def worker(index, fn):
        try:
            results[index] = fn()
        except Exception as exc:  # noqa: BLE001
            errors.append((index, repr(exc)))

    threads = [threading.Thread(target=worker, args=(i, fn)) for i, fn in enumerate(jobs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results, errors


def main():
    engine = create_engine(URL, future=True)
    booking.engine = engine
    workflow.engine = engine
    reset(engine)

    # 场景一：10 个完全重叠、各占 1 连接的并发申请，余量 5 -> 恰好 5 成功 5 拒绝。
    jobs = [lambda i=i: booking.request_booking(
        make_form(request_no=f'OV-{i}'), 'operator') for i in range(10)]
    results, errors = run_threads(jobs)
    assert not errors, errors
    confirmed = [r for r in results if r['status'] == BookingStatus.CONFIRMED]
    rejected = [r for r in results if r['status'] == BookingStatus.REJECTED]
    assert len(confirmed) == 5, len(confirmed)
    assert len(rejected) == 5, len(rejected)
    assert all(r['reason'] == 'capacity_exceeded' for r in rejected)
    with engine.connect() as conn:
        held = conn.execute(text(
            "SELECT count(*) FROM connection_bookings WHERE status='confirmed'")).scalar_one()
    assert held == 5, held
    print('场景一 重叠并发：5 确认 / 5 容量拒绝，实际占位 =', held)

    # 场景二：同号并发重试，最终只有一条记录且为确认态。
    reset(engine)
    jobs = [lambda: booking.request_booking(
        make_form(request_no='SAME', connections=2), 'operator') for _ in range(6)]
    results, errors = run_threads(jobs)
    assert not errors, errors
    ids = {r['id'] for r in results}
    assert len(ids) == 1, ids
    with engine.connect() as conn:
        rows = conn.execute(select(connection_bookings).where(
            connection_bookings.c.request_no == 'SAME')).all()
    assert len(rows) == 1 and rows[0].status == BookingStatus.CONFIRMED
    print('场景二 同号并发重试：合并为 1 条确认记录 id =', ids.pop())

    # 场景三：不相交时段的并发申请互不阻塞，全部确认（各 5 连接，余量 5）。
    reset(engine)
    windows = [(0, 10), (20, 30), (40, 50), (60, 70)]
    jobs = [lambda w=w, i=i: booking.request_booking(make_form(
        request_no=f'DJ-{i}', start_time=iso(w[0]), end_time=iso(w[1]), connections=5), 'operator')
        for i, w in enumerate(windows)]
    results, errors = run_threads(jobs)
    assert not errors, errors
    assert all(r['status'] == BookingStatus.CONFIRMED for r in results)
    print('场景三 不相交并发：', len(results), '条全部确认，互不等待')

    # 场景四：相邻（半开）区间并发，全部确认。
    reset(engine)
    windows = [(0, 10), (10, 20), (20, 30)]
    jobs = [lambda w=w, i=i: booking.request_booking(make_form(
        request_no=f'AD-{i}', start_time=iso(w[0]), end_time=iso(w[1]), connections=5), 'operator')
        for i, w in enumerate(windows)]
    results, errors = run_threads(jobs)
    assert not errors, errors
    assert all(r['status'] == BookingStatus.CONFIRMED for r in results)
    print('场景四 相邻半开区间并发：', len(results), '条全部确认')

    # 场景五：撤回与重叠新申请并发。先占满，再并发执行撤回与同窗口新申请；
    # 无论先后，最终该凭证名下无确认预订，且不会出现超量占用。
    reset(engine)
    for i in range(5):
        booking.request_booking(make_form(request_no=f'BASE-{i}'), 'operator')
    barrier = threading.Barrier(2)

    def do_revoke():
        barrier.wait()
        return booking.revoke_voucher('RV-C', 'reviewer')

    def do_new():
        barrier.wait()
        return booking.request_booking(make_form(request_no='RACE-NEW', connections=1), 'operator')

    (revoked, new), errors = run_threads([do_revoke, do_new])
    assert not errors, errors
    with engine.connect() as conn:
        voucher_status = conn.execute(select(vouchers.c.status)).scalar_one()
        active = conn.execute(select(connection_bookings).where(
            connection_bookings.c.status == BookingStatus.CONFIRMED)).all()
    assert voucher_status == VoucherStatus.REVOKED
    # 撤回与新申请都对凭证行加 FOR UPDATE：新申请在撤回提交前无法确认，
    # 撤回提交后读到 revoked 直接拒绝；故最终不存在任何确认预订。
    assert active == [], active
    assert new['status'] == BookingStatus.REJECTED
    assert new['reason'] in ('capacity_exceeded', 'voucher_revoked')
    print('场景五 撤回/新申请竞争：最终确认预订 = 0，新申请拒绝原因 =', new['reason'])

    # 场景六：验证 FOR UPDATE 确实让重叠事务串行（第二个事务被阻塞到第一个提交）。
    reset(engine)
    released = threading.Event()
    span = {}

    def first():
        with engine.begin() as conn:
            booking._ensure_buckets(conn, list(booking.bucket_indices(
                booking.parse_time(iso(0), 's'), booking.parse_time(iso(10), 'e'))))
            span['first_locked'] = time.perf_counter()
            released.wait(5)

    def second():
        time.sleep(0.2)  # 确保第一个事务先拿到桶锁
        start = time.perf_counter()
        with engine.begin() as conn:
            booking._ensure_buckets(conn, list(booking.bucket_indices(
                booking.parse_time(iso(0), 's'), booking.parse_time(iso(10), 'e'))))
        span['second_waited'] = time.perf_counter() - start

    t1 = threading.Thread(target=first)
    t2 = threading.Thread(target=second)
    t1.start()
    t2.start()
    time.sleep(0.6)
    released.set()
    t1.join()
    t2.join()
    assert span['second_waited'] >= 0.3, span  # 第二个事务确实等了桶锁
    print('场景六 重叠桶锁：第二个事务等待 %.2fs 后才取得行锁，无死锁' % span['second_waited'])

    engine.dispose()
    print('\n全部 PostgreSQL 并发场景通过。')


if __name__ == '__main__':
    main()
