"""凭回放凭证预订额外连接。

并发口径
--------
申请按申请号幂等；任意时刻已确认的连接总数不得超过值班设定的扩容余量。
时间区间采用半开区间 ``[start_time, end_time)``，首尾相接的两个区间互不重叠。

重叠申请借助「时间段桶锁」串行化：把时间轴切成固定宽度的桶，一次申请锁定它
覆盖的全部桶。时段不相交的申请落在不同桶上，互不等待；时段重叠的申请至少共享
一个桶，因而在桶锁内依次完成容量扫描与写入。撤回与新申请撞车时，新申请在同一
事务内先锁凭证行，撤回必须等待该事务结束，故撤回生效后该凭证名下的预订均已释放，
不会再有新的确认预订引用该凭证。
"""
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from src.config.settings import engine
from src.constants.workflow import BookingStatus, RejectReason, VoucherStatus
from src.models.tables import (booking_locks, capacity_settings,
                               connection_bookings, evidence, vouchers)
from src.services.workflow import found, log
from src.utils.time import utc_time

# 桶宽 60 秒。宽度只影响并发粒度，不影响容量判定的时间精度。
BUCKET_WIDTH_SECONDS = 60
DEFAULT_HEADROOM = 10


def _insert_ignore(conn, table, rows):
    """跨方言的「存在即跳过」批量插入。"""
    if not rows:
        return
    dialect = conn.dialect.name
    if dialect == 'mysql':
        conn.execute(mysql_insert(table).values(rows).prefix_with('IGNORE'))
    elif dialect == 'sqlite':
        # SQLite 支持 INSERT OR IGNORE。
        conn.execute(table.insert().prefix_with('OR IGNORE'), rows)
    else:
        conn.execute(pg_insert(table).values(rows).on_conflict_do_nothing())


# --------------------------------------------------------------------------- #
# 时间与桶
# --------------------------------------------------------------------------- #
def parse_time(value, label):
    if not isinstance(value, str) or not value.strip():
        raise HTTPException(422, f'{label}须为 ISO 8601 时间文本')
    text = value.strip()
    try:
        moment = datetime.fromisoformat(text.replace('Z', '+00:00'))
    except ValueError:
        raise HTTPException(422, f'{label}不是合法的 ISO 8601 时间') from None
    if moment.tzinfo is None:
        raise HTTPException(422, f'{label}须带时区偏移')
    return moment.astimezone(timezone.utc)


def stamp(moment):
    """统一成可按字典序比较的 UTC 文本（毫秒精度，Z 结尾）。"""
    return moment.astimezone(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def bucket_indices(start, end):
    first = int(start.timestamp()) // BUCKET_WIDTH_SECONDS
    # 半开区间 [start, end)：末端若正好落在桶边界，该桶并不被覆盖。
    last = int((end - timedelta(microseconds=1)).timestamp()) // BUCKET_WIDTH_SECONDS
    return range(first, last + 1)


def _ensure_buckets(conn, indices):
    """确保桶行存在并对其加行锁；同一事务内对重叠区间形成互斥。

    先用「存在即跳过」保证桶行落库（并发创建同一桶不会报唯一冲突），再对覆盖的
    全部桶按序 ``FOR UPDATE``，保证所有重叠事务串行；不相交事务锁不同桶，互不等待。
    """
    if not indices:
        return
    keys = [str(index) for index in indices]
    _insert_ignore(conn, booking_locks, [{'bucket_key': key} for key in keys])
    locked = conn.execute(
        select(booking_locks.c.bucket_key)
        .where(booking_locks.c.bucket_key.in_(keys))
        .order_by(booking_locks.c.bucket_key)
        .with_for_update()).all()
    # 消费结果，确保行锁在各驱动下都已取得。
    _ = [row[0] for row in locked]


# --------------------------------------------------------------------------- #
# 容量
# --------------------------------------------------------------------------- #
def get_headroom(conn):
    row = conn.execute(select(capacity_settings).where(capacity_settings.c.id == 1)).mappings().first()
    return row['headroom'] if row else DEFAULT_HEADROOM


def peak_overlap(conn, start_text, end_text):
    """扫描与目标区间重叠的已确认预订，返回区间内的并发连接峰值（半开口径）。"""
    rows = conn.execute(
        select(connection_bookings.c.start_time, connection_bookings.c.end_time,
               connection_bookings.c.connections)
        .where(connection_bookings.c.status == BookingStatus.CONFIRMED,
               connection_bookings.c.start_time < end_text,
               connection_bookings.c.end_time > start_text)
    ).all()
    events = []
    for start, end, amount in rows:
        events.append((start, amount))
        events.append((end, -amount))
    # 同一时刻先归还（负值）再占用（正值），首尾相接不计为并发。
    events.sort(key=lambda item: (item[0], item[1]))
    current = peak = 0
    for _, delta in events:
        current += delta
        peak = max(peak, current)
    return peak


# --------------------------------------------------------------------------- #
# 凭证
# --------------------------------------------------------------------------- #
def _voucher_payload(conn, row):
    active = conn.execute(
        select(connection_bookings.c.connections)
        .where(connection_bookings.c.voucher_id == row['id'],
               connection_bookings.c.status == BookingStatus.CONFIRMED)
    ).all()
    data = dict(row)
    data['active_bookings'] = len(active)
    data['active_connections'] = sum(item[0] for item in active)
    return data


def register_voucher(form, actor):
    code = form.voucher_code.strip()
    summary = form.summary.strip()
    with engine.begin() as conn:
        existing = conn.execute(select(vouchers).where(vouchers.c.voucher_code == code)).mappings().first()
        if existing is not None:
            raise HTTPException(409, f'凭证号已存在：{code}')
        if form.evidence_id is not None:
            found(conn, evidence, form.evidence_id)
        savepoint = conn.begin_nested()
        try:
            voucher_id = conn.execute(vouchers.insert().values(
                voucher_code=code, evidence_id=form.evidence_id, summary=summary,
                status=VoucherStatus.SIGNED, created_by=actor, created_at=utc_time())
            ).inserted_primary_key[0]
            savepoint.commit()
        except IntegrityError:
            savepoint.rollback()
            raise HTTPException(409, f'凭证号已存在：{code}') from None
        log(conn, actor, 'voucher_sign', voucher_id)
        return _voucher_payload(conn, found(conn, vouchers, voucher_id))


def list_vouchers():
    with engine.connect() as conn:
        rows = conn.execute(select(vouchers).order_by(vouchers.c.id.desc()).limit(200)).mappings()
        return [_voucher_payload(conn, row) for row in rows]


def revoke_voucher(code, actor):
    with engine.begin() as conn:
        row = conn.execute(select(vouchers).where(vouchers.c.voucher_code == code)
                           .with_for_update()).mappings().first()
        if row is None:
            raise HTTPException(404, '找不到该凭证')
        if row['status'] == VoucherStatus.REVOKED:
            raise HTTPException(409, '该凭证已撤回')
        now = utc_time()
        conn.execute(vouchers.update().where(vouchers.c.id == row['id']).values(
            status=VoucherStatus.REVOKED, revoked_by=actor, revoked_at=now))
        released = conn.execute(
            connection_bookings.update()
            .where(connection_bookings.c.voucher_id == row['id'],
                   connection_bookings.c.status == BookingStatus.CONFIRMED)
            .values(status=BookingStatus.RELEASED, reason=RejectReason.VOUCHER_REVOKED,
                    updated_at=now)).rowcount
        log(conn, actor, 'voucher_revoke', row['id'])
        data = _voucher_payload(conn, found(conn, vouchers, row['id']))
        data['released_bookings'] = released
        return data


# --------------------------------------------------------------------------- #
# 预订
# --------------------------------------------------------------------------- #
def _booking_payload(conn, row):
    voucher = conn.execute(select(vouchers.c.voucher_code).where(vouchers.c.id == row['voucher_id'])).first()
    data = dict(row)
    data['voucher_code'] = voucher[0] if voucher else None
    return data


def request_booking(form, actor):
    request_no = form.request_no.strip()
    start = parse_time(form.start_time, '起始时间')
    end = parse_time(form.end_time, '结束时间')
    if start >= end:
        raise HTTPException(422, '结束时间必须晚于起始时间')
    start_text, end_text = stamp(start), stamp(end)
    code = form.voucher_code.strip()

    # 快路径：已处理过的申请号直接回原结果，不进入任何锁（回执丢失重试）。
    with engine.connect() as conn:
        prior = conn.execute(
            select(connection_bookings).where(connection_bookings.c.request_no == request_no)
        ).mappings().first()
        if prior is not None:
            return _booking_payload(conn, prior)

    with engine.begin() as conn:
        _ensure_buckets(conn, list(bucket_indices(start, end)))

        # 锁内复查，防止并发的同号申请各自占位。
        prior = conn.execute(
            select(connection_bookings).where(connection_bookings.c.request_no == request_no)
            .with_for_update()).mappings().first()
        if prior is not None:
            return _booking_payload(conn, prior)

        voucher = conn.execute(
            select(vouchers).where(vouchers.c.voucher_code == code).with_for_update()
        ).mappings().first()
        if voucher is None:
            raise HTTPException(404, '找不到该回放凭证')

        now = utc_time()
        confirmed = voucher['status'] == VoucherStatus.SIGNED
        reason = None
        if not confirmed:
            reason = RejectReason.VOUCHER_REVOKED
        else:
            headroom = get_headroom(conn)
            if form.connections > headroom or peak_overlap(conn, start_text, end_text) + form.connections > headroom:
                reason = RejectReason.CAPACITY
        status = BookingStatus.CONFIRMED if reason is None else BookingStatus.REJECTED
        savepoint = conn.begin_nested()
        try:
            booking_id = conn.execute(connection_bookings.insert().values(
                request_no=request_no, voucher_id=voucher['id'], start_time=start_text,
                end_time=end_text, connections=form.connections, status=status, reason=reason,
                created_by=actor, created_at=now, updated_at=now)).inserted_primary_key[0]
            savepoint.commit()
        except IntegrityError:
            # 同号申请在极窄竞争下同时到达：回滚到保存点后返回已存在结果，保持幂等。
            savepoint.rollback()
            existing = conn.execute(
                select(connection_bookings).where(connection_bookings.c.request_no == request_no)
            ).mappings().first()
            if existing is not None:
                return _booking_payload(conn, existing)
            raise
        log(conn, actor, f'booking_{status.value}', booking_id)
        return _booking_payload(conn, found(conn, connection_bookings, booking_id))


def get_booking(request_no):
    with engine.connect() as conn:
        row = conn.execute(
            select(connection_bookings).where(connection_bookings.c.request_no == request_no)
        ).mappings().first()
        if row is None:
            raise HTTPException(404, '找不到该申请号的预订')
        return _booking_payload(conn, row)


def list_bookings():
    with engine.connect() as conn:
        rows = conn.execute(
            select(connection_bookings).order_by(connection_bookings.c.id.desc()).limit(200)
        ).mappings()
        return [_booking_payload(conn, row) for row in rows]


# --------------------------------------------------------------------------- #
# 值班容量设定
# --------------------------------------------------------------------------- #
def current_capacity():
    with engine.connect() as conn:
        headroom = get_headroom(conn)
        row = conn.execute(select(capacity_settings).where(capacity_settings.c.id == 1)).mappings().first()
        return {
            'headroom': headroom,
            'updated_by': row['updated_by'] if row else None,
            'updated_at': row['updated_at'] if row else None,
        }


def set_capacity(headroom, actor):
    now = utc_time()
    values = {'id': 1, 'headroom': headroom, 'updated_by': actor, 'updated_at': now}
    with engine.begin() as conn:
        dialect = conn.dialect.name
        if dialect == 'mysql':
            statement = mysql_insert(capacity_settings).values(**values).on_duplicate_key_update(
                headroom=headroom, updated_by=actor, updated_at=now)
        elif dialect == 'sqlite':
            conn.execute(capacity_settings.insert().prefix_with('OR REPLACE'), [values])
            statement = None
        else:
            statement = pg_insert(capacity_settings).values(**values).on_conflict_do_update(
                index_elements=['id'],
                set_={'headroom': headroom, 'updated_by': actor, 'updated_at': now})
        if statement is not None:
            conn.execute(statement)
        log(conn, actor, 'capacity_set', 1)
    return current_capacity()
