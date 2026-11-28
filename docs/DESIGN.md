# Dispatching-Spawn 技术设计

Hermes Kanban 持久会话路由补丁的技术说明：架构、生命周期、与原生的差异、核证结论与验收状态。原始设计文档（内部）不随仓库分发；本文件是它的公开技术版。

## 1. 目标

任务卡按约定进入指定项目会话执行并保留全部历史；任务结束后该会话可继续人工使用；同项目后续新卡继续进同一会话。无 `Session:` 头的卡完全维持原生行为（每次执行新会话）——两个世界互不影响。

## 2. 已定决策（实现依据）

| # | 决策 | 实现落点 |
|---|---|---|
| D1 | 纯源码补丁，不做插件 | `git format-patch` 序列 + manifest |
| D3/D4 | 不改卡片 UI；会话指定写在任务描述头部 | `parse_session_header`：精确格式 `Session: <名称>`，区分大小写、行首无空白 |
| D5 | `assignee` 决定 profile；`Session:` 只在该 profile 域内解析 | 预留键 `(profile, route_key)`；解析走 owner 的 authority store |
| D6 | 未指定卡零回归 | `run_task` 与 `_dispatch_lane_task` 对无头卡走原路径，逐字节不变 |
| D7 | 名称存在且唯一→复用；不存在→新建可见持久会话 | `resolve_titled_session`（原生基础件）+ `create_local_session` + `title_new_session` |
| D8 | 同名多条→停下报歧义，不猜 | `title_holder` 探测（含归档行），压缩续接祖先豁免；`session_route_ambiguous`/`session_route_archived` 拒绝 |
| D9 | 历史共享、控制逐次绑定 | 执行 policy 冻结到 run（`route_bound` 事件 + `task_runs.metadata`），不写进会话 |
| D10/D11/D12 | 派发准入阶段检查占用并原子预留；冲突卡保持 ready 不烧预算 | `_session_route_admission`（claim 前）+ `RouteReservations.try_reserve`（BEGIN IMMEDIATE） |
| D13 | 首次受理冻结"本次执行→实际会话 ID"；描述改名只影响下一次 | 冻结按 `(task_id, run_id)` 查询，重连沿用 |
| D14 | 会话提交队列保留为第二道防线 | 不改 `session_authority.submit`；`_record_worker_result` 释放后由队列串行化后继 |
| D15 | 会话删除→下次执行新建同名 | `resolve_titled_session(missing_ok)` 查无 → 新建 |
| D16 | 停用/失效绝不静默回落 | 受理层 `session_route_mismatch` 拒绝 + 部署层 `verify.py` |

## 3. 架构

三个插入层 + 一个共享预留域：

```
1) dispatch 准入门（hermes_cli/kanban_db_dispatch.py::_dispatch_lane_task）
   guard 通过后、claim 之前：
   解析卡描述 → 无头：原路径（不碰任何新状态）
                格式错：skipped_session_route 事件 + 保持 ready
                有名：RouteReservations.try_reserve（原子查+写）
                  被占 → skipped 事件（含占用者）+ 保持 ready（不认领/不烧预算）
                  预留成功 → claim；claim 输了 CAS → token 释放
                  claim 成功 → bind_attempt（run_id+claim_lock 绑上预留）
   workspace/spawn 失败（run 已终态）→ 按_attempt 释放

2) owner 受理（gateway/session_kanban.py::run_task 路由分支）
   复核预留（marker 已在=已受理过的重试可豁免；否则 verify_attempt 不匹配即拒）
   冻结查询命中（重连）→ 会话仍在则恢复（policy 从冻结恢复）；消失 → session_route_vanished 停下告警
   首次受理 → build_kanban_policy（含原生 claim 校验）→ 解析/新建会话 →
              归一登记 bind_session + 会话 ID 交叉复核（防名称/续接绕过）→
              冻结写入（route_bound 事件 + task_runs.metadata，含 asdict(policy)）
   card 标记带 db 路径（kanban_card_v1['db']）供执行注入定位

3) 执行注入（gateway/session_managed_worker.py::managed_policy + session_ingress）
   admission payload 带 kanban_card_v1 且会话存量 policy 无 kanban_json
   → routed_kanban_policy(row)：从板库读冻结 policy → restore_policy → 注入
   普通人工 turn（无卡标记）→ 会话自己的 policy → 原生路径
   冻结读不出 → AuthorityRefusal('session_route_policy_unavailable')，fail-closed

预留域（hermes_cli/kanban_session_route.py::RouteReservations）
   一个 SQLite 文件（HERMES_KANBAN_ROUTES_DB 可钉，默认 <HERMES_HOME>/kanban-routes.db）
   跨板共享（键含 profile + 路由名）；BEGIN IMMEDIATE 原子写；token CAS 释放
   每个板的 dispatcher tick 里 sweep_board 清死预留（run 终态/消失，或未绑定的预留超时）

释放路径：
   正常完成 → _record_worker_result 内 release_route_after_result（worker 自己写，turn 已结束）
   取消/崩溃/超时 → run 终态 → dispatcher sweep
   启动失败 → dispatch 侧失败分支立即释放
```

## 4. 关键语义

- **幂等键仍按 attempt**：request_id 不变（`kanban:[board,task,run]`）；重试同 attempt 恢复冻结会话与 admission 回执，绝不误用他卡回执
- **预留释放与"真正死亡"**：worker_result 写入发生在 `_TURNS_DONE` 之后（turn 流真正结束）；任务标 done 但执行进程未退的窗口由会话提交队列串行化兜底（D14）；崩溃场景预留由 sweep 在 run 终态后清除
- **重连发现冻结会话消失**：不自动迁移（防重复执行副作用），`session_route_vanished` 拒绝，交人工决策（此情景与"下次新执行发现删除→新建"是两个不同情景）
- **歧义规则覆盖原生**：原生 resolver 是"最新续接优先"；补丁规则更严——除压缩祖先外的同名行（含主动归档）即拒绝

## 5. §6 核证关口结论（开发前核证，2026-11-28 实读基线 8fc037444731）

| 关口 | 结论 |
|---|---|
| 6.1 归档行为 | `resolve_by_title` 底层与 `title_holder` 已实读：主动归档行在标题解析时被跳过、`title_holder` 不过滤归档——歧义探测可用。归档最终处置（拒绝始终 or 释放名称）**待项目侧裁决**，v0.1 取保守拒绝 |
| 6.2 删除与重连 | 两情景分离实现：下次执行查无→新建（D15）；已冻结 run 重连查无→停下告警。后者待项目侧确认 |
| 6.3 策略生命周期（最高风险） | **已核证并按缝实现**：执行帧 policy 从会话冻结存量恢复（`policy_for_source`→`adapter.policies`）；`bind_worker_context` 对无 kanban_json 的会话静默跳过 → 补丁改为按 admission 的 `kanban_card_v1` 标记 + run 冻结 policy 注入（`managed_policy(row)`）。冻结往返（asdict→JSON→restore_policy）有测试实证。人工续聊零残留（执行 policy 不写会话） |
| 6.4 停用语义 | `dispatch_in_gateway=false` 只停该 gateway 的自动 dispatcher；CLI 手动 dispatch / dashboard 直调 / standalone daemon 不受它控制。补丁准入语义在 `dispatch_once` 共用路径上，上述入口实际全部继承 |
| 6.5 fail-closed | 三层：受理层预留不匹配即拒（不回落）；执行注入读不出冻结即拒；部署层 `verify.py` 哈希检查（补丁之外的独立检查，升级覆盖后退出非零） |
| 6.6 未实证表述 | 未依赖（调度周期 60s、scratch 清理、产物保全、worker 会话命名规则均不作实现依赖） |

## 6. 测试与验收状态

已验证（本机，基线 8fc037444731，Python 3.14.9）：

- **44 项补丁测试通过**：头解析 12、预留域 12、板库冻结辅助 6、执行注入 3（含冻结 JSON 往返 + fail-closed 拒绝）、dispatch 准入集成 11（真实 SQLite 板库 + dispatch_once：空闲预留/占用跳过/格式错跳过/claim 丢失释放/spawn 失败释放/dry-run 只读/sweep 清死预留/混合卡并行）
- **原生回归**：触碰模块的 10 个原生测试文件 74 通过；3 个失败（`test_kanban_worker_spawn_toolsets`）经装机仓基线对照为环境固有失败（同一测试在未打补丁的基线上同样失败），非补丁引入

未验证（如实声明）：

- **整机验收未执行**：真实 gateway 起卡→受理→worker 执行→完成释放→人工续聊的全链路（设计 §9 验收矩阵）按项目流程须在方案确认后执行，本版未做
- 网关重启中途恢复的各故障点、同卡重跑的端到端幂等、多板真实并发

## 7. 升级与重适配

`hermes update` 覆盖源码 → 补丁消失。处置流程：升级后跑 `scripts/verify.py`（未过即停用指定会话卡的自动派发）→ 参照本仓重适配（新基线上重放补丁、修复冲突、重跑测试、更新 manifest 与版本号）。上游同族动向（#143842 会话恢复 FR、PR #75951 --resume fail-open、#96683 Project Workspace 提案）持续观察：官方合并等效功能后按三分支流程处置（已修等效→退役补丁；未修→重适配）。
