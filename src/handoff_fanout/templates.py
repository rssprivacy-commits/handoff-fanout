"""Markdown templates rendered into handoff queue files.

Three top-level builders, one per file kind:
  - ``build_handoff_md`` — the standard single-task baton handed to the next session.
  - ``build_sub_task_handoff_md`` — given to each fan-out worker tab (role=sub-task).
  - ``build_fan_in_handoff_md`` — given to the tab that consolidates a finished batch.

Project-specific blocks (e.g. accounting redlines, in-house legislation) are
not hardcoded; instead, the caller supplies them via ``inject_blocks`` from
``handoff_fanout.config.Config``.

Templates are plain f-strings (no Jinja dependency) so the wheel stays
zero-dep.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from pathlib import Path


def _join_inject_blocks(blocks: Iterable[str]) -> str:
    return "\n\n".join(b.rstrip() for b in blocks if b and b.strip())


def _format_baseline_block(baseline: dict) -> str:
    """Render the baseline header — only fields actually present are shown."""
    lines = [
        f"**HEAD**: `{baseline.get('git_head', '(unknown)')}` ({baseline.get('branch', 'main')})",
    ]
    for k, v in baseline.items():
        if k in {"git_head", "branch", "last_3_commits"}:
            continue
        if v in (None, "", "(N/A)"):
            continue
        lines.append(f"**{k}**: `{v}`")
    return "\n".join(lines)


def _worktree_banner(worktree_info: dict | None, project: str, workspace: Path) -> str:
    """Markdown banner shown to the successor when worktree isolation is in play.

    For a CREATED worktree it states the isolation + the merge-back closure protocol
    (commit to the task branch, push it, then ff-publish to the integration branch);
    for DEGRADE it warns the session it is on the shared tree (local main may lag
    origin). Empty string when isolation is off / no worktree info.
    """
    if not worktree_info:
        return ""
    status = worktree_info.get("status")
    if status == "created":
        branch = worktree_info.get("branch")
        intb = worktree_info.get("integration_branch")
        warns = worktree_info.get("warnings") or []
        warn_block = ""
        if warns:
            warn_block = "\n> ⚠️ **前任 dump 警告**:\n" + "".join(f">   - {w}\n" for w in warns)
        return f"""
## 🌿 隔离 worktree (per-session git worktree isolation)
{warn_block}

> 本会话在**独立 git worktree** 工作：你的 `reset --hard` / 工作树改动 / pytest **只动这棵树**，
> 不会卷走其它会话或主树的 WIP（事故根治点）。⚠️ **但 `refs/stash` 是 repo 全局的** —— `git
> stash list` / `pop` 跨 worktree 共享，别用 `git stash` 当隔离手段（优先 commit，不要 stash/pop）。
> **目录 basename = task-id ≠ project** —— 所有 `handoff` 命令必须显式带 `--project {project}`（见 §-1，已注入）。

- **worktree**: `{workspace}`
- **branch**: `{branch}`（从 `origin/{intb}` 切出）
- **integration branch**: `{intb}`

### 闭环合并协议 (merge-back / 不可省)
1. 在本 worktree 正常 `commit` 到分支 `{branch}` + `git push origin {branch}`（保留分支）。
2. **闭环 dump 前**把工作 ff-publish 到集成分支：`git push origin HEAD:{intb}`。
3. 然后才跑 §-1 的 `handoff precheck` + `handoff dump`（引擎会校验 `origin/{intb}` 已含本会话
   HEAD；未 publish → dump 被 BLOCK，提示先 push）。
4. 终态后本 worktree 由 `handoff prune` / `handoff worktree gc` 安全回收（脏/未合并则保留现场）。
"""
    if status == "degraded":
        reason = worktree_info.get("reason") or "unknown"
        return f"""
## ⚠️ worktree 隔离已降级 (degraded → 共享主树)

> 本会话请求了 worktree 隔离但**降级回共享主树**（原因：{reason}）。你在主树工作，
> 若本项目曾用 worktree relay，本地 `{worktree_info.get("integration_branch") or "main"}`
> 可能滞后 origin —— 必要时先 `git pull --ff-only`。注意与其它会话的共享树并发风险。
"""
    if status == "report":
        return f"""
## 🌿 worktree 隔离 report-only（未创建 / 仅演示）

> report-only 模式：本会话仍在共享主树。计划命令：`{worktree_info.get("planned_cmd") or ""}`。
"""
    return ""


def build_handoff_md(
    *,
    task: str,
    project: str,
    workspace: Path,
    next_brief: str,
    status: str,
    tests: str | None,
    baseline: dict,
    roadmap_excerpt: str,
    inject_blocks: Iterable[str],
    handoff_home: Path,
    handoff_md_path: Path,
    worktree_info: dict | None = None,
    self_task_args: str = "",
) -> str:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    baseline_block = _format_baseline_block(baseline)
    wt_banner = _worktree_banner(worktree_info, project, workspace)
    # R1-X1: under worktree isolation the cwd basename is the task-id, NOT the
    # project, so every generated handoff command MUST carry an explicit
    # ``--project``/``--workspace`` or it writes evidence/queue/ack under a project
    # named after the task. Empty for the non-worktree path (byte-identical legacy).
    wt_args = (
        f" --project {project} --workspace {workspace}"
        if worktree_info and worktree_info.get("status") == "created"
        else ""
    )

    test_section = ""
    if tests:
        test_section = f"""
### 测试基线
```bash
cd {workspace}
pytest {tests} 2>&1 | tail -10
# 期望全 PASS / fail 即停 + dump --status blocked
```
"""

    inject_section = _join_inject_blocks(inject_blocks)
    if inject_section:
        inject_section = "\n" + inject_section + "\n"

    return f"""\
# Handoff — project `{project}` / task `{task}`

**生成**: {now}
**Project**: `{project}` ({workspace})
{baseline_block}
**Status**: `{status}`
{wt_banner}
> 📖 本 baton = 职责清单 + 指针；每节的判定/理由全文在 `docs/PROTOCOL.md` Part II（§11-19，docstring SOT）。命令原样照跑，理由按需查 PROTOCOL。

## §0 上任审计 — 核对前任 retro evidence (v5.4 / 不可跳过)

**职责**: 开张第一步不是写代码，是审计前任是否真复盘 + 校验有无强制 follow-up。判定 / bypass / forced-follow-up 全文 → PROTOCOL §13.2 + §14。

```bash
TASK="{task}"; PROJ="{project}"
EVID="$HOME/.claude-handoff/$PROJ/precheck/$TASK.retro.evidence.json"
OLDREADY="$HOME/.claude-handoff/$PROJ/ack/$TASK.old_ready"
if [ -f "$EVID" ]; then
    jq '{{head, mode, phase0, phase1, next_brief, evidence_hash}}' "$EVID" 2>/dev/null || cat "$EVID"
    [ -f "$OLDREADY" ] && jq '{{session_id_kind, retro_evidence_hash, commit_hash, codex_audit_hash, codex_audit_mode, next_session_forced_task, code_repo, code_repo_head}}' "$OLDREADY"
    echo "✅ 前任 retro evidence 在位 — 可推进 task"
else
    echo "⛔ 前任无 retro.evidence.json (HANDOFF_RETRO_MANDATE=1 已拨) — 不代签、不自己补跑 precheck 假装前任复盘过。"
    echo "   立即写 queue/$TASK.BLOCKED.md ('前任缺 retro evidence') 通知 owner；仅 owner 授权后 'handoff precheck --mode forensic_retro' 补登记。"
fi

# codex 审计 bypass = 欠一次审计 → 下一棒(=本会话)首任务必须 = 前任记录的 forced follow-up，不得继续 roadmap (§0 工具层硬拒·PROTOCOL §14.4)。
FORCED=$([ -f "$OLDREADY" ] && jq -r '.next_session_forced_task // empty' "$OLDREADY" 2>/dev/null)
if [ -n "$FORCED" ] && [ "$FORCED" != "$TASK" ]; then
    echo "⛔ 前任 codex 审计 bypass — 强制 follow-up = '$FORCED' ≠ 本会话 task '$TASK'。写 queue/$TASK.BLOCKED.md ('跳过 codex audit follow-up') 通知 owner，不继续 roadmap。"
fi
```

## §0.5 retrieval-pull — 调出前任 lesson + 强制回引 (enforce 硬闸 / 学习闭环 keystone)

**职责**: §0 验完"前任存了没"后，本步把"前任的坑"真调出来用上——闸只卡存没存、不卡下一棒读没读用没用 (Goodhart)，让沉淀对接棒人承重。全文 → PROTOCOL §13.7。

1. 调出前任 lesson（按本任务域 trigger-keyword / 本链前缀 grep），读其 `## 当前有效摘要`：
```bash
ls "$HOME/.claude/projects/-Users-chenmingzhong-Projects-{project}/memory"/lesson-*.md 2>/dev/null | tail -3
```
2. 每条 lesson 产一条结构化回引，交棒时折进 audit-close（见 §-1.5）：`--predecessor-lesson-backref <lesson>=applied` / `=superseded:<new>` / `=not_relevant:<原因>`（即 已应用 / 已被取代 / 不相关）·多条可用 `--predecessor-lesson-backref-file <backref.json>` 批量。真无新课 → `--lesson-disposition no_novel_lesson_attested:<诚实理由>`（禁当偷懒旁路）。
3. **enforce 硬闸**（项目在 `retrieval_pull_enforce_projects` 内时）：active 交棒缺回引且缺 no_novel_lesson_attested → dump 拒 (`ERR-RETRY`)、不产 artifact。default-OFF；一键回滚 `touch $HANDOFF_HOME/{project}/.retrieval-pull-enforce-off`。

## §0.6 closeout obligations — 交棒前记录复盘义务向量 (warn-mode / DEFAULT-OFF)

**职责**: 把软规则⑬「交棒前先复盘」机器化成 scope-by-delivery 向量；缺向量**永不 block**（仅 warn 项目出 advisory，handoff 照常推进）。全文 → PROTOCOL §13.5。

6 个 key（按本棒实际交付裁剪，不适用 = `skip:<理由>`）：`sedimentation_always`(每棒必 ✅) / `audit`(有代码改动) / `doc_mapping`(改 instructions·architecture·config) / `release`(有用户可见交付) / `sync_pipeline`(改 artifacts) / `postmortem`(本棒有事故·回归)。交棒时在 audit-close 加 `--closeout-status <key>=<✅|skip:理由>`（canonical 命令见 §-1.5）。一键静默 `touch $HANDOFF_HOME/{project}/.closeout-obligations-warn-off`。

## §0.7 parked-backlog scan — 开张扫 owner backlog, 防衰减失忆

**职责**: 开张强制扫一遍 owner parked backlog，防 owner-req 衰减出摘要。逐项判定 still valid(本棒可推) / done / dx-handed；本棒无自主切片时**禁报 "没活了 / nothing left"**，须显式列 owner-gated 清单交 owner。全文 → PROTOCOL §19。
```bash
OL="$HOME/.claude/projects/-Users-chenmingzhong-Projects-{project}/memory/open-loops.md"
grep -nE "BACKLOG|DONE|dx territory|owner-gated|parked|待 owner|RESURFACED" "$OL" | head -25
```

## §0.8 window placement — 开张自摆 + 派 worker 自动入位 (Rectangle within-desktop)

**职责**: 中枢窗自摆右半、每派一个 worker 自动入位（n 从 0 起、本棒每派 +1，偶数→top-left 奇数→bottom-left），owner 一眼看全队形。DRY-RUN 默认（去 `--execute` 只打印 plan）；身份 fail-closed（非本链窗 HARD REFUSE）；桌面*分配*归 dharmaxis vscode-spaces（红线#4·本工具只读 winlist/goto）。全文 → PROTOCOL §19。
```bash
# 开张自摆右半 (onboarding 后一次):
~/.claude-handoff/supervisor-monitor/coord-place-window.py --project {project} --self --slot right-half --execute
# 每派一个 worker 后入位:
~/.claude-handoff/supervisor-monitor/coord-place-window.py --project {project} --task <worker-task> --role worker --worker-index <n> --wait 45 --execute
```

## §0.9 closure attestation — 声称用户可见交付必绑 live 证据 (ship-live 硬闸 / DEFAULT-ON)

**职责**: 声明 `--closeout-status release=✅` 就必须给「闭环证书」——把交付绑到具体 live 证据，否则 dump 拒 (retry→block)。闸只读你填的结构化字段、绝不解析散文判真假（绕开 field-verify p67 "不可判定"坑）。全文 → PROTOCOL §13.6。

- 每个交付一条证书（交棒 audit-close 上加，canonical 见 §-1.5）：`--closure-evidence '<交付名>=shipped:<deployed: SHA|路径|合 main commit>::<verified: 命令 → 观察效果>'`。`shipped` 须双绑 deployed+verified，非"我觉得好了"。
- 本棒无用户可见交付 → `--closeout-status release=skip:<理由>`，无需证书（只 `skip` 不算证书；声明 release=✅ 却全 skip / 缺证书 → 闸拦）。
- 一键回滚 `touch $HANDOFF_HOME/{project}/.closure-gate-off`（本项目）/ `$HANDOFF_HOME/.closure-gate-off`（全域）/ `HANDOFF_CLOSURE_OFF=1`。

## 第一步: 启动 heartbeat (v5.1+ / 529 风暴防御 / v4.1 单 task 模式)

**职责**: 新会话每 60s touch heartbeat；watchdog mode 6 在 >5min 失活时写 `.529-suspected` + 通知 owner（治 5/29 'API Error 会话裸跑'）。闭环前 kill 后台 pid。

```bash
( while true; do
    touch {handoff_home}/{project}/queue/{task}.heartbeat
    sleep 60
  done ) &
echo $! > /tmp/heartbeat-{task}.pid
# 闭环前 kill: kill $(cat /tmp/heartbeat-{task}.pid) 2>/dev/null
```

## §第一步.5: 长跑 CLI 调用必须 wrap `timeout` (529 风暴防御延伸 / v5.4)

**铁律**: 调用任何可能长跑的外部 CLI (codex / `claude -p` / `gh` / 大 `curl` / 全量 `pytest`) **必须** wrap `timeout`（默认 300s，上限 600s）——单次 hang 会冻结整会话 + 饿死 heartbeat，与 watchdog mode 6(被动 kill)互补。全文 → PROTOCOL §19。

```bash
timeout 300 codex exec "..." || echo "⚠️ codex 超时/失败 (exit $?) — 不阻塞，记录后继续"
```
⚠️ 自递归防御: codex audit 期间 mode 6 可能误杀本会话，必要时先 `touch {handoff_home}/{project}/STOP_AUTO`，audit 完 `rm`。

## 第二步: Baseline 验证 (新会话开局必跑)

```bash
cd {workspace}
git log --oneline -1                          # 应 = {baseline.get("git_head", "(unknown)")}
git status -sb                                 # 工作区干净
```

近 3 commits:
```
{baseline.get("last_3_commits", "(unavailable)")}
```
{test_section}

## 当前进度 (roadmap 摘要)

{roadmap_excerpt}

## 下一步任务 (task: `{task}`)

{next_brief}

## 必读 (按顺序 / 项目相关)

1. 本文件 (`{handoff_md_path}`)
2. 项目 CLAUDE.md / AGENTS.md (`{workspace}/CLAUDE.md`)
3. 当前 task 涉及的源文件
{inject_section}
## STOP 控制 (主人秒级介入)

```bash
touch {handoff_home}/STOP_AUTO                       # 全局暂停所有项目
touch {handoff_home}/{project}/STOP_AUTO              # 仅暂停本项目
touch {handoff_home}/done                            # 全局永久停所有
touch {handoff_home}/{project}/queue/{task}.done      # 仅停本 task
```

中文快捷指令 (任何会话有效):
- `暂停` / `pause` → touch {handoff_home}/STOP_AUTO
- `放行` / `resume` → rm STOP_AUTO
- `永久停` / `done` → touch {handoff_home}/done
- `状态` / `status` → ls {handoff_home}/*/queue/

## AI 自检 (闭环前)

4 触发场景任一命中 → 必沉淀全局 skill:
1. 写 > 30 行复用脚本
2. 跨项目共享库
3. 文档提取 / 邮箱 / OCR / 银行
4. 绕守护 / 解锁

## §-1 老会话自检 + 启动指令 (dump 前必跑 / v5.4)

**职责**: 本 task 闭环后、dump 下一棒前必先跑 retro precheck → dump（Phase 闭环 SOP 工具层 invariant）。exit-code 语义 / mandate scoping / 紧急 bypass 全文 → PROTOCOL §13.2 + §13.4。

```bash
cd {workspace}
# 1) 生成 retro evidence (Phase 0 五项 + Phase 1 五类显式声明)
handoff precheck \\
    --task <next-task-id>{wt_args}{self_task_args} \\
    --phase0-status memory=✅ --phase0-status tests=✅ \\
    --phase0-status audit=✅ --phase0-status commit=✅ --phase0-status code_review=✅ \\
    --phase1-status codex=✅ --phase1-status claude_md=✅ \\
    --phase1-status l2_memory=✅ --phase1-status tests=✅ --phase1-status prs=✅
# 2) dump 传 --retro-evidence (project/workspace 从 cwd 推断；worktree 下已显式注入 --project/--workspace)
handoff dump \\
    --task <next-task-id>{wt_args}{self_task_args} \\
    --next "<next-task-brief>" --status active --tests "<test-files>" \\
    --retro-evidence ~/.claude-handoff/{project}/precheck/<next-task-id>.retro.evidence.json
```

**status enum**: `✅` 本 task 实改 / `⚠️` warning 不阻塞 / `❌` 漏做(gate 拒) / `skip` 显式跳过(须 reason)。phase0 keys=`memory / tests / audit / commit / code_review`，phase1 keys=`codex / claude_md / l2_memory / tests / prs`。exit code(§7.1)按 subcode 决定 retry(4 `ERR-RETRY`) / stop(2 `ERR-BLOCKED`) / 让位(3 `ERR-LOCKED`) / 补 trail(6 `ERR-BYPASS`)。**紧急 P0** 走 `HANDOFF_RETRO_BYPASS=1`（须 `ack/<task>.retro.override.json` 含 `follow_up_retro_task_id` + ISO-8601 `follow_up_deadline`）。handoff-fanout 未列入 `mandate_projects` → 裸 no-evidence dump 走 legacy，显式 `--retro-evidence` 始终校验（详 PROTOCOL §13.3）。

### §-1.5 codex 审计门禁 — audit-close 流程 (Phase D / mandate ON) — 交棒命令 canonical

**职责**: 本 task 若**改了代码**，闭环用 `handoff audit-close` 替代裸 `handoff dump`——单进程持锁内把 codex 审计块折进 retro evidence 再 dump，HEAD 不漂移。**§0.5/§0.6/§0.9 的 flags 都在这一处提交。** G0-G9 判定 / bypass=欠债 / owner_override 全文 → PROTOCOL §14.3 + §14.4。

```bash
cd {workspace}
# 1) 跑 codex 审计 → 登记机器产物
handoff audit-run --task <next-task-id>{wt_args}{self_task_args} --run-index 1 ...   # 写 codex-findings.json + sidecar
handoff audit-disposition --task <next-task-id>{wt_args}{self_task_args} ...          # 每个 P0/P1 一条 disposition
# 2) audit-close: 折审计块 + closeout/closure/backref 向量 + dump 一气呵成
handoff audit-close \\
    --task <next-task-id>{wt_args}{self_task_args} --next "<brief>" --status active \\
    --audit-mode full_codex_audit --run-record '<run-record-json>' \\
    --phase0-status memory=✅ ... --phase1-status codex=✅ ... \\
    --closeout-status sedimentation_always=✅ --closeout-status audit=✅ \\
    --predecessor-lesson-backref <lesson>=applied \\
    --closure-evidence '<交付名>=shipped:<deployed>::<verified>'   # 仅 release=✅ 时必给 (§0.9)
```

**4 模式**: `full_codex_audit`(有代码改动) / `empty_diff_attestation`(diff 空) / `docs_only_light_audit`(纯文档，prompts/CLAUDE.md/schema/SQL 不算) / `codex_unavailable_bypass`(codex 不可用)。**bypass = 欠债**: 走 `--audit-mode codex_unavailable_bypass --bypass-file <f>`（含 ≥3 次机器失败证明 + `follow_up_audit_task_id`）；下一棒 `--task` 必须 = `follow_up_audit_task_id`（写进 `old_ready.next_session_forced_task`，§0 校验），audit-close 自动写 `ack/<task>.audit.override.json`（deadline now+1天）。**owner_override**(豁免 finding): AskUserQuestion 单按钮 → 写 `ack/<task>.owner_ack.*.json` 绑 `owner_ack_token`（防篡改+摩擦校验和·**非加密**·单用户假设，详 PROTOCOL §14.4）。

成功 → launchd / cron WatchPaths 1 秒内 spawn 新 Claude tab.

## 并发会话提示

Queue 模式: 本会话只负责自己的 task `{task}`. 同项目内其他 task 由各自会话推进.
跨项目: 主人可能并行推其他项目, 本会话仅在 `{project}` 内活动.
"""


def build_sub_task_handoff_md(
    *,
    task: str,
    project: str,
    workspace: Path,
    next_brief: str,
    batch_id: str,
    sub_task_id: str,
    file_ownership: list[dict],
    baseline: dict,
    roadmap_excerpt: str,
    inject_blocks: Iterable[str],
    handoff_home: Path,
    git_guard_path: Path,
) -> str:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ownership_md = "\n".join(f"- type=`{o['type']}` path=`{o['path']}`" for o in file_ownership)
    role_env_path = handoff_home / project / "batches" / batch_id / f"{sub_task_id}.env"
    batch_dir_disp = handoff_home / project / "batches" / batch_id
    inject_section = _join_inject_blocks(inject_blocks)
    if inject_section:
        inject_section = "\n" + inject_section + "\n"

    return f"""\
# Handoff v5 SUB-TASK — `{project}` / `{task}`

**生成**: {now} | **HEAD**: `{baseline.get("git_head", "(unknown)")}` | **batch**: `{batch_id}` | **sub-task**: `{sub_task_id}`

## 🛡 第零步: 孤儿自检 (v5.2 / 必跑 / 缺则立即 BLOCKED)

**触发原因**: 历史 case 发现 spawn 完成后 batch_dir 被外部 rm, sub-task tab
在没有 env / manifest 的壳中跑成孤儿. 本步骤是孤儿自我识别 + 优雅退出.
**任何 Bash 操作之前必须先跑这个 block**:

```bash
ORPHAN_FAIL=""
[ -d "{batch_dir_disp}" ] || ORPHAN_FAIL="batch_dir 不存在: {batch_dir_disp}"
[ -z "$ORPHAN_FAIL" ] && [ -f "{role_env_path}" ] || ORPHAN_FAIL="${{ORPHAN_FAIL:-env 文件不存在: {role_env_path}}}"
[ -z "$ORPHAN_FAIL" ] && [ -d "{git_guard_path}" ] || ORPHAN_FAIL="${{ORPHAN_FAIL:-git wrapper 目录不存在: {git_guard_path}}}"
[ -z "$ORPHAN_FAIL" ] && [ -f "{batch_dir_disp}/manifest.json" ] || ORPHAN_FAIL="${{ORPHAN_FAIL:-manifest.json 不存在}}"

if [ -n "$ORPHAN_FAIL" ]; then
    echo "❌ 孤儿自检失败: $ORPHAN_FAIL"
    mkdir -p {handoff_home}/{project}/queue
    cat > {handoff_home}/{project}/queue/{sub_task_id}.BLOCKED.md <<EOF
# BLOCKED — orphan sub-task ({sub_task_id})

Reason: $ORPHAN_FAIL
Detected at: $(date -Iseconds)
Batch: {batch_id}
Workspace: {workspace}

## 主人恢复路径
1. handoff dump --cleanup-orphan 列孤儿
2. 确认无误后 --cleanup-orphan --apply 清残留
3. 手动关闭本 VS Code Claude tab (task: {sub_task_id})
EOF
    exit 1
fi
echo "✅ 孤儿自检通过 (batch_dir + env + git_guard + manifest 全在)"
```

## ⚠️ 第一步: 角色环境 (v5 hard rule)

**本 tab 是 sub-task 角色, 禁 git commit/push/rebase/reset/cherry-pick/tag/revert.**

每次 Bash 调用必须先 source 角色环境 (强制):

```bash
source {role_env_path}
```

这会设置:
- `HANDOFF_ROLE=sub-task`
- `HANDOFF_BATCH_ID={batch_id}`
- `HANDOFF_SUB_TASK_ID={sub_task_id}`
- `PATH={git_guard_path}:$PATH` (git wrapper 接管)

git wrapper + pre-commit hook 双保险: sub-task 角色调 commit 会被物理拦截.

## 第二步: 启动 heartbeat (v5.1 / 529 风暴防御)

```bash
( while true; do
    touch {handoff_home}/{project}/batches/{batch_id}/{sub_task_id}.heartbeat
    sleep 60
  done ) &
echo $! > /tmp/heartbeat-{sub_task_id}.pid
# 闭环前 kill: kill $(cat /tmp/heartbeat-{sub_task_id}.pid)
```

## §第二步.5: 长跑 CLI 调用必须 wrap `timeout` (529 风暴防御延伸 / v5.4)

> **触发**: 5/29 04:05 实战 — codex audit CLI stuck 19 min，会话冻结、heartbeat 失活。
> 根因: codex / `claude -p` / 任意外部 CLI 无超时上限时，单次 hang 拖垮整会话。

**铁律**: 本 sub-task 调用任何可能长跑的外部 CLI (codex / `claude -p` / 全量 `pytest`
/ 大文件 `curl` 等) **必须** wrap `timeout` (默认 300s，按预估调整，上限 600s):

```bash
timeout 300 <cmd> "..." || echo "⚠️ 超时/失败 (exit $?) — 不阻塞，记录后继续"
```

- ✅ 超时即退出，不让单次 hang 冻结会话 / 拖垮 heartbeat (主动预防)
- ✅ 与 watchdog mode 6 (被动 kill) 互补，不替代

## 第三步: Baseline 验证

```bash
cd {workspace}
source {role_env_path}
git log --oneline -1                          # 应 = {baseline.get("git_head", "(unknown)")}
git status -sb                                 # 工作区干净
```

## 文件领域 (file_ownership 严格不可越界)

{ownership_md}

**越界行为**: fan-in tab 会 grep working tree diff 抓到越界文件 + dump BLOCKED. 你的工作会被回滚.

## 当前进度 (roadmap 摘要)

{roadmap_excerpt}

## 你的任务 (sub-task `{sub_task_id}`)

{next_brief}

## 闭环规范

**只在 file_ownership 范围内改文件**. 不要 git commit (会被 wrapper 拦). 完成后:

```bash
cd {workspace}
source {role_env_path}
handoff dump \\
    --task {sub_task_id}-done \\
    --next "(by fan-in tab)" \\
    --batch-id {batch_id} \\
    --batch-done
```

失败 → `--batch-blocked` + `--blocked-reason "<reason>"`.

## STOP 控制

```bash
touch {handoff_home}/STOP_AUTO                                    # 全局暂停
touch {handoff_home}/{project}/STOP_AUTO                            # 项目暂停
touch {handoff_home}/{project}/batches/{batch_id}/STOP              # batch 暂停
```
{inject_section}"""


def build_fan_in_handoff_md(
    *,
    project: str,
    workspace: Path,
    batch_id: str,
    manifest: dict,
    done_files: set[str],
    blocked_files: set[str],
    baseline: dict,
    inject_blocks: Iterable[str],
    handoff_home: Path,
    degraded: bool = False,
    missing: set[str] | None = None,
) -> str:
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    fan_in_task = manifest["fan_in_task"]
    next_after = manifest.get("next_after_fanin", "(待定)")
    role_env_path = handoff_home / project / "batches" / batch_id / "fan-in.env"
    batch_dir = handoff_home / project / "batches" / batch_id

    sub_tasks_md = "\n".join(
        f"- `{st['id']}`: {st['brief']} "
        f"({'✅ done' if st['id'] in done_files else '❌ blocked' if st['id'] in blocked_files else '⚠️ missing'})"
        for st in manifest["sub_tasks"]
    )

    degraded_section = ""
    if degraded:
        missing_str = ", ".join(sorted(missing or [])) or "(none)"
        degraded_section = f"""

## ⚠️ DEGRADED MODE (watchdog 超时降级)

`missing_sub_tasks` (无 .done 无 .blocked): {missing_str}

按 v5 §7.2 详细化:
1. `git status --porcelain=v1` 快照半成品
2. 按 file_ownership 归属分类: accept / orphan / unknown
3. 如 orphan 或 unknown 非空 → dump --status blocked + 三选一让主人裁决:
   - A. 采纳 (orphan 视同 missing sub-task 完成)
   - B. 回滚 (git checkout -- + rm)
   - C. 移 recovery (mv 到 .recovery/{batch_id}/)
"""

    inject_section = _join_inject_blocks(inject_blocks)
    if inject_section:
        inject_section = "\n" + inject_section + "\n"

    return f"""\
# Handoff v5 FAN-IN — `{project}` / `{fan_in_task}`

**生成**: {now} | **HEAD**: `{baseline.get("git_head", "(unknown)")}` | **batch**: `{batch_id}`

## 你的角色: FAN-IN tab

汇总所有 sub-task 结果 + 统一 commit + 跑回归测试 + 推进下一个 task.

## 第一步: 启动状态机 (v5 §4.6)

```bash
cd {workspace}
source {role_env_path}    # 设置 HANDOFF_ROLE=fan-in (git wrapper 放行 commit)

# atomic_create _fan_in_started + 开启心跳后台 (60s touch _fan_in_heartbeat)
handoff heartbeat heartbeat {batch_dir} &
HEARTBEAT_PID=$!
echo "💓 heartbeat daemon pid=$HEARTBEAT_PID"
```

崩溃恢复: watchdog 3 min 检测心跳失活, 自动重 dump 让你重启 (幂等).

## Batch 信息

- batch_id: `{batch_id}`
- 拆分依据: {manifest.get("split_rationale", "(N/A)")}
- Amdahl 估算: {manifest.get("amdahl_estimate", {}).get("estimated_speedup", "N/A")}x

## Sub-task 状态

{sub_tasks_md}
{degraded_section}

## 必做 7 步 (v5 §6.2)

### Step 2: working tree 全量审计

```bash
cd {workspace}
source {role_env_path}
git diff --name-only HEAD > /tmp/modified.txt
git diff --cached --name-only > /tmp/staged.txt
git ls-files --others --exclude-standard > /tmp/untracked.txt
cat /tmp/modified.txt /tmp/staged.txt /tmp/untracked.txt | sort -u > /tmp/all_changes.txt
wc -l /tmp/all_changes.txt
```

### Step 3: file_ownership 守纪律

```bash
python3 -c "
import json, sys
from pathlib import Path
from handoff_fanout.dump import expand_ownership
mf = json.load(open('{batch_dir}/manifest.json'))
ws = Path('{workspace}')
all_owned = set()
for st in mf['sub_tasks']:
    for spec in st['file_ownership']:
        all_owned |= expand_ownership(spec, ws)
all_changes = set(open('/tmp/all_changes.txt').read().splitlines())
out_of_scope = all_changes - all_owned
print(f'all_changes: {{len(all_changes)}} / owned: {{len(all_owned)}}')
if out_of_scope:
    print('❌ 越界:', out_of_scope)
    sys.exit(1)
print('✅ file_ownership pass')
"
```

### Step 4: 验证无擅自 commit

```bash
git log --oneline HEAD@{{1}}..HEAD
# 期待: 空 (sub-task 被 git wrapper 拦截了)
```

### Step 5: 统一 git add + commit (仅 file_ownership 范围)

```bash
xargs git add < /tmp/owned_changes.txt
git commit -m "feat({batch_id}): 汇总 {len(done_files)}/{len(manifest["sub_tasks"])} sub-task"
```

### Step 6: 跑全量回归测试

```bash
pytest tests/ 2>&1 | tail -30
```

### Step 7: 状态机收尾 + 记录 metrics

```bash
handoff heartbeat complete {batch_dir} \\
    --actual-minutes <wall-time-min> \\
    --amdahl-actual <实际 speedup> \\
    --summary "<batch 汇总>"
```

### Step 8: dump 下一个 task

```bash
cd {workspace}
handoff dump \\
    --task {next_after} \\
    --next "<brief>" \\
    --status active
```
{inject_section}"""


def build_blocked_md(*, project: str, task: str, head: str, reason: str) -> str:
    return (
        f"# BLOCKED — project `{project}` / task `{task}`\n\n"
        f"Generated: {datetime.now()}\n"
        f"HEAD: {head}\n\n"
        f"## Reason\n{reason or '(unspecified)'}\n"
    )


def build_orphan_blocked_md(
    *,
    project: str,
    task_id: str,
    age_seconds: float,
    grace_seconds: float,
    handoff_home: Path,
    workspace_root: Path,
    now_iso: str,
) -> str:
    return (
        f"# BLOCKED — orphan sub-task `{task_id}` (watchdog mode 5)\n\n"
        f"Detected at: {now_iso}\n"
        f"Spawned age: {age_seconds:.0f}s (> {grace_seconds:.0f}s grace)\n"
        f"Project: {project}\n\n"
        f"## 判定依据\n"
        f"`ack/{task_id}.spawned` 文件存在 (launchd 已派会话), 但:\n"
        f"- `queue/{task_id}.md` 不存在 (task 文件被消费/清掉)\n"
        f"- `queue/{task_id}.done` 不存在 (未闭环)\n"
        f"- `queue/{task_id}.BLOCKED.md` 不存在 (无 BLOCKED 记录)\n\n"
        f"= **孤儿 tab**: 任务调度环境仍在跑, 但没任务可做.\n\n"
        f"## 可能原因\n"
        f"1. batch_dir 被外部 rm (cleanup 未级联清 spawned tab)\n"
        f"2. STOP_AUTO 之前/期间清了 queue/*.md\n"
        f"3. dump spawn 中途崩, 已 spawn 的 tab 留下成孤儿\n\n"
        f"## 主人恢复路径\n"
        f"1. 查 `{handoff_home}/{project}/launched/{task_id}-*.txt` 确认是哪次 spawn\n"
        f"2. 跑 `handoff dump --cleanup-orphan` 列所有孤儿\n"
        f"3. 确认后 `--cleanup-orphan --apply` 清残留\n"
        f"4. 手动关闭 IDE 中 task=`{task_id}` 的 Claude tab\n"
    )
