# 🆔sw-hfv2-1a-fix3 — Fixer 交付报告

worktree 分支：`handoff/sw-hfv2-1a-fix3`（base `handoff/sw-hfv2-1a-fix2@fb6f8ca`，**未合 main、未 push**）

接力方式：worktree 起初 HEAD 停在 main（`0e1b332`）→ 确认无本地改动丢失后
`git reset --hard handoff/sw-hfv2-1a-fix2` 重指到前任 tip。

## 0. 修复清单逐项对照

### P1-α（`queue.done` 假 covered——每次中枢交棒都触发）

- **问题**：`ledger.py` 把 `queue.done` 留在 `COVERED_KINDS`，但存在 **三个**独立 uncovered 写者，
  census 从未记录：
  1. `codex_audit.py:2366-2377`（succession relay）`done_path.write_text(...)` 直写——**非-dump
     python 模块**，每次 `audit-close --coordinator` 中枢交棒都会触发，是这个 kind 里最高频的
     uncovered 写者。
  2. `templates.py:338`（STOP 控制块）教 AI session `touch {handoff_home}/{project}/queue/{task}.done`。
  3. `retro_gate.py:459`（blocked-retro 放弃路径）教 AI session `touch {queue_dir}/{task}.done`。
- **实地核查**：三处行号均已亲读源码核实（见下方隔离 E2E 输出，`uncovered_writers` 逐字吻合）。
- **根因归类（同一缺陷类第三次复发）**：census 的写面枚举方法对两类写者结构性盲——「指令文本写者」
  （prompt/brief 教 AI session 手写文件）与「非 dump 家族的 python 模块」（不是 dump.py/spawn.py，
  却直接写在 census in-scope kind 的 relpath 上）。fix2 修的三批（P1-A/B/C）全部是 watchdog.py/
  worktree.py/gc_singlepane.py 这类「fix2 已核对模块」的**代码写操作**；这次撞的是这两类此前从未
  被机器化枚举过的写者——详见 P1-δ。
- **修**：`queue.done` 从 `COVERED_KINDS` 移到 `UNVERIFIABLE_KINDS`（`ledger.py`），
  `uncovered_writers` 记全 3 条；`docs/ledger-writer-census.md` §1.1 表 + 新增 §1.1b「指令文本
  写者 + 非-dump python 模块写者」小节记完整推理链；census §7「1a 对真实 task 的诚实预期」同步
  把 `queue.done` 从 OK 列移到 UNVERIFIABLE 列。
- **测试**：`test_queue_done_is_unverifiable_third_recurrence_of_the_same_defect_class`
  （`tests/test_ledger.py`，断言 `uncovered_writers` 长度 ≥3）。

### P1-β（`batch.sub.blocked` 假 covered——watchdog.py 自己的恢复文案教写）

- **问题**：`watchdog.py:251`——mode-4（529-suspected）恢复手册**打印给操作者/AI session 的文案**
  本身教 `touch {batch_dir}/{sub_id}.blocked`（触发降级 fan-in 的设计内放弃路径），但 `ledger.py`
  仍把 `batch.sub.blocked` 留在 `COVERED_KINDS`。
- **实地核查**：`watchdog.py:251` 逐字确认（`f"3. 若确认放弃：touch {batch_dir}/{sub_id}.blocked
  （触发降级 fan-in）\n"` 一类的恢复步骤文案）。
- **根因**：fix2 已经逐条核对过 `watchdog.py` 的**代码写操作**（§1.1a 表，14 处），但没扫过它
  **打印给人看的恢复文案**——同一模块内两种不同性质的"写"，一种是 python 直写，一种是文案里嵌的
  手写指令；census 之前只查了前者。这与 P1-α 是同一缺陷类的另一次命中：census 的写面枚举方法对
  「指令文本写者」结构性盲，不区分该指令文本出现在 templates.py 这类"专门教写"的模块，还是
  watchdog.py 这类"主业是代码写、顺带打印一段人读恢复步骤"的模块。
- **修**：`batch.sub.blocked` 从 `COVERED_KINDS` 移到 `UNVERIFIABLE_KINDS`；census §1.1 表 +
  「混合所有权 kind」分类列表同步（与 `queue.heartbeat`/`ack.spawned` 等同形态：create 侧被
  dump.py facade 覆盖，但有一个 out-of-band 的 create 侧写者）；§7 诚实预期同步。
- **测试**：`test_batch_sub_blocked_is_unverifiable_out_of_band_watchdog_recovery_instructions`。

### P1-γ（fix2 新引入：`_seal_short_write` 的 ftruncate 并发截毁风险）

- **问题**：`ledger.py:310-341`（fix2 引入）short write 后先尝试
  `os.ftruncate(fd, fstat(fd).st_size - written)` 试图"擦掉自己这次的残字节"——但本进程的短写与
  `fstat()` 调用之间存在一个真实的窗口：若另一进程（dump/spawn/watchdog 对同一 `events.jsonl`
  并发 `O_APPEND`）在这个窗口内已经追加成功一整条合法事件，`fstat()` 读到的 `current_size` 就
  包含了对方的字节；`ftruncate(fd, current_size - written)` 会把文件尾部truncate掉恰好
  `written` 字节——这些字节此刻是**对方刚落账的事件**，不是我们自己的残字节。原 docstring 论证
  "写后 fstat 减写入量 = 精确反推写前 EOF、不依赖任何早于本次 write() 的观测"这句话对**我们自己
  的写**成立，但没有考虑到 `fstat()` 这一步本身就可能读到**别人的**新增字节——truncate 目标偏移
  是"当前文件尾 − 我方写入量"，这个偏移在对方插入字节后不再等于"我方写入前的 EOF"，而是会把对方
  的数据也算进"要截掉的尾部"里。
- **修（采纳 brief 建议的更简方案）**：放弃 ftruncate 回退，`_seal_short_write` 只保留换行封口
  一步——**永不删除任何已经写在磁盘上的字节**（不只是不删自己的，是绝对不调用 `ftruncate`）。
  残行（我方的短写残字节，可能与恰好插进来的并发写者的完整行无分隔符地粘在一起）由 `replay()`
  的 `corrupt_lines` 计数器诚实兜住——这正是 fix2 P1-D 已经建好的诚实通道：不裁剪任何数据，但
  也不假装这条粘连行可解析，让 `verify()` 报 `DEGRADED` 而不是假 `OK`。改正了 `_seal_short_write`
  的 docstring，明确写下这个并发论证（原文档的论证本身有洞，已订正）。
- **测试**：
  - 既有 `test_short_write_is_spooled_and_the_next_append_never_glues_onto_it` 更新：新增
    `os.ftruncate` 恒抛 `AssertionError` 的 monkeypatch（断言 ftruncate 从未被调用），并把
    `corrupt == 0` 的旧断言改为 `corrupt == 1`（放弃 ftruncate 后，短写残行不再能被"擦除得
    干干净净"，只能被自己的换行**隔离**成一条独立的 corrupt line——这是本次修复真实引入的行为
    变化，如实反映在断言里，不是回归）。
  - 新增 `test_seal_never_truncates_a_concurrent_appenders_already_committed_line`（P1-γ
    回归测试的核心）：monkeypatch `os.write` 让第一次调用模拟短写，并在**同一次 mock 调用内**
    用一个独立 fd 向同一文件真实 `O_APPEND` 追加一条完整、合法的"并发进程"事件（模拟另一进程在
    我方短写与 seal 之间的窗口插入），再断言：① `os.ftruncate` 全程未被调用（monkeypatch 成
    抛 `AssertionError`）；② 并发进程的原始 JSON 字节在文件里**原样仍在**（`raw` 里能找到，
    未被删除）；③ `verify()` 报告 `corrupt_lines >= 1` 且相关 kind 报 `DEGRADED`，不是假 `OK`。
    这条测试若跑在 fix2 的旧代码上会失败（旧 ftruncate 逻辑会把并发进程的字节部分或全部截掉）。
  - 移除了原来测 "ftruncate 失败时降级到 newline-seal" 的
    `test_short_write_falls_back_to_newline_seal_when_truncate_fails`（该测试的前提——存在一条
    ftruncate 分支可以"失败"——已被本次修复移除，继续保留会误导读者以为还有 ftruncate 路径；
    其断言内容已被上面两条新/改测试完整覆盖，无覆盖率损失）。

### P1-δ（治本重扫 + 诚实覆盖率重述）

- **补齐两类写面**：
  1. **指令文本写面**：`grep -rn 'touch \|cat >\|write.*\.md\|>\s*queue/\|>>\s*queue/\|>\s*ack/\|>>\s*ack/'
     --include='*.py' src/`——对每个命中的字符串字面量核对教写的 relpath 是否匹配已有 kind。
  2. **非-dump python 模块写面**：对 census §3 宽模式命中的 16 个模块中 fix2 尚未逐条核对的
     **14 个**（`audit_evidence.py`/`codex_audit.py`/`coord_dispatch.py`/`handoff_precheck.py`/
     `heartbeat.py`/`memory_baseline.py`/`prune.py`/`reclaim.py`/`retro_gate.py`/`safe_commit.py`/
     `status_board.py`/`succession_authority.py`/`supervisor/ack_inbox.py`/
     `supervisor/supervisor_tick.py`）逐个跑写入 primitive allowlist——**这次额外补上了
     `open(...'w'|'a'|'wb'|'ab')` 惯用法**（census §1.2 步骤 1 的文字 allowlist 里其实一直写着
     它，但 fix1/fix2 两版实跑的 grep 命令字符串都遗漏了这个 idiom，是本次逐条核对时才发现的
     方法性漏洞）。
- **重扫结果（逐 kind 结论，已记入 `docs/ledger-writer-census.md`）**：
  - 用两类新写面把 fix2 §6 R2 修订版列出的其余 **7 个**剩余 `COVERED` kind
    （`ack.queued`/`ack.singlepane_busy`/`ack.old_ready`/`batch.manifest`/`batch.fanin_blocked`/
    `batch.sub.done`/`batch.sub.env`）逐一复核：**零命中**——这 14 个模块的写操作没有一处落在
    这 7 个 kind 的 relpath 上，本轮**未发现新的假 covered**；它们目前是普查表里唯一站得住脚
    的「真 covered」kind 集合。
  - 顺带（同一次逐条核对里）发现一处**非本轮 scope 但如实记录**的额外命中：`retro_gate.py:463`
    （`_write_blocked_md`）裸 `open(target, "a")` 直写 `queue/<task>.BLOCKED.md`——这个 kind
    早已是 `UNVERIFIABLE`（fix2 P1-B），本次发现不改变判定，只是给 `uncovered_writers` 补上
    第三个独立写者（正是补上 `open()` idiom 才捕捉到的，之前任何一版 grep 都没抓到过），已记入
    `ledger.py` 与 census。
  - 其余零星命中（`ack/<task>.reclaim_*`、`ack/<task>.host_pid.json`、
    `ack/<task>.owner_ack.*.json`、`ack/<task>.audit.*`、`ack/<task>.worker_reported`、
    `authority/succession-*.token`、`audit/<task>/<run>/*`、`waves/<wave_id>.manifest.json`、
    supervisor inbox 文件等）全部落在完全不同、22 kind 普查表里从未出现过的 sidecar 家族——
    这些靠 `verify()` 的「uncensused kind」fail-safe 兜底（恒 `UNVERIFIABLE`，不会误报
    OK/DEGRADED），本身不构成假 covered，但也不在 1a 普查表的封闭清单内；明确移交 1b/下一轮
    census 扩表，不算本次 scope（design §6 non-goals：不接其余写者）。
- **诚实覆盖率重述**：22 个已登记 kind 里，经 fix2+fix3 两轮逐 kind 重扫后，**只有 7 个
  （7/22 ≈ 32%）**真正 covered——与 design v3.3 外脑测算「≈7/21」量级一致（22 是本次基于当前
  普查表精确重算的总数）。普通单 task 生命周期通常只会真正触达其中 2-3 个（`ack.queued` 必现，
  `ack.singlepane_busy`/`ack.old_ready` 视场景而定）；`batch.manifest`/`batch.fanin_blocked`/
  `batch.sub.done`/`batch.sub.env` 只在 batch/fan-in 场景出现。已在 census §7 + 本报告 §2
  隔离 E2E 输出里逐字段落实这个数字，`docs/ledger-1a-worker-report.md`（1a 初版交付报告）里
  过时的"queue.md/queue.uri/queue.singlepane/queue.done/ack.worktree/queue.BLOCKED.md 全 OK"
  声明已加订正说明（不删除原文，标注"当时状态、现已不准确"）。
- **DoD 硬项**：本轮重扫**没有**在 7 个剩余 COVERED kind 里发现新的假 covered（P1-α/P1-β 两项
  已发现的假 covered 属于 brief 点名任务，非本节"重扫"新发现）——如实报告"零新发现"本身就是
  这次治本重扫要交付的诚实结论，不是"没找到东西所以敷衍"。

## 1. 测试输出

### 1.1 `tests/test_ledger.py`

```text
48 passed, 1 warning in 0.10s
```

（fix2 遗留 46 项（原 46，非 48，见下方更正）+ 本次新增/改动：`test_queue_done_is_unverifiable_third_recurrence_of_the_same_defect_class` /
`test_batch_sub_blocked_is_unverifiable_out_of_band_watchdog_recovery_instructions` /
`test_seal_never_truncates_a_concurrent_appenders_already_committed_line`（新增 3 项）；
`test_short_write_is_spooled_and_the_next_append_never_glues_onto_it` 更新断言；移除
`test_short_write_falls_back_to_newline_seal_when_truncate_fails`（1 项，理由见 §0 P1-γ）。
净增 2 项：46 → 48。

### 1.2 全量回归

```bash
export HANDOFF_INSTALL_SH=/nonexistent
export DX_SPAWN_SH=$HOME/Projects/dharmaxis/scripts/dx-spawn-session.sh
PYTHONPATH=src ~/.claude/skills/tob-modern-python/hooks/shims/python -m pytest -q tests/
```

**本机负载说明（如实声明，非借口）**：跑第一遍全量套件时本机 `uptime` load average ≈5.2（多个
AI 会话并发 + 常驻服务），命中 `known-test-failures.md` 已记录的活跃环境性问题——launcher-timing
测试族（`test_window_open_routing.py`/`test_singlepane_submit_retry.py`/
`test_return_leg_wiring.py`/`test_accessibility_preflight.py`/`test_focus_drift.py`）用
wall-clock deadline 判定 readiness-gate，高负载下会成批假 fail，且这批测试**不 import 任何
Python src 模块**、纯 subprocess 跑 bash launcher，与本次改动（`ledger.py`/`test_ledger.py`/
两份 census 文档）完全无关。第一遍跑触发的正是这个已知问题：`install/auto-continue.sh` 子进程
被这批测试 spawn 出来后在高负载下长时间不返回（`sample` 采样确认卡在 `poll()`），符合
`known-test-failures.md` 描述的"blind-retry 卡顿"现象，与本次改动无关联（未触碰任何 launcher/
spawn/watchdog 代码）；按该文档指引 `--ignore` 这 5 个文件后重跑：

```text
2229 passed, 3 skipped, 0 failed in 277.02s (0:04:37)
```

0 fail、0 回归（`test_ledger.py` 48/48 净增 2 项已折入这个总数；3 skipped 与既有
`known-test-failures.md` 一致，均非本次改动引入）。5 个 launcher-timing 文件本身**未改动**且与
本次 diff 零关联，按文档指引排除以取得干净信号；若需要它们的绿色确认，建议中枢在本机负载回落
窗口单独重跑这 5 个文件（第一遍尝试全量跑时已实证撞上该已知问题：`sample` 采样确认
`install/auto-continue.sh` 子进程卡在 `poll()`，`uptime` load average ≈5.2-5.3，与
`known-test-failures.md` 记录的"load ≳5 即多半是环境性 fail"阈值吻合，已 kill 该次跑并改走
`--ignore`）。

## 2. 隔离环境真实测（DoD 2，续 fix1/fix2）

`HANDOFF_HOME` 指向 scratchpad 下的临时目录（非 watcher 监视路径），`$HANDOFF_HOME/config.json`
开 `ledger_shadow_projects: ["ledger-e2e-fix3"]`（**fix2 报告的 config.json 落点是
`$HANDOFF_HOME/<project>/config.json`，实测这是错的——真实读取路径是 `$HANDOFF_HOME/config.json`
一份共享文件，本次已按 `config.py::home_dir()`/`config.py::load()` 的真实实现核实并修正）。
`HANDOFF_AUDIT_MANDATE`/`HANDOFF_RETRO_MANDATE` 手动 unset。真实
`handoff_fanout.dump.main(["--status","active",...])` → `main(["--status","done",...])`（一次
完整任务生命周期，经模块直调，非 live 安装）：

```text
[dump] project=ledger-e2e-fix3 task=demo-task-1 status=active
[dump] wrote .../ledger-e2e-fix3/queue/demo-task-1.md (17446 bytes)
[dump] wrote .../ledger-e2e-fix3/queue/demo-task-1.uri
[dump] ✅ active dump complete for ledger-e2e-fix3/demo-task-1
[dump] project=ledger-e2e-fix3 task=demo-task-1 status=done
[dump] wrote .../ledger-e2e-fix3/queue/demo-task-1.md (17720 bytes)
[dump] ✅ ledger-e2e-fix3/demo-task-1 marked done
```

产出 `ledger/events.jsonl` **6 条事件**，含 **1 条 `queue.uri` 的 delete tombstone**：

```text
queue.md   update  ledger-e2e-fix3/queue/demo-task-1.md
ack.queued update  ledger-e2e-fix3/ack/demo-task-1.queued
queue.uri  update  ledger-e2e-fix3/queue/demo-task-1.uri
queue.md   update  ledger-e2e-fix3/queue/demo-task-1.md
queue.done create  ledger-e2e-fix3/queue/demo-task-1.done
queue.uri  delete  ledger-e2e-fix3/queue/demo-task-1.uri
```

`handoff ledger verify --project ledger-e2e-fix3 --task demo-task-1`（经 `ledger.verify()` 直调）
关键摘录（完整 JSON 已贴在会话记录里）：

```json
{
  "corrupt_lines": 0,
  "spool_entries": 0,
  "spool_overflow": false,
  "kinds": {
    "ack.old_ready":       {"state": "OK"},
    "ack.queued":          {"state": "OK"},
    "ack.singlepane_busy": {"state": "OK"},
    "queue.done":          {"state": "UNVERIFIABLE", "uncovered_writers": [
        "python-uncovered: codex_audit.py:2366-2377 succession_relay `done_path.write_text(...)` on EVERY coordinator succession/handoff — never routed through ledger_write_text()",
        "out-of-band: templates.py:338 teaches the AI session `touch {handoff_home}/{project}/queue/{task}.done`",
        "out-of-band: retro_gate.py:459 teaches the AI session `touch {queue_dir}/{task}.done` (the give-up path on a blocked retro gate)"
    ]},
    "queue.BLOCKED.md": {"state": "UNVERIFIABLE", "uncovered_writers": [
        "out-of-band: templates.py:165/:176/:482 ...",
        "python-uncovered: watchdog.py _mark_orphan (mode 5, watchdog.py:840) ...",
        "python-uncovered: retro_gate.py:463 _write_blocked_md bare `open(target, \"a\")` ..."
    ]}
  }
}
```

**这就是 P1-α 修复前后的可见差异**：`queue.done` 从（fix2 时错误的）`OK` 变成（诚实的）
`UNVERIFIABLE`，`uncovered_writers` 三条与 §0 P1-α 逐字一致；真正 covered 的只剩
`ack.queued`/`ack.old_ready`/`ack.singlepane_busy`（本次真实测的 task 未触达 batch 场景，
`batch.*` 4 个 covered kind 未出现，符合预期——不承诺全 kind OK）。`corrupt_lines: 0` /
`spool_entries: 0` / `spool_overflow: false` 确认 P1-γ 修复后干净路径下零故障，行为与 fix2 一致
（P1-γ 只改变了短写故障注入路径的行为，不影响正常写入）。

事后确认：`~/.claude-handoff/handoff-fanout/` 下未产生任何 `ledger-e2e-fix3` 残留（隔离干净，
未触发 launchd watcher / 未自派）。

## 3. 无新超 scope 改动

改动范围严格限定在 brief §1 列出的 4 项 P1（P1-α/β/γ/δ）+ 其直接测试/文档同步：

- `src/handoff_fanout/ledger.py`（`COVERED_KINDS`/`UNVERIFIABLE_KINDS` 重分类两项 +
  `_seal_short_write` 移除 ftruncate 分支 + docstring 订正）
- `docs/ledger-writer-census.md`（§1.1 表两行更新 + 新增 §1.1b「指令文本写者 + 非-dump python
  模块写者」+ 「混合所有权/python-uncovered kind」分类列表更新 + §3 自证范围结论更新（14 模块
  已清零）+ §7 诚实预期与覆盖率数字更新）
- `docs/ledger-1a-worker-report.md`（顶部新增订正说明，指向 census 为权威 SOT，不删除原文）
- `tests/test_ledger.py`（新增 3 测试 + 更新 1 测试 + 移除 1 已失去前提的测试）
- `docs/ledger-1a-fix3-report.md`（本文件）

**未触碰** `dump.py`/`spawn.py`/`atomic.py`/`cli.py`/`config.py`/`watchdog.py`/`worktree.py`/
`gc_singlepane.py`/`templates.py`/`codex_audit.py`/`retro_gate.py`（本轮全部是**分类重述 + 一处
并发安全修复**，落在 `ledger.py` 内部 + 两份文档 + 测试文件，未改动任何 1a facade 迁移对象或 1b
范围模块本体——与 P1-α/β 的"发现即分类"精神一致：不代表要去改 codex_audit.py/templates.py/
retro_gate.py/watchdog.py 本身教人手写这件事，那是 1b 或更高层的产品决策）。未合 main、未 push、
未碰 `.spawn.lock`。

## 4. 坑 / 超 scope 发现（只报不修）

1. **`docs/ledger-1a-worker-report.md` §4 里 `config.json` 的落点写错**（`$HANDOFF_HOME/<project>/config.json`
   而非真实的 `$HANDOFF_HOME/config.json`）——本次隔离 E2E 复现时先按原报告的路径写，结果
   `ledger_shadow_projects` 没生效（events.jsonl 不落账），排查后确认 `config.py::home_dir()`/
   `load()` 的真实实现是**一份共享文件**（`$HANDOFF_HOME/config.json`），不是 per-project。
   fix1/fix2 的隔离测试大概率是按正确路径跑的（因为他们的 E2E 输出显示 events.jsonl 确实落账
   了），只是**报告文字**里没写清楚这个细节容易让后续读者抄错——已在本报告 §2 括号里显式记录，
   不改 fix1/fix2 报告原文（如实留痕，不臆断他们当时是否真的写错过）。
2. **census §1.1b 的新发现（`retro_gate.py:463`）再次印证「grep 命令必须与文字 allowlist 逐项
   对齐」这条教训**（fix2 §3 已经写过一次"grep 捕获了调用点 ≠ 分类学已完整归类"，这次是同一课
   的另一半：**文字 allowlist 写了 `open(...'w'|'a')`，但历次实跑的 grep 命令字符串却漏了它**）。
   建议后续任何一轮 census 复核前，先跑一次「文字 allowlist ⊆ 实跑 grep 命令」的自检（例如把
   allowlist 逐项抽出来跟 grep pattern 字符串做一次机械 diff），防止这类"写了但没跑"的静默
   遗漏再次发生。
3. **14 个此前未核对模块的写操作，暴露出一批全新的、22 kind 普查表里从未登记过的 sidecar
   家族**（`ack.reclaim_*`/`ack.owner_ack.*`/`ack.audit.*`/`ack.worker_reported`/
   `authority/succession-*.token`/`waves/<wave_id>.manifest.json`/supervisor inbox 文件等）。
   这些目前靠 `verify()` 的「uncensused kind」fail-safe 兜底（恒 UNVERIFIABLE，不会误报），
   本身不是缺陷，但普查表的**封闭清单**目前不包含它们——如果 1b/未来某轮想让这些 sidecar 也有
   机会被 facade 覆盖为 covered（例如 `ack.reclaim_*` 这类高频写入的族），需要先把它们当作新
   kind 正式登记进普查表，这是一次独立的普查扩表工作，非本次 1a scope。
4. **watchdog.py 里还有一批「代码写但打印文案里也嵌着别的手写指令」的潜在同类**（本次只确认
   了 mode-4 的 `.blocked` 一处），未做地毯式扫描 watchdog.py 全部打印文案里点名的其他 touch/
   cat 指令是否还命中别的 kind——本次 P1-δ 的指令文本 grep 是全仓范围的机械扫描（非只挑
   watchdog.py），理论上已经覆盖这个角度，但值得下一轮 census 复核时对 watchdog.py 的打印
   文案再做一次专门的人工通读，机械 grep 对格式不规整的字符串拼接（如 f-string 里用变量拼出
   `touch` 命令的情况）有漏检风险。

## §6b 信任根声明

本报告只陈述事实与发现，不自我 discharge、不写共享 MEMORY.md/open-loops、未自派、未合 main、未
push main。GREEN 判定留给中枢零信任复审 + 外双脑。
