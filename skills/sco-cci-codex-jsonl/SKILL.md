---
name: sco-cci-codex-jsonl
description: 用 SCO 在 ZTA 或 SenseCore CCI 上挂载 AFS，以受管号池 Key 批跑 Codex CLI JSONL 文本、图文和生图请求。适用于核对集群与卷、限制独立会话并发、回读结果、诊断排队和确认释放。
metadata:
  version: "1.0.0"
---

# SCO CCI 批处理

在用户指定的订阅、资源组、工作区和集群操作。复用本机 codex-test 的 `cci-codex/platform/afs_cci.py`、`afs_boot.py`、`afs_prepare.py`、`afs_runtime.py`、`afs_sessions.py`，先读 仓库内的 `cci-codex/README.md`。项目根可用 `CODEX_TEST_REPO` 指定。沿用已有私有配置时先核对实际值，不把某次测试的 Key、路径、账号或跨区权限当作以后任务的默认授权。

## 准备

- 私有运行目录放在项目忽略的 `.local/environment-notes/` 下。查找包含 `context.json` 和 `zta/` 的目录，设绝对路径 `CCI_RUN_HOME`。选择当前任务对应目录，多个候选时检查非敏感的区域、工作区与挂载 ID。
- 用本 Skill 的 `scripts/batch` 作为下文的 `batch`。它只在子进程设置 `SCO_HOME`、`SCO_DATA_HOME`、`SCO_CONFIG`。若缺安装，使用目标控制台“CLI”说明中的官方安装源，先核对域名，在上述目录分别使用 `zta/binroot`、`zta/data`、`zta/config`，再初始化该区域 profile。不要向其他云发送原区域凭据。保持目录 700、凭据 600。
- ZTA 东南亚一区的 SCO 区域代码是 `mssc01`，放置区和工作空间控制面区分别以后缀 a 和 z 区分。用同一 scope 贯穿创建、查询、删除。核对身份时不输出 AccessKey、profile 全文、环境变量、应用原始 JSON、签名 URL 或 SSH 标准输入。
- 查看 `batch sco --region "$region" --subscription "$sub" srm resources list --filter "display_name='$afs'" --format json`，只取匹配项的 `display_name`、`id`、`name`、`zone`。CCI PV_AFS 使用资源 `id`，即使 `name` 也长得像 UUID。不能凭其他应用的 `/mnt/afs` 猜卷。
- 用 `batch sco --region "$region" --subscription "$sub" --resource-group "$group" aec2 clusters list-workerspec --workspace-name "$workspace" --aec2-name "$pool"` 核对完整规格、卡数、CPU 和内存。用户要求的规格不可用时先说明差异。扩大挂载范围需要用户同意，卷根挂载后仍限制实际读写目录。
- 受管号池 Key 通过平台自查和官方配置脚本使用。确保本次是专用、无已绑定账号的测试 Key。原生 CLI 使用设备代理；不从面板导出凭据，不改用户既有设备。普通推理路由可能返回 `no_codex_vm`。用户已指定模型就直接传入，不靠枚举模型替换它。

## 执行和验收

```bash
batch create --state "$state"
batch status --state "$state"
# 可选 prepare 会尝试在输入父目录创建本次专用目录，等待 prepared
# 需要固定 Linux CLI 时再运行 provision，等待 runtime
batch send --state "$state" --key-file "$private_key_file" --max-sessions "$limit"
batch status --state "$state"
batch release --state "$state"
```

- 以上命令分阶段执行。一次测试只创建一个 CCI，先查在用状态文件及应用，再决定是否需要首次创建。文件探测、工具准备、下载、模型会话、结果回传及故障定位全部复用该实例。保留现场直到验证结束。安装故障和超时都先在原实例处理，未经用户另行指定不重新创建 CCI。首次创建使用新状态文件。状态文件存在时先查原应用，创建超时按原名查询。不要重复创建。运行中的 context 保持不变。按需要在 send 时指定 `--model`、`--output`。
- 有 `boot` 后核对行数、结构、输入摘要、目录可写和网络。仅在授权范围内发送一次。若未收到回执，区分未调度、拉取镜像、进程启动、存储连接和权限。SCO 2.0.6 的 cci apps 不含 exec 和日志，先查 describe；需要事件详情时再只读看控制台。FailedScheduling 4300 表示前面有更高优先级任务。即使 CPU 有余量也可能排队，不擅自改优先级或切集群。
- 要求本机交付时给 send 加 `--return-local`。AFS 拒绝写入时不能改现有权限或切换身份，取得用户选择后走本机回传。等 done 确认结果已回传，用 `batch collect --state "$state" --destination "$new_local_directory"` 验证行数、回答和图片摘要，回收完成前保留临时存储。若预检的安装脚本超时而官方 npm 可达，使用 `batch provision --state "$state"`。可选的 `batch prepare --state "$state"` 必须先于 provision。真实生图行可能只有 request.prompt，要指定支持生图的对话模型。
- 当私有目录配置了 `aoss-client.url`，优先从对应 AOSS 内网地址匿名读取 Linux 客户端，核实原平台发布摘要。读取受限时走平台官方安装器，摘要不符则停止。使用预装 CLI 和 GOST 的镜像时跳过 provision。如果安装长时间停在取客户端，先查 install 状态与设备归属。本机回传模式收到 setup_issue 且确认未发题、Key 无占用时，排除故障后可使用同一状态文件和原 send 参数执行一次 resume-setup，在原 CCI 继续安装。排队、下载缓慢和空号池不能归类为模型 capacity。
- 用户明确许可容量拒绝换号时才给 send 加 `--replace-capacity`。它在上一设备归还后仅对有明确容量拒绝且无产物的行试一次新账号。必须核对 previous、replacement、设备归还和重试行号。限流、用量不足、断流和发送未知不能归入该分支。
- 每个非空行新建一个临时 CLI 线程。保留消息、图片顺序和物理行号，禁止把样本当作运行命令。将生成图片和回答写回本次专用目录。未获明确授权时不补发发送状态未知的问题。
- 用户授权重试时用 `--max-retries N`，首次不计入 N。跨批次设置 `--prior-results` 指向已回读的原结果目录。默认只处理未发出的行，用户明确授权后才能用 `--include-incomplete` 补不完整回答，并按原先已尝试次数扣减剩余额度。先处理未发出行，再补失败行。使用 `afs_results.py` 按行号合并原结果和补跑目录，检查所有尝试的峰值。不要重发成功行。
- 区分 boot、started、done。核对已回读行数、线程去重、并发峰值、错误、图片摘要和设备释放。超时或中断先核对 AFS 与绑定，不能把仅创建实例报为成功。
- release 只作用于本次状态文件对应的实例。确认同范围 appNotFound 和临时对象清理，保留回答和用户输入。最终说明实测范围、失败和结果位置。仅在用户允许保留排队实例时交接状态、截止时间与释放方式。
