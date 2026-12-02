[English](README.md) | [简体中文](README.zh-CN.md)

# Hermes-Patch.Dispatching-Spawn

给 Hermes 原生 Kanban 增加**持久会话路由**：任务卡可以指定一个具名持久会话来执行——任务历史全部留在该会话里，任务完成后可以继续人工使用，同项目的后续新卡继续进同一会话。无指定的卡**完全保持原生行为**（每次执行新建 worker 会话）。

- 上游基线：[NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) `v0.23.4` @ `8fc037444731`（见 `patches/manifest.json`）
- 形态：纯源码补丁（`git am` 应用），不引入第二个插件开关
- 状态：**v0.1.4**——新增认领前预压缩维护层：owner 侧 watcher 在派发前按真实投影字节（帧/日志/回执三层，非 token 估算）预检路由会话，超限会话经原生 `session.mutate(compress)` 通道压缩，期间卡保持 `ready`（不 claim、不烧执行预算）；维护连续失败 3 次将卡置 `blocked` 并落 `maintenance_required` 事件——维护预算与任务失败预算独立。82 项单元/集成测试通过；完整因果链已在隔离多 profile 网关端到端验证（mock 模型——真实模型压缩质量不在覆盖内）。v0.1.3 使具名会话获得稳定 cwd（v0.1.2 修复无头卡受理崩溃；v0.1.1 修复预留域路径分裂）；剩余项见[已知限制](#已知限制-v014)

## 用法

在任务卡描述的**第一行**（到第一个空行为止的头部区）写：

```text
Session: GW宣传设计

（以下是任务正文……）
```

行为：

| 情形 | 处理 |
|---|---|
| 头部无 `Session:` | 原生行为，零影响 |
| 指定名称，该 profile 内唯一活跃匹配 | 复用该会话（压缩续接 `"#N"` 视为同一逻辑会话） |
| 指定名称，不存在 | 新建普通**可见**持久会话（以该名称命名） |
| 同名多条（非压缩续接） | 停下报歧义，不猜（比原生"取最新"更严） |
| 同会话忙（正在执行或已预留的 attempt） | 卡保持 `ready`，不认领、不 spawn、不进 running、不烧预算；板上记录 `skipped_session_route` 事件，下个派发周期重查 |
| 格式错误（空值/多个不一致头） | 卡不动 + 明确报错事件 |

`Session:` 解析为**精确字符串匹配**，区分大小写、行首无空白，不做自然语言推断。

## 安装

```bash
./scripts/apply.sh            # 默认 ~/.hermes/hermes-agent；或传你的 Hermes 检出路径
./scripts/apply.sh /path/to/hermes-agent
```

脚本会：核验检出在钉定基线上且目标文件无本地修改 → `git am` 应用补丁序列 → 逐文件哈希核验（`patches/manifest.json`）。应用后**重启 Hermes gateway** 才会加载补丁代码。

## 验证

```bash
# 部署层 fail-closed 检查：所有补丁文件的 SHA-256 与 manifest 一致
./scripts/verify.py
./scripts/verify.py --hermes-root /path/to/hermes-agent

# 测试（在已应用补丁的 Hermes 检出上跑）
cd /path/to/hermes-agent
python3 -m pytest tests/hermes_cli/test_kanban_session_route.py tests/hermes_cli/test_kanban_dispatch_session_route.py
```

`verify.py` 退出非零 = 补丁不在位（例如 `hermes update` 覆盖了源码）。**这是停用信号的检查**：补丁失效后原生不识别 `Session:` 头，指定会话的卡会静默按原生新会话派发——升级后请先跑 `verify.py`，未通过则停止自动派发指定会话的卡（本补丁的 fail-closed 语义在受理层也内建：预留不匹配直接拒绝，不回落）。

## 回退

```bash
./scripts/rollback.sh         # git am --abort（半应用）或回退补丁提交到基线
```

## 机制（速览）

```
卡(ready) → dispatch 准入门 → claim → spawn 递交员 → owner 受理 → 会话执行 → 释放
              │                                        │                │
              ├─ 原子预留（跨板共享的 kanban-routes.db，   ├─ 复核预留      ├─ worker 完成时释放
              │  键 = profile + 路由名，token CAS）        ├─ 解析/新建会话 ├─ dispatcher sweep 兜底
              └─ 冲突 → 保持 ready + skip 事件             └─ 冻结绑定到 run
```

- **维护门（v0.1.4）**：派发前 owner 侧 watcher 直读会话存储的投影字节（不经 worker RPC——8 MB 帧上限会在预检自身重现），超限会话在多 profile 密钥 scope 内经原生 mutate 通道压缩，门（routes 库的 `maintenance_reservations` 行）持卡 `ready`；压缩达标复检释放后下个 tick 正常派发，持续失败（3 次）置 `blocked` 落 `maintenance_required` 事件——维护预算不烧任务失败预算
- **历史共享、控制逐次绑定**：需求/讨论/结果留在持久会话；卡 ID、run、claim_lock、工具与预算按本次执行注入（冻结到 `task_runs.metadata`），任务结束不留控制权残留，人工续聊不受影响
- **重试幂等**：同一 attempt 重连沿用冻结的会话 ID；冻结会话消失时停下告警（不自动迁移，防重复执行副作用）
- 详细设计：`docs/DESIGN.md`

## 已知限制 v0.1.4

- **v0.1.4 新增（认领前预压缩）**：网关配置 `kanban.precompression` 默认开启（设 `false` 停用）。扫描异常按退避窗口持路（本 tick fail-closed）。已知缺口：routes 库在维护读与预留写之间故障的窄窗口内，派发退化为 v0.1.4 前的有界行为（worker 在超限会话上失败、任务自身失败预算生效）——一般情形下读失败预留写同样失败，卡保持 `ready`。
- **验证边界（v0.1.4）**：在隔离多 profile 网关以 **mock 模型**端到端验证——超限检测 → 门跳过 → 原生压缩 → 复检达标 → 释放 → 下 tick 派发 → `done` 且 `consecutive_failures=0`、不新建会话、路由绑定不变、模型流量落在卡的时间窗口内。压缩通过原生授权链；验收轮以真实异常栈逐层驱动了五道独立门（解析路径、LOCAL owner/operator 门、冷历史授权、payload/`expected_generation` 契约、多 profile 密钥 scope），但 payload 采用原生构造器而非逐字段独立证明，**真实模型压缩质量不在覆盖内**。负向路径（维护三次失败 → `blocked`+`maintenance_required`、任务零失败）以真实板事件验证。未执行：压缩后残余超限、活跃网关重启下的租约过期回收、崩溃恢复、与会话名解析的受理路径等价性。

- **v0.1.3 修复**：路由卡新建的具名会话不再把当卡短命 scratch 工作区当作持久 cwd——该目录在卡完成时被清理，人工续聊轮次曾因此被 `workspace_unavailable` 拒绝。稳定 cwd 取 assignee profile 配置的 `terminal.cwd`，经框架的具名 profile 工作区解析器（`_profile_workspace_cwd`）解析；解析不出即受理拒绝（`session_route_workspace_unresolved`），不猜任何目录。既有同名会话的复用不受影响（只读，绝不改写）；无头卡保持原生行为。
- **路由要求具名 profile 配置有效 `terminal.cwd`**：`_profile_workspace_cwd` 按设计排除 `default` profile——分派给 `default` 的 `Session:` 卡在需要新建会话时被受理拒绝；既有同名会话仍可复用（复用分支先于解析器执行）。新建分支上 `terminal.cwd` 未配置或指向不存在目录的 profile 同样被拒，目录日后被删会拒绝下一次新建——既有同名会话仍可复用（复用不重新解析 cwd）。注意「目录存在」不等于长期稳定：本补丁不检测 `terminal.cwd` 本身位于 scratch 内的情形，也不防止目录日后被删除。
- **验收覆盖（部分）**：端到端主链路已在干净隔离验收机、不设任何 routes-db override 的条件下验证——路由卡完成（worker exit 0）、具名会话只创建一次并被后续同名卡复用、预留随完成与失败重试正确释放、已完成任务的会话可人工续聊且不受任务冻结策略影响。设计文档 §9 矩阵中尚未执行：跨板并发互斥整机用例、B/C 组故障注入用例。50 项单元/集成测试（真实 SQLite 板库）通过，原生 kanban 回归批次无补丁引入的失败。
- **v0.1.2 修复**：`_routed_card_target` 改为按 `header.specified` 过滤——只有正文以 `Session:` 头开头的卡才走路由。v0.1.1 把无头卡的 SessionHeader（name=None）原样透传，`run_task` 对所有卡都进了路由分支并在 `route_key_for(None)` 上崩溃；无头卡在任何 worker 起来之前就烧完了失败预算（由干净验收机上的门槛测试发现）。
- **v0.1.1 修复**：预留域默认路径改经 `kanban_home()` 解析（板库自身使用的共享 Kanban 实例根：`HERMES_KANBAN_HOME` override，否则进程默认根）。v0.1.0 经上下文本地 hermes home 解析，导致 dispatcher 与 owner 受理 handler 看到不同的域文件；显式 `HERMES_KANBAN_ROUTES_DB` 钉定保持原优先级。
- 归档会话处置（仅归档匹配存在时拒绝 `session_route_archived`）为保守实现，最终语义待项目侧裁决
- 跨板互斥依赖各板 dispatcher tick 的 sweep 清理死预留；某板 dispatcher 长期停止时其预留会滞留（不影响正确性，只影响该路由名的释放时效）
- 本补丁只保证 `dispatch_once` 共用路径的准入语义（gateway 自动派发、CLI 手动 `hermes kanban dispatch`、dashboard 直调入口实际全部经过该函数）

## 仓库结构

```
patches/    git format-patch 序列 + manifest.json（基线与逐文件哈希）
tests/      补丁测试（对已应用补丁的 Hermes 检出运行）
scripts/    apply.sh / verify.py / rollback.sh
docs/       技术设计
```

## 许可

补丁代码 MIT（Annipu Technology），见 `LICENSE`；上游 Hermes 为 MIT（Nous Research），见 `NOTICE`。本仓库不再分发上游源码树，应用补丁需要你自己的基线检出。
