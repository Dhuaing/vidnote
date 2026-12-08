# ADR-002: 跨 workspace 仅复用审核通过公开源的确定性媒体结果

## 状态

已接受；审核公开 connector 发布前需完成 cache schema、HMAC 轮换与 timing-floor 实现。上传 beta 不启用共享 cache，此项不阻塞上传入口发布。

## 日期

2026-12-07

## 背景

同一公开视频可能被多个用户分析。完全隔离会重复支付 ASR/OCR 成本；共享 LLM 知识结果则会泄露其他用户的分析选择、目录和内容。用户上传媒体具有私密性，不能跨租户共享。

## 决策

- 仅对经过来源审核的公开 connector 开放跨 workspace cache。
- 全局只复用确定性 ASR/OCR 派生产物；视频/job/workspace 关联、LLM 提取、目录、归并和结果均按 workspace 隔离。
- 上传轨不计算、不查询、不写入全局指纹索引。
- cache key 使用 Secret Manager 管理、版本化的 HMAC-SHA-256；轮换期 active/previous key 双查，命中时重写为 active digest。
- 全局 cache 无 owner/workspace/提交者/任务/博主身份，只允许 worker 账号访问，固定最多保留 30 天。
- API、UI、进度和用户日志不标识 cache hit；成功结果按媒体分钟设置发布下限。T0.4 决定发布下限的运行时值。
- 用户删除立即删除 workspace 专属记录和关联；共享公开 cache 按自身 30 天 TTL 过期，删除验收扫描确认用户关联零残留。

## 备选方案

### 全部按 workspace 隔离

隐私最简单，但同一公开来源的 ASR/OCR 重复付费，不符合托管成本目标。

### 跨租户共享 LLM 派生结果

节省更多 token，但会泄露某用户分析过的内容和知识结构，且模型结果受提示词/配置影响，不具备确定性；拒绝。

### 上传媒体也全局去重

可节省处理费用，但文件指纹可成为跨用户确认“某私有材料是否存在”的探针；拒绝。

## 后果

- worker 必须实现 HMAC key version、双查迁移、TTL 清理和共享缓存权限边界。
- 缓存命中在时序上可能比重新转写快，因此不公开阶段耗时，并在结果可见前执行基准定出的最小时长下限。
- 删除 SLA 明确区分 workspace 私有数据与无 owner 的公开派生 cache。
