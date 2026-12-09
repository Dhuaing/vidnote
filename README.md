# 抖音博主视频分析工具（dva）

> 产品方向已扩展为**自部署 Web 上传版（PostgreSQL + Worker + BYOK Docker Compose）**与**本地 CLI/SQLite 模式**并行，并向邀请制托管多用户版演进；目标架构、实施顺序和已冻结决策见 [托管产品架构方案](docs/托管产品架构方案-v0.1.md)、[托管产品实施任务板](docs/托管产品实施任务板.md) 和 [决策建议](docs/托管产品决策建议-v0.1.md)。

输入博主主页链接，自动采集其全部公开视频，提取内容（字幕/语音转写/画面 OCR），
用大模型逐条结构化总结，并可将一位博主的全部内容合成为一本流程化学习手册。

> 仅限个人学习研究使用，请勿二次分发采集内容；请遵守目标平台服务条款，
> 频控参数保持默认（人手速级），不要压低。

## 架构

```
dva run "博主主页/sec_uid"
  ├─ discover    Playwright 拦截博主主页自身 API 请求 → 视频列表落库
  ├─ extract     三段状态机（task_state 幂等推进，中断无损续跑）
  │    captions  detail → cla_info 字幕接口（命中即零网络结束）
  │    asr       无字幕 → ffmpeg 读流(仅音频) → faster-whisper 转写
  │    ocr       fps 抽帧 → RapidOCR → pHash 去重合并；图集帖(aweme_type=68)直接下载原图 OCR
  ├─ summarize   逐条 LLM 结构化摘要（DeepSeek 等 OpenAI 兼容接口）
  └─ learn       map-reduce 合成学习手册（学习者视角：全科材料按章节组织，条目带视频来源）
```

CLI 是薄壳，核心逻辑在 `src/dva/` 各模块，可直接 import 作库用。

托管改造已加入 PostgreSQL repository、SQLite 导入工具和独立 Worker（`python -m dva.worker`），
支持租约、重试、取消与单视频后台分析。Worker 的安装、私有媒体输入契约和验收记录见
[数据库与任务执行验收](docs/数据库与任务执行验收.md)。新增 PostgreSQL 上传页面由 `python -m dva.web` 启动，
支持上传、进度、笔记/来源、导出、取消和删除；启动方式见 [自部署上传预览](docs/自部署上传预览.md)。
`dva serve` 仍使用原来的 SQLite/线程任务页面；Web 上传版（`dva.web` + `dva.worker`）已提供 Compose 编排与 BYOK 密钥隔离。

## 自部署 Web 版（Docker Compose + BYOK）

适用于希望通过浏览器上传 MP4/MOV 视频、后台异步提取并阅读可溯源学习笔记的自部署场景（`web` 仅绑定本机回环 `127.0.0.1`，模型 API Key 仅注入 `worker`，不进入数据库、日志或前端）：

```powershell
# 方式一：使用 .env（.env 已 gitignore）
Copy-Item .env.example .env
# 编辑 .env，设置随机 POSTGRES_PASSWORD 与自己的 DVA_LLM_KEY
docker compose up -d --build

# 方式二：使用文件级 Docker Secrets（不把密钥放入环境变量）
New-Item -ItemType Directory -Force secrets | Out-Null
# 将数据库密码与模型 Key 分别写入 secrets/postgres_password.txt、secrets/dva_llm_key.txt
docker compose -f compose.yaml -f compose.secrets.yaml up -d --build
```

启动后在浏览器访问 **http://127.0.0.1:8001**（演示模式无需数据库/模型 Key，可打开 `?demo=1#/overview`）。详细接口、安全边界、删除/TTL 策略及从旧 SQLite 只读迁移到 PostgreSQL（`dva migrate-pg`）见 [自部署上传预览](docs/自部署上传预览.md)。

前端源码位于 `frontend/`（Vite + React 19 + TypeScript），修改前端后执行：

```powershell
npm --prefix frontend install
npm --prefix frontend run build   # 构建产出直接写入 src/dva/static/upload/
```

## 安装（本地 CLI / SQLite 模式）

```powershell
# Python 3.12+（开发用 3.14）
python -m venv .venv
.venv\Scripts\pip install -e ".[dev]"
.venv\Scripts\playwright install chrome   # 或复用本机 Chrome
```

依赖检查（ffmpeg / Chrome / LLM key 一并体检）：

```powershell
.venv\Scripts\dva.exe doctor
```

## 使用

```powershell
# ① 首次登录（扫码，会话持久化在 data/browser_profile）
dva login

# ② 采集博主全部视频列表（输入主页链接或 sec_uid 均可）
dva discover "https://www.douyin.com/user/MS4wLjAB..."

# ③ 提取内容：字幕 + ASR + OCR（--steps 可只跑部分；已 done 的自动跳过）
dva extract "sec_uid" --steps "captions,asr,ocr"

# ④ LLM 摘要 + 实战手册（需要 DVA_LLM_KEY）
$env:DVA_LLM_KEY='sk-...'
dva summarize "sec_uid"          # 已 structured 的幂等跳过
dva learn "sec_uid"              # → 创作者经验学习手册.md（按视频内容归纳跨行业经验并保留来源）

# 或者一条龙（无 key 时自动止步于 extract）
dva run "sec_uid"
```

辅助命令：`dva status "sec_uid"`（各工序进度）；`dva retry "sec_uid" --step asr`
（重置 error 待重跑）；`dva clean media|cache|all --yes`（清产物不动数据库）。

## 配置

可选文件 `data/config.toml`（缺省用内置默认值）：

```toml
[llm]
base_url = "https://api.deepseek.com/v1"   # 任意 OpenAI 兼容接口
model = "deepseek-flash"                    # 逐条摘要（日常 LLM 用途）
base_url_learn = ""                         # learn 手册合成独立后端（空 = 沿用 base_url）
model_learn = "deepseek-flash"              # learn 对提炼质量敏感；留空 = 跟随 model（单后端）

[asr]
model = "small"     # faster-whisper 档位；medium 更准但约慢一倍
compute_type = "int8"

[ocr]
fps = 0.5           # 抽帧率（帧距 2s）
dedupe_threshold = 0.8

[freq]
scroll_delay = [3.0, 8.0]   # 主页滚动间隔（秒，随机区间）
detail_delay = [1.0, 3.0]   # detail 请求间隔
```

API key 只走环境变量 `DVA_LLM_KEY`，不落文件、不进 git；`learn` 后端与全局不同源时
另设 `DVA_LLM_KEY_LEARN`（缺省回落 `DVA_LLM_KEY`）。免费档模型（如硅基流动
`Qwen/Qwen2.5-7B-Instruct`，¥0）可通过改 `base_url`/`model` 两行接入——换模型
必须过 `dva eval` 金标准（structured 率不劣化才许当默认）。

## 数据与产物

| 路径 | 内容 |
|---|---|
| `data/dva.db` | SQLite（WAL）：博主/视频/转写/OCR/摘要/报告，全部 upsert 幂等 |
| `data/media/` | 提取中间产物（wav/帧/图集原图），`dva clean media` 可清 |
| `data/cache/` | detail TTL 缓存、LLM 能力探测缓存 |
| `data/reports/<sec_uid>/latest.md` | 账号分析报告 |

## 并发与锁

- 浏览器 profile 独占：同一时间只能有一个 dva 浏览器任务，discover/extract 共用 `.dva.lock`；
  互斥由操作系统文件锁保证（进程退出自动释放），锁文件作为稳定载体保留；升级前遗留的 PID 锁按陈旧规则兼容接管；
- SQLite WAL：读（status/report 查询）与后台写（extract）可并行；
- extract 天然增量：二次运行只处理新视频或此前 error/empty 的条目。

## 开发

```powershell
& ".venv\Scripts\python.exe" -m pytest -q      # 全量测试（不触网不需要 key）
```

任务板与实测记录见 `docs/工作流与任务编排.md`；设计文档见 `docs/`。

## 合规与许可

- **技术边界**：本项目只拦截页面自身发出的 API 请求，**不逆向、不破解任何签名/加密算法**；
  所有请求均来自用户自己登录的浏览器会话，频控为人手速级。
- **使用边界**：仅供个人学习研究；禁止商用、禁止二次分发采集到的内容；
  遵守目标平台服务条款的责任归使用者。
- **许可**：代码以 [Apache-2.0](LICENSE) 提供。

