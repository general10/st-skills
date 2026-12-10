# EnvHub Agent 操作手册

使用正式环境 `https://envhub.sensetime-inc.com:8000/api/v1`。使用其他站点时设置 `ENVHUB_API_BASE` 为管理员公布的完整 API 基址，包含 `/api/v1`。在集群内直连时，可设置管理员确认的 `ENVHUB_INTERNAL_HOST` 和 `ENVHUB_INTERNAL_PORT`，客户端保留正式域名、HTTPS SNI 和证书校验。Python 3 客户端使用直接连接。网页会话和内部 Cookie 路径见 [EnvHub 使用指南](https://gitlab.sh.sensetime.com/agent_data/tasks/harbor_task_registry/-/blob/main/docs/registry_user_guide.md)。

`ENVHUB_API_KEY` 由执行环境的密钥配置提供。也可把 `ENVHUB_API_KEY_FILE` 指向用户已有的私有 Key 文件。脚本会给每次请求添加 Bearer 头。接口有独立 scope，`read` 查任务、运行和已发布产物，`run` 建运行计划和控制任务，`export` 保存名单和构建导出，`import` 管理导入。个人 Key 与角色权限取交集。机器 API 的运行请求使用服务端登记的 `profile_id`。需要使用个人自定义模型且机器接口未提供匹配配置时，用网页对应的模型配置流程。

## 查任务和运行

以下命令从 Skill 目录调用。接口路径相对于 `/api/v1`。用 `--query 名=值` 添加查询参数，脚本自动编码。使用运行 ID 区分同名记录。

```bash
python3 scripts/envhub.py get session
python3 scripts/envhub.py get openapi.json
python3 scripts/envhub.py get harnesses
python3 scripts/envhub.py get executions/session
python3 scripts/envhub.py get executions/library/options
python3 scripts/envhub.py get tasks --query 'filters={"domain":"TerminalCoding"}' --query offset=0 --query limit=20
python3 scripts/envhub.py get executions --query mode=rollout --query scope=mine --query limit=5
```

Domain、用途、品质和集合版本以 API 返回值为准。筛选 `release` 用正式集合的完整 digest。多个集合或 Domain 可按当前契约传 `releases` 或 `domains`。已有运行和名单从列表查找，导入列表需要 `import` scope。`GET harnesses` 按 DataHub 官方名称分组返回全部已注册 Harness 版本及其来源标签（官方未修改 / 用户上传）；管理员或上传人可通过 `POST harnesses/{id}/update`（`run` scope）更新 `official_name`、`version`、`description`、`image_ref`（须 `@sha256:` 固定摘要）或 `enabled`。

## 冻结计划与提交

`POST executions/plans` 仅生成计划。用它返回的 `plan_id` 和 `task_count`，可通过 `GET executions/plans/{plan_id}` 分页核对成员，并检查返回中是否提示计划内任务 `task.toml` 声明了 `[verifier.env]` 必填环境变量。抽样使用 `count`，用户明确选择全量时使用 `{"mode":"all"}`。

```json
{
  "filters": {"release": "<正式集合的完整digest>"},
  "selection": {"mode": "count", "count": 3},
  "seed": "42"
}
```

`POST executions` 使用下列字段。模型、harness 兼容性、并发上限和默认值来自 `GET executions/session`（站点启用 `static_acp` 静态分片调度时，后台自动派发至 SCO ACP 多集群或专用 CVM，`max_rollouts` 最高可达 `5000`，并可附带可选字段 `rollouts_by_member` 按 `member_id` 单独指定采样次数，或 `placement` 指定 `"acp"` / `"sandbox"`）。示例是 3 题每题 2 次、合计 6 个逻辑 Trial。评测改用 `mode="evaluation"` 和 `rollouts_per_task=1`。同一个正文只有一个来源，可用 `plan_id` 或旧流程的 `source_preview_id`。

```json
{
  "request_id": "a11085fc-cc3c-440b-b121-4f20c06db859",
  "plan_id": "<冻结计划ID>",
  "mode": "rollout",
  "harness": "<选定的harness ID>",
  "profile_id": "<与harness兼容的模型连接ID>",
  "max_turns": 20,
  "concurrency": 2,
  "rollouts_per_task": 2
}
```

每次新运行生成自己的 UUID。先把完整正文保存为请求文件，避免超时后重建请求。`max_turns` 上限可达 `800`，支持可选 `run_name`、单题超时/推理参数（`terminus-2`、`stirrup`、`stirrup-official`、`stirrup-no-warning` 支持 `model_parameters` 推理参数，Stirrup 默认最大输出 64,000 tokens）；当计划预检提示任务或评测器需要运行时环境变量（如 `[verifier.env]` 声明的 `GDPVAL_JUDGE_API_KEY`）时，可通过 `advanced.env` 传入键值对象（自定义变量值在服务端私密存储，响应只回显 `env_keys`）。

```bash
python3 scripts/envhub.py post executions/plans --body plan.json
python3 scripts/envhub.py post executions --body run.json
python3 scripts/envhub.py get "executions/${job_id}"
python3 scripts/envhub.py get "executions/${job_id}/items" --query offset=0 --query limit=50
```

提交响应的运行 ID 在 `job.id`。暂停、恢复、取消和重试执行异常分别为 `POST executions/{id}/pause`、`/resume`、`/cancel`、`/retry-failed`，均传 `{}`。取消后查询清理状态。重试更新原逻辑序号的 attempt（其中瞬时未派发失败 `not_dispatched` 分片允许重试且不消耗已启动重试次数），有效零分需要保留。用 `GET executions/saved-lists` 查保存的名单，`POST executions/saved-plans` 传 `{"job_id":"<名单作业 ID>"}` 得到计划后按相同步骤提交。

若用户明确选择 Harbor Hub 引用，先查询 `GET executions/hub-catalog`，再用 `POST executions/hub-plans` 提交 `ref`、已选的 `task_names` 和受支持的 `runtime`。该来源标记 `unverified`，训练用途应先冻结到正式库并审核。[Harbor Hub 说明](https://gitlab.sh.sensetime.com/agent_data/tasks/harbor_task_registry/-/blob/main/docs/harbor_hub_reference.md)

## 日志、ATIF 与训练数据

- 单条轨迹 `GET runs/{child_run_id}/trials/{trial_id}/trajectory`。
- 增量日志 `GET runs/{child_run_id}/logs`，常用参数 `kind=console`、`cursor=0`，可附 `trial_id`，使用返回游标继续。
- 任务产物 `GET runs/{child_run_id}/artifacts`，可附 `trial_id`。从返回结果选择 `artifact_id`，用 `GET runs/{child_run_id}/artifacts/{artifact_id}/download` 写入本地路径。
- 批量原生 ATIF 在父级运行结束并清理后，`POST executions/{id}/exports` 传 `{}`。SFT 用 `{"format":"sft"}`，其状态和下载都附 `format=sft`。SFT 适用于可用于训练的 Rollout（已支持 Terminus-2、Claude Code 与 Stirrup 系列轨迹），缺失原始工具定义、返回或必要推理字段的条目会记录跳过原因。读取 manifest 的计数和 `skip_reasons`。[SFT 格式规范](https://gitlab.sh.sensetime.com/agent_data/tasks/harbor_task_registry/-/blob/main/docs/sft_trajectory_format.md)

先 `GET executions/{id}/exports` 查看持久状态。状态为 `ready` 且快照仍有效时下载 `executions/{id}/exports/manifest/download`，按 manifest 的 `shards` 下载全部分片。每份文件按回执或 manifest 中的 SHA-256 校验。返回链接只用于同一部署的 API。

```bash
python3 scripts/envhub.py get "executions/${job_id}/exports/manifest/download" --output manifest.json --sha256 "$manifest_sha256"
python3 scripts/envhub.py get "executions/${job_id}/exports/${shard_id}/download" \
  --output shard.jsonl --sha256 "$shard_sha256"
```

保存选择先 `POST preview`，再将同一正文发给 `POST jobs`。正文含 `name`、`version`、`combine` 和 `rules`。常用规则为 `{"filters":{"release":"<digest>"},"sample":{"mode":"count","value":100,"seed":"42"}}`，外层 `combine` 用 `union`。在 `GET jobs/{id}` 显示 `complete` 后，可调用 `POST jobs/{id}/exports` 传 `{"kind":"meta"}` 或 `{"kind":"files"}`。用 `GET jobs/{id}/exports?kind=...` 等到完成，再 `GET jobs/{id}/download?kind=...`。共享存储上的 Meta 引用要求下游能访问相同 AFS 路径。跨环境请选择完整文件包。若需删除本人不再需要的名单作业，调用 `POST jobs/{id}/remove`（传 `{}`，`export` scope）。

从 Rollout 难度保存名单时，先 `GET executions/{id}/difficulty` 核对覆盖率、有效样本数和阈值（连续分值或单次 rollout 可在 `filters` 中设 `band_metric: "mean_score"` 并使用 `score_min`/`score_max` 区间筛选）。再以返回的 `snapshot_id` 和 `filters` 连同 `dataset_digest`、`difficulty_name`（或旧格式的 `name`、`version`）发给 `POST executions/{id}/difficulty-lists`。保存后用 `GET jobs/{id}/task-list` 下载名单。难度依据该运行的任务版本、模型及配置。

## 数据导入

1. 查询 `session` 可用 Domain。路径使用服务端可访问的共享目录，负责人由服务端按个人 API Key 关联到账号。
2. Meta 导入先 `POST imports/previews`，正文示例 `{"source_path":"/mnt/afs/.../meta.json","input_type":"meta","classify":false}`。明确需要调用分类模型时选择 `true`。轮询 `GET imports/previews/{id}` 至 `ready`，取 `source_digest` 和全部分组。
3. `POST imports` 提交 `request_id`、`source_path`、`collection_id`、`source`、`input_type`（可选布尔值 `auto_exclude_invalid`，默认 `false`；设为 `true` 时在无网络或环境阻断且至少保留 1 条通过任务时自动剔除确定不合格任务），Meta 另带 `preview_id`、`source_digest`、覆盖全部分组的 `group_labels`。分组键是预览返回的名称，值形如 `{"domains":["<站点允许的Domain>"]}`。当 `meta.json` 含多个数据集分组（分组数 `> 1`）时，服务端会自动拆分为多个独立数据集导入任务，每个数据集命名为 `<collection_id>--<分组key>`（响应含 `split_count` 与 `jobs` 列表，各子集拥有独立导入 ID、MR 及入库确认条目）；仅含单分组的 `meta.json` 保留原 `collection_id`。Harbor 任务目录使用 `input_type="tasks"` 和目录路径。版本由平台自动分配，镜像凭据等可选字段以线上 OpenAPI 为准。
4. 查 `GET imports/{id}`、`GET imports/{id}/logs?after=0&limit=200`、下载 `GET imports/{id}/ci-report?kind=json|csv|failed` 看进度与校验报告。新导入在上传 AOSS 前由后台完成全量校验：若状态停在 `awaiting_confirmation`，核对报告后按用户明确指令调用 `POST imports/{id}/resolve-validation`（正文含 `{"confirm":true,"report_digest":"<64位摘要>","request_id":"<幂等标识>","policy":"invalid-only"|"passed-only"|"retry-failed"}`）或 `POST imports/{id}/close`（正文 `{"confirm":true}`）。已有本仓库 GitLab 数据 MR 可 `POST imports/link-mr`，正文示例 `{"mr_url":"!50"}`，服务会复用已有记录。
5. 导入通过后台校验后签发 Ed25519 回执并创建候选 MR，GitLab 运行轻量 `release_plan + release_verify` 门禁。CI、人工审批和正式库收录分别核对，正式版本以主线同一清单摘要为准。

## 状态与重试

用 5–10 秒作为状态轮询起点。读取遇到 `429` 或暂时性 `503`（如 `worker_unavailable`、PG 连接池繁忙 `service_unavailable`）时退避。运行提交和导入重试使用原请求文件。计划、预览、控制和导出有各自的持久状态，先读现有结果再处理超时。接口错误里的 `request_id` 用于排障，提交正文里的是幂等标识。遇到成功发布或状态不明确时，保留返回的 ID 和证据。

客户端的 `--output` 适用于下载，目录须存在，已有文件会保留。使用 `--sha256` 时只有校验通过才发布本地文件。请求正文使用 UTF-8 JSON 对象文件，控制接口可省略 `--body` 发送 `{}`。
