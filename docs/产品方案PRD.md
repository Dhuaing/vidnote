# 产品方案 PRD —— 创作者经验知识库

> 版本 v0.2 · 2026-12-07 · 状态：产品方向已确认，托管商业规则待定
> 目标形态：公共网站托管分析、用户数据私有；同一项目开源并支持自部署与 BYOK。
> 当前架构与迁移细节见 [`托管产品架构方案-v0.1.md`](托管产品架构方案-v0.1.md) 和 [`托管技术方案.md`](托管技术方案.md)。

## 1. 产品定位

将一位创作者分散在多条视频中的经验整理成可学习、可导航、可溯源、可增量更新的知识体系。默认学习创作者分享的全部有价值经验，不要求用户预先选择学习主题。内容可来自不同领域；知识类别和目录由语料决定，不把提示词绑定到单个博主或 AI 编程行业。

目标用户是希望系统学习某位经验分享型创作者内容的个人学习者。产品形态包含：

1. **托管网站**：注册用户提交来源并运行托管分析，只能访问自己的任务和结果。
2. **开源自部署版**：用户在自己的设备或服务器运行同一套核心能力，并配置自己的模型 API Key。

## 2. 用户主流程

1. 注册/登录，创建自己的分析。
2. 提交视频文件/创作者来源；托管站首发通过上传导入，主页链接只对经审核的来源接入开放；其他来源由用户自部署连接器处理。
3. 查看采集/导入、转写、知识提取、目录规划、归并与渲染进度和预计额度。
4. 阅读按材料主题组织的知识库：具体流程、问题与解法、决策、团队/产品经验、观点等；用户无需先选择类别。
5. 点击知识条目查看来源视频和匹配到的原文时间点；没有可靠定位时退化为视频级来源。
6. 重新运行时只处理新增/失效内容；用户可以删除任务及其转写、媒体和知识结果。

## 3. 产品原则与验收

- **私有默认**：没有显式分享功能；未授权用户不可读取、搜索、修改或下载他人的任何数据。
- **来源优先**：每条知识点带稳定来源视频标识；时间点只由可校验的原文片段定位，不由模型猜测。
- **来源和解释分开**：创作者明确陈述、个人体感、跨视频归纳分别标示；不补写材料未说明的因果和结果。
- **跨行业**：提取提示词描述通用经验，不硬编码行业目录；动态目录根据语料生成。
- **费用可见可控**：任务前显示估算/额度，限制单用户和全站并发、单任务视频量和月度额度。
- **云端最小留存**：媒体为处理中间产物，设置自动过期；用户删除后可追踪完成清理。

验收层次：

| 层级 | 验收项 | 通过条件 |
|---|---|---|
| 内容质量 | 知识点召回、来源合法、编造率、动态目录合理性 | 以 20 条人工金标准集评估；召回目标 ≥80%，可溯源编造率为 0 |
| 隔离与安全 | 两个用户间读/写/搜/下载互相隔离；Key 不进入 DB/log | 跨用户访问拒绝测试全部通过；Key 扫描无泄漏 |
| 可靠性 | job 重试、worker 崩溃恢复、重复请求幂等、额度账本 | 无重复扣费/重复结果；过期租约可恢复 |
| 成本 | 单任务及单账户的 tokens/金额上限 | 达上限后停止并可解释；不产生无界后台任务 |
| 部署 | 自部署能运行迁移、API、worker 并配置 BYOK | Docker Compose 从空环境启动并完成一条上传分析 |

## 4. 范围

### 托管版 MVP

- 注册、登录、退出和账户删除。
- 个人 workspace；分析任务、队列进度、知识库和结果导出均属该用户。
- **单文件上传/导入是托管首发的默认数据入口**：校验、私有存储、异步处理、进度、知识库、删除全链路必须在 hosted MVP 内完成。
- 主页链接仅在对应平台 connector 审核通过后启用；否则页面清楚提示使用上传或自部署版本，不暗示“粘贴链接即可云端采集”。
- 知识点提取、增量处理、动态目录、来源查看、额度限制、任务取消/删除。
- 运维所需的任务失败、队列积压和费用概览；不做复杂运营后台。

### 自部署 MVP

- Docker Compose：API、worker、PostgreSQL；可选本地媒体目录或 S3 兼容私有存储。
- BYOK：通过环境变量/secret 文件配置支持的模型供应商。
- 保留 CLI 和当前本地 SQLite 路径作为迁移/个人使用模式；不要求升级时破坏旧数据。
- 接入连接器可独立启用；登录态浏览器采集仅在用户自有环境运行。

### 暂缓

团队/组织空间、知识库分享、复杂订阅计费、托管站 BYOK、移动端原生应用、多博主跨库合并、学习进度/闪卡、向量搜索。

## 5. 数据模型（目标）

```sql
users(id, email, password_hash, status, created_at, deleted_at)
sessions(id, user_id, token_hash, expires_at, revoked_at)
workspaces(id, owner_user_id, name, created_at)
analysis_jobs(id, workspace_id, created_by, source_type, status, stage,
             progress, quota_reserved, attempts, lease_until, error_code, timestamps)
bloggers(id, workspace_id, source_key, display_name, metadata, ...)
videos(id, workspace_id, blogger_id, source_key, source_label, metadata, ...)
transcripts(id, workspace_id, video_id, source, text, segments, ...)
ocr_frames(id, workspace_id, video_id, frames, ...)
knowledge_points(id, workspace_id, video_id, category, content, quote,
                 source_t, difficulty, chapter, status, merged_into, model, timestamps)
knowledge_point_sources(workspace_id, point_id, video_id, source_label, source_t, quote)
usage_ledger(id, workspace_id, job_id, request_key, usage_kind, provider, model,
             input_tokens, cached_tokens, output_tokens, amount, state, created_at)
media_objects(id, workspace_id, job_id, object_key, media_type, size_bytes, expires_at, deleted_at)
```

约束：业务实体带 `workspace_id`；视频、转写、OCR、知识点、来源关联、usage 和 media 外键携带 workspace 复合键，阻止跨租户引用；job 创建者必须匹配 workspace owner。用户邮箱以 `lower(email)` 唯一索引避免大小写重复。所有用户查询仍由服务端认证身份限定 workspace。模型密钥不属于上述业务表；托管 Key 注入 Secret Manager，自部署 Key 注入本地进程 secret。

**去重与隔离**：仅审核通过的公开 connector 可全局复用确定性转写/OCR；不存提交者/任务/博主身份，不向用户暴露缓存命中，公开缓存最多保留 30 天。用户删除会立即清除 workspace 关联与专属结果，共享公共派生 cache 按 TTL 过期。LLM 提取、归并、目录和结果按 workspace 隔离。私有上传文件、hash、转写和 OCR 永不跨 workspace 去重或共享。进度不公开阶段耗时，成功结果按媒体分钟设置发布下限以降低缓存时序侧信道。

## 6. 账号、额度与隐私

- 认证首版使用服务端 session cookie（HttpOnly、Secure、SameSite=Strict）和 Argon2id 密码哈希；状态变更校验 Origin/CSRF；邮箱验证/恢复纳入托管站发布门禁。
- 首版托管站使用平台模型 Key；每用户有明确额度和并发限制。BYOK 先用于自部署版，托管 BYOK 延后。
- 建任务时预留额度，按 provider 返回 token usage 记账，成功结算，失败按规则释放或记录部分用量。
- 账号/任务删除触发数据库、对象存储、缓存和关联任务的清理；日志保留周期与业务数据分离。
- 不公开用户分析历史、转写、知识点或原始文件；不将用户间内容用于共享检索或训练。

## 7. 来源与合规边界

来源连接器必须独立并经过逐来源审核。托管站优先使用官方/授权接口；若特定平台无法确认允许服务端访问、处理和保留，则禁止该平台云端自动采集，改用上传/授权导入，并保留本机自部署连接器的选择。禁止破解签名、绕过访问控制或强化对抗风控。

云端媒体只在处理需要的时间内存于私有临时区，设置 TTL、访问隔离和删除流程。转写文本发送给模型服务前向用户说明所用供应商和数据范围。

上传校验继承 F4：仅接受 mp4/mov；扩展名、MIME、文件签名三重校验；默认 ≤200MB 流式限制；服务端 UUID 重命名；写入私有隔离存储，不使用用户文件名构造路径。上传轨关闭浏览器登录态采集依赖。

## 8. 交付阶段

1. **方案基线**：本 PRD、托管技术方案、威胁模型与实施任务板一致；选定首个允许云接入的数据源和保留期。
2. **领域/存储解耦**：隔离现有知识处理核心与 SQLite、本地文件、CLI 和浏览器采集实现。
3. **自部署公开 beta**：Postgres、API、worker、BYOK、可恢复队列、单文件上传闭环；README 可从空环境部署。
4. **邀请制托管 beta**：复用同一代码部署；上传是首发数据入口，包含账号、workspace 授权、平台 Key 配额、媒体 TTL、删除/审计。通过租户隔离门禁后再开放邀请。
5. **来源与扩容**：依据合规和真实负载增加连接器；按观测再决定队列/存储扩展。

## 9. 开放决策（不阻止架构拆分）

- 邀请制 hosted beta 已确定；初始免费额度和单任务上限在 Phase A 定稿。
- 转写、知识库、媒体、审计日志的具体保留天数。
- 首发托管连接器和该平台授权/条款审查结论。
- 云端 ASR 选型和算力/排队目标：Phase A 用基准测试比较 faster-whisper CPU 与云 ASR API，再冻结 worker 规格及成本模型。
- 部署域名、邮件服务和对象存储供应商；技术接口保持可替换。
