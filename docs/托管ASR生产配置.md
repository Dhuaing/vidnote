# 托管 ASR 生产配置（T4.1）

> 状态：**provider 开关与云适配器已实现，2026-12-15 真容器验收通过**（本地 CPU 默认、云 ASR 可选）。
> 上游依据：`托管ASR基准方案.md`（T0.4 容器单/双路 + 云 ASR 核价与质量对比）。

## 一、配置

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `DVA_ASR_PROVIDER` | `local` | `local`（本机 faster-whisper）或 `cloud`（DashScope Paraformer 实时协议） |
| `DVA_ASR_CLOUD_MODEL` | `paraformer-realtime-v2` | 云 ASR 模型 |
| `DVA_ASR_CLOUD_WS_URL` | `wss://dashscope.aliyuncs.com/api-ws/v1/inference` | 百炼实时识别 WebSocket 地址（可用业务空间专属域名） |
| `DVA_ASR_CLOUD_TIMEOUT_SECONDS` | `120` | 基础超时；实际预算 = `min(1800, max(基础值, 音频秒×0.3+30))`，与媒体子进程 1800 s 墙钟上限对齐 |
| `DVA_ASR_CLOUD_MAX_RETRIES` | `2` | 0–5；连接/事件失败按 0.5 s × attempt 退避重试 |
| `DVA_ASR_CLOUD_CHUNK_BYTES` | `6400` | 上行 PCM 分片（200 ms @16 kHz/16-bit） |
| `DVA_ASR_CLOUD_FALLBACK_LOCAL` | `1` | 云失败后回退本机 CPU ASR；设为 0 则任务直接失败 |
| `DVA_ASR_COST_MICROUNITS_PER_MINUTE` | 未设 | 成本账本单价；未设时 **cloud=13200、local=0** |
| `DVA_MEDIA_ASR_THREADS` | `2` | 仅本机 ASR 的 CPU 线程数（云模式不使用） |

Key 复用平台模型 Key：`DVA_LLM_KEY` 或 `DVA_LLM_KEY_FILE`（Docker secret）。worker 仅在
`provider=cloud` 时把它注入媒体子进程的 `DVA_ASR_CLOUD_KEY`，子进程只在本次任务生命周期内
持有，不写磁盘、不写日志；API/DB/前端不接触该 Key。

## 二、行为与边界

- **local**：媒体子进程内 faster-whisper `small/int8`（2 线程）+ RapidOCR，受
  `RLIMIT_AS=12 GiB`、`RLIMIT_FSIZE=1 GiB` 约束；转写自带句级时间戳。
- **cloud**：ASR 改为 WebSocket 流式调用 Paraformer：`run-task → task-started → PCM 分片 →
  finish-task → result-generated(sentence_end=true) → task-finished`。只取最终句，
  `begin_time/end_time` 转成 `Segment.start/end`，保留标点；OCR 仍在本机执行。
- **重试/回退**：网络/协议失败重试；仍失败且允许回退时改用本机 ASR（不改变知识库契约）；
  否则任务以稳定 `JOB_FAILED` 结束。抽取值额外记录 `asr_provider` 与 `asr_usage_seconds`。
- **成本账本**：`GET /api/usage` 的媒体分钟来自 `usage_ledger`；T4.4 `cost.asr` 用
  `media_settled_minutes × 单价`。云模式未显式配置单价时按官方价 13,200 micro-units/分钟
  （¥0.00022/秒）计；本机模式为 0。
- **并发与队列 SLA**：每个 worker 进程一次处理一个 job；空闲轮询 1 s，租约 60 s，
  崩溃后 ≤60 s 被接管（G2 实测 60.4 s）；横向扩展 worker 数量提升吞吐。
  T4.4 告警阈值（backlog >25 或最老排队 >900 s）作为首版运维 SLA 的观察线。
- **音频出站**：cloud 模式会把 16 kHz 单声道音频发给 DashScope；自部署默认 local，
  不产生任何外部音频传输。隐私说明与来源审核应在部署文档中明示。

## 三、验收

离线单测（`tests/test_asr_cloud.py`，7 例）：provider/单价解析、配置校验、事件解析与句级时间戳、
重试后成功、重试耗尽失败、回退开关、非 16 kHz 音频拒绝；`tests/test_ops.py` 覆盖
cloud 默认单价 13200 与 env 覆盖。

真容器云模式（构建后以 `.env` 的 `DVA_ASR_PROVIDER=cloud` 重建 worker，跑完整 G2 冒烟）：
结果见下方「实测记录」。

复跑：

```powershell
# .env 中设置
# DVA_ASR_PROVIDER=cloud
# DVA_LLM_BASE_URL / DVA_LLM_MODEL / DVA_LLM_KEY 为平台模型配置
docker compose up -d --force-recreate worker
python scripts/g2_smoke.py --video data/g2/g2-sample.mp4 --base-url http://127.0.0.1:18001 --delete
```

## 四、实测记录（2026-12-15，2 vCPU / 4 GiB 容器）

- **云模式**（`paraformer-realtime-v2`）G2 全链路：**30.1 s succeeded**；
  markdown 504 字、4 个知识点、首个引句 `source_t=3.58`、导出 1,356 B；
  worker 容器峰值 RSS **0.755 GiB**（云 ASR 不加载 whisper，显著低于本机模式）。
  媒体子进程直测：`asr_provider=cloud`、`asr_usage_seconds=20.0`、5 个句级 segment
  （首句 `0.00–3.18 s`），输出带中文标点（本机 whisper 路径无句号）。
- **本机模式**（默认）：G2 端到端 27.1 s；extract ≈15 s；容器峰值 RSS 1.0–1.4 GiB。
- **失败回退**（真容器）：把 `DVA_ASR_CLOUD_WS_URL` 指向不可达地址、`MAX_RETRIES=0`
  后直测，`asr_provider=local`、耗时 14.2 s、任务不失败；单测另覆盖重试与耗尽。
- 成本：本次 20.7 s 音频云调用 ≈ 4,554 micro-units（≈¥0.005）；按媒体分钟结算口径
  20 s ÷ 60 × 13,200 ≈ 4,400 micro-units。
- 构建说明：本机验收镜像因 `deb.debian.org` 间歇不可达，使用**同一 Dockerfile 的增量层**
  （`FROM` 已构建镜像 + 重装项目代码）构建；完整 apt/pip 构建路径此前已验证，仓库
  Dockerfile 未作环境特化。

## 五、未实现/后续

- 云 ASR 不提供词级时间戳（句级足够当前 `source_t`）；不支持热词、说话人分离、情感。
- 没有按 provider 的 token/秒级账本行，成本仍按媒体分钟估算；账单以云厂商为准。
- 队列 SLA 通过 worker 数量与 T4.4 观察，不是带优先级的调度器；超长视频（>数小时）仍受
  媒体子进程 1800 s 墙钟限制。
- 云模式 Key 会进入媒体子进程环境（同容器同 uid，任务结束即消失）；如需更严格隔离，
  可改为由父进程调用云 ASR、子进程只做 ffmpeg+OCR（后续演进项）。
