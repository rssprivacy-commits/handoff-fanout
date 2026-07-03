# 🆔sw-hfv2-1a-ledger — worker 交付报告

worktree 分支：`handoff/sw-hfv2-1a-ledger`（commit `9240f8b`，base `main@0e1b332`，**未合 main**）

> **🔴 fix3 覆盖率订正（如实声明，本节权威覆盖下方 §1/§4 的原始数字）**：本报告 §1/§4 写于初版
> 交付时，当时census尚未经过 fix1/fix2/fix3 三轮外脑对抗审 + 治本重扫。**当前真实状态**（详见
> `docs/ledger-writer-census.md` §1.1/§1.1b/§7，那里才是权威 SOT）：22 个已登记 kind 里只有
> **7 个**（`ack.queued`/`ack.singlepane_busy`/`ack.old_ready`/`batch.manifest`/
> `batch.fanin_blocked`/`batch.sub.done`/`batch.sub.env`）真正 covered；`queue.md`/`queue.uri`/
> `queue.singlepane`/`queue.done`/`queue.BLOCKED.md`/`ack.worktree`/`batch.sub.blocked` 等
> **均已重分类为 UNVERIFIABLE**——下面 §1「12 covered + 5 UNVERIFIABLE」与 §4「python-covered
> kinds 全 OK」列出的 `queue.md`/`queue.uri`/`queue.singlepane`/`queue.done`/`ack.worktree`/
> `queue.BLOCKED.md` 六项，**均已不再准确**，保留原文只为如实记录当时的（不完整）状态，
> 请勿据此判断当前 verify 行为。

## 0. Phase 0 发现：brief 引用的设计稿在本 worktree 里不存在

`brief` 要求 Read `audits/hf-v2-evolution-design.md`，但该文件在本 worktree（以及任何 git 历史/分支）里都不存在——它只作为**未提交（`?? `）文件**存在于中枢的主 checkout `~/Projects/handoff-fanout/audits/` 下。已确认版本 = v3.3（R4 mini-verdict 已折入）。这不是我可以「顺着走」的小事——若直接假设文件不存在=设计未定稿而自行编造 scope，会产出「精美的错误答案」；已改为直接读中枢主 checkout 里的那份 v3.3 全文（134 行，只读，未改动/未纳入本次改动范围）。**给中枢的信号**：worktree worker 若被要求读一个未提交到 git 的中枢产物，路径解析会静默失败（`Read` 报 file not found 但不说明"其实在别的 checkout"）——以后跨 worktree 派工前，建议中枢把这类必读设计稿先 `git add`（哪怕只 add 不 commit，worktree 也看不到 untracked 文件；必须至少 commit 到一个 worker 能 fetch 到的分支/或直接把内容嵌进 brief）。

## 1. 写点清点结果（docs/ledger-writer-census.md）

- 全仓宽模式扫描（`src/` 全量 + `install/*.sh` + `extension/src/*.ts`）+ dump.py/spawn.py 窄模式扫描，diff 为空（细节见 census §3）。
- **in-scope kind 枚举**：17 个 kind（13 covered + 5 UNVERIFIABLE + `batch.corrupted`/`batch.fanin_triggered` 属 covered，实为 12 covered + 5 UNVERIFIABLE，见 census §1.1 最终表）。
- **实施期修正**：初版普查遗漏了 4 个 kind 的分类归位（`batch.sub.env`/`batch.fanin_env`/`batch.corrupted`/`batch.fanin_triggered`）——它们的**调用点**在最初的全量 grep 里已经被捕获（`write_role_env`/`load_manifest`/两处 `atomic_create`），但写 kind 枚举表时漏记。这是一个真实的方法论教训（已写进 census）：**grep 捕获了调用点 ≠ 分类学已完整归类**，宽窄双跑 diff 只保证「没漏调用点」，不保证「每个调用点都归对了 kind」。逐 call-site 过一遍代码时补上，未影响 unlink（16）/write_text+touch（9）两条硬计数。
- **显式排除 2 类**（判断，非遗漏，供中枢/外双脑复核）：
  1. `*.handoff.code-workspace`（singlepane `ws_file` + worktree `cws`）——VS Code 编辑器读的载荷文件，不是协议判定 sidecar；unlink 调用点仍统一走 `ledger_unlink()` facade（`ledger=None`），但不记账。
  2. `_recovery/orphans-<ts>.json`——跨项目全局文件（`handoff_root()/_recovery/`，不挂在任何单一 project 下），不吻合"每项目一本账"模型。

## 2. facade 覆盖率

- `atomic.py` 三个 chokepoint（`atomic_create`/`write_with_fsync`/`atomic_replace`）新增可选 `ledger=` kwarg，向后兼容（`None`=零行为变化）。
- 新建 `ledger_unlink()` / `ledger_touch()` / `ledger_write_text()` 三个 facade。
- **dump.py**：13 处 unlink 全迁移，9 处 write_text/touch 中 7 处迁 facade + 2 处显式列 uncovered；另外 7 处 `atomic_replace` + 7 处 `write_with_fsync` + 2 处 `atomic_create` 全部补了 `ledger=` 实参。
- **spawn.py**：3 处 unlink 全迁移（其中 1 处 `ledger=None`，见排除项）；4 处 `atomic_replace` 全部补 `ledger=` 实参。
- 一处**次要签名扩展**：`dump.load_manifest()` 新增可选 `cfg` 参数（仅 `trigger_fan_in_if_ready` 这个 in-scope 调用点传入）；`watchdog.py`（1b 范围）的调用点未传 `cfg`，其 `_corrupted` 标记因此不记账——接受的 gap，不是缺陷（watchdog.py 整体在 1b）。

## 3. 测试输出

- 新增 `tests/test_ledger.py`：**29 项全过**，覆盖 DoD 点名的每一项：covered-kind parity / 真实混合态断言（UNVERIFIABLE 非 OK/extra）/ uncensused-kind 兜底 UNVERIFIABLE / `ledger/` 只读故障注入（主流程零影响 + spool 增长 + verify DEGRADED 不假绿）/ readiness probe 失败 fail-closed（双写关闭，主写不受影响）/ 「append 失败路径不首次 mkdir spool」独立负断言 / spool overflow → sticky marker → verify 不得 OK / verify 输出携带 epoch id（含非零 epoch 读取）/ 撕裂尾行（含"非尾部撕裂行不设 torn 标记"的区分断言）/ 8 线程并发 append 交错（200 事件零冲突零损坏）/ secret-scan 对 delete_reason 的脱敏 / atomic_replace 临时文件不计入 extra / config 的 `ledger_shadow_projects` fail-closed 语义（含全局 CLAUDE.md 惯用的"裸字符串 typo 不迭代成字符"footgun 回归）/ `handoff ledger` CLI 四个子命令（`verify`/`tail`/`append`/`probe`）往返。
- 因签名变更同步修复 4 个既有测试文件的 monkeypatch fixture（`_write_uri`/`_write_sidecar`/`_rollback`/`atomic_replace`/`write_with_fsync` 的 probe/recorder wrapper 补 `cfg, project` 或 `**kwargs`）：`tests/test_reclaim.py` / `tests/test_spawn_fresh.py` / `tests/test_spawn_window_integration.py` / `tests/test_batch_atomic_writes.py`。
- **全量回归**：`PYTHONPATH=src DX_SPAWN_SH=... python -m pytest -q tests/` → **2290 passed, 3 skipped, 0 failed**（0 回归；跳过项与既有 known-test-failures.md 一致，非本次改动引入）。

## 4. 隔离环境真实测（DoD 2）

`HANDOFF_HOME` 指向 scratchpad 下的临时目录（非 watcher 监视路径，非 live home），`config.json` 开 `ledger_shadow_projects: ["e2eproj"]`：

1. `handoff dump --status active` → `handoff dump --status done`（真实一次任务生命周期）：产出 `ledger/events.jsonl` 6 条事件，含 **1 条 `queue.uri` 的 delete tombstone**（`op:"delete"`，`content_hash` = 删前内容哈希，与 create/update 时记的哈希一致，证明 tombstone 语义正确）。
2. 真实 `handoff spawn`（`--isolation singlepane`，非 dump 路径）：产出 `queue.singlepane` + `queue.uri` 两条事件，`writer:"spawn.py"`。
3. `handoff ledger verify --project e2eproj --task <t>` 对两个真实 task 的完整输出（见下）：**python-covered kinds 全 OK**（`queue.md`/`queue.uri`/`queue.singlepane`/`queue.done`/`ack.queued`/`ack.old_ready`/`ack.worktree`/`queue.BLOCKED.md`/`ack.singlepane_busy`），**launcher/AI-session 写的 kinds 全 UNVERIFIABLE**（`ack.spawned`/`ack.submitted`/`queue.heartbeat`）——与 census §7「1a 诚实预期」逐字吻合，无一处假 OK、无一处把 out-of-band 活动误报成 extra。
4. 事后确认：`~/.claude-handoff/handoff-fanout/` 下未产生任何 `e2eproj` 残留（隔离干净，未触发 launchd watcher / 未自派）。

完整 verify JSON（两个 task）已贴在本次会话记录里；关键摘录：
```
t-e2e-2  (done, 含 delete tombstone): queue.uri → OK, queue.heartbeat → UNVERIFIABLE
t-e2e-spawn1 (spawn, singlepane):     queue.singlepane → OK, ack.spawned → UNVERIFIABLE
```

## 5. 坑 / 超 scope 发现（只报不修）

1. **§0 提到的设计稿路径缺口**——已上报，建议中枢日后 worker 派工前把必读设计稿至少 commit 到 worker 能看到的分支。
2. 真实环境跑 `handoff dump`/`handoff spawn` 时，ambient shell 继承了 `HANDOFF_AUDIT_MANDATE=1` / `HANDOFF_RETRO_MANDATE=1`（本机全局 launchd env）——这两个闸与本次账本功能无关，但会阻断任何裸 `--status active` 调用；隔离测试里手动 `unset` 掉了。这不是本次任务的 bug，只是「隔离测试」这件事本身的一个环境细节，记录下来供以后类似任务参考。
3. `ledger_shadow_projects` 与 `worktree_projects`/`singlepane_projects`/`mandate_projects` 等既有 `*_projects` 槽是同构但**独立**的字段——目前没有一个「万物 `*_projects` 统一解析」的抽象层，每个新 flag 都要在 `config.py` 里重复约 15 行 fail-open/fail-closed 判断逻辑。这不是本次任务的缺陷（照抄既有先例是正确选择——不该在此顺手做一次跨 5+ 个字段的抽象重构，超出「只动必须动的」范围），但如果 1b/1c 还要加更多 `*_projects` 槽，值得中枢单独考虑一次性抽出 `_parse_slug_list_field` 之类的小助手（`_anchor_slug_list` 已经是这个方向的雏形，只是还没被非 anchor 字段复用）。
4. 未接其余写者（1b 范围，设计已声明 non-goal，仅复述留痕）：`retro_gate.py` / `autoclose_gate.py` / `reclaim.py` / `worktree.py` / `prune.py` / `gc_singlepane.py` / `watchdog.py`（python）；`install/auto-continue.sh`（bash，~25 处）；VS Code 扩展（node，`ack.reclaim_ack` / `ack.host_pid`）。

## 6. DoD 自检

| DoD 项 | 状态 |
|---|---|
| 全量测试 0 fail + 新测试全过 + 普查自证 diff 为空 | ✅ 2290 passed / 0 failed；`test_ledger.py` 29/29；census §3 diff 为空 |
| 隔离环境真实 dump/spawn → events.jsonl 落账（≥1 条 delete tombstone）→ verify per-kind 三态报告 | ✅ 见 §4 |
| 普查表交付 + uncovered writers 名单移交 1b | ✅ `docs/ledger-writer-census.md` |
| commit 到 worktree 分支，不合 main | ✅ `9240f8b`，仍在 `handoff/sw-hfv2-1a-ledger` |
| 报告：写点清点/facade 覆盖率/测试输出/坑 | ✅ 本文件 |

## §6b 信任根声明

本报告只陈述事实与发现，不自我 discharge、不写共享 MEMORY.md/open-loops、未自派、未合 main、未 push main。GREEN 判定留给中枢零信任复审 + 外双脑。
