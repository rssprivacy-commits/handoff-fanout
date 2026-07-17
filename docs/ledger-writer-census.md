# sidecar 变更者普查表 — Phase 1a 交付物一

> **行号锚定（1b-3）**：本文件所有 file:line 引用以 **`439ecc6` 树**（1b-3 最后一笔代码 commit）
> 为准，在代码全部定稿之后按最终树逐处实 grep 刷新（p82 lesson「行号 stale-at-birth」防复发：
> 禁在改代码的同一编辑波里顺手写行号）。watchdog.py / templates.py / retro_gate.py / prune.py
> 本切片未动，其行号与 fac44ed 树一致。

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
   **filename 级**恒判 UNVERIFIABLE，不管 python 侧有没有 facade。指令文本必须**双侧**扫：
   **创建侧**（教 `touch`/`cat >`/`echo >`/heredoc）与**删除侧**（教 `rm`/`unlink`/`shutil`/
   `-delete`/`rmdir` 等教删措辞）——1b-2 fix1 正式补进方法：fix3 的指令文本扫描只跑了创建侧，
   教 `rm` 的删除侧是同一缺陷类（指令文本写者）的第三次盲区（第一次 `touch` 教写、第二次
   watchdog 恢复文案、第三次教删），扫描记录见 §1.1d。
   **1b-2 fix2 方法层治本（第四次复发后废动词扫、改目标扫）**：按**动词**（touch/rm/mv/cat>…）
   grep 教写指令是一个**开放集**——动词变体永远扫不完（第四次复发实证：fix1 宣称「双侧齐扫」，
   却在与已录 `rm`-teach 同一个 f-string 块里漏掉两行外的 `touch`-teach）。自 fix2 起权威方法
   改为**目标封闭扫描**（§1.1e）：枚举扫描范围内所有字符串字面量/f-string/heredoc/文案行里
   **出现 censused relpath 形状**（`queue/`/`ack/`/`launched/`/`batches/` 目录形状 + 全部
   censused kind 的文件名后缀形状——1b-2 时 22 kind、1b-3 起 24 kind，census 增 kind 时形状
   集合同步增——含 `{task_id}.uri` 式变量拼接）的位置，逐处人工归类「教写指令/纯描述/读方」。
   目标集合对 census 封闭，动词开放性问题消失；本步骤 3 的动词清单降级为辅助分类词汇、不再是
   扫描入口。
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

> **术语定义（1b-2 fix3，一处定义、全表生效）**：「**out-of-band 指令文本写者**」= 写操作的
> **指令来源**（教写/教删文案所在的代码位置），实际执行者是操作者/AI 的 shell——把这类位置登记为
> 「写者」是 AC-1「可能写者集合」语义（该路径的写不可被 facade 观测），**非**声称该行代码自己
> 执行 I/O。既有各处归因措辞均按此语义理解，不逐行改写。

| kind | relpath 模式 | create/update 写者 | delete 写者 | 1a 判定 |
|---|---|---|---|---|
| `queue.md` | `queue/<task>.md` | dump.py（`atomic_replace`，含 batch sub-task / fan-in 复用同 kind）；watchdog.py `_dump_degraded_fan_in`（mode 3，`watchdog.py:331`）`atomic_replace`——**1b 起线程 `ledger=`** | （从不删） | **covered**（1b：watchdog.py 降级 fan-in 路径已接 facade，唯一 uncovered 写者关闭，promoted from UNVERIFIABLE） |
| `queue.uri` | `queue/<task>.uri` | dump.py, spawn.py（`atomic_replace`）；watchdog.py `_dump_degraded_fan_in`（`watchdog.py:337-340`）**1b 起线程 `ledger=`**；launcher mv-back 写回（3 处 restore 路径，**1b-2 起经绝对路径 CLI 接入**，见 §1.1c）；**out-of-band**（`watchdog.py:425` mode-6（529-suspected）恢复手册教操作者/AI `touch <queue/task.uri>` 重派路径——1b-2 fix2 目标封闭扫描发现，见 §1.1e） | dump.py, spawn.py（`ledger_unlink`）；launcher `mv "$URI_FILE" "$LAUNCHED_FILE"` dispatch 消费（**1b-2 起经绝对路径 CLI 接入**）；**prune.py terminal-task 清扫裸 `f.unlink(missing_ok=True)`（`SIDECAR_EXTS` 含 `"uri"`，未接 facade）** | **UNVERIFIABLE**（1b-2 fix2 改真：fix1 版此格声称「仅剩 prune.py 这一个 uncovered 写者、接上即可 promote」为**假**——目标封闭扫描发现 `watchdog.py:425` mode-6 touch-teach 同样挡着。现知**两个独立** uncovered 写者：① prune.py 裸 unlink（不在 1b-2 可动清单，移交后续切片）② mode-6 教写指令文本（教学文案不可 facade 化）——即便后续接上 prune.py，本 kind 仍恒 UNVERIFIABLE，除非 mode-6 文案改造另行立项） |
| `queue.singlepane` | `queue/<task>.singlepane` | dump.py（`write_text`→`ledger_write_text`）, spawn.py（`atomic_replace`） | dump.py, spawn.py（`ledger_unlink`）；gc_singlepane.py `_quarantine()`（`gc_singlepane.py:220`）`shutil.move` 进 `_gc_quarantine/`（`op=quarantine`）——**1b 起经 `ledger_quarantine()`**；**out-of-band**（`watchdog.py:923` `_mark_stale_spawn`（live mode-5）清理指引教操作者/AI `rm <queue/task.singlepane>`——1b-2 fix1 删除侧指令文本扫描发现，见 §1.1d） | **UNVERIFIABLE**（1b-2 fix1：AC-1 复位 1b-1 的 promotion——gc_singlepane 的 facade 修复仍在且有效，但 watchdog.py mode-5 教删文案是另一个（删除侧）out-of-band 写者，任一 uncovered 写者 → 整 kind 恒 UNVERIFIABLE） |
| `queue.done` | `queue/<task>.done` | dump.py（`touch`→`ledger_touch`）；**codex_audit.py succession relay（`codex_audit.py:2575-2587`）1b 起经 `ledger_write_text`**；**out-of-band**（`templates.py:338` 教 STOP 控制块 `touch {handoff_home}/{project}/queue/{task}.done`；`retro_gate.py:480` 教 blocked-retro 放弃路径 `touch {queue_dir}/{task}.done`） | （从不删；终态） | **UNVERIFIABLE**（fix3 P1-α → 1b-1 收敛：codex_audit.py 的 python 直写已在 1b 接 facade，仅剩**两个** out-of-band 指令文本写者——`templates.py:338` STOP 控制块 + `retro_gate.py:480` blocked-retro 放弃路径，均教 AI session 裸 `touch`——使本 kind 恒 UNVERIFIABLE） |
| `queue.BLOCKED.md` | `queue/<task>.BLOCKED.md` | dump.py（2 处 `write_text`→`ledger_write_text`：`write_active_dump` blocked 分支 + `_write_worktree_block`）；**out-of-band**（`templates.py:165`/`:176`/`:482` 教 AI session `echo`/heredoc 手写）；**out-of-band**（`watchdog.py:426` mode-6（529-suspected）恢复手册教操作者/AI `touch <queue/task.BLOCKED.md>` 放弃路径——1b-2 fix2 目标封闭扫描发现，见 §1.1e）；**watchdog.py `_mark_orphan`（mode 5，`watchdog.py:870`）1b 起线程 `ledger=`** | dump.py（2 处 `ledger_unlink`：active-supersede + `_write_worktree_block`）；**out-of-band**（`retro_gate.py:479` 裁决路径文案教主人/AI `rm <queue/task.BLOCKED.md>`——1b-2 fix1 删除侧扫描补记；另 `retro_gate.py:1020-1021` counter-corrupted 裁决 reason 文案「…然后清除 BLOCKED.md.」同类 prose 教删——1b-2 fix3 补录；判定本就 UNVERIFIABLE 不变） | **UNVERIFIABLE**（fix2 P1-B → 1b-1 收敛：watchdog.py mode-5 与 retro_gate.py `_write_blocked_md` 的 python 写者 1b 均已接 facade；剩余 out-of-band 写者——`templates.py:165`/`:176`/`:482` 教手写 + `watchdog.py:426` mode-6 教 `touch`（1b-2 fix2 补录，fix1 版「仅剩一个 out-of-band 写者」计数不实）+ `retro_gate.py:479`/`:1020-1021` 教删（delete 侧）——任一都使本 kind 恒 UNVERIFIABLE） |
| `queue.heartbeat` | `queue/<task>.heartbeat` | **out-of-band**（`templates.py:279` 教 AI session 裸 `touch`） | dump.py（`ledger_unlink`，终态清理，2 处） | **UNVERIFIABLE**（create 侧不可判） |
| `ack.worktree` | `ack/<task>.worktree` | dump.py, spawn.py（`atomic_replace`） | spawn.py（`ledger_unlink`，rollback）；worktree.py GC reclaim（`worktree.py:1402`/`:1425`）——**1b 起经 `ledger_unlink()`** | **covered**（1b：worktree GC 的 delete-族写者已接 `ledger_unlink()`，唯一 uncovered 写者关闭，promoted from UNVERIFIABLE） |
| `ack.queued` | `ack/<task>.queued` | dump.py（`write_text`→`ledger_write_text`） | dump.py（`ledger_unlink`，经 `handle_cleanup_orphan`） | **covered** |
| `ack.singlepane_busy` | `ack/<task>.singlepane_busy.txt` | dump.py（`write_text`→`ledger_write_text`） | （从不删） | **covered** |
| `ack.old_ready` | `ack/<task>.old_ready` | dump.py（`write_with_fsync`，经 `atomic.py` chokepoint） | dump.py（`ledger_unlink`，经 `handle_cleanup_orphan`） | **covered** |
| `ack.spawned` | `ack/<task>.spawned` | `install/auto-continue.sh` `write_ack` chokepoint（唯一 create 写者，1 个 spawned 调用点——**1b-2 起经绝对路径 CLI 接入**，`--source bash-launcher`，见 §1.1c） | dump.py（`ledger_unlink`，经 `handle_cleanup_orphan`）；**out-of-band**（`watchdog.py:923` `_mark_stale_spawn`（live mode-5）清理指引教操作者/AI `rm <ack/task.spawned>`——:909 拼 spawned 路径正是为了喂给这行 `rm`；1b-2 fix1 删除侧扫描发现，见 §1.1d） | **UNVERIFIABLE**（1b-2 fix1：1b-2 的 promotion 是超额声明——create 侧确已接入，但删除侧存在教删指令文本写者，按 AC-1 整 kind 恒 UNVERIFIABLE） |
| `ack.submitted` | `ack/<task>.submitted` | `install/auto-continue.sh` `write_ack` chokepoint（唯一写者，7 个 submitted 调用点全走同一函数——**1b-2 起经绝对路径 CLI 接入**，见 §1.1c） | dump.py（`ledger_unlink`，经 `handle_cleanup_orphan`） | **covered**（1b-2：同上，promoted from UNVERIFIABLE） |
| `launched` | `launched/<task>-*.txt` | `install/auto-continue.sh` dispatch `mv "$URI_FILE" "$LAUNCHED_FILE"`（唯一 create 写者——**1b-2 起经绝对路径 CLI 接入**，见 §1.1c） | dump.py（`ledger_unlink`，经 `handle_cleanup_orphan`，一次调用可覆盖多个 launched 文件——**1b-3 P1-1：归属改 `_LAUNCHED_NAME_RE` 精确反解**，治前缀 glob 偷删链式兄弟活任务文件+铸错 task tombstone，见 §1.1e followup〔已修〕）；launcher mv-back 3 处 restore（**1b-2 起经 CLI 接入**） | **covered**（1b-2：launcher create + mv-back delete 全部接入，promoted from UNVERIFIABLE） |
| `ack.reclaim_ack` | `ack/<task>.reclaim_ack.json` | **1b-3 新登记（node 写点表 §1.1f）**：`extension/src/extension.ts` `writeReclaimAck`（唯一 create/update chokepoint，temp+rename；poll 腿/URI 腿/close_issued 三个调用点全走同一函数——**1b-3 起经绝对路径 CLI 接入**，`--source vscode-extension`） | reclaim.py `_terminate_pending_state`（`reclaim.py:938`）+ stale-ack 预清（`reclaim.py:1238`）——**1b-3 起经 `ledger_unlink()`**（此前裸 unlink） | **covered**（1b-3：create 侧 CLI 接入 + delete 侧 facade 接入，双侧闭合；目标封闭扫描零指令文本写者，见 §1.1f） |
| `ack.host_pid` | `ack/<task>.host_pid.json` | **1b-3 新登记（node 写点表 §1.1f）**：`extension/src/extension.ts` `writeHostPid`（唯一写者，activate 时写 PID dead-man token，reload 重写=update——**1b-3 起经绝对路径 CLI 接入**） | （从不删——prune.py `ACK_SIDECAR_EXTS` 明示排除 §6c reclaim 协议文件〔`prune.py:45`〕；reclaim.py 只读） | **covered**（1b-3：唯一写者接入；目标封闭扫描零指令文本写者，见 §1.1f） |
| `batch.manifest` | `batches/<batch>/manifest.json` | dump.py（`write_with_fsync`） | （从不删） | **covered** |
| `batch.fanin_blocked` | `batches/<batch>/_fanin_blocked` | dump.py（`write_text`→`ledger_write_text`，经 `trigger_fan_in_if_ready`——watchdog.py 调用它时也**正确**线程 `cfg`，故这条路径仍 covered，见下方 watchdog.py 小节） | dump.py（`ledger_unlink`） | **covered** |
| `batch.sub.done` | `batches/<batch>/<sub>.done` | dump.py（`write_with_fsync`） | （从不删） | **covered** |
| `batch.sub.blocked` | `batches/<batch>/<sub>.blocked` | dump.py（`write_with_fsync`）；**out-of-band**（`watchdog.py:277` mode-4 529-suspected 恢复手册教操作者/AI session `touch {batch_dir}/{sub_id}.blocked`——触发降级 fan-in 的设计内放弃路径） | （从不删） | **UNVERIFIABLE**（fix3 P1-β：watchdog.py 自己打印的恢复文案是这个 kind 的一个未插桩写者，与 templates.py 教写 BLOCKED.md/heartbeat 同类，本次普查重扫才发现） |
| `batch.sub.heartbeat` | `batches/<batch>/<sub>.heartbeat` | **out-of-band**（`templates.py:522` 教 AI session 裸 `touch`） | dump.py（`ledger_unlink`，2 处：batch-done / batch-blocked 终态清理） | **UNVERIFIABLE** |
| `batch.sub.env` | `batches/<batch>/<sub>.env` | dump.py（`write_role_env`→`atomic.write_with_fsync`，实施中补发现，原始 grep 漏记在 kind 表但未漏调用点） | （从不删） | **covered** |
| `batch.fanin_env` | `batches/<batch>/fan-in.env` | dump.py（同上，`write_role_env` 第二调用点，task=batch_id）；watchdog.py `_dump_degraded_fan_in`（mode 3，`watchdog.py:304`）调用同一 `write_role_env`——**1b 起线程 `ledger=`** | （从不删） | **covered**（1b：降级 fan-in 路径的 role-env 写已接 facade，唯一 uncovered 写者关闭，promoted from UNVERIFIABLE） |
| `batch.corrupted` | `batches/<batch>/_corrupted` | dump.py（`load_manifest` 内 `atomic_create`，manifest.json JSON 解析失败时的哨兵） | （从不删） | **covered**（1b：watchdog.py 的前置 `dump.load_manifest(batch_dir, cfg=cfg)` 现线程 `cfg`——`_corrupted` 哨兵写路径已接 facade，唯一 uncovered 写者关闭，promoted from UNVERIFIABLE） |
| `batch.fanin_triggered` | `batches/<batch>/_fanin_triggered` | dump.py（`trigger_fan_in_if_ready` 内 `atomic_create`，一次性触发哨兵，watchdog.py 经该函数调用时 `cfg` 有正确线程，这条路径 covered）；watchdog.py mode 3 超时路径（`watchdog.py:244`）额外 `atomic_create`——**1b 起线程 `ledger=`** | dump.py（同上，从不删）；watchdog.py mode 2 心跳陈旧重置（`watchdog.py:195-204`）`.unlink()` 清掉该 marker 后重触发——**1b 起经 `ledger_unlink()`** | **covered**（1b：mode 3 create 与 mode 2 delete 两条路径均已接 facade，两个 uncovered 写者全关闭，promoted from UNVERIFIABLE） |

**实施期修正说明**：上述 4 个 kind（`batch.sub.env`/`batch.fanin_env`/`batch.corrupted`/`batch.fanin_triggered`）在初版普查（§3 自证 diff）时已被 grep 捕获到调用点（`write_role_env`/`load_manifest`/`atomic_create` 均在最初的 `atomic_replace|write_with_fsync|atomic_create` 全量列表里），但写 kind 枚举表时遗漏——这是「grep 捕获了调用点 ≠ 分类学已完整归类」的真实教训：自证 diff 只保证「没漏调用点」，不保证「每个调用点都归对了 kind」。实现阶段逐个 call site 过一遍时补上，未影响 unlink/write_text/touch 的 16+9 计数（这 4 个都是 create/update 侧，走既有 atomic.py chokepoint，不占 unlink/write_text 迁移清单名额）。

**「混合所有权 kind」= `queue.heartbeat` / `batch.sub.heartbeat` / `ack.spawned` / `ack.submitted` /
`launched` / `queue.uri` / `batch.sub.blocked`**（fix3 P1-β 新增）：前五者 delete 侧被 dump.py 的
in-scope facade 覆盖（fix3 时代的判断——1b-2 fix1 删除侧扫描发现 `ack.spawned` 的 delete 侧
其实还有 watchdog.py:923 教删文案这一写者，见 §1.1d；本段保留为历史推导），但 create 侧的可能
写者里有一个 out-of-band/1b 写者；`queue.uri` 是另一种
混合形态——create/update/delete 三侧全被 python facade 覆盖，但 launcher
（`install/auto-continue.sh`，out-of-band bash）在 dispatch 时 `mv` 走它、在 defer/retry 路径
又 `mv` 回来，是第四个不受 python 管辖、且会**改写 relpath 本身**的写者（1b-2 fix2 目标封闭
扫描又发现第五个：`watchdog.py:425` mode-6 恢复手册教 `touch` 重建 `.uri`，见 §1.1e——本段
其余为历史推导）；`batch.sub.blocked`
（fix3 新增）与前五者同形态——create 侧被 dump.py facade 覆盖，但 watchdog.py mode-4 打印给
操作者/AI session 的恢复文案自己教 `touch {batch_dir}/{sub_id}.blocked`，是 create 侧的第二个
（out-of-band）可能写者——按 AC-1 规则，只要一个 kind 存在**任一** uncovered 可能写者，整个 kind
恒 `UNVERIFIABLE`（不猜 provenance；不因为「python 侧三态都能看见」就升级为 OK/DEGRADED）。

**1b-2 收敛（launcher 切片）**：上表七个混合所有权 kind 里，`ack.spawned` / `ack.submitted` /
`launched` 的 launcher 写者已经绝对路径 CLI 接入（见 §1.1c），三 kind 当时 promoted 为 **covered**；
`queue.uri` 的 launcher mv 双侧（dispatch 消费 + 3 处 restore 写回）也全部接入，但本次机器化重扫
发现 **prune.py 的 terminal-task 清扫用裸 `f.unlink(missing_ok=True)` 删 `queue/<task>.uri`**
（`SIDECAR_EXTS = ("heartbeat", "529-suspected", "uri")`）——fix3 §3 当年把 prune.py 归入「零命中」
是因为当时 `queue.uri`/`queue.heartbeat` 本就 UNVERIFIABLE、命中不改判定；一旦 launcher 侧关闭、
这个 python-uncovered delete 写者就成了决定性的一个，按 AC-1 本 kind 恒 UNVERIFIABLE（prune.py
不在 1b-2 可动清单，禁凑 covered，移交后续切片。**1b-2 fix2 改真：prune.py 并非「决定性的一个」
——`watchdog.py:425` mode-6 教写指令文本同为 uncovered 写者，见 §1.1e，两者独立各自足以挡
promote**）。`queue.heartbeat` / `batch.sub.heartbeat` /
`batch.sub.blocked`（out-of-band 指令文本教写）不受本切片影响，判定不变。

**1b-2 fix1 复位（删除侧指令文本 · 同一缺陷类第三次盲区）**：上段三 kind promotion 里
`ack.spawned` 是**超额声明**——fix3 的指令文本扫描只查了创建侧（教 `touch`/`cat >`/heredoc），
**教 `rm` 的删除侧从未进过任何一版扫描方法**。`watchdog.py:923`（`_mark_stale_spawn`，live
mode-5）产出的清理指引教操作者/AI `rm <ack/task.spawned> <queue/task.singlepane> <marker>`，
按 AC-1 使 `ack.spawned`（1b-2 promotion 复位）与 `queue.singlepane`（1b-1 promotion 同源复位）
双双降回 **UNVERIFIABLE**；`ack.submitted` / `launched` 不在该 `rm` 行内、经 §1.1d 全量删除侧
扫描核对后 promotion 站得住脚，维持 covered。方法级补扫与全部命中处置见 §1.1d。

**「python-uncovered kind」（fix2 P1-A/B/C + fix3 P1-α 新增分类）= `queue.md` / `queue.BLOCKED.md` /
`ack.worktree` / `queue.singlepane` / `batch.corrupted` / `batch.fanin_env` /
`batch.fanin_triggered` / `queue.done`**（fix3 新增，见 §1.1b）：这些 kind 的额外写者是
**python**（watchdog.py / worktree.py / gc_singlepane.py / retro_gate.py / **codex_audit.py**），
只是这些调用点从未传 `ledger=`（或从未线程 `cfg`）——AC-1 的措辞「uncovered 可能写者」不区分写者
是 out-of-band 还是 python-uncovered，两者都使整个 kind 恒 `UNVERIFIABLE`；design §3.1 R3 早已
预留了这个说法（"也允许「python 写者自有的 uncovered kind」"）。`queue.done` 同时也命中了「混合
所有权」的 out-of-band 一侧（templates.py/retro_gate.py 教写）——两类盲区在同一个 kind 上并发，
见 §1.1b。详见 §1.1a「watchdog.py / worktree.py / gc_singlepane.py 补充」+ §1.1b「指令文本写者 +
非-dump python 模块写者」。**1b-1（`5f11b28`）已把这些 python 调用点全部接入 facade**：
`queue.md` / `ack.worktree` / `queue.singlepane` / `batch.corrupted` / `batch.fanin_env` /
`batch.fanin_triggered` 六个 kind **当时已知的唯一** uncovered 写者就是这个 python 写者，故 1b-1
时 promoted 为 **covered**（其中 `queue.singlepane` 后经 1b-2 fix1 删除侧扫描发现 `watchdog.py:923`
教删而复位回 UNVERIFIABLE，见「1b-2 fix1 复位」段 + §1.1d；其余五个现仍 covered，见 §1.1 表 +
ledger.py `COVERED_KINDS`）；`queue.BLOCKED.md` / `queue.done` 的 python
写者也一并接入，但因它们**还**各自命中「混合所有权」的 out-of-band 一侧（templates.py 等教写）而按
AC-1 仍恒 `UNVERIFIABLE`。

### 1.1a watchdog.py / worktree.py / gc_singlepane.py 补充（fix2 P1-A/P1-C）

design §6 non-goals 仍然成立——1a **不**把这三个模块接入 facade（那是 1b 的工作）。本节只是把
它们「已经在做、且会撞进 1a in-scope kind 空间」的写操作如实记入普查表，让 §1.1 的分类学完整。

**watchdog.py**（`watchdog.py` 全量 primitive 命中逐条过）：

| 行号 | primitive | 目标 | kind 归属 | 结论 |
|---|---|---|---|---|
| `:117`/`:126` | `.unlink()` | `watchdog.lock`（`handoff_root()` 级、非任何 `<project>/`） | 不是 kind（liveness-state 同 `.spawn.lock`，design §1.1 状态二分本就排除） | 不需处置 |
| `:160` | `dump.load_manifest(batch_dir, cfg=cfg)`（1b 起传 `cfg`） | `batches/<batch>/_corrupted`（仅 manifest 损坏时触发） | `batch.corrupted` | **covered**（1b：见上表） |
| `:181`/`:207` | `dump.trigger_fan_in_if_ready(..., cfg=cfg)`（**有传 `cfg`**） | `_fanin_triggered` / `_fanin_blocked` / fan-in `.md`/`.uri`/`fan-in.env` 等 | 各自 kind | **该路径本身正确插桩**——cfg 被线程进 `trigger_fan_in_if_ready` 内部（dump.py 自己的函数体），这条调用不新增缺口 |
| `:195-204` | `(batch_dir / marker).unlink()`（marker ∈ `_fan_in_started`/`_fanin_triggered`，mode 2 心跳陈旧重置；1b 起 `_fanin_triggered` 经 `ledger_unlink()`，`_fan_in_started` 仍裸 unlink=非 kind） | `_fan_in_started`（非 kind）/ `_fanin_triggered` | `batch.fanin_triggered` | **covered**（1b：delete 侧已接 facade，见上表） |
| `:242` | `atomic.atomic_create(... "_watchdog_triggered")` | `_watchdog_triggered` | 不是既有 kind（watchdog 私有终态标记，未被 `_scan_actual` 扫描，不影响 verify） | 不扩展 kind 表（防 scope creep；1b 若要接它再建） |
| `:244` | `atomic.atomic_create(... "_fanin_triggered")`（1b 起线程 `ledger=`，mode 3 超时路径） | `_fanin_triggered` | `batch.fanin_triggered` | **covered**（1b：create 侧已接 facade，见上表） |
| `:262`/`:264`, `:407`/`:411` | `_mark_529_suspected` / `_mark_single_task_529` | `<sub>.529-suspected` / `<task>.529-suspected` | 不是既有 kind（健康/心跳信号族，design §1.1 liveness-state 精神一致） | 不扩展 kind 表 |
| `:302` | `dump.detect_baseline(...)` | 只读 | — | 无写操作 |
| `:304` | `dump.write_role_env(batch_dir / "fan-in.env", ...)`（1b 起线程 `ledger=`，mode 3 降级 fan-in） | `batches/<batch>/fan-in.env` | `batch.fanin_env` | **covered**（1b：见上表） |
| `:331` | `atomic.atomic_replace(queue_dir / f"{fan_in_task}.md", content)`（1b 起线程 `ledger=`，mode 3 降级 fan-in） | `queue/<fan_in_task>.md` | `queue.md` | **covered**（1b：见上表） |
| `:337-340` | `atomic.atomic_replace(queue_dir / f"{fan_in_task}.uri", ...)`（**1b 起线程 `ledger=`**） | `queue/<fan_in_task>.uri` | `queue.uri` | 本写者 1b 起已接 facade；kind 仍 UNVERIFIABLE——真 blocker = prune.py 裸 unlink（delete 侧）+ `watchdog.py:425` mode-6 touch-teach（create 侧）；launcher mv 双向 1b-2 已接入、不再是 blocker。见 §1.1 主表 `queue.uri` 行 |
| `:870` | `atomic.write_with_fsync(blocked_md, content)`（**1b 起线程 `ledger=`**，mode 5 孤儿检测） | `queue/<task>.BLOCKED.md` | `queue.BLOCKED.md` | **UNVERIFIABLE**（本写者 1b 起已接 facade，kind 仍 UNVERIFIABLE——剩余 out-of-band 写者 = `templates.py:165`/`:176`/`:482` 教手写 + `watchdog.py:426` mode-6 touch-teach（create 侧）+ `retro_gate.py:479`/`:1020-1021` 教删（delete 侧）。见 §1.1 主表 `queue.BLOCKED.md` 行） |
| `:925` | `atomic.atomic_replace(marker, content)`（`<task>.stale-spawn`） | `queue/<task>.stale-spawn` | 不是既有 kind（unified-spawn 残留清理提示，未被 `_scan_actual` 扫描） | 不扩展 kind 表 |

**worktree.py**：`worktree.py:1402`/`:1425`（GC reclaim 分支）清 `ack/<task>.worktree` 侧车——**1b 起经
`ledger_unlink()`**，`ack.worktree` promoted 为 covered（见上表）。同文件 `ws_file.write_text`
（`:607`/`:668`/`:814`）落在 §1.2 已排除的 `.handoff.code-workspace` payload 上，不新增分类；
`shutil.copy2`（`:501`）/`shutil.rmtree`（`:1207`）操作的是 worktree 源码树本体，不是任何协议 sidecar。

**gc_singlepane.py**：`gc_singlepane.py:220`（`_quarantine()`）把
`queue/<task>.singlepane` 侧车（及其配对的 `.handoff.code-workspace`，已排除）移进
`_gc_quarantine/<stamp>/`——**1b 起经 `ledger_quarantine()`**（`op=quarantine`），`queue.singlepane`
promoted 为 covered（见上表）。

### 1.1b 指令文本写者 + 非-dump python 模块写者（fix3 P1-α/β：同一缺陷类第三次复发）

design §1.2 步骤 1 的写入 primitive allowlist 本就包含「instruction/prose that TEACHES a
session/operator a bare shell command」这一类（out-of-band，§1.2 步骤 3），以及「非 dump.py/
spawn.py 的其他 python 模块」这一类（§3 自证的宽模式命中）——但 fix1/fix2 两轮普查扫描时，前者
只在 grep 恰好命中 `touch`/`cat >`/heredoc 字面量时才会被人工发现（不是机器化枚举），后者
（fix2 §3 自证列出的 16 个宽模式命中模块）只**逐条核对过 watchdog.py / worktree.py /
gc_singlepane.py 三个**（见 §1.1a），其余 13 个模块当时明确「移交而非静默略过」（见 §3 结论）。
fix3 收到的两项发现，正是这两个盲区各命中一次：

- **`queue.done`**（P1-α → 1b-1 收敛）：`codex_audit.py:2575-2587`（succession relay）的 python 直写
  原是「非-dump python 模块」盲区的命中（每次 `audit-close --coordinator` 中枢交棒都触发，曾是本
  kind 里最高频的 uncovered 写者），**1b-1 已把它接入 `ledger_write_text`**；现仅剩 `templates.py:338`
  （STOP 控制块教 `touch {handoff_home}/{project}/queue/{task}.done`）与 `retro_gate.py:480`（blocked-retro
  放弃路径教 `touch {queue_dir}/{task}.done`）两处「指令文本」盲区命中。这两个 out-of-band 写者独立
  存在，任一都足以让整个 kind 恒 `UNVERIFIABLE`（AC-1）。
- **`batch.sub.blocked`**（P1-β）：`watchdog.py:277`——mode-4（529-suspected）恢复手册打印给
  操作者/AI session 的文案本身教 `touch {batch_dir}/{sub_id}.blocked`（触发降级 fan-in 的
  设计内放弃路径）——「指令文本」盲区命中，且命中源恰恰是 watchdog.py 自己（fix2 已核对过
  watchdog.py 的**代码写操作**，但没扫过它**打印给人看的文案**——同一模块内两种不同性质的
  「写」，一种是 python 直写，一种是文案里嵌的手写指令，census 之前只查了前者）。

**fix3 P1-δ 重扫方法（把这两类盲区补齐后，对§6 R2 修订版列出的其余 7 个 COVERED kind 逐一复核）**：

1. **指令文本写面**：`grep -rn 'touch \|cat >\|write.*\.md\|>\s*queue/\|>>\s*queue/\|>\s*ack/\|>>\s*ack/' --include='*.py' src/`
   —— 对每个命中的字符串字面量，核对其教写的 relpath 是否匹配 `_KIND_FILE`（或 batch.* 特殊
   路径）已有的任何一个 kind。
2. **非-dump python 模块写面**：对 §3 宽模式命中的 16 个模块中、fix2 尚未逐条核对的 14 个
   （`audit_evidence.py`/`codex_audit.py`/`coord_dispatch.py`/`handoff_precheck.py`/
   `heartbeat.py`/`memory_baseline.py`/`prune.py`/`reclaim.py`/`retro_gate.py`/
   `safe_commit.py`/`status_board.py`/`succession_authority.py`/`supervisor/ack_inbox.py`/
   `supervisor/supervisor_tick.py`）逐个跑写入 primitive allowlist（**这次额外补上了
   `open(...'w'|'a'|'wb'|'ab')` 惯用法**——fix1/fix2 的窄模式 grep 命令字符串里其实没有这个
   idiom，是本次 P1-δ 逐条核对时才发现的方法性漏洞；正是这个漏洞让 fix3-δ 当时抓到 `retro_gate.py`
   `_write_blocked_md` 的裸 `open(target, "a")` 直写 `queue/<task>.BLOCKED.md`——fix3 当时 `queue.BLOCKED.md`
   的第三个独立 uncovered 写者，见 §1.1 表——此前完全没被任何一版 grep 捕获到过；**该 python 写者
   1b-1 已接 `ledger_append_text`（`retro_gate.py:494`），原 open() 所在的 line 463 现为 `ev_path = str(...)`
   赋值、不再是 open()**），逐条核对目标 relpath 是否落在剩余 7 个
   COVERED kind（`ack.queued`/`ack.singlepane_busy`/`ack.old_ready`/`batch.manifest`/
   `batch.fanin_blocked`/`batch.sub.done`/`batch.sub.env`）的 `_KIND_FILE` 模式内。

**重扫结论（逐 kind）**：14 个模块的写入 primitive 命中已全部过一遍上述两类写面核对（含新补的
`open()` idiom）——**零命中**落在这 7 个剩余 COVERED kind 的 relpath 上。这 14 个模块的写操作
绝大多数落在完全不同、且 21+1=22 kind 普查表里从未出现过的 sidecar 家族（`ack/<task>.reclaim_*`
系列、`ack/<task>.host_pid.json`、`ack/<task>.owner_ack.*.json`、`ack/<task>.audit.*`、
`ack/<task>.worker_reported`、`authority/succession-*.token`、`audit/<task>/<run>/*`、
supervisor inbox 的 `{kind}-{node}-{run_id}-{attempt}-{digest}.json` 等）——这些属于
`verify()` 的「uncensused kind」fail-safe（§6 表之外的任何 kind 恒 UNVERIFIABLE，见
`ledger.py::verify`），本身不构成假 covered，但也不在本次 1a 普查表的封闭清单内，留作 1b（或
下一轮普查扩表）的已知残差，明确移交而非默认「反正会 fail-safe 就不用管」。**结论：本轮（fix3-δ）
对当时 7 个剩余 COVERED kind 的复核未发现新的假 covered。1b-1（`5f11b28`）随后把 `queue.md`/
`ack.worktree`/`queue.singlepane`/`batch.corrupted`/`batch.fanin_env`/`batch.fanin_triggered` 六个
kind 的 python 写者接入 facade，promoted from UNVERIFIABLE，使真 covered 集合达 13 个（见 §1.1 +
ledger.py `COVERED_KINDS`）。**

### 1.1c launcher 写点表（1b-2 普查 + 接入处置 · bash 侧五步法）

**方法**：对 `install/auto-continue.sh` 全文机器化枚举 bash 写 idiom 全集
（`>` / `>>` / `mv` / `touch` / `tee` / `: >`，§1.2 步骤 1 bash 侧），逐点归类到已注册 22 kind
或「非 kind」。`tee` 与 `touch` 在本脚本**零命中**（`touch` 仅出现在注释/教程文案里，且教的是
`queue/<task>.heartbeat`——那是 spawn prompt 里 AI session 的写点，census 已记在 `queue.heartbeat`
的 out-of-band 行）。行号以 **`439ecc6` 树**为准（1b-3 逐处实 grep 刷新——1b-3 P2-2 在
ledger_append 区提出 `_tk_probe()` 共用 helper、place 路径加 probe-gated `-k 3` 分支，:295 之后
全体行号下移；kind/语义不随行号漂移）。

**接入形态（每处硬性双保险）**：写操作**成功之后**（committed-event）经
`ledger_append()`（`auto-continue.sh:303`，收口 helper；`-k` probe 自 1b-3 提为共用
`_tk_probe()`〔`:295`〕，place 路径同用，见 P2-2）调
`handoff ledger append`——绝对路径 `HANDOFF_LEDGER_BIN`（默认
`/opt/homebrew/Caskroom/miniforge/base/bin/handoff`；launchd PATH 无 console-script）+
`--source bash-launcher --writer auto-continue.sh`（CLI 侧 argparse **封闭白名单**：`ledger.py`
append 子命令 `--source` choices 仅 `cli-manual|bash-launcher`、`--writer` 仅
`cli-manual|auto-continue.sh`，default 均 cli-manual 零行为变化——`source:"python"` 仍只属真
facade，防伪不变量不破）+
timeout 双路径（外部 `timeout` 二进制或脚本自带 `run_with_timeout`，上限
`HANDOFF_LEDGER_TIMEOUT`=10s）+ `|| true`（fail-open 铁律：binary 缺失/挂死/refuse 时 launcher
行为零变化——`ledger_shadow_projects` 门禁在 CLI 内，不在列 → refuse exit 1 被吞 = 免费开关）。
`HANDOFF_HOME` 由 helper 经 `/usr/bin/env` 显式注入（= `$HANDOFF_ROOT`），事件必然落在 sidecar
所在的同一 home。delete tombstone 的 content_hash 在 mv **前**取（§3.1 tombstone 规则）；mv 保字节，
故 dispatch 对的 create 事件复用同一 hash。

| 行号 | idiom | 目标 | kind 归类 | 处置 |
|---|---|---|---|---|
| `:124` | `>> "$LOG"`（log()，另有 :444/:449/:458/:1558/:1723/:1903/:2062 等 `>>"$LOG" 2>&1` 命令输出重定向族——1b-3 实 grep 刷新，place 路径 `-k` 分支新增 :444/:449 两处） | `auto-continue.log` | 非 kind（日志） | 不接 |
| `:185` | `: >` | `.auto-continue.drift-notified.<sha>`（HANDOFF_ROOT 级哨兵） | 非 kind | 不接 |
| `:336` | `printf … > "$ack_file"`（**write_ack chokepoint**——全脚本 ack 族唯一写函数，24 个调用点：1×spawned + 7×submitted + 16×failed） | `ack/<task>.spawned` / `.submitted` / `.failed` | `ack.spawned` / `ack.submitted` = kind；`.failed` = 非 kind（census 先例不扩表） | **1b-2 接入**（:340-350 case 块，op 按写前存在性 create/update；failed 不发事件） |
| `:1442` / `:1468` | `: >` | `.accessibility-warned` / `.lockprobe-unreliable-warned` | 非 kind | 不接 |
| `:1616` | `printf … >` | `queue/<task>.deferred`（defer marker） | 非 kind（kind 表无此条目；同 `.stale-spawn` 不扩表先例） | 不接 |
| `:1624` / `:2419` | `: >` | `<project>/.deferred-notified` | 非 kind | 不接 |
| `:1673` | `printf … >` | `<project>/.unlock-cooldown` | 非 kind | 不接 |
| `:1690` | `echo "$$" >` | `.unlock.lock/pid`（全局 unlock 互斥锁内 pid 文件） | 非 kind（liveness/锁，design §1.1 状态二分排除；注意这是 `.unlock.lock` **不是** `.spawn.lock`——后者空 dir 不变量不受影响） | 不接 |
| `:1718` / `:1726` | `: >` | `.relock-failed` | 非 kind | 不接 |
| `:2099` | `mv "$URI_FILE" "$LAUNCHED_FILE"`（dispatch 原子认领） | `queue/<task>.uri` → `launched/<task>-<ts>.txt` | `queue.uri` delete + `launched` create | **1b-2 接入**（:2107-2110，pre-hash :2097-2098（fix1 P2-2 起带 `[ -x ]` 门）；mv 失败=race lost 不发事件） |
| `:2425` | `printf … >` | `queue/<task>.focus_contended` | 非 kind | 不接 |
| `:2431` | `mv "$LAUNCHED_FILE" "$URI_FILE"`（focus-contended restore） | 反向 | `launched` delete + `queue.uri` create | **1b-2 接入**（:2432-2435，仅 mv 成功后发） |
| `:2633` | 同上（re-locked-before-submit restore） | 反向 | 同上 | **1b-2 接入**（:2634-2637） |
| `:2840` | 同上（open-URI-failed restore）——**中枢粗查只列了两处 restore，本处第 4 个 mv 写点为 1b-2 机器化枚举新发现** | 反向 | 同上 | **1b-2 接入**（:2841-2844） |
| `:3045` / `:3048` | `>> "$audit"` | `ack/<task>.retro.retry_audit.jsonl` / `.audit.retry_audit.jsonl` | 非 kind（uncensused ack.* 家族，`verify()` fail-safe 兜底，§1.1b 已知残差） | 不接 |
| `:3062` / `:3065` | `>`（noclobber 原子首写） | `ack/<task>.retro_overdue.txt` / `.audit_overdue.txt` | 非 kind（同上） | 不接 |
| `:3240` / `:3254` / `:3271` / `:3278` / `:3324` | `printf … >` | `ack/<task>.autoclose_failed.txt` | 非 kind（同上） | 不接 |
| `:3319` | `printf … >` | `ack/<task>.autoclose_done` | 非 kind（同上） | 不接 |

**普查自证（bash 侧宽窄双跑）**：宽模式 =
`grep -nE '(^|[^>&2])>{1,2} *"?\$|mv |touch |tee |: *>' install/auto-continue.sh`（滤注释与
`2>>`/`2>/dev/null`/`>&2` 纯 stderr 重定向）；窄模式 = 上表。diff 为空——宽模式全部命中都已逐行
归入上表（日志重定向族 `>>"$LOG"` 与 heredoc/`$(...)` 内的非文件写不单列）。**delete 侧核对**：
launcher 的 `rm -f` 全部落在非 kind 文件（`.deferred` :2094、`.focus_contended` :1931/:2390/:2520、
overdue/override marker :3022/:3033 等），无一命中 kind relpath——kind 文件的 delete 只发生在
mv（上表已接）与 python 侧 facade。

**接入后每 kind 写者闭合性核对（promote 依据 · 1b-2 fix1 改真）**：原版此段声称
「`grep -rn '\.spawned\|\.submitted' src/ extension/src/ templates.py` 只命中读方与文案里的
『查』指引」——**这是事实错误**：该 grep 实际命中 `watchdog.py:909`（`_mark_stale_spawn` 拼
`ack/<task>.spawned` 路径），而那次拼路径**正是为了喂给 :923 的 `rm` 指令行**（教操作者/AI 删
`.spawned`+`.singlepane`+marker 的清理指引）——`.spawned` 的删除侧存在指令文本写者，promote
不成立，`ack.spawned` 降回 UNVERIFIABLE（§1.1d）。`.submitted` 不在该 `rm` 行内（§1.1d 全量
删除侧扫描零其他命中），其闭合性核对成立：create 只有 write_ack chokepoint（已接入）、delete
只有 dump.py facade；`launched/` 的 create 只有 :2099 的 mv、delete 只有 dump.py facade + 3 处
mv-back；`install/dump-handoff.py` 是 70 行纯 exec 壳（零写 primitive）；prune.py 的
`ACK_SIDECAR_EXTS = ("worker_reported",)` 刻意排除 `.spawned`/`.submitted`（其 docstring 明示
「watchdog/autoclose 机制读的 ack 一律不删」）→ `ack.submitted`/`launched` 两 kind 全写者闭合，
promote 成立。`queue.uri` 不闭合：prune.py `SIDECAR_EXTS` 含 `"uri"` 的裸 unlink（delete
侧）与 `watchdog.py:425` mode-6 教 `touch` 重建（create 侧，1b-2 fix2 目标封闭扫描发现），
见 §1.1 表 + §1.1e。

**fail-open 边界的诚实说明**：bash 侧 append 失败（CLI 缺失/timeout/refuse）**不落 spool**（python
侧 `_spool_record` 是进程内 fallback，bash 进程无此通道）——漏发事件表现为 verify 的
extra/missing 分歧 → 该 kind 判 `DEGRADED`，绝不假 OK（AC-1 语义内诚实降级）。

**迁移噪音（1b-2 fix1 改真——原版「自然消退」声明为假）**：**1b-2 部署前就存在的 ack/launched
存量文件没有对应事件**，verify 会报 extra→DEGRADED；且**没有任何自动机制清这些存量 breadcrumb**
——`prune.py` 的排除名单刻意不含 `.spawned`/`.submitted`（`ACK_SIDECAR_EXTS =
("worker_reported",)`）、从不碰 `launched/`；`dump.py handle_cleanup_orphan` 是 dry-run 默认 +
`--apply` 手动门控。实测 live home 现有 287 个 ack `.spawned`/`.submitted` + 151 个 `launched`
文件无账本事件 → 不处理则 verify 对 handoff-fanout **永久饱和 DEGRADED**（毒化 C0 四周三态趋势
数据、并让 sweep 告警形同虚设）。**真解 = `handoff ledger baseline --project <p>`**（1b-2 fix1
新增，中枢部署时手动跑一次）：为每个「在盘上存在、账本零事件史」的 censused sidecar 补一条
`op=create`、`source="baseline-snapshot"`、`writer="ledger-baseline"` 的基线事件（content_hash
取当前字节；**如实标注这是观察者中途加入时的快照、非目击写入**，reviewer 经 verify 的
`events_by_source` 可见计数）；幂等性 = 按「relpath 已有任何事件史（含 delete tombstone）即跳过」
——重复跑零新增，且「账本说已删、盘上却在」的真漂移**不会**被基线抹掉。跑完后 expected 与实况
对齐、饱和消除，此后的 extra/missing 才是真信号。

**每任务累计延迟形态（部署预期，1b-2 fix1 P2-5 记档）**：每次 `ledger_append` CLI 调用有界
`HANDOFF_LEDGER_TIMEOUT`（默认 10s）；单 task 一个 tick 内最多 ~5 次 ledgered 调用（dispatch mv
两事件 + mv-back 两事件 + ack 一次），CLI 全部挂死时最坏累计 ~50s ≈ 一个 launchd tick 间隔——
fail-open 语义下主流程不被阻断，但 tick 时长会被拉长，部署时如实预期（正常路径 CLI 毫秒级返回，
该上界仅在 binary 挂死的病态场景成立）。

### 1.1d 删除侧指令文本扫描（1b-2 fix1 · 方法级补扫，修方法而非修实例）

**方法**：对 census 扫描范围全量（`src/` + `install/*.sh` + `extension/src/*.ts`）grep 字符串
字面量/heredoc/打印文案里的教删措辞，逐条核对教删目标 relpath 是否命中**全部剩余 covered kind**
的 `_KIND_FILE` 模式（含 batch.*/launched 特殊路径）。实跑命令：

```
# python 侧（字符串字面量命中，人工滤掉代码调用/docstring）：
grep -rn 'rm \|unlink\|shutil' src/handoff_fanout/ --include='*.py'
grep -rnE '(-delete|rmdir |mv )' src/handoff_fanout/*.py
# bash 侧（打印/log 文案）：
grep -nE '(echo|printf|log|LOG).*rm ' install/*.sh
# node 侧：
grep -rn 'rm \|unlink' extension/src/*.ts
```

**自证注记改真（1b-2 fix2——fix1 版此处两条「零命中」为假记录）**：

- 第二条 python 命令（`-delete|rmdir |mv`+空格）fix1 版标注「其余教删 idiom：零指令文本命中」
  为**假**——实跑命中 `templates.py:634`（`mv 到 .recovery/{batch_id}/`，教移走 batch 半成品
  repo 工作文件，目标非任何 kind relpath，已补入下表）；且 `templates.py:633` 教 `rm`（文案
  `git checkout -- + rm)`——`rm` 后无空格，连第一条命令的「`rm`+空格」模式都匹配不到）两版
  动词 grep 全漏，是「动词开放性」的又一实证（教删措辞不带尾空格即逃逸）。
- node 侧命令 fix1 版标注「零命中」为**假**——实跑返回 **3 行**（`extension.ts:140`/`:315`、
  `handoffClose.ts:38`），全部是英文单词子串误中（confi**rm**/a**rm**/fo**rm** 后跟空格即含
  「rm+空格」），**零真实指令文本**；但如实记录应为「3 行命中、逐条核为假阳」而非「零命中」
  ——自证注记必须与命令实际输出一致，否则复跑者会立刻发现记录为假。

**全部指令文本命中（9 处）逐条处置**：

| 位置 | 教删目标 | kind 归属 | 处置 |
|---|---|---|---|
| `watchdog.py:923`（`_mark_stale_spawn`，路径拼装 :909-:911） | `ack/<task>.spawned` + `queue/<task>.singlepane` + `queue/<task>.stale-spawn` | `ack.spawned` / `queue.singlepane` / 非 kind | **两 kind 降级 UNVERIFIABLE**（本轮 P1-A，见 §1.1 表） |
| `watchdog.py:424`（mode-6 529 marker 恢复手册） | `queue/<task>.529-suspected` | 非 kind | 不处置 |
| `watchdog.py:697`（mode-6 STOP_AUTO enforcement 文案） | `queue/<task>.529-suspected` | 非 kind | 不处置 |
| `retro_gate.py:479`（blocked-md 裁决路径） | `queue/<task>.BLOCKED.md` | `queue.BLOCKED.md`（本就 UNVERIFIABLE） | note 补记删除侧写者，判定不变 |
| `templates.py:343`（快捷指令表 `放行`→`rm STOP_AUTO`） | `{handoff_home}/STOP_AUTO` | 非 kind | 不处置 |
| `templates.py:633`（DEGRADED 三选一裁决 B：`git checkout -- + rm` 回滚半成品）——**1b-2 fix2 补记：fix1 两版动词 grep 均漏（`rm` 后无空格）** | batch 半成品 repo 工作文件（git 树内，非 sidecar） | 非 kind | 不处置 |
| `templates.py:634`（DEGRADED 三选一裁决 C：`mv 到 .recovery/{batch_id}/`）——**1b-2 fix2 补记：`mv`+空格 grep 实际命中、fix1 版假记「零命中」** | batch 半成品 repo 工作文件 → `.recovery/`（非 sidecar relpath） | 非 kind | 不处置 |
| `templates.py:784`（诊断「可能原因」：batch_dir 被外部 rm） | 描述性文字、非指令 | 非 kind | 不处置 |
| `auto-continue.sh:226`（HALT log 文案教 `rm .relock-failed`） | `$HANDOFF_ROOT/.relock-failed` | 非 kind | 不处置 |

**结论（1b-2 fix2 改真 + 方法降级说明）**：对 14 个 covered kind 的删除侧教删扫描**零新增命中**
仍成立——watchdog.py:923 的两个命中即 P1-A 已降级的两 kind，其余命中全部落在非 kind 或本就
UNVERIFIABLE 的 kind 上；extension/src/*.ts 的 3 行命中全为英文子串假阳（见上「自证注记改真」）。
但 fix1 版本节声称的「双侧齐扫」**没有扫干净**：与已录 `watchdog.py:424` rm-teach 同一个
f-string 块里、两行之外的 `watchdog.py:425-426` touch-teach（创建侧）漏扫——动词扫描（本节方法）
自 1b-2 fix2 起**降级为辅助手段**，权威扫描 = §1.1e 目标封闭扫描（该轮已把 :425/:426 补录进
`queue.uri`/`queue.BLOCKED.md` 的写者名单，分类不变——两 kind 本就 UNVERIFIABLE）。

### 1.1e 目标封闭扫描（1b-2 fix2 · 第四次复发的方法层根治 — 权威指令文本扫描法）

**为什么废动词扫**：§1.1b/§1.1d 的历轮扫描都以**动词**（`touch`/`cat >`/heredoc/`rm`/`mv`…）为
grep 入口——动词是开放集，四轮四次复发（教 touch → watchdog 恢复文案 → 教 rm → 本轮：与已录
rm-teach 同一 f-string 块里两行外的 touch-teach 漏扫 + `rm)` 无尾空格逃逸 grep）。fix2 起权威
方法反转方向：**从目标出发**——censused relpath 形状是**封闭集**（census 当期全部 kind 的
目录前缀 + 文件名形状：1b-2 时 22、1b-3 起 24），枚举扫描范围内所有含这些形状的字符串字面量
位置，逐处归类。census 增 kind 时形状集合同步增，扫描完备性由目标集合定义、与教写动词的措辞
无关。

**方法与可复现命令**：python 侧用 ast 提取 `src/` 全量 `.py` 的字符串常量（含 f-string 字面量
段、docstring），bash/ts 侧对 `install/*.sh` + `extension/src/*.ts` 做行级匹配；形状正则集 =
目录形状 `queue/`、`ack/`（前置非字母数字断言防 pack/black 误中）、`launched/`、`batches/` +
文件名形状 `\.uri\b`、`\.BLOCKED\.md`、`\.singlepane(?!_busy)\b`、`\.singlepane_busy`、
`\.done\b`、`\.heartbeat\b`、`\.worktree\b`、`\.queued\b`、`\.old_ready\b`、`\.spawned\b`、
`\.submitted\b`、`manifest\.json`、`fan-in\.env`、`_fanin_blocked`、`_fanin_triggered`、
`_corrupted\b`、`\.blocked\b`、`\.md\b`、`\.env\b`、**`\.reclaim_ack\.json` / `\.host_pid\.json`
（1b-3 随两新 kind 扩入——census 增 kind 时形状集合同步增的首次实践）**（变量拼接形如
`{task_id}.uri` 同被后缀形状命中）。ast 按字符串**起始行**合并巨型模板块，故对指令文本重灾区（templates.py / watchdog.py）
追加**物理行级**同形状 grep 复扫，保证块内每一物理教学行被单独过目；教删行本身不含形状字面量
时（如 `watchdog.py:923` 的 `rm {spawned_path}…`），其**拼路径行**（`:909-:911` 的
`f"{task_id}.spawned"`）必含形状被扫中——归类必须顺着字符串的**用途**追到消费点，不止看命中行。

**本轮实跑规模**：全量 **474 个命中行**（python 字符串字面量 374 / bash 93 / ts 7）。逐行归类
五桶：① kind 名/路径模板常量与代码构径（代码写面归 §3 primitive 普查管辖，不在本扫描职权）
② docstring/注释/日志/诊断描述 ③ 读方指引（如 `auto-continue.sh:2409` 教主人**读** launched
文件粘贴 prompt、succession 文案教「打开 queue/<task>.md 继续」）④ uncensused sidecar 家族
（`ack.reclaim_*`/`ack.audit.*`/`ack.host_pid`/`ack.worker_reported`/override 等——`verify()`
fail-safe 兜底，§1.1b 已知残差）⑤ **教写/教删指令文本**（决定性桶，两表如下）。
`install/backup-handoff-state.sh`（纯 tar 归档读方）、`install/install.sh`（`ls` 读方）、
`install/ledger-verify-sweep.sh`（跑 verify 读方）零写者命中；templates.py 物理行级复扫：按上列
形状正则集全量实扫 = **33 行**形状行（fix2 版记「24 行全数过目」与其自己声明的正则集实扫结果不符，
当时实际用的窄子集无从追溯——1b-2 fix3 以可复现全集重扫为准），33 行逐行归类：教写/教删 8
（⑤-A 表 templates.py 6 行〔:165/:176/:279/:338/:482/:522〕+ ⑤-B 表 :588 与 :389〔:389 = ⑤-B
「:141 块内」override JSON 教写的物理行〕）+ 读方 7（:157/:192/:234/:345/:477/:696/:788）+
代码构径 2（:455/:610）+ prose/docstring/诊断 16。8 个教学行 fix2 时已全数在 ⑤-A/⑤-B 表内，
故无论当时 24 行子集为何、9 行 delta 必落 prose/读方/构径三桶——零新增教写命中、既有归类零变化。

**⑤-A 教写/教删【censused kind relpath】全量命中（13 处物理教学行 / 表内 11 个行项；计数规则 =
按物理教学行：`templates.py:165`/`:176` 与 `retro_gate.py:479`/`:480` 各两行共享一个行项，
`watchdog.py:923` 的 rm 教学行〔经 :909-:911 拼路径〕计 1 行，`retro_gate.py:1020-1021` 跨行
reason 文案计 1 行——fix2 版表头「11 处物理教学点」与其表内 12 个被引教学行两种数法都对不上，
1b-2 fix3 定死规则并随 F 项补录更新为 13）**：

| 位置 | 指令 | 目标 kind | 处置 |
|---|---|---|---|
| `templates.py:165` / `:176` | echo 教手写 | `queue.BLOCKED.md` | 已录（§1.1） |
| `templates.py:279` | 教 `touch` | `queue.heartbeat` | 已录 |
| `templates.py:338` | 教 `touch` | `queue.done` | 已录 |
| `templates.py:482` | `cat >` heredoc | `queue.BLOCKED.md` | 已录 |
| `templates.py:522` | 教 `touch` | `batch.sub.heartbeat` | 已录 |
| `retro_gate.py:479` / `:480` | 教 `rm` / 教 `touch` | `queue.BLOCKED.md` / `queue.done` | 已录 |
| ★ `retro_gate.py:1020-1021` | prose 教删（counter-corrupted 裁决 reason 文案「…然后清除 BLOCKED.md.」——指示删除动作、无具体命令形态） | `queue.BLOCKED.md` | **1b-2 fix3 补录（教删·prose 形态）→ §1.1 主表 delete 侧同步登记；kind 本就 UNVERIFIABLE、delete 侧已有 :479 教删，分类不变** |
| `watchdog.py:277` | 教 `touch`（mode-4 放弃路径） | `batch.sub.blocked` | 已录 |
| `watchdog.py:909-:911`→`:923` | 教 `rm`（mode-5 清理指引） | `ack.spawned` + `queue.singlepane` | 已录（fix1 §1.1d） |
| ★ `watchdog.py:425` | 教 `touch`（mode-6 重派路径） | `queue.uri` | **新发现 → §1.1 表 + ledger.py note 补录；分类不变（本就 UNVERIFIABLE）** |
| ★ `watchdog.py:426` | 教 `touch`（mode-6 放弃路径） | `queue.BLOCKED.md` | **新发现 → 同上补录；分类不变** |

**⑤-B 教写/教删【非 kind 目标】命中（如实登记，零处置需求）**：

| 位置 | 指令 | 目标 |
|---|---|---|
| `watchdog.py:424` / `:697` | 教 `rm` | `queue/<task>.529-suspected`（非 kind marker） |
| ★ `watchdog.py:276` | 教 `touch`（mode-4 重试路径，与已录 :277 同一 f-string 块） | `batches/<batch>/<sub>.retry`（非 kind marker；幽灵 teach——`.retry` 除本教学行外全 repo 零命中、无任何消费者代码。1b-2 fix3 补录） |
| `templates.py:343` | 教 `rm` | `{handoff_home}/STOP_AUTO` |
| `templates.py:588` | 教 `touch` | `batches/{batch_id}/STOP`（batch 暂停 marker，22-kind 表无此条目——本轮新登记） |
| `templates.py:633` / `:634` | 教 `rm` / 教 `mv 到 .recovery/` | batch 半成品 repo 工作文件（非 sidecar，§1.1d 表已录） |
| `templates.py:141` 块内（§7.1/§7.9 bypass 段） | 教写 override JSON | `ack/<task>.retro.override.json`（uncensused ack.* 家族，fail-safe） |
| `retro_gate.py:479`（裁决路径 2 的后半） | 教 `touch` | retro override 文件（`_override_path`，uncensused ack.* 家族——同行前半的 `rm` BLOCKED.md 教删已录 ⑤-A/§1.1d） |
| `auto-continue.sh:226` | 教 `rm` | `$HANDOFF_ROOT/.relock-failed` |

**据此重核全部 22 kind 写者名单的结论**：唯一变更 = `queue.uri` / `queue.BLOCKED.md` 各补录一个
create 侧教写指令文本写者（`watchdog.py:425`/`:426`——两 kind 本就 UNVERIFIABLE，**分类不变**，
但 `queue.uri` 的「仅剩 prune.py、接上即可 promote」复活路径声明被证伪，§1.1 表已改真）；
**14 个 covered kind 在 ⑤-A 表零命中**（promotion 名单不变、无新降级）；其余 6 个 UNVERIFIABLE
kind 的既有写者名单与扫描输出零矛盾。COVERED 计数维持 **14/22**。

**诚实边界（已知残差声明）**：本法覆盖「字符串字面量里含 relpath 形状」的教学文本；若未来某教学
文案的路径全部经变量在运行时拼出（字面量里不含任何形状），单靠本扫描会漏——本轮 474 命中已核
实现存教学点位全部以字面量形状出现（含拼路径行），该逃逸面目前为空集，如实记为方法边界而非
「不存在」。

**followup 记账（1b-2 fix3 登记的两笔缺陷——1b-3 双双已修）**：

- ~~`dump.py:2079`（`handle_cleanup_orphan`）前缀 glob 偷删~~ → **1b-3 P1-1 已修
  （`6e71a9d`）**：`find_orphans` 的 launched 归属现为 glob 后逐个 `_LAUNCHED_NAME_RE`
  精确反解、task 全等才收（`dump.py:2084-2089`，与 fix2 P1-α `_scan_actual` 同一单一真相源
  正则）；碰撞对回归测试断言活兄弟文件幸存 + 账本零错铸 tombstone
  （tests/test_handoff_orphan.py `test_cleanup_orphan_apply_spares_prefix_sibling_launched`）。
- ~~`memory_baseline.py:193`（`_fallback_weak_proof`）同类前缀 glob~~ → **1b-3 P2-1 已修
  （`439ecc6`）**：同一修法（`memory_baseline.py:198-203`），兄弟任务更新的 launched mtime
  不再混入 `max()` 污染 launch_ts；碰撞对单测
  （tests/test_memory_baseline.py `test_fallback_weak_proof_ignores_prefix_sibling_launched`）。

**1b-3 目标封闭扫描（新增两形状 `\.reclaim_ack\.json` / `\.host_pid\.json` 的首轮全范围实跑）**：
对 census 扫描范围全量（`src/` + `install/*.sh` + `extension/src/*.ts`）按两新形状（含裸
`reclaim_ack`/`host_pid` 宽化词干）grep：python 侧 33 行命中（config.py 5〔`reclaim_ack_timeout`
配置字段名词干误中，非路径形状〕/ ledger.py 9〔kind 注册与 census mirror 注释=代码构径桶①〕/
reclaim.py 18〔路径构造函数 `:214`/`:222`、facade 调用 `:935-940`/`:1237-1240`=桶①，其余
docstring/诊断文案=桶②〕/ prune.py 1〔排除清单注释=桶②〕）；ts 侧 16 行命中（extension.ts 8 +
handoffLedger.ts 4 + handoffReclaim.ts 3 + handoffClose.ts 1——relpath 构造/kind 常量=桶①，
其余注释=桶②；`handoffReclaim.ts:129` 的 relPath 构造即被插桩写者本身的喂入路径，非独立写者）；
bash 侧（`install/*.sh`）**零命中**。**⑤ 教写/教删指令文本桶：零命中**——两新 kind 无
out-of-band 写者，covered 判定的闭合性由本扫描背书（见 §1.1f）。

### 1.1f node 写点表（1b-3 普查 + 接入处置 · node 侧五步法）

**方法**：对 `extension/src/*.ts` 全量机器化枚举 node 写 idiom 全集（§1.2 步骤 1 node 侧
allowlist `writeFileSync`，加扫 `mkdirSync`/`renameSync`/`unlinkSync`/`appendFileSync`/
`rmSync`/`rmdirSync`/`copyFileSync`/`createWriteStream`/`fs.promises` 全族防漏）。实跑结果：
**写原语命中仅 extension.ts 一个文件的两个函数块**（`handoffClose.ts`/`handoffReclaim.ts` 纯
决策逻辑零写原语；`handoffLedger.ts` 为 1b-3 新增的账本发射模块、自身零 sidecar 写）。行号以
`439ecc6` 树为准。

| 位置 | idiom | 目标 | kind 归类 | 处置 |
|---|---|---|---|---|
| `extension.ts:70-98`（`writeReclaimAck`——§6c ack 族唯一写函数；poll 腿/URI 腿/close_issued 三调用点全走它） | `mkdirSync` + `writeFileSync`(tmp) + `renameSync` 原子替换 | `ack/<task>.reclaim_ack.json` | `ack.reclaim_ack` = kind（1b-3 新登记） | **1b-3 接入**（:84-94 committed-event，rename 落地后才发；op 按写前存在性 create/update〔:76〕，镜像 write_ack `_ack_op`） |
| `extension.ts:110-145`（`writeHostPid`——PID dead-man token，activate 时写） | 同上 | `ack/<task>.host_pid.json` | `ack.host_pid` = kind（1b-3 新登记） | **1b-3 接入**（:131-141，同上；reload 重 activate 覆写=update） |

**接入形态（镜像 §1.1c bash 双保险，第二个机器写者身份）**：写操作**成功之后**
（committed-event）经 `extension/src/handoffLedger.ts` `ledgerAppend()` 调
`handoff ledger append`——绝对路径（extension host 与 launchd 同病：PATH 无 console-script；
默认 `/opt/homebrew/Caskroom/miniforge/base/bin/handoff`，与 bash 侧共用 `HANDOFF_LEDGER_BIN`
env 旋钮）+ `--source vscode-extension --writer extension.ts`（CLI 侧 argparse 封闭白名单
1b-3 扩为三值：`cli-manual|bash-launcher|vscode-extension` × `cli-manual|auto-continue.sh|
extension.ts`，`ledger.py:1278/:1283`——`source:"python"` 仍只属真 facade，防伪不变量不破）+
`HANDOFF_HOME` 显式注入（= extension 自身写 sidecar 的同一 root `~/.claude-handoff`，防 CLI
config 默认 `~/.handoff` 岔家）+ fire-and-forget 硬界（spawn `timeout` 10s→SIGKILL，镜像
`HANDOFF_LEDGER_TIMEOUT`）+ 全 fail-open（binary 缺失=零成本跳过〔X_OK 探测，镜像 `[ -x ]`
门〕、spawn 同步异常吞、async `error` 事件挂监听防 uncaught——任何失败只进 output channel 日志，
扩展原功能字节不变）。`detached+unref`：`writeReclaimAck` 的 close_issued ack 紧接
`workbench.action.closeWindow` 杀 host——detach 让毫秒级 CLI 不随 host 陪葬；残余诚实声明=
host 先死且 CLI 病态挂死时该子进程无界（接受：等价于漏发事件→verify extra→DEGRADED，绝不假
OK）。**方案取舍（best-solution-selection 留痕）**：a) CLI 外呼（取）vs b) node 直写
spool/events.jsonl（弃：绕开「writer 经受控入口」防伪姿态、需在 TS 复制 append 的
secret-scan/bounded-write/O_APPEND 语义=双实现漂移面）——比较详见 1b-3 worker 报告。

**delete 侧闭合（跨语言写者组合的第一例）**：`ack.reclaim_ack` 的消费删除方 = python
（reclaim.py `_terminate_pending_state` :938 + 写 pending 前 stale-ack 预清 :1238），1b-3 一并
迁 `ledger_unlink()`（模块级 `_lref` helper `reclaim.py:98`，writer=`reclaim.py`）；毗邻的
`reclaim_pending.json` unlink 与 `atomic_replace` 创建**保持零事件**（uncensused，见下）。
`ack.host_pid` 无删除方（prune.py `ACK_SIDECAR_EXTS` 明示排除 §6c 协议文件〔`prune.py:45`〕）。
两 kind 的指令文本写者=目标封闭扫描零命中（§1.1e 1b-3 段）→ **covered** 成立。

**明确不扩表（如实移交）**：`ack/<task>.reclaim_pending.json`（producer 状态文件：reclaim.py
`atomic_replace` 创建〔:1244 区〕+ 4 处 unlink 消费）仍属 census 桶 ④ uncensused 残差——它是
python 单方读写、与 node 写点无关，扩表+facade 线程属后续 python 切片，本切片禁凑 scope。

**fail-open 边界的诚实说明（node 侧）**：extension 侧 append 失败（CLI 缺失/timeout/refuse/
host 先死）**不落 spool**（同 bash 侧：spool 是 python 进程内 fallback）——漏发事件表现为
verify 的 extra 分歧 → 该 kind 判 `DEGRADED`，绝不假 OK。

**迁移噪音（同 §1.1c 先例，部署时必做）**：1b-3 部署前已存在的 `*.reclaim_ack.json`/
`*.host_pid.json` 存量文件无事件史，两新 kind 一经注册即被 verify 扫描 → 存量全部报
extra→DEGRADED 且无自动衰减。**真解 = 部署后重跑 `handoff ledger baseline --project
handoff-fanout`**（幂等：有事件史的 relpath 全跳过，只为两新 kind 的存量补 `baseline-snapshot`
事件——这正是 baseline 为「观察者中途扩视野」设计的场景）。

### 1.2 显式排除（不进 1a 账本，理由记录 — 不是遗漏，是 scope 决策）

| 对象 | 出现位置 | 排除理由 |
|---|---|---|
| `*.handoff.code-workspace`（singlepane `ws_file` / worktree `cws`） | `dump.py:641`（`write_text`）/ `spawn.py:498`（`atomic_replace`）/ `spawn.py:313`（`unlink`，`_rollback`） | 这是 VS Code 编辑器读的**载荷文件**，不是 watchdog/闸解析的协议判定 sidecar（AC-1 的「sidecar 变更事件」指协议状态，不指编辑器 payload）。unlink 调用点仍按 §2 规则迁移到 `ledger_unlink()`（facade 统一），但传 `ledger=None`——即「migrate 调用点」与「migrate 语义」分开处理。 |
| `_recovery/orphans-<ts>.json` | `dump.py:2166`（`write_text`） | **跨项目全局文件**（`handoff_root() / "_recovery"`，不挂在任何单一 `<project>/`），不吻合本账本「每项目一本」的模型；且是操作员触发的诊断快照，非协议状态。留作 uncovered，不建 facade 调用。 |
| `queue/INBOX-*`（跨项目 INBOX 投递，如 dharmaxis 中枢直投 `queue/INBOX-from-*.md`） | `ledger.py` `_enumerate_tasks`（queue 枚举循环）按常量 `_EXTERNAL_DELIVERY_PREFIXES = ("INBOX-",)` 排除 | **不是 task sidecar**：跨项目消息收件箱，无 `.uri`、不经任何 handoff 写路径 → 账本天然无 create 事件。它恰好落 `queue/` 且匹配 `{task}.md` 形状，若被 `_enumerate_tasks` 反推成 task，`verify` 会把它当某 task 的 `queue.md` → 永久 `extra` → DEGRADED，毒化 sweep 告警通道（C0）。故 `_enumerate_tasks` 明确排除、**不计入 verify scope**（`verify_all` × `baseline` 同源 `_enumerate_tasks`，一处排除双处生效）。前缀元组可扩展；无 `INBOX-` 开头的真 task（task id 由 spawn 生成，命名 `sw-*`/`dx-*`/`dump-*`），故不误伤。`_scan_actual` 无需对称改动——它按 `_KIND_FILE` 模板对**给定 task** 精确取样（非前缀/glob），任何真 task 的 `{task}.md` 探测都不会命中 INBOX 文件名。 |

## 2. `atomic_replace` temp 路径归一化规则（verify 实况扫描必须遵守）

`atomic.atomic_replace` 写入时会先建临时文件 `{parent}/.{name}.tmp.{pid}.{monotonic_ns}`，
`os.replace` 成功后临时文件消失；失败路径会 `tmp.unlink()`。**任何真实文件系统扫描（verify 的
"actual" 侧）在 glob 一个目录寻找某 kind 的候选文件时，必须用正则
`^\.(?P<name>.+)\.tmp\.\d+\.\d+$` 排除匹配到的条目**——它们是握手窗口内的瞬态产物，从未被
任何 kind 的「稳态」认领，把它们计入「多出（extra）」是假阳性。`ledger.py` 的 `_scan_actual()`
落这条规则。（**1b-3 注**：node 侧 extension.ts 的原子替换 temp 形状不同——`<name>.tmp-<pid>`
后缀式——但 `_scan_actual` 只按 `_KIND_FILE` 模板精确路径取样、`_enumerate_tasks` 只按注册
后缀反解，两处对该形状天然不可见，无需扩正则；如未来改为目录 glob 扫描须同步补排除。）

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

**宽模式（fix2 修正 — 原方法有 bug，见下）**：跨全仓 `src/` 用同一组 idiom 扫描：

```
grep -rn "atomic_replace(\|write_with_fsync(\|atomic_create(\|\.unlink(\|\.write_text(\|\.write_bytes(\|\.touch(\|os\.replace(\|os\.rename(\|shutil\." src/
```

真实命中（fix2 重新完整跑一遍，非 dump.py/spawn.py/atomic.py/ledger.py 部分）：`audit_evidence.py`
/ `codex_audit.py` / `coord_dispatch.py` / `gc_singlepane.py` / `handoff_precheck.py` /
`heartbeat.py` / `memory_baseline.py` / `prune.py` / `reclaim.py` / `retro_gate.py` /
`safe_commit.py` / `status_board.py` / `succession_authority.py` / `supervisor/ack_inbox.py` /
`supervisor/supervisor_tick.py` / **`watchdog.py`** / `worktree.py`。

**原版自证的方法性 bug（fix2 P1-A 根因）**：原文档在这里只列了 11 个模块（`reclaim.py` /
`status_board.py` / `gc_singlepane.py` / `worktree.py` / `retro_gate.py` /
`succession_authority.py` / `codex_audit.py` / `spawner_focus.py` / `heartbeat.py` /
`supervisor/event_log.py` / `memory_baseline.py`）；`spawner_focus.py` 与 `supervisor/event_log.py`
两个文件仍在当前树上，但今日用同一条 grep 命令重跑零命中——这两个模块大概率在原版census编写后被
重构掉了匹配到的写操作（无法可靠追溯到具体历史 commit，如实记录现状而非臆断），不属于本次要修的
缺口。真正的缺口是**漏了
`watchdog.py`、`prune.py`、`audit_evidence.py`、`coord_dispatch.py`、`handoff_precheck.py`、
`safe_commit.py`、`supervisor/ack_inbox.py`、`supervisor/supervisor_tick.py`**——用 fix2 的宽模式
命令重新在当前树上跑一遍即可直接复现这个差集，不是某种只在历史某个 commit 才成立的瞬态状态。

更严重的是方法论本身：原版自证的判定规则是**「宽模式命中的模块 ∉ {dump.py, spawn.py} ⇒ 自动落
1b ⇒ 与 1a in-scope 边界无关，diff 为空」**——这条规则在 §1.1 的分类学下是**错的**：covered/
UNVERIFIABLE 是 **(kind × op)** 的属性，不是「哪个模块调用了写入原语」的属性。`watchdog.py` 恰好
是一个反例：它是 in-scope 相邻的 python 模块，其若干调用点（`_dump_degraded_fan_in` 的直接
`atomic_replace`/`atomic_create`/`write_with_fsync`、mode 2 的裸 `unlink`、`:143` 未传 `cfg` 的
`load_manifest` 调用）精确命中了 dump.py/spawn.py 已声明 covered 的**同一批 kind**（`queue.md`/
`queue.BLOCKED.md`/`batch.fanin_triggered`/`batch.corrupted`/`batch.fanin_env`）——按「模块过滤」
规则它被当作「1b，不影响」直接放过，但按 AC-1 的真规则（「kind 有任一 uncovered 可能写者 → 恒
UNVERIFIABLE」）它必须让这些 kind 集体降级。`worktree.py`（`ack.worktree` 的裸 GC unlink）与
`gc_singlepane.py`（`queue.singlepane` 的 `shutil.move` quarantine）是另外两个同类反例（P1-C）。
（**1b-1（`5f11b28`）已把这三个模块的上述调用点全部接入 facade，故这批 kind 现已 promoted 为
covered——见 §1.1；本段是 fix2/fix3 普查方法论的历史推导，讲「模块过滤」规则为何错，不是当前判定。**）

**修正后的自证方法**：宽模式每命中一个 `{dump.py, spawn.py}` 之外的调用点，除了记录「这个模块本身
不在 1a facade 迁移对象里」，**还必须额外核对该调用点的写入目标 relpath 是否匹配 §1.1 `_KIND_FILE`
（含 batch.* 的特殊路径）里任何一个已有 kind 的模式**——命中即该 kind 必须（重新）判 UNVERIFIABLE，
不能因为写它的模块「属于 1b」就当作与 1a 无关而略过；不命中（写入目标不是任何已知 kind 的 relpath，
例如 `.spawn.lock`、`watchdog.lock`、`_watchdog_triggered`、`*.529-suspected`、
`*.stale-spawn`、`ack.reclaim_ack`/`ack.host_pid`（node）等）才真正可以放心归 1b/不影响。
（**1b-3 更新**：末两例已不再是「非 kind」——`ack.reclaim_ack`/`ack.host_pid` 经 1b-3 扩表为
正式 censused kind 且 covered，见 §1.1/§1.1f；本段其余为 fix2 方法论历史推导，保留原文。）

**本次实际核对范围（如实声明，防止过度声称完整性）**：fix2 按上述修正方法**完整核对了**
`watchdog.py` 全部命中（§1.1a 表，14 处逐条过）、`worktree.py`、`gc_singlepane.py`——这三个是当时
brief 点名 + 中枢外脑对抗核验 CONFIRMED 的模块。**fix3 补完了其余 14 个宽模式命中模块的逐条核对**
（`audit_evidence.py`/`codex_audit.py`/`coord_dispatch.py`/`handoff_precheck.py`/`heartbeat.py`/
`memory_baseline.py`/`prune.py`/`reclaim.py`/`retro_gate.py`/`safe_commit.py`/`status_board.py`/
`succession_authority.py`/`supervisor/ack_inbox.py`/`supervisor/supervisor_tick.py`）——对每个模块
的每一处写入 primitive 命中（含 P1-δ 补上的 `open(...'w'|'a')` idiom）逐一核对目标 relpath 是否
匹配 §1.1 `_KIND_FILE`（或 batch.* 特殊路径）里任何一个已有 kind，结果：
- **命中已有 kind**：`codex_audit.py`（`queue.done`，非-dump python 模块写者，1b-1 已接 `ledger_write_text`，见 §1.1b）、
  `retro_gate.py`（`queue.done` 的指令文本教写〔out-of-band，仍在〕 + `queue.BLOCKED.md` 的 `_write_blocked_md`
  写者〔fix3-δ 当时是裸 `open(...'a')`，1b-1 已接 `ledger_append_text`〕）——**均已折入 §1.1/§1.1b**；两 kind 仍
  UNVERIFIABLE 因各自剩的 out-of-band 指令文本写者，追加记录不改判定。
- **零命中**（写入目标不落在任何已知 kind 的 relpath 上）：其余 12 个模块（`audit_evidence.py`/
  `coord_dispatch.py`/`handoff_precheck.py`/`heartbeat.py`（只写非 kind 目标：`_fan_in_started`
  〔:97 `atomic_create`〕/`_fan_in_heartbeat`〔:102/:143 `touch`〕/`_fan_in_done`〔:170
  `atomic_create`〕哨兵族 + `metrics.jsonl`〔:196-198 `O_APPEND`〕——不触 censused kind；fix2 版
  「除只读 load_manifest/*.done glob 外无写」字面为假，1b-2 fix3 改真、分类零影响）/
  `memory_baseline.py`/`prune.py`（删的是已 UNVERIFIABLE 的 `queue.heartbeat`/
  `queue.uri`/`529-suspected` 或未censused 的 `ack.worker_reported`）/`reclaim.py`
  （**1b-3 更新**：其 `ack/<task>.reclaim_ack.json` 两处 unlink 随该 kind 扩表已迁
  `ledger_unlink()` 接 facade，见 §1.1f；`reclaim_pending.json` 读写仍属残差）/
  `safe_commit.py`/`status_board.py`/`succession_authority.py`/`supervisor/ack_inbox.py`/
  `supervisor/supervisor_tick.py`）的写操作全部落在完全不同、22 kind 普查表里从未出现过的
  sidecar 家族（`ack/<task>.reclaim_*`、`ack/<task>.host_pid.json`
  （**此两族的 reclaim_ack/host_pid 成员 1b-3 已扩表为正式 kind**）、
  `ack/<task>.owner_ack.*.json`、`ack/<task>.audit.*`、`ack/<task>.worker_reported`、
  `authority/succession-*.token`、`audit/<task>/<run>/*`、`waves/<wave_id>.manifest.json`
  等），这些落在 `verify()` 的「uncensused kind」fail-safe 里（详见 §1.1b）。
- 另有一处方法性发现：本次核对补上了 `open(...'w'|'a'|'wb'|'ab')` idiom——fix1/fix2 两版窄/宽
  模式 grep 命令实际上都没有覆盖这个 idiom（§1.1 方法步骤 1 的 allowlist 文字上写了它，但历次
  实跑的 grep 命令字符串遗漏），这正是 fix3-δ 当时 `retro_gate.py` `_write_blocked_md` 的裸 `open()` 直写此前完全没被任何一版
  grep 捕获到的根因（该写者 1b-1 已接 `ledger_append_text`（`retro_gate.py:494`）、原 open() 所在的 line 463 现为 `ev_path = str(...)` 赋值）——本表已在 §7「方法（§1.2 五步）」的命令示例层面记下这个教训（grep 命令必须
  与文字 allowlist 逐项对齐，不能只靠文字描述）。

**结论：diff 不再为空，且 14 个残差模块已清零** — 窄模式枚举的 in-scope 清单（dump.py/spawn.py）
本身无变化；宽模式的自证方法已从「模块级过滤」修正为「kind 级交叉核对」，fix2+fix3 两轮合计对
16 个宽模式命中模块（`watchdog.py`/`worktree.py`/`gc_singlepane.py`/其余 13 个）全部完成核对，
新增 9 个 kind 的 UNVERIFIABLE 重分类（fix2 的 7 个 + fix3 的 `queue.done`/`batch.sub.blocked`
共 2 个，见 §1.1 表 + §1.1a + §1.1b）。宽模式命中模块的「模块级」核对至此已闭环；仍然明确移交、
不算本表 scope 的是这些模块暴露出的**新 sidecar 家族本身**（`ack.reclaim_*`/`ack.owner_ack`/
`authority/*` 等）尚未被普查表**逐 kind 枚举登记**——它们靠 `verify()` 的「uncensused kind」
fail-safe 兜底（恒 UNVERIFIABLE，不会误报 OK/DEGRADED），但若要把它们变成本表 §1.1 里的正式 kind
条目（从而将来有机会被 facade 覆盖为 covered），需要 1b（或下一轮 census 扩表）逐个登记，不在 1a
scope 内（design §6 non-goals：不接其余写者）。

## 4. unlink 迁移清单（DoD 硬项，共 16 处，全部改用 `ledger_unlink()`）

行号为实现完成后的现状（初版普查时行号见 git blame；kind/语义未变，实现期只有行号随插入代码上移）。

| # | 文件:行 | 目标 relpath | kind | `ledger=` |
|---|---|---|---|---|
| 1 | dump.py:603 | `queue/<task>.singlepane` | `queue.singlepane` | 实参 |
| 2 | dump.py:680 | `queue/<task>.singlepane`（except 分支） | `queue.singlepane` | 实参 |
| 3 | dump.py:1256 | `queue/<task>.uri` | `queue.uri` | 实参 |
| 4 | dump.py:1262 | `queue/<task>.heartbeat` | `queue.heartbeat` | 实参（kind 本身 UNVERIFIABLE，delete 事件仍记） |
| 5 | dump.py:1281 | `queue/<task>.uri` | `queue.uri` | 实参 |
| 6 | dump.py:1285 | `queue/<task>.heartbeat` | `queue.heartbeat` | 实参 |
| 7 | dump.py:1297 | `queue/<task>.BLOCKED.md` | `queue.BLOCKED.md` | 实参 |
| 8 | dump.py:1886 | `batches/<batch>/_fanin_blocked` | `batch.fanin_blocked` | 实参 |
| 9 | dump.py:1989 | `batches/<batch>/<sub>.heartbeat` | `batch.sub.heartbeat` | 实参 |
| 10 | dump.py:2035 | `batches/<batch>/<sub>.heartbeat` | `batch.sub.heartbeat` | 实参 |
| 11 | dump.py:2147 | 循环：`ack.spawned`/`ack.submitted`/`ack.queued`/`queue.BLOCKED.md`/`ack.old_ready`/`queue.heartbeat`（按 dict key 逐个归类，非单一 kind） | 各自对应 | 实参（逐项） |
| 12 | dump.py:2152 | `launched/<task>-*.txt`（**1b-3 P1-1：清单来源 `find_orphans` 的归属改 `_LAUNCHED_NAME_RE` 精确反解**〔dump.py:2084-2089〕，前缀兄弟活任务文件不再入删除清单） | `launched` | 实参 |
| 13 | dump.py:2232 | `queue/<task>.uri` | `queue.uri` | 实参 |
| 14 | spawn.py:307 | `queue/<task>.uri` + `queue/<task>.singlepane`（循环） | `queue.uri` / `queue.singlepane` | 实参 |
| 15 | spawn.py:313 | `*.handoff.code-workspace`（`ws_file`） | （排除，见 §1.2） | `None`（facade 调用点统一，但不记账） |
| 16 | spawn.py:395 | `ack/<task>.worktree` | `ack.worktree` | 实参 |

## 5. `write_text`/`touch` 9 处显式二选一（DoD 硬项）

行号为实现完成后的现状。

| # | 文件:行 | relpath | 决策 |
|---|---|---|---|
| 1 | dump.py:641 | `*.handoff.code-workspace`（singlepane ws_file） | **列 uncovered**（§1.2 排除，原样保留裸 `write_text`，不建 facade 调用） |
| 2 | dump.py:672 | `queue/<task>.singlepane` | **迁 facade**（`ledger_write_text`，kind=`queue.singlepane`） |
| 3 | dump.py:757 | `ack/<task>.singlepane_busy.txt` | **迁 facade**（kind=`ack.singlepane_busy`） |
| 4 | dump.py:1270 | `queue/<task>.BLOCKED.md` | **迁 facade**（kind=`queue.BLOCKED.md`） |
| 5 | dump.py:1318 | `ack/<task>.queued` | **迁 facade**（kind=`ack.queued`） |
| 6 | dump.py:1868 | `batches/<batch>/_fanin_blocked` | **迁 facade**（kind=`batch.fanin_blocked`） |
| 7 | dump.py:2166 | `_recovery/orphans-<ts>.json` | **列 uncovered**（§1.2 排除，跨项目全局文件） |
| 8 | dump.py:2221 | `queue/<task>.BLOCKED.md` | **迁 facade**（kind=`queue.BLOCKED.md`，同 #4） |
| 9 | dump.py:1255（`touch`） | `queue/<task>.done` | **迁 facade**（`ledger_touch`，kind=`queue.done`） |

## 6. verify 的 expected 计算来源

`handoff ledger verify --task <t> [--project <p>]`：

1. **replay** 该 project 账本（`ledger/events.jsonl`，只按物理文件序，见设计 §3.1）过滤出
   `task == t` 的事件，按 relpath 做 last-write-wins 折叠 → 得到「账本认为」每个 relpath 当前是
   `exists(content_hash=H)` 还是 `deleted`。
2. **实况扫描**（`_scan_actual`，遵守 §2 temp 路径归一化）对该 task 涉及的目录
   （`queue/`, `ack/`, `batches/*/`, `launched/`——launched 侧自 1b-2 fix2 起
   `_LAUNCHED_NAME_RE` 精确反解归属）按 §1.1 已知 relpath 模式枚举，得到「文件系统实况」。
3. 按 kind 分组比较：
   - kind 存在任一 uncovered 写者（§1.1 标 UNVERIFIABLE）→ 该 kind 直接判 `UNVERIFIABLE`，列出
     uncovered 写者名单，**不计入分歧统计**。
   - kind 全 covered → 比较账本 vs 实况：relpath 只在实况出现（账本无记录）→ `extra`；只在账本
     出现且账本说 exists（实况却没有）→ `missing`；两边都说 exists 但 `content_hash` 不同 →
     `content-mismatch`；两边一致 → 该 relpath OK。kind 内任一 relpath 有分歧 → 该 kind
     `DEGRADED`（如果分歧同时对应一条 spool 记录 / 撕裂尾行）或视为需要人工核查的不一致（无 spool
     佐证的真分歧同样不放行 OK——三态里没有第四态，DEGRADED 是唯一「非 OK 非纯不可判」的出口）。
   - kind 全 covered 且账本/实况完全一致，且本 task/窗口无关联 spool 条目、无撕裂尾行、无
     `spool_overflow` marker 命中、无 `corrupt_lines`（fix2 P1-D）命中 → `OK`。

**fix2 P1-D 修正**：「撕裂尾行」只是 events.jsonl 不可解析的一种（且只发生在物理最后一行、被容忍为
「append 中途崩溃」的正常现象）；**任何位置**的不可解析行（`corrupt_lines`，见 `replay()`）都会让
该 project 下**所有** task 的 verify 至少报 `DEGRADED`，不只是撞见撕裂尾行的那次——这与
`spool_overflow` sticky marker 的项目级连坐同一精神（1a 无轮转，`events.jsonl` 整个文件即「窗口」）。
写侧配套：`_append_line` 短写时尽力 `ftruncate` 回写前 offset，失败则补写一个换行把残行封口，两者
都失败才落 spool 标注 `partial_bytes_left`——目的是防止残字节在没有换行分隔的情况下被下一条成功
append 粘连成一行不可解析的垃圾，进而错误地「毁掉」紧邻它的好事件（读侧看不出好事件本身有问题，
只看到一整行解析失败）。

## 7. 1a 对真实 task 的诚实预期（复述 AC-1，防止误读为「全绿」）

**fix2 重大修正**：P1-A/B/C 把 `queue.md`/`queue.BLOCKED.md`/`ack.worktree`/`queue.singlepane`
从 OK 列移到 UNVERIFIABLE 列（watchdog.py/worktree.py/gc_singlepane.py 的未插桩写者，见 §1.1）——
这比 fix1 时的诚实预期更收紧：真实 dump/spawn 的单任务路径能报 OK 的 kind 集合比之前认为的更小。

**fix3 再次收紧（P1-α/β + P1-δ 治本重扫）**：`queue.done` 从 OK 列移到 UNVERIFIABLE 列
（codex_audit.py 非-dump python 模块直写 + templates.py/retro_gate.py 指令文本教写，三个独立
uncovered 写者，见 §1.1b）；`batch.sub.blocked` 从 covered 移到 UNVERIFIABLE（watchdog.py mode-4
恢复文案教写，见 §1.1）。

**1b-1 放宽（`5f11b28`：其余 python 写者接入 facade）**：fix2/fix3 把上述 6 个 kind 判 UNVERIFIABLE
的根因，都是「watchdog.py / worktree.py / gc_singlepane.py 的某个 python 调用点从未传 `ledger=`/
`cfg`」这一个 uncovered 写者。1b-1 把这些调用点全部接入 facade（watchdog.py 的降级/超时 fan-in +
mode-1 `load_manifest(cfg=cfg)` + mode-5 orphan、worktree.py GC reclaim 的 `ledger_unlink()`、
gc_singlepane.py `_quarantine` 的 `ledger_quarantine()`），使 `queue.md`/`ack.worktree`/
`queue.singlepane`/`batch.corrupted`/`batch.fanin_env`/`batch.fanin_triggered` 六个 kind **当时已知
的唯一** uncovered 写者关闭，**promoted from UNVERIFIABLE 为 covered**（`queue.singlepane` 后被
1b-2 fix1 复位，见下；其余五个现仍 covered，见 §1.1 + ledger.py `COVERED_KINDS`）。

**1b-2 再放宽（launcher bash 写点接入，见 §1.1c）**：`ack.spawned` / `ack.submitted` / `launched`
三个 kind **当时已知的**唯一 uncovered 写者就是 launcher 的 bash 直写（write_ack chokepoint + dispatch mv），
1b-2 把它们全部经绝对路径 CLI 接入（committed-event、fail-open 双保险），当时 **promoted from
UNVERIFIABLE 为 covered**。`queue.uri` 的 launcher mv 双侧也已接入，但 prune.py 的裸 unlink
（本次重扫新确认的 python-uncovered delete 写者）使它如实保持 UNVERIFIABLE（禁凑 covered）。

**1b-2 fix1 再收紧（删除侧指令文本扫描，见 §1.1d）**：`ack.spawned` 的 1b-2 promotion 与
`queue.singlepane` 的 1b-1 promotion 均被 AC-1 复位——`watchdog.py:923`（`_mark_stale_spawn`，
live mode-5）的清理指引教操作者/AI `rm` 这两个 relpath，教删指令文本是此前所有扫描方法都没查过
的删除侧盲区（同一缺陷类第三次复发）。两 kind 降回 **UNVERIFIABLE**；对其余 covered kind 的
删除侧全量补扫零新增命中（§1.1d）。

**1b-3 扩表（node 写点接入，见 §1.1f）**：census 表 22 kind → **24 kind**——新登记
`ack.reclaim_ack` / `ack.host_pid`（§6c reclaim 协议里 VS Code 扩展写的两个 sidecar，此前是
桶 ④ uncensused 残差）。两 kind 首登记即 **covered**：create/update 侧 = extension.ts 唯二写
chokepoint 经绝对路径 CLI 接入（`--source vscode-extension`，机器身份白名单第二席）；
`ack.reclaim_ack` 的 delete 侧 = reclaim.py 两处消费 unlink 同轮迁 `ledger_unlink()`；
`ack.host_pid` 从不删（prune 排除）；两新形状目标封闭扫描零指令文本写者。跨语言写者组合
（node create + python delete）为 census 首例。同轮 P1-1 修复 `handle_cleanup_orphan` 的
launched 前缀 glob 偷删（delete 语义修正，见 §1.1 `launched` 行 + §1.1e followup〔已修〕）。

**诚实覆盖率数字**：fix2+fix3 后有 **7 个**
（`ack.queued`/`ack.singlepane_busy`/`ack.old_ready`/`batch.manifest`/`batch.fanin_blocked`/
`batch.sub.done`/`batch.sub.env`）经逐 kind 重扫站得住脚；1b-1 promote 6 个（计 13），1b-2 又
promote 3 个（计 16），1b-2 fix1 按 §1.1d 删除侧扫描降回 2 个（`ack.spawned`/
`queue.singlepane`）= 14/22；**1b-3 扩表新增 2 个 covered（`ack.reclaim_ack`/`ack.host_pid`），
COVERED kind 总数现为 16/24**，是**唯一** `handoff ledger verify` 有机会报
`OK` 的 kind 集合（普通单 task 生命周期通常只会真正触达其中少数几个 breadcrumb sidecar，其余只在
busy/retro/batch/worktree-reclaim 等特定场景才会出现）——design v3.3 外脑测算「≈7/21」是 1b 前
的量级，1b-1 后 13/22，1b-2 后 16/22，1b-2 fix1 后 14/22，**1b-3 后精确值为 16/24**（剩余
8 个 UNVERIFIABLE 不变：`queue.heartbeat`/`batch.sub.heartbeat`/`queue.done`/`queue.BLOCKED.md`/
`batch.sub.blocked`/`queue.uri`/`ack.spawned`/`queue.singlepane`）。worktree worker 场景额外看到
`ack.host_pid`（activate 必写）/`ack.reclaim_ack`（reclaim 流程时）判 `OK`/`DEGRADED`——1b-3
部署**前**的存量文件同样报 extra→`DEGRADED`，须部署后重跑 `handoff ledger baseline` 回填
（§1.1f「迁移噪音」段）。

一次真实 dump/spawn（`handoff dump` / `handoff spawn`）产生的 task，`handoff ledger verify` 的
诚实结果（**1b-2 fix1 后**）= **`ack.queued` / `ack.singlepane_busy`（仅 busy 场景）/
`ack.old_ready`（仅 retro 场景）/ `queue.md` / `ack.worktree`（worktree 模式）
/ `ack.submitted` / `launched`（后两者 1b-2 起由 launcher CLI 接入，见 §1.1c；1b-2 部署**前**
已存在的存量 ack/launched 文件无事件，对老任务报 extra→`DEGRADED`——用
`handoff ledger baseline` 一次性回填消除，见 §1.1c「迁移噪音」段）判 `OK`/`DEGRADED`**；
**`queue.BLOCKED.md`（涉 BLOCKED 场景时）/ `queue.uri` / `queue.heartbeat` / `queue.done`
（fix3 新增）/ `ack.spawned` / `queue.singlepane`（后两者 1b-2 fix1 降级，见 §1.1d）判
`UNVERIFIABLE`**
（`queue.uri` 因 prune.py 裸 unlink（delete 侧）+ watchdog.py:425 mode-6 教 `touch`（create 侧，
1b-2 fix2 目标封闭扫描发现——「仅剩 prune.py 一个」的旧归因不实，见 §1.1e）；`queue.BLOCKED.md`
因 templates.py 的 out-of-band 教写 + retro_gate.py:479 教删（另 :1020-1021 同类 prose 教删，
1b-2 fix3 补录）+ watchdog.py:426 mode-6 教
`touch`（1b-2 fix2 补录）、`queue.done` 因 templates.py/retro_gate.py 两处指令文本教写——这两个
kind 的 python 写者 1b-1 已接 facade，但 out-of-band 写者仍在，按 AC-1 恒 `UNVERIFIABLE`，见
§1.1b；`queue.heartbeat` 是 AI-session `touch` 的部分；`ack.spawned`/`queue.singlepane` 因
watchdog.py:923 mode-5 清理指引教删，见 §1.1d）。
batch 相关 task（fan-in）会额外看到 `batch.corrupted`/`batch.fanin_env`/`batch.fanin_triggered`
判 `OK`/`DEGRADED`（1b-1 已接 facade），仅 `batch.sub.blocked`（fix3 新增，仅 529-suspected 恢复
场景，根因是 watchdog.py 自己打印的恢复文案）/ `batch.sub.heartbeat`（AI-session `touch`）仍判
`UNVERIFIABLE`。**不承诺全 kind OK** —— 若某次真实测出现全 kind OK（没有任何 UNVERIFIABLE），那本身是可疑
信号（意味着这次 task 从未触达任何混合所有权/python-uncovered kind，需要在报告里说明为什么，而
不是当成更好的结果）。
