# 开源与前端 UI 方案（v1.0 征求意见稿）

> **历史方案提示（2026-12-07）**：本文提出的是本地单用户 UI 与开源整理方案，不覆盖公共托管、多用户隔离或 BYOK 自部署目标。当前目标架构以 [`托管技术方案.md`](托管技术方案.md) 和 [`托管产品实施任务板.md`](托管产品实施任务板.md) 为准。

> 2026-10-29 · 基于代码现状盘点（T0–T8 完成，87/87 测试，24 commit）。
> 定位：动手前的共识文档——先定形态与边界，再排任务。

---

## 一、现状盘点：缝在哪、缺什么

### 1.1 已经预留的接口（library-first 红利）

| 缝 | 位置 | UI 怎么用 |
|---|---|---|
| 命令=库函数 | CLI 是薄壳：`run_extract` / `run_summarize` / `build_manual` / `discover` | HTTP 路由直接转发，零业务逻辑重复 |
| console 注入点 | 所有长任务接受 `console` 参数 | 传"写队列的假 console"→ 进度行进事件流 |
| 进度存储 | `task_state` 表 + `status_stats()` | UI 轮询此表拿实时进度（WAL 允许边跑边读，已实测） |
| 图表数据 | `status_stats()` / `usage_summary()`（原 stats_for_report 随报告移除） | 纯 dict，直接 JSON 化 |
| 防呆 | `.dva.lock` 单实例锁 + 全链路幂等 | UI 重复触发安全，续跑无损 |

### 1.2 缺的（本方案要补的）

1. **HTTP API 层**——不存在，需新建 `api.py`；
2. **长任务后台化**——CLI 同步阻塞，UI 需要 job 模型；
3. **开源收尾**——LICENSE、脱敏、合规声明。

### 1.3 部署现实（决定 UI 形态的硬约束）

浏览器自动化需要**本机 Chrome + 扫码登录态**（`data/browser_profile`）。
→ UI 只能是 **self-hosted 本地应用**（localhost 服务 + 浏览器界面），
不做云端多租户（登录态不可共享、风控不可控）。

---

## 二、开源方案

### 2.1 LICENSE

**Apache-2.0**（推荐）：宽松 + 有专利条款；爬虫类工具通常配"免责 + 合规"声明而非 GPL。
（若想阻止闭源二开选 GPL-3.0，但会显著减少使用面。）

### 2.2 脱敏清单（开源前必须过一遍）

| 位置 | 内容 | 处理 |
|---|---|---|
| `docs/工作流与任务编排.md` | 真实博主A/B sec_uid、昵称 | 替换 `<sec_uid-A>` 占位；实测数据保留（工程日志有价值） |
| `docs/方案设计.md` | 1 处真实 sec_uid | 同上 |
| `docs/预测结果.md` | 真昵称、真实互动数字 | 匿名为"博主A（技术类）" |
| `tests/` | fixture 里的 sec_uid | 已核为合成数据，不动 |
| git 历史 | 早期 commit 可能含真实 sec_uid | 可接受（sec_uid 是公开标识符非凭据）；洁癖方案=squash 后重开库，**不建议**（丢工程档案） |

已验证安全：DeepSeek key 从未入 git（`git grep 5d093c5` 无命中）；`data/` 全程 gitignore。

### 2.3 合规声明（README 增强）

- 仅限个人学习研究；禁止商用、禁止二次分发采集内容；
- 频控默认值即"人手速级"，**移除/压低频控的 fork 后果自负**；
- 不绕过任何签名/加密（设计上只拦截页面自身请求）——这点是项目与纯逆向爬虫的边界，README 显著位置声明；
- 平台服务条款遵守责任归用户。

### 2.4 发布物

```
dva/                    # 现有 src/dva
docs/                   # 设计文档 + 本文件
tests/                  # 87 测试（不触网不触浏览器）
README.md / LICENSE / CHANGELOG.md / pyproject.toml（补 [ui] extras）
```

版本 v0.1.0 起；GitHub Actions 跑 pytest（ubuntu+windows 矩阵）。

---

## 三、前端 UI 方案

### 3.1 形态：两档

| | MVP（建议先做） | 完整版 |
|---|---|---|
| 后端 | FastAPI + 内存 job 表 | 同左 |
| 进度 | 轮询 `GET status`（2s） | SSE（console 注入 → 队列 → 流） |
| 前端 | 单页静态 HTML + htmx（无构建链） | Vite+React+ECharts（主题分布/节奏图） |
| 量级 | ~1 天 | ~3–4 天 |

MVP 先行的理由：接口层（api.py）两档完全一致；前端壳可无痛替换。

### 3.2 接口清单（api.py，全部薄转发）

```
POST /api/bloggers            {target}            → discover（job）
POST /api/extract             {sec_uid, steps, parallel} → job
POST /api/summarize           {sec_uid, video_limit}     → job
POST /api/learn               {sec_uid}                  → job   （原 /api/report 已移除）
GET  /api/jobs/{job_id}                           → {status, done, lines[]}
GET  /api/bloggers                                 → 列表（含进度摘要）
GET  /api/bloggers/{sec_uid}/status                → status_stats
GET  /api/bloggers/{sec_uid}/videos                → 列表+摘要状态（分页）
GET  /api/bloggers/{sec_uid}/learn                 → 最新手册 md   （原 report 已移除）
GET  /api/usage                                    → token/成本
```

约束：所有 POST 幂等（库层保证）；同一时刻只允许一个浏览器类 job
（`.dva.lock` 已兜底，API 层只需友好报 409）。

### 3.3 Job 模型（刻意不上任务队列）

```python
JOBS: dict[str, Job] = {}   # job_id → {thread, console_buffer, status}
```

- 长任务在 daemon 线程跑库函数；console 换成 ring buffer 版假 console 收进度行；
- 进程重启丢 job 状态**无所谓**：task_state 在 SQLite，UI 重开即见真实进度，任务幂等续跑；
- SQLite 写并发：API 读 + 任务写靠 WAL + busy_timeout（已就位）；
- 单用户本地场景，不上 celery/redis——复杂度不成比例。

### 3.4 页面结构（MVP）

```
[博主输入框 + 一条龙按钮]
[进度卡：采集 370 | 字幕 0 | ASR 370 | OCR 8 | 摘要 6]          ← 轮询 status
[视频表：标题 | 主题 | 一句话 | 赞 | 摘要状态]                    ← videos
[手册 Tab：learn 手册渲染]  [成本 Tab：dva usage]
```

### 3.5 任务拆解

| 任务 | 内容 | 依赖 |
|---|---|---|
| T9.1 | `api.py` + job 模型 + console ring buffer + mock 测试（不触浏览器，可现在做） | 无 |
| T9.2 | MVP 前端（静态页 + 轮询） | T9.1 |
| T9.3 | SSE 进度流（console→queue→EventSource） | T9.1，实跑验证需浏览器窗口期 |
| T9.4 | 开源收尾：LICENSE/脱敏/CI/CHANGELOG → 发 v0.1.0 | 可与 T9.1 并行 |

T9.1/T9.2/T9.4 均不依赖浏览器；T9.3 与博主B 实测（Gate G5）同批做。

---

## 四、风险与边界

1. **UI 不做并发触发浏览器 job**——profile 独占是物理约束，API 层 409 拒绝而非排队；
2. **token 记账价格**是估算口径（无缓存保守价），报告页标注"估算"；
3. **开源后的滥用**：频控参数在 config 可改——合规声明 + 不提供"解除频控"文档，尽到合理注意义务；
4. **登录态安全**：`data/browser_profile` 含登录 cookie，文档明确警告勿分享该目录。
