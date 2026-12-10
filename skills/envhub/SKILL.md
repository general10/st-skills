---
name: envhub
description: >-
  Uses EnvHub's authenticated API to search the task library, freeze and reuse task lists, submit and monitor evaluations and rollouts, inspect results, export ATIF or SFT trajectories and training bundles, and manage data imports. Use when a user asks an agent to operate EnvHub, including 选数、评测、Rollout、轨迹导出、数据导入.
metadata:
  title: EnvHub Agent 操作
  description_short: 通过个人 EnvHub API Key 选数、提交评测和 Rollout、导出 ATIF 或 SFT，并查询导入和 CI 状态。
  version: "1.1.0"
  author: liangjinwei
  tags: "envhub, rollout, atif, data-import"
---

# EnvHub

## 开始操作

1. 确认用户要操作的环境和对象。默认站点为正式 EnvHub。用户指定 dev 或其他部署时，使用管理员公布的 API 地址和该环境的 Key。
2. 使用同目录的 [API 客户端](scripts/envhub.py)。以技能目录为工作目录，或用绝对路径调用脚本。首次连接先运行 `python3 scripts/envhub.py get session`。用户在飞书登录后的「个人中心 → 我的 API Key」生成个人 Key，并通过执行环境的 `ENVHUB_API_KEY` 或 `ENVHUB_API_KEY_FILE` 提供。Key 只进入请求头，不要求用户贴到对话、命令参数或请求 JSON。
3. 用 [操作手册](reference.md) 选择流程。若部署返回不同的能力或字段，以 `get openapi.json` 和相关 session 响应为准。读取用户可见的记录可直接进行。只有用户的请求包含对应实际操作时，才提交运行、导入、保存、生成导出或改变作业状态。
4. 返回作业 ID、网页入口和当前状态。用服务返回的 `web_url` 拼接当前环境对应的站点地址。等待操作完成时按手册轮询，并报告终态、有效评分覆盖或导出校验结果。

## 常用流程

- **查询任务、运行、Harness 或历史**：先用任务库选项、Harness 版本列表（`get harnesses`）或历史列表定位对象，按分页筛选。只有用户确实需要详情时才读取日志、轨迹或产物。查询自己的历史使用 `scope=mine`。
- **选数与管理名单**：用正式集合的完整 manifest digest 筛选，记录版本、条件及抽样 seed。生成运行计划和保存可复用任务名单是不同操作。用户要看计划或预览时，返回筛选条件、实际命中数及 `[verifier.env]` 缺失环境变量预检结果；删除不再使用的本人名单用 `post jobs/{id}/remove`。
- **跑评测或 Rollout**：读取 `executions/session`，在同一 `profile_id` 的兼容列表里选 harness（含官方未修改 `terminus-2`、`claude-code`、`stirrup-official` 及定制版 `stirrup`、`stirrup-no-warning`、MiMo 系列）。先冻结计划，核对样本数、每题次数、总 Trial 数、模型、轮数（上限 800）、推理参数和并发，再按用户明确的运行范围提交。评测每题一次。对实际执行保存完整正文和幂等 UUID，原样重试。
- **看轨迹或构建导出**：单条轨迹用执行项上的 `child_run_id` 和 `trial_id`。批量 ATIF 或 SFT（含 Stirrup 轨迹）从父级 execution 导出，等运行终态并完成清理。先查已有导出。下载分片时读完整 manifest，并按 SHA-256 校验文件。
- **难度分析与派生名单**：先调用 `get executions/{id}/difficulty`，连续分值或单次 rollout 可用 `band_metric=mean_score` 与 `score_min`/`score_max` 筛选，核对覆盖率后再调用 `post executions/{id}/difficulty-lists` 保存。
- **导入和排查校验**：路径须能被 EnvHub 服务端读取。导入 meta 先取得预览和摘要，核对每个分组的 Domain。新导入在上传 AOSS 前由 EnvHub 后台完成全量任务结构、官方格式、镜像及环境证据校验（可选 `auto_exclude_invalid: true` 自动剔除确定不合格任务），未通过时暂停为 `awaiting_confirmation` 供下载报告并通过 `resolve-validation` 确认处理；发布后 GitLab 运行轻量 `release_plan + release_verify` 回执验签门禁。区分待审候选与已进入正式库的版本。

## 出错时

- `401` 检查 EnvHub Key 与部署环境。模型 Key 只用于模型端点。
- `403` 返回缺少的 scope 或访问限制，引导用户使用自己的相应角色。升权后已有 Key 的 scope 保持签发时的范围。
- 提交超时先查询原记录。运行或导入重试沿用原请求 ID 和原正文。其他写请求先查状态再决定是否重发。
- 运行清理未知或 `blocked` 时，报告占位与日志证据。任务通过率使用有效评分做分母，并列出评分覆盖。有效零分属于任务结果。
- 报告服务返回的错误码和排障 `request_id`。遇到 `429` 或暂时性 `503`（含 `worker_unavailable` 与 `service_unavailable`）按操作手册退避重试；瞬时未派发分片（`not_dispatched`）重试不消耗已启动重试次数。

## 示例请求

- `$envhub 查我的最近 5 次 Rollout，告诉我状态和有效评分覆盖。`
- `$envhub 从已审核的指定版本抽 20 道题，先给我冻结计划。`
- `$envhub 导出这个运行的原始 ATIF，并校验所有分片。`
- `$envhub 看这个导入为什么失败，告诉我卡在哪个 CI 节点。`
