# E 批 — 交棒协议收敛 · 设计稿 v1

> 中枢 `sw-ebatch-coord` / 2026-07-18 / Fable5 路线图 Phase E（hf 引擎域任务①）
> 北极星：把 hf 交棒协议里**脚本化的机械步收敛为职责描述**，降低非技术 owner 与新中枢的消化成本。
> 验收标准（达标才算 RESULT OUT）：①收敛后 queue 单显著更易读 ②**引擎闸判定逻辑零改动、仍正确** ③**端到端联测**证明收敛后 baton 喂真实 dump/spawn/§0 流程闸仍正确 + AI 仍能执行完整交棒闭环（意图不丢）。

---

## 1. Phase0 审计 — 耦合面核实（承重安全判定）

### 1.1 收敛对象定位

膨胀主体 = `src/handoff_fanout/templates.py::build_handoff_md`（协调/单任务 baton 生成器，~340 行 f-string → 生成 292 行/23.5KB queue 单）。它生成的节：§0 上任审计 / §0.5 retrieval-pull / §0.6 closeout obligations / §0.7 parked-backlog scan / §0.8 window placement / §0.9 closure attestation / 第一步 heartbeat / §第一步.5 timeout / 第二步 Baseline / §-1 老会话自检 / §-1.5 codex 审计门禁 —— 每节含大段 `> 触发`/`> 为什么` 散文 + 内嵌 bash。

次要同模式（本批**不改**，记账留后续切片）：`build_sub_task_handoff_md`（fan-out sub-task baton，SUB_TASK_N_MAX=3 低频路径）/ `build_fan_in_handoff_md`（fan-in 7 步）。`build_blocked_md` / `build_orphan_blocked_md` 小、无膨胀，出范围。

**范围裁定理由**：INBOX 任务单显式锚定"queue 单 23.5KB/292 行" = 协调 baton；sub-task/fan-in 是独立低频路径，混进本批扩大爆炸半径且稀释联测焦点。收敛方法在协调 baton 验证 SHIPPED 后，可低风险复制到 sub-task/fan-in（后续切片）。

### 1.2 引擎闸耦合核实（零改判定的依据）

**核实结论**：所有治理闸读 **sidecar JSON + 环境变量**，**不解析 baton md 文本结构**。

| 闸 | 读什么 | 是否碰 baton md |
|---|---|---|
| `retro_gate.check_retro_gate`（§13 retro 闸） | `precheck/<task>.retro.evidence.json`（canonical hash）+ env `HANDOFF_RETRO_MANDATE`/`_BYPASS` | ❌ 不碰 |
| `retro_gate.evaluate_audit_gate` G0-G9（§14 codex 闸） | `audit/<task>/<run>/` 机器产物 + sidecar manifest + `ack/<task>.audit.override.json` | ❌ 不碰 |
| §0 forced-follow-up 校验 | `ack/<task>.old_ready` 的 `next_session_forced_task` 字段（**JSON**，非 md） | ❌ 不碰 |
| `dump.py`（写者） | `templates.build_handoff_md(...)` → `atomic_replace(md_path, ...)` | ✅ **只写、从不回读解析** |

PROTOCOL.md §3.1 明确 baton md = "human-readable handoff（the baton）"，是**给 AI 读的指令文本**，非机器解析结构。收敛 md 文本对闸判定逻辑**零耦合**。

### 1.3 cc-global / 扩展侧 guard 核实（Phase0 核实点②·read-only 子代理全量扫描已坐实）

**判定：无任何 class-A 耦合。** 全量扫描 `src/`（含 retro_gate/codex_audit/dump/watchdog/status_board/reclaim/prune/spawn/gc_singlepane）+ `install/`（auto-continue.sh/dump-handoff.py）+ `~/.claude/scripts`+`~/.claude/hooks` + 扩展 `.ts`，31 处消费点全部分类：

- **class-A（解析 md 内容/结构）= 0 处**。对 `queue/<task>.md` 的 `read_text/open/cat/grep/<` 在 `src/`/scripts/hooks/launcher 全 **0 命中**；section marker（§0/上任审计/retrieval-pull/next_session_forced_task…）在 `templates.py` 与注释外 **0 可执行解析**。
- **class-D（读 sidecar JSON+env）= 真闸**：retro_gate/codex_audit/dump 全读 `precheck/*.retro.evidence.json`、`ack/*.old_ready`、`*.override.json`、`.singlepane` JSON + `HANDOFF_*_MANDATE` env。`next_session_forced_task` 独家源 = `old_ready` JSON（`dump.py:1537` 写），**从不从 md 解析**。
- **class-C（文件名/存在性普查）**：watchdog/status_board/prune/auto-continue 只 `.exists()`/`glob`/mtime `queue/<task>.{md,uri,done,BLOCKED.md,heartbeat,singlepane}`——**碰文件名不碰 md body**。
- **class-B（.uri 写意图触发）**：launcher `auto-continue.sh:1955` 按 `.uri` 派发，不读 md。

**三条行为性（非解析性）约束**（收敛须守·均已折进 §3/§6）：
1. **文件名约定 + JSON schema 不动**（E 批不碰这些）。
2. **heartbeat/`.done`/`.uri` 的指令意图必须存活**：无人解析 heartbeat 措辞，但 liveness/dispatch 机器依赖会话仍真去 `touch queue/<task>.heartbeat` → **§3.2 第一步保留可执行 while-loop 正中此约束**（A 类保命令）。
3. **`ledger-template-freeze-guard.py` 编辑锁**：已核实 `.locked-files` 不存在且该 guard 是 `/Private/ledger` 作用域 → **handoff-fanout 的 `templates.py`/`PROTOCOL.md` 未被锁·worker 编辑无需 unlock**。

### 1.4 仓内真消费者 = 测试套件（唯一需同步的"解析器"）

baton md 文本在仓内唯一断言其内容的消费者 = **测试**（可判定、CI 失败即响的良性耦合）：

| 测试文件 | 钉死的锚（收敛须同步或保留） |
|---|---|
| `test_v41_heartbeat.py` | §0 present+"前任无 retro.evidence.json" / §0.5 flags+dispositions(已应用/已被取代/不相关)+enforce+no_novel_lesson_attested+排序 / 第一步 heartbeat+path+sleep 60+pid kill / §第一步.5+`timeout 300 codex exec`+排序 / 第二步 Baseline |
| `test_closure_attestation.py` | §0.9+`--closure-evidence`+kinds+`.closure-gate-off` |
| `test_closeout_obligations.py` | §0.6+`--closeout-status`+keys+off-switch / §0.7+open-loops 路径 / §0.8+`coord-place-window.py`两命令 / §0.5 present |
| `test_audit_gate_phase_c.py` | §0 `FORCED`bash+`"$FORCED" != "$TASK"`+next_session_forced_task+codex_audit_hash / audit-close+codex_unavailable_bypass+follow_up_audit_task_id+owner_ack_token |
| `test_project_gated_inject.py` | `--self-task` 注入 / 不注入 |

**★ 决定性洞察**：这些锚绝大多数是**功能锚**（section 名、CLI flags、执行命令、§0 判据 bash）——正是"意图不丢"要保留的。膨胀在**锚周围的散文**。故收敛 = 保留几乎全部锚 + 全部可执行命令，只砍散文 → 测试改动最小化，"意图不丢"结构性成立。

---

## 2. 内容三分类（收敛的操作依据）

生成的 baton 混了三类内容：

- **A 类·开张即执行命令**（AI 开张时真跑）：§0 audit check（jq 前任 evidence + FORCED 校验）、第一步 heartbeat、第二步 Baseline、§0.8 开张自摆右半。→ **保留可执行 bash，剥离周围散文**。
- **B 类·交棒时执行命令**（AI dump 下一棒时真跑）：§-1 precheck+dump、§-1.5 audit-close、§0.8 派 worker 后入位、§0.5/§0.6/§0.9 的 flags（折进同一 audit-close）。→ **保留命令模板，去重（audit-close 示例现出现 4 次：§0.5/§0.6/§0.9/§-1.5，收敛为 §-1.5 一处 canonical + 前面只列各自 flag）**。
- **C 类·理由/元历史散文**（AI 执行不需要）：所有 `> 触发`/`> 为什么`、exit-code 表、status-enum 表、"当前阶段 Phase 4c/Phase D flipped 2026-05-29/30"元历史、owner_ack_token 密码学随笔、"新会话不代签"整段。→ **这是 ~60% 的字数。移到 PROTOCOL.md（已是 docstring 指向的 SOT），baton 留一行职责 + 指针**。

---

## 3. 收敛设计（方案与择优）

### 3.1 best-solution-selection（≥2 方案）

- **方案 A·纯内联压缩**：删散文、去重命令，全部命令留内联，不建新文件。baton ~292→~150。优：零新读依赖、耦合风险最低、意图不丢（命令全在）。劣：仍偏长。
- **方案 B·抽离到新 SOT 文档**：新建 `docs/SESSION-HANDOFF-GUIDE.md` 装全部 how-to+理由，baton 变薄清单（~60 行）+ 指针。优：最薄。劣：加读依赖（AI 不读 guide 就不会跑 dump/audit-close → **意图丢失风险**，直接违验收③）；新 SOT 需同步维护（额外耦合面）。
- **方案 C·内联压缩 + 指向既有 PROTOCOL SOT**（**推荐**）：命令全留内联（同 A），但被砍的理由散文**指向 PROTOCOL.md 既有节**（§13.5 closeout / §13.6 closure / §13 retro / §14 audit 已覆盖大部分），少数 baton-only 概念（retrieval-pull enforce / window placement / parked-backlog / timeout caveat）加**compact PROTOCOL 子节**或保留更紧内联职责行。**不建新 SOT 文档**（PROTOCOL 已是 docstring 指向的 SOT）。baton ~292→~140。

**选 C 理由**：既得 A 的低耦合/意图不丢（命令全内联），又把理由归位到既有权威源（PROTOCOL 本就是 docstring SOT，非新增维护面）；避开 B 的读依赖意图丢失风险。简约是候选间的后置过滤（C 不建新文件比 B 简约、又比 A 少重复理由）。

### 3.2 逐节收敛映射表（方案 C）

| 节 | 现状(行) | 类 | 收敛后（保留锚 / 砍散文去向） | 后(行) |
|---|---|---|---|---|
| §0 上任审计 | ~30 | A | 保留 jq evidence + FORCED 校验 bash（测试钉死）；砍"新会话不代签"整段 + "Phase D codex 门禁状态"元历史段 → 指 PROTOCOL §13.2/§14 | ~14 |
| §0.5 retrieval-pull | ~22 | B | 保留 section 名 + `--predecessor-lesson-backref` + 3 dispositions + enforce + no_novel_lesson_attested + **off-switch(`.retrieval-pull-enforce-off`)**（测试钉死；off-switch 是 hard-gate 逃生口·须与 §0.6/§0.9 行对齐保留）压成 1 职责行 + `ls lesson` 1 命令；砍 `> 触发/为什么/5 点/示例块` → 指 PROTOCOL §13(新增 retrieval-pull 子节) | ~6 |
| §0.6 closeout | ~20 | B | 保留名+6 keys+`--closeout-status`+off-switch；砍散文 → 指 PROTOCOL §13.5（已有） | ~7 |
| §0.7 parked-backlog | ~12 | A | 保留名+grep 命令+open-loops 路径；砍散文 | ~5 |
| §0.8 window placement | ~14 | A/B | 保留名+2 个 coord-place-window 命令（测试钉死）；砍散文 | ~6 |
| §0.9 closure attestation | ~15 | B | 保留名+`--closure-evidence`+kinds+off-switch；砍散文 → 指 PROTOCOL §13.6（已有） | ~6 |
| 第一步 heartbeat | ~14 | A | 保留 while-loop+path+sleep 60+pid kill（测试钉死）；砍 `> 触发`理由 | ~9 |
| §第一步.5 timeout | ~13 | C | 保留 `§第一步.5`+`timeout 300 codex exec`+排序（测试钉死）压成 1 铁律行+1 示例；砍 `> 触发/为什么` | ~4 |
| 第二步 Baseline | ~8 | A | 基本保留（已紧凑） | ~7 |
| §-1 老会话自检 | ~30 | B | 保留 precheck+dump 命令+status enum keys；砍 exit-code 表(~8)+"当前阶段 Phase 4c"元历史(~5)+bypass 段 → 指 PROTOCOL §13.2/§13.4 | ~15 |
| §-1.5 audit-close | ~25 | B | 保留 audit-close 命令+4 modes+bypass 行+owner_ack 行（测试钉死 keyword）；砍 owner_override 密码学随笔(~5)+"当前阶段 Phase D"(~4) → 指 PROTOCOL §14.3/§14.4 | ~12 |

其余（header/roadmap/reading/STOP/AI 自检/并发提示）基本保留。**估算：292 → ~140 行（~52% 削减）**，全部可执行命令内联、全部测试功能锚保留。

### 3.3 PROTOCOL.md 侧改动（配套·additive）

PROTOCOL 已覆盖 §13.5(closeout)/§13.6(closure)/§13(retro)/§14(audit)。需 **additive 补**（不改既有闸判定描述）：①§13 加 retrieval-pull enforce 闸 compact 子节（baton §0.5 指向落地）②§0.7 parked-backlog / §0.8 window placement / §第一步.5 timeout caveat 三个 baton-only 运行纪律，若 PROTOCOL 无家 → 加一节"§0-协调会话运行纪律"承接指针。**只加不改**（治理棘轮只加不减）。

---

## 4. 硬约束合规

1. **证据闸判定逻辑零改**：本设计**不碰** `retro_gate.py` / `codex_audit.py` 任何判定分支（只改 `templates.py` 的散文表达 + `docs/PROTOCOL.md` additive + 同步测试断言）。§1.2 核实闸读 sidecar 不读 md = 零改的依据。
2. **模板-消费者同步 + 联测**：唯一需同步的消费者 = 测试套件（§1.4）。每改一节 → 同步改对应测试断言（保留功能锚 → 改动最小）。**端到端联测**（验收③）：见 §5。
3. **hf 标准纪律**：worker 干 + 双腿外脑审（设计稿 + 交付各一轮）+ git 可逆 + 全量 pytest 回归。

---

## 5. 端到端联测计划（验收③·意图不丢的证明）

收敛"改了模板"≠达标，必须 behavior-verified：

1. **生成器联测**：隔离 `HANDOFF_HOME` 下用新 `templates` 真跑 `handoff dump --status active`（带 `--retro-evidence`）生成收敛后 baton → 断言 (a) 全套 retro_gate/audit_gate 仍 pass（读 sidecar，与 md 无关，应零变化）(b) 生成 baton 含全部功能锚（§0 判据/heartbeat/dump/audit-close 命令）。**🔴 anti-Goodhart（workflows IP-03 P2）**：现有 5 测试对 `enforce`/`no_novel_lesson_attested`/`owner_ack_token` 只是**单 token 子串断言**——被掏空的节里这些 token 仍能子串命中（假绿）。故联测须为这 3 个弱代理加**职责行级断言**（断言 baton 里该机制的完整职责句仍在，非仅 token 出现），让"掏空机制"能被确定性测试抓到。
2. **§0 消费行为联测（🔴 双脑收敛升级·非"复述"）**：codex+gemini 双腿一致指出"让 fresh 读者**复述**动作序列"太弱、不能证明"意图不丢"（读者可能脑补 baton 没写的步骤）。**升级为真实行为演练**：fresh 子代理**仅接收收敛后 baton、无其它上下文**，在隔离 `HANDOFF_HOME` 里：
   - **≥1 条成功路径实跑**：真产生 `queue/<task>.heartbeat`（证 liveness touch 意图存活）+ `precheck/<task>.retro.evidence.json` + dump 产物 + `.done`/`.uri` 转换 + forced-task 匹配放行——**验副作用真发生**，非"我觉得会跑"。
   - **≥3 条失败路径实跑**：①FORCED 不匹配 → §0 停止（不继续 roadmap）②缺/无效 evidence → 闸 fail-closed 拒 ③audit-close 非 pass/bypass → 不宣告完成。证收敛后 baton 缺大段散文时 AI 仍会**跟指针查 PROTOCOL 理解异常并正确上报**、不因"不知所以然"忽略报错（gemini followup）。
   - "复述"仅保留作可读性评估，**不充当 closure proof**。
3. **回归**：全量 pytest（shim python）保 baseline（收敛前 hf main **2459 passed**）绿；被改测试断言更新后仍全绿。
4. **回滚 fail-safe（codex followup）**：保留收敛前模板黄金样本；新旧 baton 做动作清单差分；行为演练未全绿则不部署；部署后首个真实 baton 人工观察 heartbeat/forced-follow-up/closeout 无缺失。

---

## 6. worker 任务分解（派发用）

单 worker（worktree 隔离，接力分支 `handoff/sw-ebatch-converge`）：
- 改 `src/handoff_fanout/templates.py::build_handoff_md`（按 §3.2 映射表逐节收敛）。
- additive 改 `docs/PROTOCOL.md`（按 §3.3，只加不改判定描述）。
- 同步更新 5 个消费者测试断言（§1.4·保留功能锚 → 最小改动；被彻底重构的散文断言改为断言新职责行形式）。**🔴 anti-drift（workflows IP-03 P2）**：每**放松**一条测试断言（改小/删）须在 commit/PR 写一句 rationale-only 说明"为何这不是掏空意图"——防 worker 走"改测试迁就更瘦 baton"的最省事路径静默丢意图。中枢收货时逐条核这些 rationale。
- 端到端联测脚本（§5·1+2 落 tests/ 或 audits/ 联测产物）。
- **禁碰**：`retro_gate.py`/`codex_audit.py`/`dump.py` 判定逻辑；launcher（红线#1，本批不该碰）；p84 现役的 post-merge hook + 别链。
- §6b worker 信任根：只报告抛坑·禁写共享 MEMORY/open-loops·禁自 discharge·哨兵 `touch ack/<task>.worker_reported`。

收货 SOP：worker_reported → 中枢零信任复审（亲跑测试+读实际 diff+§5 联测独立复现）→ 双腿外脑审（workflows 深审嵌 diff + 跨厂商）→ GREEN 合 main（pre-push evidence）→ record-head + audit-discharge → 部署（src editable 即 live）+ behavior-verify（§5 联测真跑）。
