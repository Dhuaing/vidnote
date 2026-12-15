# ASR 基准方案

> 状态：本机单路与预热双 worker 测试已完成；Hosted 云 API 未测。自部署与 Hosted 是双轨方案，不做“本机或云端”的单选。

## 目标与固定边界

- **自部署**始终保留本机 faster-whisper；BYOK 不依赖云 ASR 服务。
- **Hosted**可以选择调用云 ASR，当前候选为 DashScope Paraformer。云端成本和数据条款须单独核实。
- 基准需要回答本机 worker 规格、双路争用、120 媒体分钟/月是否可承载，以及 Hosted 采用云 ASR 的单用户/月成本。

## 样本与步骤

选取现有 `data/media` 的 16kHz、单声道、PCM16 WAV，分别取约 30 秒、2 分钟、5 分钟的真实语音样本。样本只保存在本机；不传云服务，除非已配置 Hosted 专用凭证并明确启用云端基准。

1. 本机 faster-whisper `small` / `int8`，每档串行运行一次；记录模型加载时间与纯转写墙钟时间。
2. 本机两路并发：两份 2 分钟样本同时转写，各 worker 单转写并发；记录两条总墙钟、单条耗时、实时率、机器/进程峰值内存和 CPU。
3. Hosted 云 API 对相同时长档各运行一次；记录墙钟、返回音频时长、请求费用/估算费用、限流与失败情况。质量只抽样听辨，不计算完整 WER。
4. 费用计算：`每用户月 ASR 成本 = 120 分钟 × provider 单价/分钟`；另列 20 用户 beta 的总额，不把音频分钟和视频时长混算。

按阿里云当前公布的录音文件识别价 ¥0.00008/秒估算，20 名用户各用满 120 分钟为 40 音频小时，未计免费额度时约 ¥11.52/月；若该账号可用每月 10 小时免费额度，边际金额约 ¥8.64/月。Paraformer 只按模型判定为语音的时长计费，故这只是上界式预算估算，最终以账户地区、模型和账单为准。[官方计费说明](https://help.aliyun.com/zh/model-studio/model-pricing)

## 当前本地样本

| 档位 | WAV | 时长 |
|---|---|---:|
| 30 秒 | `data/media/7593256179241979539.wav` | 30.0 秒 |
| 2 分钟 | `data/media/7617145332837867263.wav` | 120.0 秒 |
| 5 分钟 | `data/media/7656086067707299940.wav` | 299.0 秒 |

本地 `small` 模型缓存存在；当前环境未发现 DashScope API Key。因此先完成本机吞吐；云 API 不调用、不发送音频，待 Hosted 专用凭证可用后核实价格并测量。不得把其他模型供应商的 Key 代用于该基准。

## 记录表与决策门

| 轨道/样本 | 墙钟 | 实时率 | 峰值内存 | 并发争用/限流 | 费用 | 质量抽样 |
|---|---:|---:|---:|---|---:|---|
| Local 30s | 5.38s | 0.18× | 测量中 | — | 本机资源 | 82 字，待听辨 |
| Local 2m | 39.60s | 0.33× | 测量中 | — | 本机资源 | 518 字，待听辨 |
| Local 5m | 132.87s | 0.44× | 测量中 | — | 本机资源 | 1380 字，待听辨 |
| Local 2m × 2（独立预热 worker） | 两轮：worker 分别 56.35/56.64s、52.26/52.36s；两路总墙钟 56.65s、52.36s | 每路 0.44–0.47×；aggregate 4.23–4.58× | 每进程峰值 712.5/704.8MB，合计约 1.39GB | 相较单路 39.60s，每路慢 1.32–1.43×；两轮差约 7.6% | 本机资源 | 每次 517 字，待听辨 |
| Hosted API 各档 | 待测 | 待测 | 不适用 | 待测 | 待核价 | 待听辨 |

本机初测环境：Windows，Intel Core i9-14900HX，16GB RAM，CPU small/int8。两个 worker 分别启动、加载模型并用 30 秒音频预热后，同步处理两条 2 分钟音频，重复两轮；推理墙钟不含模型启动。模型加载+预热分别约 89.1 秒和 57.8 秒。前期同进程/冷启动双路实验波动较大，不用于容量判断。稳定两轮支持“这台笔记本可跑 2 路”的初步判断，但不能据此冻结云端容器规格。尝试启动 Docker Desktop 后，Linux Engine API 持续返回 500，目标容器复测未能运行；云 API 成本可按官方价估算，但 API 调用/质量与条款仍需 Hosted 专用凭证和云端验证。当前 2 worker / 2 路转写仍为候选配置。

## 自部署容器复测（2026-12-15，G2 同轮）

Linux 容器（`dva-selfhosted:local`，Python 3.12-slim，Compose `cpus=2.0`、`mem_limit=4g`；
宿主机 i9-14900HX 32 线程，容器内 `nproc=32`、`cpu.max=200000 100000`）实测：

| 项目 | 数值 | 说明 |
| --- | --- | --- |
| 样片 | 20.70 s MP4（H.264 640×360 + AAC 22.05 kHz 单声道，中文 TTS） | `scripts/make_g2_video.py` 生成 |
| extract 墙钟 | **≈16 s（0.77× 实时）** | ffmpeg 抽音/抽 30 帧 + whisper small/int8 + RapidOCR 30 帧；模型已缓存 |
| 端到端（含 knowledge） | **27.1 s**（extract ≈15 s + knowledge ≈9 s） | 真实 DashScope 兼容 `qwen-plus`；320 字手册 / 2 个知识点 / 引句 `source_t=12.3` |
| 容器峰值 RSS | **1.00–1.39 GiB**（两次独立容器运行 cgroup `memory.peak`） | 1 s 采样最大 974 MiB、均值 351 MiB |
| 子进程 VAS 峰值 | **9.13 GiB**（线程收敛后；未收敛 15.83 GiB） | ASR 2 线程 + OCR 1 线程 |
| 线程数 | ASR 37 / 合计 69（未收敛 119） | `RLIMIT_AS` 校准依据 |
| 识别质量 | 中文口播可读；OCR 命中烧录标题/步骤/时间码 | 短样本，仅作链路验证 |

### 长样片与双路并发（同一容器，2 vCPU / 4 GiB）

样片来自 `data/media` 的真实 16 kHz 语音，`scripts/make_g2_video.py <wav> <mp4> 5` 合成
5 fps 画面（OCR 仍固定抽 30 帧），容器内用 `scripts/bench_container_media.py` 直接跑
真实媒体子进程（与 worker 相同的 `RLIMIT_AS=12 GiB`、ASR 2 线程、OCR 1 线程）：

| 轨道/样本 | 墙钟 | 实时率 | 峰值 RSS / VAS | 并发争用 | 文本量 |
|---|---:|---:|---|---|---:|
| Container 单路 30 s | 16.88 s | 0.563× | VmHWM 961 MB / VmPeak 9.56 GiB | — | 82 字 |
| Container 单路 2 min | 28.67 s | 0.239× | VmHWM 1.15 GB / VmPeak 9.63 GiB | — | 518 字 |
| Container 单路 5 min | 66.96 s | 0.224× | VmHWM 1.19 GB / VmPeak 9.79 GiB | — | 1381 字 |
| Container 双路 2 min × 2（同 cgroup） | 两路 59.0 / 59.1 s；总墙钟 59.2 s | 每路 0.49×；aggregate **4.07×** | 每路 VmHWM 1.12 / 1.15 GB；容器 cgroup peak **2.06 GiB** | 单路 28.7 s → 每路 59.0 s（**2.06× 变慢**，2 vCPU 饱和） | 每次 518 字 |

结论与候选规格：

- **2 vCPU / 4 GiB 的单个 worker 容器可同跑 2 路**：峰值 RSS 2.06 GiB，余量约 1.9 GiB；
  但 CPU 是瓶颈，双路时每路耗时翻倍，聚合吞吐 4.07× 实时。
- 容量取向应为「**2 vCPU / 4 GiB / worker 单并发，横向加 worker**」，而不是在单容器提高并发：
  单路 5 min 66.96 s（0.224×）≈ **267 音频分钟/小时**；20 用户 × 120 min/月 ≈ 2400 min，
  单 worker 约 9 小时/月即可跑完，容量充裕，上线瓶颈在峰值并发而非月总量。
- `RLIMIT_AS` 必须 ≥ 12 GiB（实测 9.1 GiB + 余量），且必须收敛 ASR/OCR 线程，
  否则按宿主核数放大的虚拟地址空间会让模型加载 `std::bad_alloc`。
- 20 s 样片只用于 G2 链路；吞吐与并发结论以上表 2/5 分钟长样片为准。
- 云 ASR（DashScope）计费/条款/质量仍未核实，`DVA_ASR_COST_MICROUNITS_PER_MINUTE` 保持 0；
  需要专用 ASR 凭证（且确认计费授权）后再补 Hosted API 行并冻结 Hosted 规格。
