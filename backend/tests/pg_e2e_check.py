"""真实 PostgreSQL 上的端到端 HTTP 验证（含建表、seed、JWT、角色鉴权）。

前置：监听 /tmp:17999 的隔离库。
运行：
    python3 -I tests/pg_e2e_check.py
"""
import os
import sys

BACKEND_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BACKEND_ROOT)

os.environ.update({
    'AUTH_KEY': 'test-key',
    'DB_DRIVER': 'postgresql+psycopg',
    'DB_HOST': '/tmp',
    'DB_USER': 'app',
    'DB_NAME': 'workflow',
    'DB_PASSWORD': 'trust',
    'SEED_DEMO': 'true',
    'REDIS_URL': 'redis://127.0.0.1:6390/0',  # 不存在也无妨：预订接口不触碰 Redis
})

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from src.main import app  # noqa: E402
from src.config.settings import engine  # noqa: E402
from src.models.tables import schema  # noqa: E402

PASSWORD = 'Demo-Walkthrough-2026'


def iso(hour, minute=0):
    return f'2026-12-03T{hour:02d}:{minute:02d}:00+08:00'


def main():
    schema.drop_all(engine)
    with TestClient(app) as client:  # 触发 lifespan：create_all + seed
        def login(role):
            resp = client.post('/login', json={'username': role, 'password': PASSWORD})
            assert resp.status_code == 200, resp.text
            return {'Authorization': f"Bearer {resp.json()['token']}"}

        operator = login('operator')
        reviewer = login('reviewer')
        viewer = login('viewer')

        # seed 已写入演示凭证与默认余量。
        cap = client.get('/capacity', headers=operator)
        assert cap.status_code == 200 and cap.json()['headroom'] == 10, cap.text
        vouchers = client.get('/vouchers', headers=operator).json()
        assert any(v['voucher_code'] == 'RV-DEMO-0001' and v['status'] == 'signed' for v in vouchers)

        # 登记新凭证；重复号冲突。
        r = client.post('/vouchers', headers=operator,
                        json={'voucher_code': 'RV-E2E-1', 'summary': '端到端凭证'})
        assert r.status_code == 201, r.text
        dup = client.post('/vouchers', headers=operator,
                          json={'voucher_code': 'RV-E2E-1', 'summary': 'x'})
        assert dup.status_code == 409

        base = {'voucher_code': 'RV-E2E-1', 'start_time': iso(9), 'end_time': iso(10), 'connections': 6}
        first = client.post('/bookings', headers=operator, json={'request_no': 'E2E-1', **base})
        assert first.status_code == 201 and first.json()['status'] == 'confirmed', first.text

        # 回执丢失重试：同号返回同一记录，不重复占位。
        retry = client.post('/bookings', headers=operator, json={'request_no': 'E2E-1', **base})
        assert retry.json()['id'] == first.json()['id']
        assert len(client.get('/bookings', headers=operator).json()) >= 1

        # 余量 10、已占 6，再订 5 重叠 -> 拒绝；不相交时段可订满。
        blocked = client.post('/bookings', headers=operator,
                              json={'request_no': 'E2E-2', **base, 'connections': 5})
        assert blocked.json()['status'] == 'rejected'
        assert blocked.json()['reason'] == 'capacity_exceeded'
        free = client.post('/bookings', headers=operator, json={
            'request_no': 'E2E-3', 'voucher_code': 'RV-E2E-1',
            'start_time': iso(11), 'end_time': iso(12), 'connections': 10})
        assert free.json()['status'] == 'confirmed'

        # 值班接口按申请号查结果及原因。
        lookup = client.get('/bookings/E2E-2', headers=operator)
        assert lookup.status_code == 200 and lookup.json()['reason'] == 'capacity_exceeded'
        assert client.get('/bookings/NOPE', headers=operator).status_code == 404

        # 角色鉴权：观察员不能登记凭证或提交预订。
        assert client.post('/bookings', headers=viewer, json={
            'request_no': 'X', 'voucher_code': 'RV-E2E-1',
            'start_time': iso(9), 'end_time': iso(10), 'connections': 1}).status_code == 403
        assert client.post('/vouchers', headers=viewer,
                           json={'voucher_code': 'Z', 'summary': 'z'}).status_code == 403

        # 复核员调容量与撤回；经办员无权调整容量。
        assert client.put('/capacity', headers=operator, json={'headroom': 20}).status_code == 403
        new_cap = client.put('/capacity', headers=reviewer, json={'headroom': 20})
        assert new_cap.status_code == 200 and new_cap.json()['headroom'] == 20

        revoked = client.post('/vouchers/RV-E2E-1/revoke', headers=reviewer)
        assert revoked.status_code == 200
        assert revoked.json()['released_bookings'] == 2  # E2E-1 与 E2E-3 两条确认预订
        # 撤回后该凭证新申请直接拒绝且不占位。
        after = client.post('/bookings', headers=operator, json={
            'request_no': 'E2E-4', 'voucher_code': 'RV-E2E-1',
            'start_time': iso(9), 'end_time': iso(10), 'connections': 1})
        assert after.json()['status'] == 'rejected'
        assert after.json()['reason'] == 'voucher_revoked'
        # 重复撤回冲突。
        assert client.post('/vouchers/RV-E2E-1/revoke', headers=reviewer).status_code == 409

        # 库里确认态预订已全部释放。
        with engine.connect() as conn:
            active = conn.execute(text(
                "SELECT count(*) FROM connection_bookings WHERE status='confirmed' "
                "AND voucher_id=(SELECT id FROM replay_vouchers WHERE voucher_code='RV-E2E-1')"
            )).scalar_one()
        assert active == 0

    print('真实 PostgreSQL 端到端 HTTP 验证全部通过。')


if __name__ == '__main__':
    main()
