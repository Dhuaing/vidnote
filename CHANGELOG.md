# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

### Removed

- **账号级汇总报告整体移除**（2026-11-08 需求变更，用户拍板）：账号诊断视图不是需求终点，
  真正终点是把博主零散内容串成一条流程化学习主线。删除 `dva report` 命令、
  `nlp/report.py`、`report/` 渲染包、API 两端点、`blogger_reports` 建表、
  `Step.REPORT`、`llm_model_report` 配置；`dva run` 终点改为 summarize。
  Map-Reduce 机制由 `dva learn`（学习手册）继承沿用；git 历史（0.1.0）可恢复。
  pytest 132 → 127（随删 5 个报告测试）。

### Changed

- **LLM 后端分层（2026-11-16）**：日常 LLM 用途（summarize 等）走全局
  `[llm] base_url/model`；learn 手册合成走独立覆盖 `[llm] base_url_learn/model_learn`
  （默认 deepseek-flash），key 优先 `DVA_LLM_KEY_LEARN`（缺省回落 `DVA_LLM_KEY`）。
  依据：硅基流动免费档 `Qwen/Qwen2.5-7B-Instruct`（¥0 常驻）过 `dva eval` 金标准
  15/15（=100%，优于 DeepSeek 基线 99.45%）可当 summarize 默认，但 learn map
  A/B 实测材料空泛复述、数字全丢（reduce 无法补救）——learn 保持 DeepSeek。
- **免费档模型成本记账**：`usage_summary` 对免费档模型（`_FREE_MODELS` 快照，
  硅基流动常驻免费名单）记 tokens、成本 ¥0，不再按 DeepSeek 牌价折算虚报。
- **learn map 空输出修复**：Qwen 小模型在 `json_object` 强制模式下对
  `{"markdown": "..."}` 单大字段任务会输出空壳（迷你能力探测发现不了）——
  map 消息前置一句强制非空的 system 消息（DeepSeek 不受影响）。pytest 128/128。

## [0.1.0] - 2026-10-30

首个公开版本。核心为 Python 库（`import dva`），CLI / HTTP API / 本地 UI 三种薄壳任选。

### Added

- **采集**（discover）：Playwright 打开博主主页，拦截页面自身 API 请求收集全部视频元数据，
  边滚边落库；支持主页 URL / sec_uid 双输入；含作品数对账（±10% 阈值告警）。
  不逆向任何签名算法。
- **提取**（extract）：三段状态机（captions / asr / ocr），`task_state` 幂等推进、
  中断无损续跑；captions 命中即零网络结束，否则 ffmpeg 读流（仅音频，默认不落 mp4）
  → faster-whisper 转写；fps 抽帧 → RapidOCR → pHash 去重；图集帖（aweme_type=68）
  走原图直下 OCR 通道。
- **并行流水线**（`--parallel`）：浏览器驻主线程、单 worker 纯计算线程；
  读流一次双输出（asr+ocr 共享）。
- **LLM 层**：OpenAI 兼容接口（key 走 `DVA_LLM_KEY` 环境变量），逐条结构化摘要
  （structured / degraded / refused 三态落库）+ map-reduce 账号级报告
  （统计数字全部本地 SQL 生成注入，禁止模型估算）；token 用量记账与成本估算。
- **报告**：Jinja2 渲染 Markdown 报告（账号定位 / 主题矩阵 / 爆款特征 / 摘要清单等）。
- **本地 UI**（`dva serve`）：FastAPI 薄壳（10 端点）+ 单文件前端
  （无构建链，进度卡轮询 / 视频表 / 报告渲染 / 用量表 / 任务日志）。
- **运维**：单实例锁（`.dva.lock`，陈旧锁自动接管）、`dva doctor` 依赖体检、
  `dva status` / `dva retry` / `dva clean` / `dva usage`。

### Security / Compliance

- 登录态、数据库、媒体、报告全部落在 `data/`（已 gitignore），不入版本库。
- 仅供个人学习研究；不逆向平台签名算法；频控默认人手速级。
