# 🆔sw-hfv2-1a-fix1 — Fixer 交付报告

worktree 分支：`handoff/sw-hfv2-1a-fix1`（base `handoff/sw-hfv2-1a-ledger@5a8775a`，**未合 main、未 push**）

接力方式：`git reset --hard handoff/sw-hfv2-1a-ledger`（worktree 起初 HEAD 停在 main，未接上前任分支——已核实无本地改动丢失后重指）。

## 0. 修复清单逐项对照

### P1-1（fail-open 结构性）

- **问题**：`ledger.record()` 只有 `_append_line` 内层的 `except OSError`；事件构造本身（`json.dumps(event, ...)`）若因调用方传入不可序列化的 `content_hash` 而抛 `TypeError`，会穿透 `record()` 直达 `atomic.py` 三个 chokepoint / `ledger_unlink` / `ledger_touch` / `ledger_write_text` 的调用方——违反「append 任何异常绝不阻断主流程」。
- **修**：`record()` 事件构造整体套一层 `try/except Exception`，命中时落 spool（`_spool_record`，附 `event construction failed: {e!r}`）+ stderr WARN，`return`（不再往下走到 `_append_line`）。`ledger.py:334-413`（`record()` 函数体）。
- **测试**：`test_record_never_raises_on_unserializable_content_hash`（`tests/test_ledger.py`）——传入一个自定义不可序列化对象作 `content_hash`，断言不抛异常、落 spool、stderr 含 `event construction failed`、`events.jsonl` 未产生任何行。

### P1-2（secret-scan 遮错字段）

- **问题**：`_secret_scan_redact(ref.kind, ref.writer, delete_reason)` 命中任一字段后，旧代码只把 `delete_reason` 换成 `[redacted:secret-scan]`——若命中的是 `kind` 或 `writer`（例如 writer 字段意外携带了凭据样式字符串），原文照样写进 `event["kind"]`/`event["writer"]` 落盘。
- **修**：命中即整个事件降级——`kind`/`writer` 都换成 `[redacted:secret-scan]`，`delete_reason`（若非 None）也换成同一占位符；`content_hash`/`sidecar_relpath`/`payload_ptr` 不受影响（本就只是 relpath+hash，非敏感内容）。降级后的 `kind` 不在 `COVERED_KINDS`/`UNVERIFIABLE_KINDS` 里 → `verify()` 自动落「uncensused kind」UNVERIFIABLE 分支，符合「命中拒记 payload」精神。`ledger.py:334-413`（`record()` 内的 secret-scan 分支）。
- **测试**：`test_secret_scan_redacts_writer_field_not_just_delete_reason`——`writer` 字段塞入 `sk-...` 样式密钥，断言原文不出现在任何落盘行、`kind`/`writer` 均被替换。既有 `test_secret_scan_redacts_bearer_token_in_delete_reason` 保留验证 `delete_reason` 路径不回归。

### P1-3（`queue.uri` 违规标 covered）

- **问题**：census `docs/ledger-writer-census.md` 表 + `ledger.py` 的 `COVERED_KINDS` 把 `queue.uri` 标为 covered——但实地核对 `install/auto-continue.sh` 后证实：launcher 在 dispatch 时 `mv "$URI_FILE" "$LAUNCHED_FILE"`（行 1983/2304/2695 三处 `mv`），在 defer/重试路径又 `mv "$LAUNCHED_FILE" "$URI_FILE"` 写回同一 relpath——这是第四个 python facade 管辖不到、且会**改写 relpath 本身**的写者。按设计 AC-1「任一 uncovered 写者 → 整个 kind 恒 UNVERIFIABLE」，`queue.uri` 不该判 OK。
- **实地核查**（brief 要求的「查 auto-continue.sh 实况后定」）：同时核查了 `queue.singlepane`——launcher 只 `[ -f ]` 测试 + 用 `$HANDOFF_PYTHON_CMD` 解析读取，全仓无 `mv`/`rm`/写操作命中该文件，故 `queue.singlepane` **维持 covered**，不受本次修复影响。
- **修**：
  - `ledger.py`：`queue.uri` 从 `COVERED_KINDS` 移到 `UNVERIFIABLE_KINDS`，附注 launcher mv 行为。
  - `docs/ledger-writer-census.md`：§1.1 表格行、「混合所有权 kind」列表、§7「1a 诚实预期」三处同步改判定 + 措辞（`queue.uri` 从 OK 列移到 UNVERIFIABLE 列）。
- **注意**（brief 提醒的坑）：这让隔离 E2E 里 `queue.uri` 从 OK 变 UNVERIFIABLE——**这是正确结果**，已在 §2 的真实 verify 输出里体现，没有为了保 OK 而绕。
- **测试**：`test_queue_uri_is_unverifiable_even_on_a_perfectly_clean_round_trip`（哪怕账本与实况完全一致也必须 UNVERIFIABLE，不是靠制造分歧才 UNVERIFIABLE）。既有 3 个断言 `queue.uri` 为 OK/DEGRADED 的测试（`test_covered_kind_parity_create_update_delete` / `test_content_mismatch_detected` / `test_readonly_ledger_dir_falls_back_to_spool_without_blocking_write` / `test_spool_overflow_marks_sticky_and_verify_never_ok`）改用 `queue.md`（同样真实存在的 covered kind，语义不变）。

### P1-4（`ledger=None` 非零行为变化）

- **问题**：
  1. `ledger_unlink()` 不论 `ledger` 是否为 `None`，都无条件跑 `_pre_unlink_snapshot()`（整份 `read_bytes()`）——`ledger=None` 时这份读纯属浪费（结果永远被丢弃，`record(None, ...)` 直接 no-op）。census §1.2 明确记录的 `spawn.py:313`（`ws_file` unlink，显式 `ledger=None`）就是被打中的真实 call site。
  2. `ledger_touch()`/`ledger_write_text()` 内部无条件 `path.parent.mkdir(parents=True, exist_ok=True)`——逐点核对 dump.py 全部 7 个迁移 call site（`maybe_write_singlepane_sidecar` / `_reject_singlepane` / `write_active_dump` 的 `.done`/`.BLOCKED.md`/`.queued` 三处 / `trigger_fan_in_if_ready` / `_write_worktree_block`），**没有一处**原始裸 `.touch()`/`.write_text()` 依赖过 facade 内置的 mkdir——父目录要么在同一函数更早处已由 `atomic_replace`/显式 `mkdir` 保证存在，facade 自己加的 mkdir 是原调用点从未有过的新行为。
- **修**：
  - `ledger_unlink()`：`ledger is None` 时走一条零额外 IO 的快路径——只做 `path.unlink()` + `missing_ok` 语义，不读文件、不算 hash。
  - `ledger_touch()`/`ledger_write_text()`：整个删掉自动 `mkdir` 调用（不做「原来没有就不加」以外的事）。
  - `ledger.py`：`ledger_unlink` (415-441)、`ledger_touch` (446-454)、`ledger_write_text` (457-467)。
- **测试**：`test_ledger_unlink_ledger_none_skips_the_pre_unlink_read`（monkeypatch `_pre_unlink_snapshot` 抛 AssertionError，证明 `ledger=None` 路径从不调用它）、`test_ledger_unlink_ledger_none_preserves_missing_ok_semantics`、`test_ledger_touch_and_write_text_do_not_auto_mkdir_parent`（父目录不存在时必须 `FileNotFoundError`，而非静默创建）。既有 `test_touch_and_write_text_facades` 补了显式 `mkdir`（它原本隐式依赖被移除的自动 mkdir，现改为像真实 call site 一样自己保证父目录存在）。

### P2-5（spool+WARN 双要求）

- **问题**：① `_append_line` 落 spool 时没有任何 stderr/stdout 输出——AC-1 明文「spool+WARN」双要求，旧代码只满足了一半。② `is_spool_ready_cached` 的探针失败 WARN 打在 stdout，会被下游脚本当协议输出误吞。
- **修**：`_append_line` 的 `except OSError` 分支补 `print(..., file=sys.stderr)`；`is_spool_ready_cached` 的 `print` 加 `file=sys.stderr`。`ledger.py:279-285`（append WARN）、`ledger.py:253-258`（probe WARN）。
- **测试**：`test_readonly_ledger_dir_falls_back_to_spool_without_blocking_write` 补充 capsys 断言（stderr 含 "append failed"，非 stdout）；`test_probe_failure_disables_double_write_fail_closed` 补充 capsys 断言（stderr 含 "readiness probe failed"，非 stdout，且 memoized 后不重复打印）。

### P2-6（readiness probe 固定文件名竞态）

- **问题**：`ensure_spool_ready()` 用固定名 `.probe`——两个进程（例如刚同时进入 `ledger_shadow_projects` 后的并发 `dump`/`spawn`）同时探测时，一方的 `unlink()` 可能与另一方的 `write_text()` 交错，造成假性探测失败（误报 `ledger-state` 不可写，进而 fail-closed 关双写）。
- **修**：探针文件名改 `.probe.<pid>`（进程独占），并用 `try/finally` 保证清理即便 `write_text` 抛异常也不留孤儿探针文件。`ledger.py:209-233`（`ensure_spool_ready`）。
- **测试**：`test_probe_is_pid_scoped_and_survives_a_stale_foreign_pid_probe_file`——预先放一个「别的进程」的探针残留文件，证明本进程的探测既不受它干扰、也不清理它（各管各的 pid），且自己的探针文件用后即焚。

### P2-7（CLI `append` 无 flag 门）

- **问题**：`handoff ledger append` 完全绕过 `ledger_shadow_projects`——任何有 CLI 访问权的会话都能给任意（哪怕从未启用账本的）project 铸造任意事件，直接翻转 `verify` 的判定，且旧代码把伪造事件的 `source` 硬编码成 `"python"`（与真实 facade 事件不可区分）。
- **修**：
  1. `main()` 的 `append` 分支先 `cfg = _config.load(home)`，`cfg.ledger_enabled_for(args.project)` 为 `False` → 打印 `refused: ...` 到 stderr、返回 `1`、不写任何事件——复用与自动双写完全相同的开关，不新开一套权限模型。
  2. `LedgerWrite` 新增 `source: str = "python"` 字段（默认值保证 dump.py/spawn.py/atomic.py 现有调用点零改动）；CLI `append` 显式传 `source="cli-manual"`（与 `writer="cli-manual"` 一致但语义分离——`writer` 描述"谁在报告"，`source` 描述"这条事件是自动双写还是人工铸造"）。
  3. `replay()` 把 `source` 带进折叠状态；`verify()` 新增 `manual_events` 顶层字段（该 task 下 `source=="cli-manual"` 的事件数）——**只可见，不改判定**：OK/DEGRADED/UNVERIFIABLE 的计算逻辑完全不看 `source`。
  4. `ledger.py`：`LedgerWrite` dataclass (132-143)、CLI `append` handler (771-793)、`verify()` 的 `manual_events` 计算 (635) 与输出字段 (703)。
- **测试**：`test_cli_append_refuses_when_project_not_shadow_enabled`（无 config.json → rc=1，stderr 含 "refused"，`tail` 为空）；`test_cli_append_succeeds_when_project_shadow_enabled_and_forces_manual_source`（config.json 开启后 rc=0，事件 `source=="cli-manual"`，`verify()["manual_events"]==1`）。旧测试 `test_cli_append_is_explicit_operator_action_bypassing_shadow_gate`（名字本身就在描述这个漏洞）已删除，被上述两条替代。

## 1. 测试输出

### 1.1 `tests/test_ledger.py`

```text
37 passed, 1 warning in 0.10s
```

（29 项 P1a 原有 + 8 项本次新增/替换：`test_queue_uri_is_unverifiable_even_on_a_perfectly_clean_round_trip` / `test_ledger_unlink_ledger_none_skips_the_pre_unlink_read` / `test_ledger_unlink_ledger_none_preserves_missing_ok_semantics` / `test_ledger_touch_and_write_text_do_not_auto_mkdir_parent` / `test_secret_scan_redacts_writer_field_not_just_delete_reason` / `test_record_never_raises_on_unserializable_content_hash` / `test_probe_is_pid_scoped_and_survives_a_stale_foreign_pid_probe_file` / `test_cli_append_refuses_when_project_not_shadow_enabled` / `test_cli_append_succeeds_when_project_shadow_enabled_and_forces_manual_source`；`test_cli_append_is_explicit_operator_action_bypassing_shadow_gate` 删除计 -1，净 +8）

### 1.2 全量回归

```bash
PYTHONPATH=src DX_SPAWN_SH=$HOME/Projects/dharmaxis/scripts/dx-spawn-session.sh \
  ~/.claude/skills/tob-modern-python/hooks/shims/python -m pytest -q
```

```text
2298 passed, 3 skipped, 1 warning in 678.30s (0:11:18)
```

0 fail、0 回归（基线 2290 passed → 2298，净 +8 与 §1.1 一致；skip 数与 `known-test-failures.md` 一致，均非本次改动引入）。

## 2. 隔离环境真实测（DoD 2 / P1-3 修复的直接验证）

`HANDOFF_HOME` 指向 scratchpad 临时目录（非 watcher 监视路径），`config.json` 开 `ledger_shadow_projects: ["ledger-e2e-demo"]`，`HANDOFF_AUDIT_MANDATE`/`HANDOFF_RETRO_MANDATE` 手动 unset（与本次账本功能无关的 ambient 闸，前任报告 §5 已记录过同一环境细节）。

真实 `handoff dump --status active` → `handoff dump --status done`（一次完整任务生命周期）：

```text
[dump] project=ledger-e2e-demo task=demo-task-1 status=active
[dump] HEAD=5a8775a
[dump] wrote .../queue/demo-task-1.md (18429 bytes)
[dump] wrote .../queue/demo-task-1.uri
[dump] ✅ active dump complete for ledger-e2e-demo/demo-task-1
...
[dump] project=ledger-e2e-demo task=demo-task-1 status=done
[dump] HEAD=5a8775a
[dump] wrote .../queue/demo-task-1.md (18427 bytes)
[dump] ✅ ledger-e2e-demo/demo-task-1 marked done
```

产出 `ledger/events.jsonl` **6 条事件**，含 **1 条 `queue.uri` 的 delete tombstone**（`op:"delete"`，`content_hash:"5d666b75fa1f6a5a"` 与 create 时记的 hash 一致，证明 tombstone 语义正确）；`ledger-state/`（spool 目录）全程空——零 append 失败。

`handoff ledger verify --project ledger-e2e-demo --task demo-task-1` 完整输出：

```json
{
  "epoch": 0,
  "kinds": {
    "ack.old_ready":        {"state": "OK", "extra": [], "missing": [], "content_mismatch": [], "uncovered_writers": []},
    "ack.queued":            {"state": "OK", "extra": [], "missing": [], "content_mismatch": [], "uncovered_writers": []},
    "ack.singlepane_busy":   {"state": "OK", "extra": [], "missing": [], "content_mismatch": [], "uncovered_writers": []},
    "ack.spawned":           {"state": "UNVERIFIABLE", "uncovered_writers": ["out-of-band: install/auto-continue.sh (bash, 1b)"]},
    "ack.submitted":         {"state": "UNVERIFIABLE", "uncovered_writers": ["out-of-band: install/auto-continue.sh (bash, 1b)"]},
    "ack.worktree":          {"state": "OK", "extra": [], "missing": [], "content_mismatch": [], "uncovered_writers": []},
    "queue.BLOCKED.md":      {"state": "OK", "extra": [], "missing": [], "content_mismatch": [], "uncovered_writers": []},
    "queue.done":            {"state": "OK", "extra": [], "missing": [], "content_mismatch": [], "uncovered_writers": []},
    "queue.heartbeat":       {"state": "UNVERIFIABLE", "uncovered_writers": ["out-of-band: templates.py teaches the AI session a bare `touch`"]},
    "queue.md":              {"state": "OK", "extra": [], "missing": [], "content_mismatch": [], "uncovered_writers": []},
    "queue.singlepane":      {"state": "OK", "extra": [], "missing": [], "content_mismatch": [], "uncovered_writers": []},
    "queue.uri":             {"state": "UNVERIFIABLE", "uncovered_writers": ["out-of-band: install/auto-continue.sh (bash) mv's queue/<task>.uri -> launched/<task>-*.txt on dispatch (and back, on retry)"]}
  },
  "manual_events": 0,
  "project": "ledger-e2e-demo",
  "spool_entries": 0,
  "spool_overflow": false,
  "task": "demo-task-1",
  "torn_tail": false
}
```

**这就是 P1-3 修复前后的可见差异**：`queue.uri` 从（错误的）`OK` 变成（诚实的）`UNVERIFIABLE`，理由字段直接点名 launcher 的 `mv` 行为——`brief` §1 P1-3 明确提醒"这是正确结果，别为保 OK 而绕"，本报告没有绕。其余 python-covered kinds（`queue.md`/`queue.singlepane`/`queue.done`/`ack.queued`/`ack.old_ready`/`ack.worktree`/`queue.BLOCKED.md`/`ack.singlepane_busy`）全 OK，launcher/AI-session 写的 kinds（`ack.spawned`/`ack.submitted`/`queue.heartbeat`）全 UNVERIFIABLE——与 census §7「1a 诚实预期」逐字吻合。`manual_events: 0` 确认没有任何 CLI 伪造事件混入本次真实测。

事后确认：`~/.claude-handoff/handoff-fanout/` 下未产生任何 `ledger-e2e-demo` 残留（隔离干净，未触发 launchd watcher）。

## 3. 无新超 scope 改动

改动范围严格限定在 brief §1 列出的 7 项 + 其直接测试/文档同步：

- `src/handoff_fanout/ledger.py`（7 项修复本体）
- `docs/ledger-writer-census.md`（P1-3 的三处判定/措辞同步，无新增 kind、无新增 call site）
- `tests/test_ledger.py`（新增 8 测试 + 4 个既有测试因 P1-3/P1-4 语义变化改用 `queue.md`/补 `mkdir`/补 capsys 断言，删 1 个描述已修复漏洞的过时测试）

未触碰 `dump.py`/`spawn.py`/`atomic.py`/`cli.py`/`config.py`（P1a 交付物本体，本轮无需改它们——7 项修复全部落在 `ledger.py` 内部 + 一个 `LedgerWrite` 新增可选字段，向后兼容零改动波及）。未合 main、未 push、未碰 `.spawn.lock`。

## §6b 信任根声明

本报告只陈述事实与发现，不自我 discharge、不写共享 MEMORY.md/open-loops、未自派、未合 main、未 push main。GREEN 判定留给中枢零信任复审 + 外双脑。
