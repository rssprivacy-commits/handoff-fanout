# sidecar 变更者普查表 — Phase 1a 交付物一

权威规格 = `audits/hf-v2-evolution-design.md` v3.3 §1.2（机器化五步法）+ §6（1a scope）。本表是
verify 语义（per-file-kind × covered-op 三态，见 AC-1）的公理基础：一个 kind 的三态判定完全由
「这个 kind 在下表里是否每个可能写者都已 covered」决定，不靠猜测。

## 方法（§1.2 五步）

1. **写入 primitive allowlist**：`atomic_replace` / `write_with_fsync` / `atomic_create` /
   `O_APPEND` / `.write_text(` / `.write_bytes(` / `os.replace(` / `os.rename(` /
   `shutil.(move|copy*|rmtree)` / `open(...'w'|'a'|'wb'|'ab')` / `.unlink(` / `.touch(`（python）；
   `mv`/`tee`/`touch`/`>`/`>>`（bash）；`writeFileSync`（node）。
2. **扫描范围**：`src/` 全量 + `install/*.sh` + `extension/src/*.ts`。
3. **out-of-band 写者类别**：prompt/brief 教会话（AI agent）用裸 shell 命令自己写的文件——按
   **filename 级**恒判 UNVERIFIABLE，不管 python 侧有没有 facade。
4. **普查自证**：宽模式（idiom 全集，见下）与窄模式（本表 in-scope 清单）双跑 diff，见 §5。
5. 产物即本文件：封闭 in-scope 清单 + kind 枚举 + 每 kind 可能写者集合 + verify 的 expected 计算
   来源 + `atomic_replace` temp 路径归一化规则。

## 1. in-scope 写者（1a 迁移对象 = dump.py + spawn.py，仅此两个模块）

设计 §6 non-goals 明示「不接其余写者（1b）」——下面只有 `dump.py` / `spawn.py` 的调用点在 1a
真正接入 facade；其余模块（含 out-of-band）只在 §3 表里作为「该 kind 是否 UNVERIFIABLE」的判据
出现，代码不动。

### 1.1 kind 枚举 + 可能写者集合（封闭分类学）

`kind` 是 verify 判定的最小粒度单元，按「sidecar 在协议里的角色」命名（与物理目录/后缀绑定，与
task-id 无关——task-id 是 relpath 的变量部分，不是 kind 的一部分）。

| kind | relpath 模式 | create/update 写者 | delete 写者 | 1a 判定 |
|---|---|---|---|---|
| `queue.md` | `queue/<task>.md` | dump.py（`atomic_replace`，含 batch sub-task / fan-in 复用同 kind） | （从不删） | **covered** |
| `queue.uri` | `queue/<task>.uri` | dump.py, spawn.py（`atomic_replace`） | dump.py, spawn.py（`ledger_unlink`） | **UNVERIFIABLE**（实施期修正：launcher `install/auto-continue.sh` `mv "$URI_FILE" "$LAUNCHED_FILE"` 消费该文件、且失败/重试路径 `mv "$LAUNCHED_FILE" "$URI_FILE"` 会写回——python facade 覆盖 create/update/delete 三侧，但 launcher 的 mv 既读又写同一 relpath，是第四个不受 python facade 管辖的写者，故整个 kind 恒 UNVERIFIABLE，混合所有权同 `queue.heartbeat`） |
| `queue.singlepane` | `queue/<task>.singlepane` | dump.py（`write_text`→`ledger_write_text`）, spawn.py（`atomic_replace`） | dump.py, spawn.py（`ledger_unlink`） | **covered** |
| `queue.done` | `queue/<task>.done` | dump.py（`touch`→`ledger_touch`） | （从不删；终态） | **covered** |
| `queue.BLOCKED.md` | `queue/<task>.BLOCKED.md` | dump.py（2 处 `write_text`→`ledger_write_text`：`write_active_dump` blocked 分支 + `_write_worktree_block`） | dump.py（2 处 `ledger_unlink`：active-supersede + `_write_worktree_block`） | **covered** |
| `queue.heartbeat` | `queue/<task>.heartbeat` | **out-of-band**（`templates.py:279` 教 AI session 裸 `touch`） | dump.py（`ledger_unlink`，终态清理，2 处） | **UNVERIFIABLE**（create 侧不可判） |
| `ack.worktree` | `ack/<task>.worktree` | dump.py, spawn.py（`atomic_replace`） | spawn.py（`ledger_unlink`，rollback） | **covered** |
| `ack.queued` | `ack/<task>.queued` | dump.py（`write_text`→`ledger_write_text`） | dump.py（`ledger_unlink`，经 `handle_cleanup_orphan`） | **covered** |
| `ack.singlepane_busy` | `ack/<task>.singlepane_busy.txt` | dump.py（`write_text`→`ledger_write_text`） | （从不删） | **covered** |
| `ack.old_ready` | `ack/<task>.old_ready` | dump.py（`write_with_fsync`，经 `atomic.py` chokepoint） | dump.py（`ledger_unlink`，经 `handle_cleanup_orphan`） | **covered** |
| `ack.spawned` | `ack/<task>.spawned` | **out-of-band**（`install/auto-continue.sh` bash 直写，1b） | dump.py（`ledger_unlink`，经 `handle_cleanup_orphan`） | **UNVERIFIABLE** |
| `ack.submitted` | `ack/<task>.submitted` | **out-of-band**（同上，bash，1b） | dump.py（`ledger_unlink`，经 `handle_cleanup_orphan`） | **UNVERIFIABLE** |
| `launched` | `launched/<task>-*.txt` | **out-of-band**（bash 直写，1b） | dump.py（`ledger_unlink`，经 `handle_cleanup_orphan`，一次调用可覆盖多个 launched 文件） | **UNVERIFIABLE** |
| `batch.manifest` | `batches/<batch>/manifest.json` | dump.py（`write_with_fsync`） | （从不删） | **covered** |
| `batch.fanin_blocked` | `batches/<batch>/_fanin_blocked` | dump.py（`write_text`→`ledger_write_text`） | dump.py（`ledger_unlink`） | **covered** |
| `batch.sub.done` | `batches/<batch>/<sub>.done` | dump.py（`write_with_fsync`） | （从不删） | **covered** |
| `batch.sub.blocked` | `batches/<batch>/<sub>.blocked` | dump.py（`write_with_fsync`） | （从不删） | **covered** |
| `batch.sub.heartbeat` | `batches/<batch>/<sub>.heartbeat` | **out-of-band**（`templates.py:522` 教 AI session 裸 `touch`） | dump.py（`ledger_unlink`，2 处：batch-done / batch-blocked 终态清理） | **UNVERIFIABLE** |
| `batch.sub.env` | `batches/<batch>/<sub>.env` | dump.py（`write_role_env`→`atomic.write_with_fsync`，实施中补发现，原始 grep 漏记在 kind 表但未漏调用点） | （从不删） | **covered** |
| `batch.fanin_env` | `batches/<batch>/fan-in.env` | dump.py（同上，`write_role_env` 第二调用点，task=batch_id） | （从不删） | **covered** |
| `batch.corrupted` | `batches/<batch>/_corrupted` | dump.py（`load_manifest` 内 `atomic_create`，manifest.json JSON 解析失败时的哨兵） | （从不删） | **covered**（`cfg` 未传入时——即 `watchdog.py` 1b 调用路径——静默跳过埋点，不影响主流程） |
| `batch.fanin_triggered` | `batches/<batch>/_fanin_triggered` | dump.py（`trigger_fan_in_if_ready` 内 `atomic_create`，一次性触发哨兵） | （从不删） | **covered** |

**实施期修正说明**：上述 4 个 kind（`batch.sub.env`/`batch.fanin_env`/`batch.corrupted`/`batch.fanin_triggered`）在初版普查（§3 自证 diff）时已被 grep 捕获到调用点（`write_role_env`/`load_manifest`/`atomic_create` 均在最初的 `atomic_replace|write_with_fsync|atomic_create` 全量列表里），但写 kind 枚举表时遗漏——这是「grep 捕获了调用点 ≠ 分类学已完整归类」的真实教训：自证 diff 只保证「没漏调用点」，不保证「每个调用点都归对了 kind」。实现阶段逐个 call site 过一遍时补上，未影响 unlink/write_text/touch 的 16+9 计数（这 4 个都是 create/update 侧，走既有 atomic.py chokepoint，不占 unlink/write_text 迁移清单名额）。

**「混合所有权 kind」= `queue.heartbeat` / `batch.sub.heartbeat` / `ack.spawned` / `ack.submitted` /
`launched` / `queue.uri`**：前五者 delete 侧被 dump.py 的 in-scope facade 覆盖，但 create 侧的
可能写者里有一个 out-of-band/1b 写者；`queue.uri` 是另一种混合形态——create/update/delete 三侧
全被 python facade 覆盖，但 launcher（`install/auto-continue.sh`，out-of-band bash）在 dispatch
时 `mv` 走它、在 defer/retry 路径又 `mv` 回来，是第四个不受 python 管辖、且会**改写 relpath 本身**
的写者——按 AC-1 规则，只要一个 kind 存在**任一** uncovered 可能写者，整个 kind 恒
`UNVERIFIABLE`（不猜 provenance；不因为「python 侧三态都能看见」就升级为 OK/DEGRADED）。

### 1.2 显式排除（不进 1a 账本，理由记录 — 不是遗漏，是 scope 决策）

| 对象 | 出现位置 | 排除理由 |
|---|---|---|
| `*.handoff.code-workspace`（singlepane `ws_file` / worktree `cws`） | `dump.py:616`（`write_text`）/ `spawn.py:459`（`atomic_replace`）/ `spawn.py:281`（`unlink`，`_rollback`） | 这是 VS Code 编辑器读的**载荷文件**，不是 watchdog/闸解析的协议判定 sidecar（AC-1 的「sidecar 变更事件」指协议状态，不指编辑器 payload）。unlink 调用点仍按 §2 规则迁移到 `ledger_unlink()`（facade 统一），但传 `ledger=None`——即「migrate 调用点」与「migrate 语义」分开处理。 |
| `_recovery/orphans-<ts>.json` | `dump.py:2066`（`write_text`） | **跨项目全局文件**（`handoff_root() / "_recovery"`，不挂在任何单一 `<project>/`），不吻合本账本「每项目一本」的模型；且是操作员触发的诊断快照，非协议状态。留作 uncovered，不建 facade 调用。 |

## 2. `atomic_replace` temp 路径归一化规则（verify 实况扫描必须遵守）

`atomic.atomic_replace` 写入时会先建临时文件 `{parent}/.{name}.tmp.{pid}.{monotonic_ns}`，
`os.replace` 成功后临时文件消失；失败路径会 `tmp.unlink()`。**任何真实文件系统扫描（verify 的
"actual" 侧）在 glob 一个目录寻找某 kind 的候选文件时，必须用正则
`^\.(?P<name>.+)\.tmp\.\d+\.\d+$` 排除匹配到的条目**——它们是握手窗口内的瞬态产物，从未被
任何 kind 的「稳态」认领，把它们计入「多出（extra）」是假阳性。`ledger.py` 的 `_scan_actual()`
落这条规则。

## 3. 普查自证（DoD 硬项：宽窄双跑 diff）

**窄模式**（本表 §1.1 in-scope 清单，仅 `dump.py`/`spawn.py`）用的具体 grep：

```
grep -n "atomic_replace(\|write_with_fsync(\|atomic_create(\|\.unlink(\|\.write_text(\|\.write_bytes(\|\.touch(\|os\.replace(\|os\.rename(\|shutil\." src/handoff_fanout/dump.py src/handoff_fanout/spawn.py
```

结果：`atomic_replace` 24 处 / `write_with_fsync` 4 处 / `atomic_create` 2 处 / `unlink` 16 处
（dump.py 13 + spawn.py 3）/ `write_text` 8 处（全部 dump.py）/ `touch` 1 处（dump.py）/
`write_bytes` 0 / `os.replace` 0 / `os.rename` 0 / `shutil.*` 0（后三者在 dump.py/spawn.py
完全不出现——两个模块的所有写操作只经三个 `atomic.py` chokepoint + 裸 `unlink`/`write_text`/
`touch`，没有第四类原语）。

**宽模式**（跨全仓 `src/` 用同一组 idiom 扫描，验证 dump.py/spawn.py 之外没有漏判的相关调用）：
额外命中 `os.replace`/`os.rename`/`shutil.*`/`O_APPEND`/`open(...'a')` 分布在
`reclaim.py` / `status_board.py` / `gc_singlepane.py` / `worktree.py` / `retro_gate.py` /
`succession_authority.py` / `codex_audit.py` / `spawner_focus.py` / `heartbeat.py` /
`supervisor/event_log.py` / `memory_baseline.py`——**全部落在 dump.py/spawn.py 之外**，即
1b（其余写者）范围，与 §6 non-goals（不接其余写者）一致，diff 为空（宽模式在 dump.py/spawn.py
内没有多找出任何窄模式漏掉的调用点）。

`extension/src/extension.ts` 的 `writeFileSync`（2 处：`writeReclaimAck` / `writeHostPid`，
kind 分别是 `ack.reclaim_ack` / `ack.host_pid`）与 `install/auto-continue.sh` 的 bash 写点
（`mv`/`touch`/`>`，约 25 处，见设计 §1.3/表）**均为 1b 范围**（node/bash 运行时，非本次 python
facade 迁移对象），只在 §1.1 表里作为 out-of-band/uncovered 判据出现。

**结论：diff 为空** — 窄模式枚举的 in-scope 清单与宽模式扫描到的 dump.py/spawn.py 写点完全重合；
宽模式在其他模块多找到的调用点全部落在设计已声明的 1b/out-of-band 范围内，不影响 1a 的 in-scope
边界。

## 4. unlink 迁移清单（DoD 硬项，共 16 处，全部改用 `ledger_unlink()`）

行号为实现完成后的现状（初版普查时行号见 git blame；kind/语义未变，实现期只有行号随插入代码上移）。

| # | 文件:行 | 目标 relpath | kind | `ledger=` |
|---|---|---|---|---|
| 1 | dump.py:600 | `queue/<task>.singlepane` | `queue.singlepane` | 实参 |
| 2 | dump.py:677 | `queue/<task>.singlepane`（except 分支） | `queue.singlepane` | 实参 |
| 3 | dump.py:1253 | `queue/<task>.uri` | `queue.uri` | 实参 |
| 4 | dump.py:1259 | `queue/<task>.heartbeat` | `queue.heartbeat` | 实参（kind 本身 UNVERIFIABLE，delete 事件仍记） |
| 5 | dump.py:1278 | `queue/<task>.uri` | `queue.uri` | 实参 |
| 6 | dump.py:1282 | `queue/<task>.heartbeat` | `queue.heartbeat` | 实参 |
| 7 | dump.py:1294 | `queue/<task>.BLOCKED.md` | `queue.BLOCKED.md` | 实参 |
| 8 | dump.py:1883 | `batches/<batch>/_fanin_blocked` | `batch.fanin_blocked` | 实参 |
| 9 | dump.py:1986 | `batches/<batch>/<sub>.heartbeat` | `batch.sub.heartbeat` | 实参 |
| 10 | dump.py:2032 | `batches/<batch>/<sub>.heartbeat` | `batch.sub.heartbeat` | 实参 |
| 11 | dump.py:2134 | 循环：`ack.spawned`/`ack.submitted`/`ack.queued`/`queue.BLOCKED.md`/`ack.old_ready`/`queue.heartbeat`（按 dict key 逐个归类，非单一 kind） | 各自对应 | 实参（逐项） |
| 12 | dump.py:2139 | `launched/<task>-*.txt` | `launched` | 实参 |
| 13 | dump.py:2219 | `queue/<task>.uri` | `queue.uri` | 实参 |
| 14 | spawn.py:307 | `queue/<task>.uri` + `queue/<task>.singlepane`（循环） | `queue.uri` / `queue.singlepane` | 实参 |
| 15 | spawn.py:313 | `*.handoff.code-workspace`（`ws_file`） | （排除，见 §1.2） | `None`（facade 调用点统一，但不记账） |
| 16 | spawn.py:395 | `ack/<task>.worktree` | `ack.worktree` | 实参 |

## 5. `write_text`/`touch` 9 处显式二选一（DoD 硬项）

行号为实现完成后的现状。

| # | 文件:行 | relpath | 决策 |
|---|---|---|---|
| 1 | dump.py:638 | `*.handoff.code-workspace`（singlepane ws_file） | **列 uncovered**（§1.2 排除，原样保留裸 `write_text`，不建 facade 调用） |
| 2 | dump.py:669 | `queue/<task>.singlepane` | **迁 facade**（`ledger_write_text`，kind=`queue.singlepane`） |
| 3 | dump.py:754 | `ack/<task>.singlepane_busy.txt` | **迁 facade**（kind=`ack.singlepane_busy`） |
| 4 | dump.py:1267 | `queue/<task>.BLOCKED.md` | **迁 facade**（kind=`queue.BLOCKED.md`） |
| 5 | dump.py:1315 | `ack/<task>.queued` | **迁 facade**（kind=`ack.queued`） |
| 6 | dump.py:1865 | `batches/<batch>/_fanin_blocked` | **迁 facade**（kind=`batch.fanin_blocked`） |
| 7 | dump.py:2153 | `_recovery/orphans-<ts>.json` | **列 uncovered**（§1.2 排除，跨项目全局文件） |
| 8 | dump.py:2208 | `queue/<task>.BLOCKED.md` | **迁 facade**（kind=`queue.BLOCKED.md`，同 #4） |
| 9 | dump.py:1252（`touch`） | `queue/<task>.done` | **迁 facade**（`ledger_touch`，kind=`queue.done`） |

## 6. verify 的 expected 计算来源

`handoff ledger verify --task <t> [--project <p>]`：

1. **replay** 该 project 账本（`ledger/events.jsonl`，只按物理文件序，见设计 §3.1）过滤出
   `task == t` 的事件，按 relpath 做 last-write-wins 折叠 → 得到「账本认为」每个 relpath 当前是
   `exists(content_hash=H)` 还是 `deleted`。
2. **实况扫描**（`_scan_actual`，遵守 §2 temp 路径归一化）对该 task 涉及的目录
   （`queue/`, `ack/`, `batches/*/`）按 §1.1 已知 relpath 模式枚举，得到「文件系统实况」。
3. 按 kind 分组比较：
   - kind 存在任一 uncovered 写者（§1.1 标 UNVERIFIABLE）→ 该 kind 直接判 `UNVERIFIABLE`，列出
     uncovered 写者名单，**不计入分歧统计**。
   - kind 全 covered → 比较账本 vs 实况：relpath 只在实况出现（账本无记录）→ `extra`；只在账本
     出现且账本说 exists（实况却没有）→ `missing`；两边都说 exists 但 `content_hash` 不同 →
     `content-mismatch`；两边一致 → 该 relpath OK。kind 内任一 relpath 有分歧 → 该 kind
     `DEGRADED`（如果分歧同时对应一条 spool 记录 / 撕裂尾行）或视为需要人工核查的不一致（无 spool
     佐证的真分歧同样不放行 OK——三态里没有第四态，DEGRADED 是唯一「非 OK 非纯不可判」的出口）。
   - kind 全 covered 且账本/实况完全一致，且本 task/窗口无关联 spool 条目、无撕裂尾行、无
     `spool_overflow` marker 命中 → `OK`。

## 7. 1a 对真实 task 的诚实预期（复述 AC-1，防止误读为「全绿」）

一次真实 dump/spawn（`handoff dump` / `handoff spawn`）产生的 task，`handoff ledger verify` 的
诚实结果 = **`queue.md` / `queue.singlepane` / `ack.worktree`（worktree 模式）/
`ack.queued` / `ack.singlepane_busy`（仅 busy 场景）/ `ack.old_ready`（仅 retro 场景）/
`queue.done` / `queue.BLOCKED.md` 判 `OK`**；**`queue.uri` / `queue.heartbeat` / `ack.spawned` /
`ack.submitted` / `launched` 判 `UNVERIFIABLE`**（`queue.uri` 因 launcher `mv` 消费/写回同一
relpath 而混合所有权，见 §1.1；其余四个是 launcher/AI-session 写的部分）。**不承诺全
kind OK** —— 若某次真实测出现全 kind OK（没有任何 UNVERIFIABLE），那本身是可疑信号（意味着这次
task 从未触达任何混合所有权 kind，需要在报告里说明为什么，而不是当成更好的结果）。
