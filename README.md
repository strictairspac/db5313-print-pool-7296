# 纸亭便民·印务库会话排队

按优先级和租户上限进行离散事件调度，统计超时和连接占用。面向演示数据和本地复现，场景、操作剧本和业务边界见 [BUSINESS.md](BUSINESS.md)。

## 业务模块

- 窗口负载
- 会话池配额
- 离散回放
- 逾时清单
- 连接预订

## 连接预订（凭回放凭证）

印务库可凭已签署的回放凭证预订额外连接，规则与接口如下。

- 经办员登记已签凭证并提交预订（起止时间 + 连接数），复核员可撤回凭证、设定值班扩容余量。
- 任意时刻全部「已确认」预订的连接总数不得超过值班扩容余量；时间按半开区间 `[start, end)` 判定，首尾相接不计为并发。
- 并发的重叠申请在数据库行锁内串行化（时间桶锁），时段不相交的申请落在不同桶上互不等待。
- 申请按申请号幂等：回执丢失后用原申请号重试，返回同一结果且不重复占位；被拒或已释放的申请不会重新占位。
- 撤回凭证在同一事务内把该凭证名下所有已确认预订置为「已释放」；撤回后该凭证的新申请直接拒绝。
- 值班接口 `GET /api/bookings/{request_no}` 按申请号查询预订结果与原因（`capacity_exceeded` / `voucher_revoked`）。

| 方法 | 路径 | 权限 | 说明 |
|---|---|---|---|
| GET/POST | `/api/vouchers` | 查看 / 经办员登记 | 回放凭证列表、登记已签凭证 |
| POST | `/api/vouchers/{code}/revoke` | 复核员 | 撤回凭证并释放其全部预订 |
| GET/POST | `/api/bookings` | 查看 / 经办员申请 | 预订列表、提交（按申请号幂等） |
| GET | `/api/bookings/{request_no}` | 登录用户 | 按申请号查预订结果及原因 |
| GET/PUT | `/api/capacity` | 查看 / 复核员设定 | 值班扩容余量 |

时间字段为带时区偏移的 ISO 8601 文本（如 `2026-12-03T09:00:00+08:00`）。新增表为纯增量，应用启动时 `schema.create_all` 自动补建，无需手动迁移。

## 本地运行

```sh
cp -n .env.example .env
docker compose up -d --build --wait
```

- 工作台 `http://127.0.0.1:18302`
- FastAPI 文档 `http://127.0.0.1:19302/docs`
- PostgreSQL 16 端口 `127.0.0.1:17802`，账号 `app`，演示库 `workflow`
- `docker compose exec -T backend python -m scripts.seed_demo` 手动重跑演示数据
- `docker compose logs -f backend worker` 查看运行情况
- `docker compose down` 停容器并保留演示卷

### 演示账号

统一密码 `Demo-Walkthrough-2026`。

| 账号 | 角色 | 能执行的操作 |
|---|---|---|
| `operator` | 经办员 | 读取档案、创建实验输入、提交执行、导出结果 |
| `reviewer` | 复核员 | 读取、导出和签署结果 |
| `viewer` | 观察员 | 读取、导出已有结果 |

`SEED_DEMO=true` 启动时生成账号与一个业务样例。工作台新建档案会预填样例。可编辑表单中的数值、文本和结构化 JSON 后提交。业务说明中的原始文件是上游示例，演示数据通过表单录入。角色枚举位于后端 `src/constants/workflow.py` 与前端 `src/constants/workflow.js`。执行状态枚举也位于这两个文件，使用于队列、列表和执行详情。证据校验码是报告 JSON 按 UTF-8、键排序且省略多余空格序列化后的 SHA-256。

## 工程结构

| 服务 | 实现 |
|---|---|
| frontend | Nginx 与原生 HTML、CSS、JavaScript |
| backend | Python 3.11、FastAPI、SQLAlchemy |
| worker | Python 持久队列执行与 Redis 唤醒信号 |
| db | PostgreSQL 16，持久卷保存档案、执行、证据及审计 |
| redis | Redis 7，追加日志卷保存队列唤醒信号 |

编辑 `backend/src/services/domain.py` 可修改试算方法与业务表单说明。API 路由、数据定义和页面位于 `backend/src/routes/`、`backend/src/models/` 与 `frontend/src/pages/`。开发时更新源文件后重新构建对应服务。

`.env.example` 提供 `FRONTEND_PORT`、`BACKEND_PORT`、`DB_PORT`、`DB_PASSWORD`、`AUTH_KEY` 、`SEED_DEMO` 与 `NETWORK_SUBNET`。修改 `NETWORK_SUBNET` 可避开本机现有容器网段。所有发布的端口绑定本机回环地址。接入独立部署前需配置自己的凭据并按业务范围做独立验收。

[MIT License](LICENSE)
