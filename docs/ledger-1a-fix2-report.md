# 🆔sw-hfv2-1a-fix2 — Fixer 交付报告

worktree 分支：`handoff/sw-hfv2-1a-fix2`（base `handoff/sw-hfv2-1a-fix1@05586fd`，**未合 main、未 push**）

接力方式：worktree 起初 `git switch -c` 失败（分支已存在，指向 main，无独立提交）→ 确认无本地改动丢失后
`git reset --hard handoff/sw-hfv2-1a-fix1` 重指到前任 tip。

## 0. 修复清单逐项对照

### P1-A（census 完整性）

- **问题**：`watchdog.py:303 atomic_replace(queue/<fan_in_task>.md)`、`:308
  atomic_replace(queue/<fan_in_task>.uri)`、`:219 atomic_create(batch/_fanin_triggered)` 用的正是
  普查 idiom（`atomic_replace`/`atomic_create`），却不在 census §3 的宽扫描命中模块名单里——census
  自己声称"跑过宽模式覆盖全仓"，但重跑同一条 grep 命令，`watchdog.py` 直接命中。
- **根因排查**（brief 要求「查清宽扫描为何漏它」）：原版 census §3 的自证方法是**按模块过滤**——
  "宽模式命中的模块 ∉ {dump.py, spawn.py} ⇒ 自动归 1b ⇒ 与 1a in-scope 边界无关"。这条规则本身是
  错的：covered/UNVERIFIABLE 是 **(kind × op)** 的属性，不是「哪个模块调用了写入原语」的属性。
  `watchdog.py` 是一个 in-scope 相邻的 python 模块，它的若干调用点精确命中了 dump.py/spawn.py 已
  声明 covered 的**同一批 kind**，只是从未传 `ledger=`（或从未线程 `cfg`）——按模块过滤规则会被
  直接放过，但按 AC-1 真正的规则（kind 有任一 uncovered 可能写者 → 恒 UNVERIFIABLE）必须让这些
  kind 集体降级。**另**：重新完整跑一遍宽模式 grep，还发现原版文档漏记的 7 个额外命中模块
  （`prune.py`/`audit_evidence.py`/`coord_dispatch.py`/`handoff_precheck.py`/`safe_commit.py`/
  `supervisor/ack_inbox.py`/`supervisor/supervisor_tick.py`），以及两个原文档提及但当前树零命中
  的模块（`spawner_focus.py`/`supervisor/event_log.py`，大概率是原版编写后被重构掉了写操作，
  已如实记录而非臆断历史）。
- **完整核对 watchdog.py 全部 14 处 primitive 命中**（逐条见
  `docs/ledger-writer-census.md` §1.1a 新表），发现除 brief 点名的 3 处外，还有**同类未插桩写
  路径**命中另外 3 个既有 kind：
  - `watchdog.py:180`（mode 2 心跳陈旧重置）裸 `.unlink()` 清 `_fanin_triggered`（delete 侧未插桩）
  - `watchdog.py:143`（mode 1/2 前置 manifest 检查）`dump.load_manifest(batch_dir)` 从不传 `cfg`
    → `batch.corrupted` 的埋点被静默跳过（`dump.py` 自己的 docstring 已经承认这个跳过，但 kind
    仍标 covered，与 AC-1 矛盾）
  - `watchdog.py:278`（mode 3 降级 fan-in）`dump.write_role_env(...)` 不传 `ledger=` → `batch.fanin_env`
    未插桩
- **修**：`queue.md` / `batch.fanin_triggered` / `batch.corrupted` / `batch.fanin_env` 从
  `COVERED_KINDS` 移到 `UNVERIFIABLE_KINDS`（`queue.uri` 本已 UNVERIFIABLE，补记 watchdog.py 作为
  额外写者，不改判定）；`docs/ledger-writer-census.md` §1.1 表 + 新增 §1.1a「watchdog.py 补充」
  逐条列出全部 14 处命中的处置结论；§3 重写为「修正后的自证方法」（kind 级交叉核对，非模块级过滤）
  + 如实声明本次只核对了 brief 点名的 3 个模块（watchdog.py/worktree.py/gc_singlepane.py），其余
  14 个宽模式命中模块的 kind 级核对是已知未闭合项，明确移交 1b/下一轮 census 复核，不静默声称
  "已全部核对"。
- **测试**：`test_queue_md_is_unverifiable_after_watchdog_reclassification` /
  `test_batch_fanin_triggered_is_unverifiable_after_watchdog_reclassification` /
  `test_batch_corrupted_and_fanin_env_are_unverifiable_after_watchdog_reclassification`
  （`tests/test_ledger.py`）。

### P1-B（out-of-band 违规标 covered）

- **问题**：`queue.BLOCKED.md` 被 `ledger.py` 的 `COVERED_KINDS` 收录、census 只列 dump.py 两处
  facade 调用点——但规格 §1.2 步骤 3 点名 `templates.py` 教写 BLOCKED.md 为 out-of-band 写者。
- **实地核查**：`templates.py:165`/`:176`（`echo "   立即写 queue/$TASK.BLOCKED.md ..."`）+
  `templates.py:482`（`cat > {handoff_home}/{project}/queue/{sub_task_id}.BLOCKED.md <<EOF`
  heredoc）——均教 AI session 用裸 shell 命令手写该文件，从不经过任何 python facade。**核查中
  额外发现**：`watchdog.py:840`（mode 5 孤儿检测 `_mark_orphan`）`atomic.write_with_fsync(blocked_md,
  content)` 同样不传 `ledger=`——是第二个独立的未插桩写者（python-uncovered，非 out-of-band）。
- **修**：`queue.BLOCKED.md` 移入 `UNVERIFIABLE_KINDS`，`uncovered_writers` 同时记两条（templates.py
  out-of-band + watchdog.py python-uncovered）；census §1.1 表 + out-of-band 列同步。
- **测试**：`test_queue_blocked_md_is_unverifiable_out_of_band_and_watchdog`（断言
  `uncovered_writers` 长度 ≥2，两个独立理由都在）。

### P1-C（delete 写者漏计）

- **问题**：`ack.worktree`（`worktree.py:1387`/`:1410` GC reclaim 分支裸 `.unlink(missing_ok=True)`）
  与 `queue.singlepane`（`gc_singlepane.py:211 shutil.move` 进 `_gc_quarantine/`，恰是 ledger.py
  自己已经预留常量的 `op=quarantine`）各有未插桩的 python delete/quarantine 写者，却仍标 covered。
- **修**：两个 kind 移入 `UNVERIFIABLE_KINDS`（brief 提醒「1b 接入 worktree.py/gc_singlepane.py 后
  再翻回」，本次未改动 worktree.py/gc_singlepane.py 本体，只改分类——与 design §6 non-goals「不接
  其余写者」一致）；census delete 写者列补全。
- **测试**：`test_ack_worktree_is_unverifiable_after_worktree_gc_reclassification` /
  `test_queue_singlepane_is_unverifiable_after_gc_singlepane_reclassification`。

### P1-D（短写粘连 + 中部撕裂行假 OK · 账本核心）

- **问题（两半）**：
  1. **写侧**：`_append_line` 的 short write 只给写入方 task 记 spool，残字节原样留在
     `events.jsonl` 里、没有换行封口——下一条成功 append 的 `O_APPEND` 写会紧贴着这些残字节，两条
     本来独立的事件粘成一整行不可解析的垃圾，**读侧看不出是"残字节 + 好事件"，只看到一整行解析
     失败**，相邻的好事件因此被间接"毁掉"。
  2. **读侧**：`replay()` 只在**物理最后一行**不可解析时置 `torn_tail=True`；中部（非末行）的坏行
     被"防御性跳过"、**没有任何信号**——verify 的 `degraded_signal` 只看 `spool_entries_for_task /
     torn_tail / overflow` 三者，一条真实存在的中部损坏完全不影响判定，可能出现假 OK。
- **修**：
  1. **写侧**（`_append_line` + 新增 `_seal_short_write`）：short write 后先尝试
     `os.ftruncate(fd, current_size - written)`（`current_size` = 短写后的 `fstat`，减去本次真实
     写入的字节数 = 本次写入前的 EOF——不用单独的"写前 fstat 快照"，因为那份快照在并发场景下可能
     被另一个 writer 抢先追加而过期；用"写后 size 减写入量"反推出来的 offset 不依赖任何早于本次
     write() 调用的观测，`O_APPEND` 单次 write 的位置原子性保证了这个反推永远精确）；truncate 失败
     则退化为补写一个换行把残行封口（不再纠缠回退 offset，至少让残行自成一行、不与下一条粘连）；
     两者都失败才落 spool，`err` 字段标 `partial_bytes_left`（brief 要求的"标记"落在既有 spool
     schema 的自由文本字段里，未新增字段——不是结构化布尔位，但内容明确可 grep）。
  2. **读侧**（`replay()`）：新增 `corrupt_lines` 计数器——**任何位置**的 JSON 解析失败都计数
     （含撞上 `torn_tail` 的末行，`torn_tail=True` 时 `corrupt_lines` 恒 ≥1，前者是后者的真子集）；
     `verify()` 的 `degraded_signal` 加入 `corrupt_lines > 0` 一项，报告顶层新增 `corrupt_lines`
     字段（可见性，同 `spool_entries`/`spool_overflow` 一致的暴露方式）。project 级连坐（同一
     `events.jsonl` 内任何位置的损坏，taint 该 project 下所有 task 的 verify）与 `spool_overflow`
     sticky marker 的既有精神一致——1a 无轮转，整份 `events.jsonl` 就是唯一的"窗口"。
  3. `ledger.py`：`_seal_short_write`（新函数，写在 `_append_line` 之前）、`_append_line`
     （outcome 折进 `OSError` 消息）、`replay()`（新增 `corrupt_lines` 返回值，签名从
     `tuple[dict, bool]` 变 `tuple[dict, bool, int]`）、`verify()`（消费新签名 + 报告字段）。
- **测试**：
  - `test_mid_file_corrupt_line_degrades_verify_for_the_whole_project`——构造一条中部坏行（前后
    各一条好事件），断言相邻 task 与完全无关的第三方 task 的 verify 均不得 OK。
  - `test_torn_line_not_at_tail_is_skipped_without_raising`（既有测试改造）——`torn is False` 仍
    成立（只有末行才设 `torn_tail`），但新增断言 `corrupt == 1`（之前这个信号完全丢失）。
  - `test_short_write_is_spooled_and_the_next_append_never_glues_onto_it`——monkeypatch `os.write`
    模拟第一次调用短写（真实截半），断言：① 失败落 spool 且 `err` 含 "short write" ② 紧接着的第二
    条真实事件 replay 后干净可解析、`content_hash` 正确，证明未被粘连。
  - `test_short_write_falls_back_to_newline_seal_when_truncate_fails`——额外 monkeypatch
    `os.ftruncate` 恒失败，断言走换行封口分支（`err` 含 "sealed-with-newline"）、残行成为独立的
    一条 `corrupt_lines`（而非撞进下一条好事件里），第二条事件仍完整可解析。
  - 既有 4 个测试（`test_append_replay_last_write_wins` / `test_torn_tail_line_is_tolerated` /
    `test_concurrent_appends_all_land_and_parse` 及上面提到的）补 `corrupt` 断言，适配 `replay()`
    新签名。

## 1. P1-A/B/C 连带影响：4 个既有测试改用新的"真正 covered"示例 kind

`queue.md` 被重分类为 UNVERIFIABLE 后，fix1 报告里选它作"genuinely covered kind"示例的 4 个测试
（`test_covered_kind_parity_create_update_delete` / `test_content_mismatch_detected` /
`test_readonly_ledger_dir_falls_back_to_spool_without_blocking_write` /
`test_spool_overflow_marks_sticky_and_verify_never_ok`）与 `test_atomic_replace_temp_file_never_counted_as_extra`
全部改用 `ack.queued`（本次修复后仍保持 covered、且没有任何已知的 out-of-band/python-uncovered
写者的 kind）替换 `queue.md`，逻辑不变、只换了示例 kind + 对应 relpath。**这不是 P1-D 之外新引入的
scope**，是 P1-A 重分类的必然连带修正——brief §1 P1-A 原文已提醒"这会让某些既有测试期望改变"的同类
坑（P1-3 fix1 时对 `queue.uri` 也发生过一次）。

## 2. 测试输出

### 2.1 `tests/test_ledger.py`

```text
46 passed, 1 warning in 0.13s
```

（37 项 fix1 遗留 + 9 项本次新增：`test_queue_md_is_unverifiable_after_watchdog_reclassification` /
`test_queue_blocked_md_is_unverifiable_out_of_band_and_watchdog` /
`test_ack_worktree_is_unverifiable_after_worktree_gc_reclassification` /
`test_queue_singlepane_is_unverifiable_after_gc_singlepane_reclassification` /
`test_batch_fanin_triggered_is_unverifiable_after_watchdog_reclassification` /
`test_batch_corrupted_and_fanin_env_are_unverifiable_after_watchdog_reclassification` /
`test_mid_file_corrupt_line_degrades_verify_for_the_whole_project` /
`test_short_write_is_spooled_and_the_next_append_never_glues_onto_it` /
`test_short_write_falls_back_to_newline_seal_when_truncate_fails`）。

### 2.2 全量回归

```bash
PYTHONPATH=src DX_SPAWN_SH=$HOME/Projects/dharmaxis/scripts/dx-spawn-session.sh \
  ~/.claude/skills/tob-modern-python/hooks/shims/python -m pytest -q
```

```text
2307 passed, 3 skipped, 1 warning in 770.80s (0:12:50)
```

0 fail、0 回归（基线 2298 passed → 2307，净 +9 与 §2.1 一致；skip 数与 `known-test-failures.md`
一致，均非本次改动引入）。

## 3. 隔离环境真实测（DoD 2）

`HANDOFF_HOME` 指向 scratchpad 临时目录（非 watcher 监视路径），`config.json` 开
`ledger_shadow_projects: ["ledger-e2e-fix2"]`，`HANDOFF_AUDIT_MANDATE`/`HANDOFF_RETRO_MANDATE`
手动 unset。真实 `handoff dump --status active` → `handoff dump --status done`（一次完整任务生命
周期，经 `handoff_fanout.dump` 模块直跑，非 live 安装）：

```text
[dump] project=ledger-e2e-fix2 task=demo-task-1 status=active
[dump] wrote .../queue/demo-task-1.md (18989 bytes)
[dump] wrote .../queue/demo-task-1.uri
[dump] ✅ active dump complete for ledger-e2e-fix2/demo-task-1
...
[dump] project=ledger-e2e-fix2 task=demo-task-1 status=done
[dump] wrote .../queue/demo-task-1.md (18702 bytes)
[dump] ✅ ledger-e2e-fix2/demo-task-1 marked done
```

产出 `ledger/events.jsonl` **6 条事件**，含 **1 条 `queue.uri` 的 delete tombstone**
（`op:"delete"`，`content_hash` 与 create 时记的一致）；`ledger-state/`（spool 目录）全程空——零
append 失败。

`handoff ledger verify --project ledger-e2e-fix2 --task demo-task-1` 完整输出（经
`handoff_fanout.cli ledger verify`）：

```json
{
  "corrupt_lines": 0,
  "epoch": 0,
  "kinds": {
    "ack.old_ready":      {"state": "OK", "extra": [], "missing": [], "content_mismatch": [], "uncovered_writers": []},
    "ack.queued":          {"state": "OK", "extra": [], "missing": [], "content_mismatch": [], "uncovered_writers": []},
    "ack.singlepane_busy": {"state": "OK", "extra": [], "missing": [], "content_mismatch": [], "uncovered_writers": []},
    "ack.spawned":         {"state": "UNVERIFIABLE", "uncovered_writers": ["out-of-band: install/auto-continue.sh (bash, 1b)"]},
    "ack.submitted":       {"state": "UNVERIFIABLE", "uncovered_writers": ["out-of-band: install/auto-continue.sh (bash, 1b)"]},
    "ack.worktree":        {"state": "UNVERIFIABLE", "uncovered_writers": ["python-uncovered: worktree.py gc ... bare .unlink(...) ..."]},
    "queue.BLOCKED.md":    {"state": "UNVERIFIABLE", "uncovered_writers": ["out-of-band: templates.py ...", "python-uncovered: watchdog.py _mark_orphan ..."]},
    "queue.done":          {"state": "OK", "extra": [], "missing": [], "content_mismatch": [], "uncovered_writers": []},
    "queue.heartbeat":     {"state": "UNVERIFIABLE", "uncovered_writers": ["out-of-band: templates.py teaches the AI session a bare `touch`"]},
    "queue.md":            {"state": "UNVERIFIABLE", "uncovered_writers": ["python-uncovered: watchdog.py _dump_degraded_fan_in ..."]},
    "queue.singlepane":    {"state": "UNVERIFIABLE", "uncovered_writers": ["python-uncovered: gc_singlepane.py `_quarantine()` ..."]},
    "queue.uri":           {"state": "UNVERIFIABLE", "uncovered_writers": ["out-of-band: install/auto-continue.sh (bash) ...", "python-uncovered: watchdog.py ..."]}
  },
  "manual_events": 0,
  "project": "ledger-e2e-fix2",
  "spool_entries": 0,
  "spool_overflow": false,
  "task": "demo-task-1",
  "torn_tail": false
}
```

**这就是 P1-A/B/C 修复前后的可见差异**：`queue.md` / `queue.BLOCKED.md` / `ack.worktree` /
`queue.singlepane` 从（错误的）`OK` 变成（诚实的）`UNVERIFIABLE`——真实测比 fix1 时能报 OK 的 kind
更少了（真正 covered 的只剩 `queue.done`/`ack.queued`/`ack.singlepane_busy`/`ack.old_ready`），
`uncovered_writers` 字段直接点名具体代码行。`corrupt_lines: 0` / `spool_entries: 0` /
`spool_overflow: false` 确认本次 E2E 全程零故障注入、P1-D 的新字段在干净路径下如实报零。
`manual_events: 0` 确认没有 CLI 伪造事件混入。

事后确认：`~/.claude-handoff/handoff-fanout/` 下未产生任何 `ledger-e2e-fix2` 残留（隔离干净，未
触发 launchd watcher）。

## 4. 无新超 scope 改动

改动范围严格限定在 brief §1 列出的 4 项 P1 + 其直接测试/文档同步：

- `src/handoff_fanout/ledger.py`（COVERED_KINDS/UNVERIFIABLE_KINDS 重分类 + `_seal_short_write`
  新函数 + `_append_line`/`replay()`/`verify()` 三处修改）
- `docs/ledger-writer-census.md`（§1.1 表 7 处判定更新 + 新增 §1.1a watchdog.py/worktree.py/
  gc_singlepane.py 补充表 + §3 自证方法重写 + §6/§7 同步）
- `tests/test_ledger.py`（新增 9 测试 + 4 个既有测试因 P1-A 重分类改用 `ack.queued` 示例 kind + 4
  个 `replay()` 调用点适配新签名 + 1 个既有测试补 `corrupt` 断言）

**未触碰** `dump.py`/`spawn.py`/`atomic.py`/`cli.py`/`config.py`/`watchdog.py`/`worktree.py`/
`gc_singlepane.py`/`templates.py`（P1a 交付物本体与 1b 范围模块本次均无需改动——4 项修复全部落在
`ledger.py` 的分类字典 + append/replay/verify 三个函数内部，向后兼容零改动波及）。未合 main、未
push、未碰 `.spawn.lock`。

## 5. 坑 / 超 scope 发现（只报不修）

- **census §3 自证的方法性 bug 本身已被本次修复**（原「按模块过滤」→「按 kind 交叉核对」），但**本
  次只用新方法核对了 watchdog.py/worktree.py/gc_singlepane.py 三个模块**——宽模式命中的其余 14 个
  模块（`audit_evidence.py`/`codex_audit.py`/`coord_dispatch.py`/`handoff_precheck.py`/
  `heartbeat.py`/`memory_baseline.py`/`prune.py`/`reclaim.py`/`retro_gate.py`/`safe_commit.py`/
  `status_board.py`/`succession_authority.py`/`supervisor/ack_inbox.py`/
  `supervisor/supervisor_tick.py`）**尚未按新方法逐条核对**是否也存在类似 watchdog.py 的「命中已有
  kind 但未插桩」情况——census §3 已明确标注这是已知未闭合项，移交 1b/下一轮 census 复核，不建议
  默认沿用旧结论。
- `watchdog.py:218`（`_watchdog_triggered`）、`:236`/`:238`/`:377`/`:381`（`*.529-suspected`）、
  `:895`（`*.stale-spawn`）、`:100`/`:109`（`watchdog.lock`）等私有标记文件不是任何既有 kind、也
  不被 `_scan_actual` 扫描，故不影响 verify 判定，本次未扩展 kind 表纳入它们（防 scope creep；1b
  若要接它们再建）。

## §6b 信任根声明

本报告只陈述事实与发现，不自我 discharge、不写共享 MEMORY.md/open-loops、未自派、未合 main、未
push main。GREEN 判定留给中枢零信任复审 + 外双脑。
