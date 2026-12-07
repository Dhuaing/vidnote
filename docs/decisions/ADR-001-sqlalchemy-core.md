# ADR-001: 新数据访问层采用 SQLAlchemy Core

## 状态

已接受；当前只完成 workspace schema/repository 的最小纵切。

## 日期

2026-12-07

## 背景

现有 `dva.db.repo.Repo` 使用手写 SQL 和 `sqlite3.Connection`，继续服务本地自部署和迁移读侧。目标托管版使用 PostgreSQL。直接在旧 Repo 中叠加第二套连接/方言，会让事务、参数绑定和租户边界难以审查。

## 决策

- 托管 PostgreSQL repository 使用同步 SQLAlchemy Core，不引入 ORM 对象图；Core 代码只放在 `dva.adapters.db`。
- domain/application 仅依赖 `dva.db.ports`；旧 `sqlite3` Repo 保持独立，不做 Core 重写。迁移工具从旧 Repo 读取、写入 PG Core。
- API/database 保持同步；FastAPI 同步数据库 I/O 使用线程池，不引入 asyncpg。
- 初始切片先建立 users、workspaces、bloggers Core schema 与 workspace owner-scoped 查询。
- `metadata.create_all` 仅供新建开发数据库的纵切验证；生产 schema 变更须使用显式版本化迁移，开始业务数据写入前确定迁移工具并完成基线迁移。

## 考虑过的方案

### 继续手写 SQL 并维护 PostgreSQL 方言

实现初期依赖少，但需要手工维护 PostgreSQL 类型、绑定、upsert 和 schema；随着 job、JSON、租户复合约束增加，方言差异容易渗入业务层。

### SQLAlchemy ORM

可提供关系对象与迁移生态，但当前产品需要显式事务、可审查 SQL 和清晰的租户查询边界；ORM 对象生命周期会扩大本次迁移面。

## 后果

- 增加 SQLAlchemy 运行依赖；锁定依赖清单需同步更新。
- PostgreSQL 的事务/schema 行为仍需通过 repository 契约验证；旧 SQLite 与新 PG adapter 由迁移工具对接，不声称两者是同一实现。
- 新旧 repository 并行仅是迁移阶段；不得从新模块回调旧 Repo 或共享连接。
