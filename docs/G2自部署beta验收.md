# G2 自部署 beta 验收记录

> 状态：**已通过（2026-12-15）**——基础设施、真实 ASR/OCR、真实模型 knowledge→精读/溯源/导出、
> 重启接管、删除零残留与旧 CLI/SQLite 回归全部实测通过。
> 日期：2026-12-15 · 环境：Windows 11 宿主机 + Docker Desktop 29.5.3（Linux Engine）

## 一、环境与制品

| 项 | 值 |
| --- | --- |
| 宿主机 CPU | Intel i9-14900HX（24 核 / 32 线程） |
| 镜像 | `vidnote-selfhosted:local`，2.3 GB，基镜像 `python:3.12-slim-bookworm` |
| Compose 服务 | postgres 17-alpine（1g）/ init（一次性）/ web（512m）/ worker（4g、cpus=2.0） |
| 数据卷 | `vidnote_postgres_data`、`vidnote_private_media`、`vidnote_app_data`、`vidnote_model_cache`（空环境新建） |
| 容器内 CPU/内存 | `cpu.max=200000 100000`（2 vCPU）、`memory.max=4294967296`（4 GiB）、`nproc=32` |
| 模型服务 | DashScope OpenAI 兼容端点（`.../compatible-mode/v1`），`VIDNOTE_LLM_MODEL=qwen-plus`；Key 只写入本机 gitignored `.env` / 生产用 `_FILE` secret，未进入仓库、镜像或日志 |
| 初始化结果 | `init` 退出码 0，`VIDNOTE_WORKSPACE_ID=6406d6ce-…`；`alembic_version=0004`，public schema 18 张表 |
| 静态产物 | `GET /` 200 `text/html`；`GET /app.js` 200、306,105 B（与 `src/vidnote/static/upload` 同源构建） |
| 健康检查 | `/healthz` → `{"status":"ok"}`；web/worker/postgres 均 healthy |
| 卷权限 | 容器内 `uid=10001(vidnote)` 可写 `/var/lib/vidnote/private_media`（命名卷初始化自镜像目录，权限 0700） |

启动方式（README 等价）：

```powershell
Copy-Item .env.example .env   # 填 POSTGRES_PASSWORD 与 VIDNOTE_LLM_KEY
docker compose up -d --build
```

## 二、本轮发现并修复的真实容器缺陷

这些缺陷在宿主机测试/替身模型下不可见，只有真实容器才暴露：

### 1. 空的 `HF_ENDPOINT` 让 ASR 必然失败（Critical）

- 现象：`compose.yaml` 把 `HF_ENDPOINT: ${HF_ENDPOINT:-}` 传成空字符串；
  `asr.py` 用 `os.environ.setdefault` 设置默认镜像，空值不会被 setdefault 覆盖，
  `huggingface_hub` 收到空字符串后报
  `Request URL is missing an 'http://' or 'https://' protocol`，任何任务在 extract 即失败。
- 修复：
  - `compose.yaml` 默认值改为 `https://hf-mirror.com`；
  - `asr.py` 显式把“空值”视为未设置后再 setdefault；
  - `.env.example` 改为注释掉的示例值，避免用户复制出空值。

### 2. `RLIMIT_FSIZE=256 MiB` 挡住 faster-whisper 权重下载（Critical）

- 现象：首次 ASR 需在受限子进程内下载 `faster-whisper small`（`model.bin≈484 MB`），
  256 MiB 文件上限直接 `[Errno 27] File too large`。
- 修复：上限提升到 **1 GiB**（2h 单声道 16k wav ≈230 MiB，仍可约束产物；权重是可信缓存）。

### 3. `RLIMIT_AS=4 GiB` 与真实模型加载不兼容（Critical，评审预判项）

实测（容器内、`/proc/self/status`）：

| 阶段 | 未限制线程 VAS 峰值 | 限制线程后 VAS 峰值 | RSS |
| --- | --- | --- | --- |
| 仅加载 whisper small/int8 | 4,353,940 kB ≈ 4.15 GiB | 4,198,104 kB ≈ 4.00 GiB | 580 MB |
| 完成一次转写 | 8,328,300 kB ≈ 7.94 GiB | 4,595,892 kB ≈ 4.38 GiB | 744 MB |
| 加载 RapidOCR | 12,635,416 kB ≈ 12.05 GiB | 8,993,048 kB ≈ 8.58 GiB | 774 MB |
| OCR 识别一帧 | **15,832,528 kB ≈ 15.10 GiB** | **9,132,316 kB ≈ 8.71 GiB** | 778 MB |

结论：4 GiB `RLIMIT_AS` 在模型加载阶段即 `std::bad_alloc`；
且 onnxruntime/ctranslate2 的线程池会按宿主机 32 线程放大虚拟地址空间（119 线程）。

修复与校准：

- `worker_media.py`：`RLIMIT_AS` 默认 **12 GiB**，可用
  `VIDNOTE_MEDIA_MAX_ADDRESS_SPACE_MIB` 覆盖（下限 1 GiB）；`RLIMIT_FSIZE=1 GiB`。
- `asr.py`：`WhisperModel(cpu_threads=VIDNOTE_MEDIA_ASR_THREADS(默认 2), num_workers=1)`。
- `ocr_frames.py`：RapidOCR `intra_op_num_threads=1`、`inter_op_num_threads=1`、
  `log_level=error`。
- 子进程环境白名单同步放行 `VIDNOTE_MEDIA_ASR_THREADS` / `VIDNOTE_MEDIA_MAX_ADDRESS_SPACE_MIB`。
- 真正的 RSS 上限仍由 Compose `mem_limit=4g`（cgroup）兜底；`RLIMIT_AS` 只防病态虚拟地址增长。

## 三、验收动作与结果

测试样片：本地生成 `data/g2/g2-sample.mp4`（20.70 s，H.264 640×360 + AAC 22.05 kHz 单声道，
TTS 中文口播 + 画面内烧录中文文本，脚本 `scripts/make_g2_video.py`）。

| 动作 | 结果 |
| --- | --- |
| 空环境 `docker compose up -d --build` | ✅ 镜像构建成功；init 退出 0；三服务 healthy；迁移到 0004 |
| 上传真实 MP4 | ✅ `POST /api/uploads` 202；244,791 B；媒体落命名卷 |
| 真实 ASR | ✅ whisper small/int8（2 线程）转写成功，中文文本可读：`今天分享一个排查问题的办法…` |
| 真实 OCR | ✅ RapidOCR 识别出烧录文本：`VidNote G2·容器冒烟样片`、`最小复现输入`、`语音转写 + 画面文字提取`、时间码 |
| 媒体时长 | ✅ `progress.media_seconds=20`（与 20.70 s 一致） |
| 容器峰值内存 | ✅ cgroup `memory.peak` 1.00–1.39 GiB（两次独立容器运行）；1 s 采样最大 974 MiB、均值 351 MiB（脚本 `scripts/g2_smoke.py` + `docker stats`） |
| extract 耗时 | ✅ 约 16 s（20.7 s 视频、缓存已预热模型、2 线程） |
| 真实模型 knowledge | ✅ 端到端 **27.1 s**（extract 15 s + knowledge ≈9 s）：`markdown_chars=320`、`points=2`、首个引句 `source_t=12.3`、导出 200 / 892 B；手册为中文「问题与解法」且每条带 V1 来源 |
| 重启中断接管（真实 Key） | ✅ extract 中 `docker compose restart worker`；60.4 s 租约接管 `attempts 1→2`，重新抽取并在 75.5 s 进入 knowledge，**85.6 s succeeded**；`completed_stages=["extract","knowledge"]`；日志两次 `WORKER_STARTED` |
| 删除任务零残留 | ✅ 两个任务 `DELETE` 均 204→404；`analysis_jobs/media_objects/bloggers/videos/transcripts/ocr_frames/knowledge_points/knowledge_point_sources/usage_ledger` 计数全 0；`private_media` 下文件数 0；仅保留空目录与 append-only `job_admissions`（3 行，删除不退额度/上限的设计，见 T4.3 修复） |
| 旧 CLI/SQLite 回归 | ✅ 宿主机 `vidnote doctor` 全绿（Python 3.14 / ffmpeg / Chrome / SQLite 40 MB）；`vidnote usage` 读取既有 SQLite 账本（1398 次调用，估算 ¥7.54）。容器内 `doctor`：ffmpeg ✓、Chrome ✗（镜像不带浏览器）、SQLite `/app` 不可写 ✗——旧 CLI 本就在宿主机运行，镜像不承诺该路径 |
| 命名卷权限 | ✅ web/worker 均以 10001 写入 `private_media`/`data`/`cache`；模型缓存落在 `vidnote_model_cache` |

复跑命令：

```powershell
# 1. 构建与启动（空环境）
docker compose down -v
docker compose up -d --build

# 2. 上传/轮询/删除冒烟（真实 API，非替身）
python scripts/g2_smoke.py --video data/g2/g2-sample.mp4 --base-url http://127.0.0.1:18001 --delete

# 3. 重启接管演练
powershell -File scripts/g2_restart_test.ps1

# 4. 删除零残留核对（示例）
docker compose exec -T postgres psql -U vidnote -d vidnote -tAc "select count(*) from analysis_jobs;"
docker compose exec -T worker sh -c "find /var/lib/vidnote/private_media -type f | wc -l"
```

## 四、G2 结论与复跑

G2 验收动作全部通过：空环境启动、真实上传、真实 ASR/OCR、真实模型知识库与原文溯源、
Markdown 导出、重启接管、删除零残留、旧 CLI/SQLite 回归。

复跑（Key 只放本机 `.env` 或 `VIDNOTE_LLM_KEY_FILE`，勿提交）：

```powershell
Copy-Item .env.example .env    # POSTGRES_PASSWORD、VIDNOTE_LLM_KEY、VIDNOTE_LLM_BASE_URL、VIDNOTE_LLM_MODEL
docker compose up -d --build
python scripts/g2_smoke.py --video data/g2/g2-sample.mp4 --base-url http://127.0.0.1:18001 --delete
powershell -File scripts/g2_restart_test.ps1   # 期望 attempts 1→2 后 succeeded
```

通过标志：`result` 事件 `markdown_chars>0`、`points>0`、`first_quote` 非空、导出字节数 >0，
且 `deleted` 事件后 DB/媒体均为零（append-only `job_admissions` 除外）。

> 本次实测使用 DashScope 兼容端点 `qwen-plus` 跑通；生产可在 `.env` 切换任意
> OpenAI 兼容模型（如 DeepSeek）。模型质量/费用与云 ASR 计费仍属 T0.4 / G4 的观察项，不影响 G2 的容器交付验收。

## 五、对 T0.4 / T4.1 的直接输入

- 容器规格：2 vCPU / 4 GiB（当前 Compose）；实测 ASR+OCR 峰值 RSS ≈1.0 GiB，
  2 线程下 20.7 s 视频 extract ≈16 s（≈0.77× 实时）。
- 长样片与并发（详见 `托管ASR基准方案.md`「自部署容器复测」）：单路 2 min/5 min 分别为
  28.7 s/66.96 s（0.24×/0.22× 实时），峰值 RSS 1.15/1.19 GiB；同容器双路 2 min×2
  每路 59.0 s、cgroup peak 2.06 GiB → 候选规格 **2 vCPU / 4 GiB / worker 单并发 + 横向扩 worker**。
- `VIDNOTE_MEDIA_MAX_ADDRESS_SPACE_MIB=12288` 是该镜像的实测下限参考值
  （9.1 GiB VAS + 30% 余量）；宿主核数更多的部署不应低于此值。
- `VIDNOTE_ASR_COST_MICROUNITS_PER_MINUTE` 仍为 0（T0.4 未定云/本机单价），
  因此 T4.4 的 ASR 成本分项保持 `null`。
  - 追加（2026-12-15）：云 ASR 对比已完成（DashScope `qwen3-asr-flash`，官方
    ¥0.00022/秒；30s/2m/5m 墙钟 1.83/3.98/11.91 s）。决策为**本机 CPU 默认、云 ASR 可选**；
    云模式成本口径 13,200 micro-units/分钟，本机模式仍为 0。T4.1 已实现
    `VIDNOTE_ASR_PROVIDER=local|cloud`（云模式 G2 30.1 s、峰值 RSS 0.755 GiB），
    详见 `托管ASR生产配置.md`。
