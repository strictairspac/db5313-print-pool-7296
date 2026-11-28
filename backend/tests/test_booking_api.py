"""API 层测试：TestClient + 鉴权依赖覆盖，后端仍走 SQLite。

运行：
    AUTH_KEY=test-key python -I -m pytest tests/test_booking_api.py -q
"""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from src.main import app
from src.models.tables import schema
from src.services import booking, workflow
from src.services.security import current_user, operator, reviewer

UTC = timezone.utc


def iso(minute):
    return (datetime(2026, 11, 28, 9, 0, 0, tzinfo=UTC) + timedelta(minutes=minute)).isoformat()


@pytest.fixture()
def client():
    import os
    path = '/tmp/booking_api_test.sqlite'
    if os.path.exists(path):
        os.remove(path)
    engine = create_engine(f'sqlite:///{path}', future=True)
    schema.create_all(engine)
    booking.engine = engine
    workflow.engine = engine

    def user(role, name):
        return {'sub': name, 'role': role, 'exp': 9_999_999_999}

    app.dependency_overrides[current_user] = lambda: user('operator', 'operator')
    app.dependency_overrides[operator] = lambda: 'operator'
    app.dependency_overrides[reviewer] = lambda: 'reviewer'
    # 不使用 with 触发 lifespan（lifespan 会连原始 Postgres 引擎）。
    test_client = TestClient(app)
    yield test_client
    app.dependency_overrides.clear()
    engine.dispose()
    if os.path.exists(path):
        os.remove(path)


def voucher(client, code='RV-API-1'):
    resp = client.post('/vouchers', json={'voucher_code': code, 'summary': '接口测试凭证'})
    assert resp.status_code == 201, resp.text
    return resp.json()


def test_voucher_lifecycle(client):
    created = voucher(client)
    assert created['status'] == 'signed'
    assert created['active_bookings'] == 0
    # 重复凭证号冲突。
    dup = client.post('/vouchers', json={'voucher_code': 'RV-API-1', 'summary': 'x'})
    assert dup.status_code == 409
    listed = client.get('/vouchers').json()
    assert any(row['voucher_code'] == 'RV-API-1' for row in listed)


def test_booking_flow_and_idempotent_retry(client):
    voucher(client)
    payload = {'request_no': 'API-1', 'voucher_code': 'RV-API-1',
               'start_time': iso(0), 'end_time': iso(10), 'connections': 3}
    first = client.post('/bookings', json=payload)
    assert first.status_code == 201
    assert first.json()['status'] == 'confirmed'
    # 回执丢失后按原申请号重试：返回同一记录，不重复占位。
    retry = client.post('/bookings', json=payload)
    assert retry.status_code == 201
    assert retry.json()['id'] == first.json()['id']
    assert len(client.get('/bookings').json()) == 1
    result = client.get('/bookings/API-1')
    assert result.status_code == 200
    assert result.json()['request_no'] == 'API-1'
    assert client.get('/bookings/NO-SUCH').status_code == 404


def test_capacity_enforced_then_revoke_releases(client):
    voucher(client)
    client.put('/capacity', json={'headroom': 5})
    assert client.get('/capacity').json()['headroom'] == 5
    client.post('/bookings', json={'request_no': 'K1', 'voucher_code': 'RV-API-1',
                                   'start_time': iso(0), 'end_time': iso(10), 'connections': 4})
    blocked = client.post('/bookings', json={'request_no': 'K2', 'voucher_code': 'RV-API-1',
                                             'start_time': iso(0), 'end_time': iso(10), 'connections': 2})
    assert blocked.json()['status'] == 'rejected'
    assert blocked.json()['reason'] == 'capacity_exceeded'
    # 不相交时段不受影响。
    free = client.post('/bookings', json={'request_no': 'K3', 'voucher_code': 'RV-API-1',
                                          'start_time': iso(20), 'end_time': iso(30), 'connections': 5})
    assert free.json()['status'] == 'confirmed'
    # 撤回释放该凭证全部已确认预订。
    revoked = client.post('/vouchers/RV-API-1/revoke')
    assert revoked.status_code == 200
    assert revoked.json()['released_bookings'] == 2
    again = client.post('/vouchers/RV-API-1/revoke')
    assert again.status_code == 409
    new_request = client.post('/bookings', json={'request_no': 'K4', 'voucher_code': 'RV-API-1',
                                                 'start_time': iso(0), 'end_time': iso(10), 'connections': 1})
    assert new_request.json()['status'] == 'rejected'
    assert new_request.json()['reason'] == 'voucher_revoked'


def test_validation_errors(client):
    voucher(client)
    bad_window = client.post('/bookings', json={
        'request_no': 'BAD', 'voucher_code': 'RV-API-1',
        'start_time': iso(10), 'end_time': iso(10), 'connections': 1})
    assert bad_window.status_code == 422
    bad_connection = client.post('/bookings', json={
        'request_no': 'BAD2', 'voucher_code': 'RV-API-1',
        'start_time': iso(0), 'end_time': iso(10), 'connections': 0})
    assert bad_connection.status_code == 422
    unknown = client.post('/bookings', json={
        'request_no': 'BAD3', 'voucher_code': 'GHOST',
        'start_time': iso(0), 'end_time': iso(10), 'connections': 1})
    assert unknown.status_code == 404


def test_role_guards_enforced(client):
    # 覆盖成无权限的观察员，撤回与容量调整都应被拒。
    app.dependency_overrides[reviewer] = lambda: (_ for _ in ()).throw(
        __import__('fastapi').HTTPException(403, '需要复核员权限'))
    denied_revoke = client.post('/vouchers/RV-API-1/revoke')
    denied_capacity = client.put('/capacity', json={'headroom': 1})
    assert denied_revoke.status_code == 403
    assert denied_capacity.status_code == 403
