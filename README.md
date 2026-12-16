# VidNote · 视频经验知识库

> **在线交互体验（免安装、无需 Key）**：[https://dhuaing.github.io/vidnote/](https://dhuaing.github.io/vidnote/)

把经验类视频转化为**可核验、可检索、可导出的结构化知识手册**。

VidNote 提供三种渐进式使用形态，共享同一套提取与知识提炼内核：

1. **自部署 Web 版（推荐，Docker Compose + BYOK）**：支持**本地上传 MP4 / MOV** 或**直接粘贴抖音、B 站、YouTube 等平台链接 / 主页合集**（`yt-dlp` 多平台解析，自部署主页采集默认不设上限），后台独立 Worker 自动完成抓取、语音转写（本机 CPU Whisper 或可选云端 Paraformer）、关键帧 OCR 与大模型结构化归纳，每一条结论均附原始引句与时间戳，可随时对照核验或导出 Markdown。
2. **零成本在线交互体验站（GitHub Pages / Cloudflare Pages）**：纯前端静态体验包，开箱体验工作台、书房精读一体化视图、按需滑出原文溯源、`Ctrl+K` 全局检索、5 套纯 CSS 配色与一键模拟上传，无需服务器或 API Key。
3. **邀请制托管多用户版（Hosted Beta）**：在自部署基础上叠加 `compose.hosted.yaml`，提供邀请注册、多租户工作区隔离、每用户月/日媒体额度、全站月度预算熔断、运维监控 `/api/ops/status` 与零停机密钥轮换；同时完整保留原有本地 **CLI / SQLite 模式**。

> 合规提示：仅限个人学习研究与自有素材整理；请勿二次分发第三方采集内容，遵守目标平台服务条款。

---

## 在线体验（GitHub Pages 一键发布）

本仓库已内置纯前端静态体验构建脚本与自动部署工作流 [`.github/workflows/pages-demo.yml`](.github/workflows/pages-demo.yml)：

- **本地预览静态体验站**：
  ```bash
  npm --prefix frontend ci
  npm --prefix frontend run build:demo
  npm --prefix frontend run preview:demo
  ```
- **发布到 GitHub Pages（¥0/月，免备案、自带 HTTPS）**：
  1. 在 GitHub 仓库进入 **Settings → Pages → Build and deployment → Source**，选择 **GitHub Actions**；
  2. 推送到 `main` 分支（或在 **Actions → Deploy Interactive Demo** 手动点击 **Run workflow**）；
  3. 约 1 分钟后即可获得公网体验链接：`https://<你的用户名>.github.io/<仓库名>/`（把该链接贴到本仓库 About 与 README 顶部即可）。
  - 也可直接将 `frontend/dist-demo` 托管到 Cloudflare Pages（构建目录 `frontend`，命令 `npm run build:demo`，输出目录 `dist-demo`）。

---

## 快速开始：Docker Compose 自部署（BYOK，3 步启动）

适合希望在自己电脑或服务器上**私有分析真实视频**的场景：
- `web` 容器仅绑定本机回环 `127.0.0.1`，不持有任何模型 API Key；
- 只有 `worker` 读取你的模型 Key（支持 DeepSeek、DashScope / 通义千问等任意 OpenAI 兼容接口），Key 不进数据库、镜像、日志或前端；
- 原始上传视频保存在私有隔离卷并按 TTL 自动清理，不对外暴露。

### 方式一：使用 `.env`（最简）

```bash
# Linux / macOS
cp .env.example .env
# 编辑 .env，设置随机 POSTGRES_PASSWORD 与自己的 VIDNOTE_LLM_KEY（及 VIDNOTE_LLM_BASE_URL / VIDNOTE_LLM_MODEL）
docker compose up -d --build
```

```powershell
# Windows PowerShell
Copy-Item .env.example .env
# 编辑 .env，设置随机 POSTGRES_PASSWORD 与自己的 VIDNOTE_LLM_KEY
docker compose up -d --build
```

### 方式二：使用文件级 Docker Secrets（生产推荐，环境变量不出现密钥）

```bash
mkdir -p secrets && chmod 700 secrets
# 分别写入随机数据库密码和模型 API Key（chmod 600）
# secrets/postgres_password.txt
# secrets/vidnote_llm_key.txt
docker compose -f compose.yaml -f compose.secrets.yaml up -d --build
```

启动后访问 **http://127.0.0.1:8001**（默认端口可通过 `VIDNOTE_WEB_PORT` 修改；也可在任意本地实例后拼 `?demo=1#/overview` 进入交互演示模式）。

- **多平台视频链接与主页采集**：支持直接粘贴单条视频链接（含抖音分享口令自动提取 URL）或选择「主页 / 合集批量」采集（基于 `yt-dlp` 与严格公网 SSRF 校验）。自部署模式默认不设单次采集上限；Hosted 公网模式默认限制单次 ≤ 10 条（`VIDNOTE_HOSTED_COLLECTION_MAX_VIDEOS`）并受并发与配额约束。遇抖音等平台的登录风控视频时，自部署可在**设置页**直接上传/更新浏览器导出的 Netscape `cookies.txt`（仅存容器私有数据卷 `0600`，无需重启，Hosted 模式自动禁用），也可挂载只读 `VIDNOTE_YTDLP_COOKIES_FILE` 或改用本地文件上传。
- **语音转写（ASR）**：默认在容器内跑**本机 CPU faster-whisper**（边际成本 ¥0、音频不出站）；如需降噪标点或卸载 CPU，可切 `VIDNOTE_ASR_PROVIDER=cloud` 启用 DashScope Paraformer 实时识别，详见 [托管 ASR 生产配置](docs/托管ASR生产配置.md)。
- 详细接口契约、资源限额与旧 SQLite 只读迁移到 PostgreSQL（`vidnote migrate-pg`）见 [自部署上传预览](docs/自部署上传预览.md) 与 [G2 自部署 beta 验收](docs/G2自部署beta验收.md)。

---

## 邀请制公网托管模式（Hosted Beta）

如需部署面向小范围受邀用户的公网 HTTPS 多用户站点，在 `compose.yaml + compose.secrets.yaml` 之上叠加 `compose.hosted.yaml`（前置 TLS 反向代理如 Caddy / Nginx）：

```bash
# 准备 secrets/{postgres_password,vidnote_llm_key,vidnote_secret_key,vidnote_ops_token}.txt
VIDNOTE_ORIGIN=https://vidnote.example.com \
  docker compose -f compose.yaml -f compose.secrets.yaml -f compose.hosted.yaml up -d

# 签发邀请码（可指定单码可用人数）
docker compose -f compose.yaml -f compose.secrets.yaml -f compose.hosted.yaml exec web \
  python -m vidnote.web --create-invite "首批内测" --invite-uses 5
```

完整部署清单、备份与恢复 SOP、删除 SLA、零停机双查密钥轮换、预算熔断与运维命令见 [G4 邀请制发布验收与运维手册](docs/G4邀请制发布验收与运维手册.md)。

---

## 系统架构

```text
Browser SPA (React 19 + TypeScript, 严格 CSP 无外链/内联样式)
    │  HttpOnly/SameSite=Strict Cookie + CSRF + Origin/Host 校验
    ▼
vidnote.web (FastAPI, 非特权 uid 10001, 不持有模型 Key)
    │  流式校验 MP4/MOV + 配额预留 + 私有隔离落盘
    ▼
PostgreSQL 17 (Alembic 版本化迁移, 租户复合外键, SKIP LOCKED 队列)
    ▲
    │  租约认领 / 心跳续租 / 崩溃自动接管
vidnote.worker (独立进程, 媒体解析在受限子进程内运行)
    ├─ Extract: FFmpeg 抽音/抽帧 → 本机 Whisper 或云端 Paraformer ASR + RapidOCR
    └─ Knowledge: OpenAI 兼容 LLM 结构化提炼 + 原文时间戳溯源 + 不可变用量账本
```

---

## 本地 CLI / SQLite 模式（兼容保留）

除 Web 上传版外，原本地 CLI 流水线继续保留并独立维护，适合本机命令行使用：

```powershell
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
.venv\Scripts\playwright install chrome   # 或复用本机 Chrome
.venv\Scripts\vidnote.exe doctor              # 检查 ffmpeg / Chrome / LLM 配置
```

```powershell
vidnote login                                        # 首次扫码登录（会话保存在 data/browser_profile）
vidnote discover "https://www.douyin.com/user/..."   # 采集公开视频列表（人手速频控，不逆向签名）
vidnote extract "<sec_uid>" --steps "captions,asr,ocr"
$env:VIDNOTE_LLM_KEY = "sk-..."
vidnote summarize "<sec_uid>"
vidnote learn "<sec_uid>"                            # 合成学习手册 Markdown（带来源标注）
```

> 本地 CLI 仅拦截浏览器自身 API 请求，不逆向、不破解任何加密算法；详细配置（`data/config.toml`、频控参数、增量续跑与 SQLite 数据布局）见 [实现文档](docs/实现文档.md) 与 [工作流与任务编排](docs/工作流与任务编排.md)。

---

## 开发与测试

```bash
# 后端离线测试（零网络、零 API Key）
pytest -q

# 后端真机 PostgreSQL 契约测试（需本地 Postgres 17）
VIDNOTE_TEST_PG_URL="postgresql+psycopg://vidnote:vidnote@127.0.0.1:55432/vidnote_test" pytest -q

# 前端单测、生产构建与独立体验包构建
npm --prefix frontend ci
npm --prefix frontend test
npm --prefix frontend run build       # 产物同步写入 src/vidnote/static/upload/
npm --prefix frontend run build:demo  # 静态体验包写入 frontend/dist-demo/（已 gitignore）
```

---

## 许可协议

代码以 [Apache-2.0](LICENSE) 开源许可发布。
