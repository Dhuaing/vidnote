# 托管 ASR 生产配置（T4.1）

> 状态：**provider 开关与云适配器已实现，2026-12-15 真容器验收通过**（本地 CPU 默认、云 ASR 可选）。
> 上游依据：`托管ASR基准方案.md`（T0.4 容器单/双路 + 云 ASR 核价与质量对比）。

## 一、配置

| 环境变量 | 默认 | 说明 |
| --- | --- | --- |
| `VIDNOTE_ASR_PROVIDER` | `local` | `local`（本机 faster-whisper）或 `cloud`（DashScope Paraformer 实时协议） |
| `VIDNOTE_ASR_CLOUD_MODEL` | `paraformer-realtime-v2` | 云 ASR 模型 |
| `VIDNOTE_ASR_CLOUD_WS_URL` | `wss://dashscope.aliyuncs.com/api-ws/v1/inference` | 百炼实时识别 WebSocket 地址（可用业务空间专属域名） |
| `VIDNOTE_ASR_CLOUD_TIMEOUT_SECONDS` | `120` | 基础超时；实际预算 = `min(1800, max(基础值, 音频秒×0.3+30))`，与媒体子进程 1800 s 墙钟上限对齐 |
| `VIDNOTE_ASR_CLOUD_MAX_RETRIES` | `2` | 0–5；连接/事件失败按 0.5 s × attempt 退避重试 |
| `VIDNOTE_ASR_CLOUD_CHUNK_BYTES` | `6400` | 上行 PCM 分片（200 ms @16 kHz/16-bit） |
| `VIDNOTE_ASR_CLOUD_FALLBACK_LOCAL` | `1` | 云失败后回退本机 CPU ASR；设为 0 则任务直接失败 |
| `VIDNOTE_ASR_COST_MICROUNITS_PER_MINUTE` | 未设 | 成本账本单价；未设时 **cloud=13200、local=0** |
| `VIDNOTE_ASR_CLOUD_KEY` / `_FILE` | 未设 | **推荐**的专用 ASR Key；优先于平台 LLM Key |
| `VIDNOTE_ASR_CLOUD_ALLOW_LLM_KEY` | `0` | 允许把 `VIDNOTE_LLM_KEY` 复用给云 ASR；跨服务商默认禁止 |
| `VIDNOTE_MEDIA_ASR_THREADS` | `2` | 仅本机 ASR 的 CPU 线程数（云模式不使用） |

Key 解析顺序：`VIDNOTE_ASR_CLOUD_KEY`（或其 `_FILE`）→ 仅当云 ASR 与 `VIDNOTE_LLM_BASE_URL`
同属 `aliyuncs.com`，或显式 `VIDNOTE_ASR_CLOUD_ALLOW_LLM_KEY=1` 时，才回落到
`VIDNOTE_LLM_KEY`。这样 **DeepSeek Key 不会被误发给阿里云**。worker 仅在 `provider=cloud`
时把解析后的 Key 注入媒体子进程 `VIDNOTE_ASR_CLOUD_KEY`，子进程立即从环境移除并仅在内存
保留给 WS 调用；ffmpeg 子进程的 env 另行剔除所有模型/ASR 凭证，不写磁盘、不写日志。

## 二、行为与边界

- **local**：媒体子进程内 faster-whisper `small/int8`（2 线程）+ RapidOCR，受
  `RLIMIT_AS=12 GiB`、`RLIMIT_FSIZE=1 GiB` 约束；转写自带句级时间戳。
- **cloud**：ASR 改为 WebSocket 流式调用 Paraformer：`run-task → task-started → PCM 分片 →
  finish-task → result-generated(sentence_end=true) → task-finished`。只取最终句，
  `begin_time/end_time` 转成 `Segment.start/end`，保留标点；OCR 仍在本机执行。
  **收发并发**：独立读线程持续消费服务端事件（接收队列 `max_queue=64`，读线程即时排空），
  发送线程在每片之间检查 `task-failed`/提前 `task-finished`，失败立即中止剩余音频；
  避免长音频下 16 条缓冲填满导致的 TCP 反压/死锁。
- **重试/回退**：网络/协议失败重试；仍失败且允许回退时改用本机 ASR（不改变知识库契约）；
  否则任务以稳定 `JOB_FAILED` 结束。抽取值额外记录 `asr_provider` 与 `asr_usage_seconds`。
- **成本账本**：结算时把**实际执行的 provider**（cloud / 回退后的 local）与真实金额写入
  `usage_ledger.model` / `amount_microunits`；T4.4 `cost.asr.cost_microunits` 优先汇总
  账本实记金额，只有旧的无金额行才按单价估算（`unpriced_legacy_minutes` /
  `legacy_estimate_microunits` 单独暴露）。云模式未显式配置单价时按官方价
  13,200 micro-units/分钟（¥0.00022/秒）；本机或回退任务记 0。
- **并发与队列 SLA**：每个 worker 进程一次处理一个 job；空闲轮询 1 s，租约 60 s，
  崩溃后 ≤60 s 被接管（G2 实测 60.4 s）；横向扩展 worker 数量提升吞吐。
  T4.4 告警阈值（backlog >25 或最老排队 >900 s）作为首版运维 SLA 的观察线。
- **音频出站**：cloud 模式会把 16 kHz 单声道音频发给 DashScope；自部署默认 local，
  不产生任何外部音频传输。隐私说明与来源审核应在部署文档中明示。

## 三、验收

离线单测（`tests/test_asr_cloud.py`，10 例）：provider/单价解析、配置与 WS URL 校验、
跨服务商 Key 门禁、事件解析与句级时间戳、200 条中间事件不阻塞发送、
`task-failed` 提前中止、重试后成功/耗尽、回退开关、非 16 kHz 音频拒绝；
`tests/test_settlement_metadata.py`（3 例）覆盖进度元数据与结算 provider/金额；
`tests/test_ops.py` 覆盖 cloud 默认单价 13200 与 env 覆盖。

真容器云模式（构建后以 `.env` 的 `VIDNOTE_ASR_PROVIDER=cloud` 重建 worker，跑完整 G2 冒烟）：
结果见下方「实测记录」。

复跑：

```powershell
# .env 中设置
# VIDNOTE_ASR_PROVIDER=cloud
# VIDNOTE_LLM_BASE_URL / VIDNOTE_LLM_MODEL / VIDNOTE_LLM_KEY 为平台模型配置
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
- **失败回退**（真容器）：把 `VIDNOTE_ASR_CLOUD_WS_URL` 指向不可达地址、`MAX_RETRIES=0`
  后直测，`asr_provider=local`、耗时 14.2 s、任务不失败；单测另覆盖重试与耗尽。
- **长音频双工**（5 分钟真实语音、299 s 音频）：直测 `provider=cloud`、
  `usage_seconds=299.0`、1,484 字 / 12 个句级 segment（首句 0.00–7.74 s），
  extract 112.3 s，容器峰值 RSS **0.517 GiB**；全程无接收缓冲反压/死锁。
  注意：Paraformer 实时协议受服务端流控影响，长音频墙钟 ≈0.38× 实时，**不是**
  qwen3-asr-flash 批式调用的 0.04×；云模式的收益是标点/鲁棒性/不占 CPU，
  纯速度仍以本机 whisper（5 min ≈67 s）更好。
- **账本元数据落库**（真容器）：任务 `progress` 实际写入
  `{"asr_provider":"cloud","asr_usage_seconds":20.0,"media_seconds":20}`；
  PG 用例验证结算写 `model=cloud`、`amount_microunits=13200/60s`，回退任务记
  `model=local`、金额 0；T4.4 优先汇总账本实记金额。
- 成本：本次 20.7 s 音频云调用 ≈ 4,554 micro-units（≈¥0.005）；按媒体分钟结算口径
  20 s ÷ 60 × 13,200 ≈ 4,400 micro-units。
- 构建说明：本机验收镜像因 `deb.debian.org` 间歇不可达，使用**同一 Dockerfile 的增量层**
  （`FROM` 已构建镜像 + 重装项目代码）构建；完整 apt/pip 构建路径此前已验证，仓库
  Dockerfile 未作环境特化。

> 复核修复（2026-12-15）：① 长音频改为“读线程常驻 + 发送线程边发边查”，
> `task-failed` 立即中止；② 专用 `VIDNOTE_ASR_CLOUD_KEY` 优先、跨服务商默认拒绝复用
> `VIDNOTE_LLM_KEY`、ffmpeg env 剔除凭证、WS URL 禁 userinfo/非回环 `ws://`；
> ③ provider/usage 写入 `ctx.progress` 并在结算时落账本，ops 优先实记成本。

## 五、未实现/后续

- 云 ASR 不提供词级时间戳（句级足够当前 `source_t`）；不支持热词、说话人分离、情感。
- 账本金额按“计费秒数 × 单价”在结算时固化，不是云厂商账单原值；最终以账单为准。
- 队列 SLA 通过 worker 数量与 T4.4 观察，不是带优先级的调度器；超长视频（>数小时）仍受
  媒体子进程 1800 s 墙钟限制。
- 云模式 Key 会进入媒体子进程环境（同容器同 uid，进程启动后立即 `pop` 且 ffmpeg
  env 剔除，任务结束即消失）；如需更严格隔离，可改为父进程调用云 ASR、子进程只做
  ffmpeg+OCR（后续演进项）。
