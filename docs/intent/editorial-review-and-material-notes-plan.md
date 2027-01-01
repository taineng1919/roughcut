# 初稿编导评审、素材备注台与互动审阅页集成方案

基于 `main` 提交 `06aa7930d17957214caf58706b0b4a0bd7c1b669`（`core_version = 0.2.10`，`tool_schema_version = 33`），施工分支 `feat/editorial-review-and-material-notes`。

本方案完整整合了全会话需求对齐、开源隐私与模型/宿主脱敏要求及独立计划审阅的全部发现，目标是在**不改动 Python Core 状态机、不新增 Core 硬门、不破坏既有打包与回归契约**的前提下，将以下三项能力正式并入 Roughcut 开源仓库：

1. **大纲到成稿编导质控与零历史独立评审**（`script-roughcut`）；
2. **前置素材整理与素材备注台**（`prepare-roughcut`，含单文件离线 `material-notes.html` 与只读校验/事务化无覆盖可逆重命名桥接脚本）；
3. **新版初稿互动审阅页与脱离 Agent 前台的本机/局域网后台审阅服务**（方案 A，不可变版本快照、默认浏览器打开、基于服务端修订号的无时钟依赖多端并发合并、令牌脱敏与多会话 Cookie 隔离）。

---

## 一、全量需求对齐台账与明确范围边界

### 1. 本轮纳入（In Scope）

| 编号 | 领域 | 已确认决策与关键细节 |
| :---: | :--- | :--- |
| **R1** | **单一用户入口** | 对外始终只保留 `/roughcut`（或 `$roughcut`）一个总入口，不要求用户记忆新的斜杠命令。新增两个内部 canonical Skills（`prepare-roughcut`、`script-roughcut`），由 `agent-skill/skills/roughcut/SKILL.md` 总路由通过自然语言与流程阶段自动分流。 |
| **R2** | **初稿编排与独立评审（去 Core 硬门 + 零历史审阅包）** | 将 `script-roughcut` 并入 `agent-skill/skills/script-roughcut/`。**Core 不加新 stage、不加新硬门、不改 `submit_draft` 契约**。保留 `review-checklist.md` 最核心的**零历史只读静态审阅包（项目外临时区 `review_package.md`）+ 三维度六类 P0 猎杀 + 最多 2 轮收敛**机制，并彻底清除宿主专名。通过「三层软护栏」防漏：① 在 `create-roughcut`（大纲批准后、`submit_draft` 前）和 `revise-roughcut`（批量/实质改稿时）设为默认流程步骤；② 在 `roughcut` 与 `script-roughcut` 加入口语化触发词；③ **如实三态可见交付回执**：每次向用户交付初稿或改稿时，摘要顶部必须显式输出 `已通过`、`已执行·待导演拍板`（含 2 轮后仍余未决项或未通过风险）、`已跳过（原因：...）` 三态之一；单会话无子代理宿主支持产出静态审阅包供用户另开干净会话审阅，或降级提示跳过；同步修订桥接文档，消除“必须 PASS 才可提交”的硬门表述。 |
| **R3** | **模型分工（零配置文件）与画面感知降级** | **不新增个人模型偏好配置文件**，开源仓库不写死任何厂商、公开或内部未公开模型代号。默认由当前执行 Agent 组稿；独立评审按宿主能力自动拉起**零历史、只读权限**的子代理/独立会话（有高推理/异构模型优先用，单模型宿主开全新干净上下文，无子代理宿主输出静态审阅包或如实跳过，最多 2 轮收敛）；用户口头指定分工时优先服从。动态现场画面感知保留 **L1 原生音视频（480p 轻量切片）→ L2 静态看图（带时间码故事板 PNG + 静音空档表）→ L3 纯文本保守兜底（强制醒目标注 `[⚠️ 未做画面感知核验]`）** 三级降级；明确 `prep_scene_media.py` 为唯一允许的只读 FFmpeg 例外（仅只读源片、每次新建独占临时子目录且拒绝覆盖/跟随符号链接、绝不替代 Roughcut 代理/导出）。 |
| **R4** | **双轨解耦与精确候选绑定（对齐 Core `submit_draft` / `approve_draft` 契约）** | 底层回写 `workflow_action(submit_draft)` 严格遵守 100% 原始 exact refs、连续不跳段（省略 `canonical_text`）、保留 `continuous_ranges` 语义、纯画面提示与叠压字卡绝不冒充 `narration` 占时长、以 `content_draft_read` 返回的 `duration_acceptance` 为唯一时长真值；展示层呈现章内二级分层、逐句发言人色标、展示层 `已校字` / `待核听`、画面卡、字幕卡与前后原始转录上下文展开。**精确绑定修订子稿**：严格从 `submit_draft` 返回的 `receipt.mutation` 提取精确三元组 `{artifact_id, schema_version, content_hash}` 构建审阅页并作为 `approve_draft` 的 `content_draft_ref`（不复用 `workflow_status` 中保持不变的原 `draft_anchor_ref`，也不附加未定义字段）；聊天批准前核验 `run_id`、`content_draft_read` 精确状态/未确认标识、无未处理批注以及用户对可见版本号的明确确认，并由 `approve_draft` 执行完整祖先链校验。 |
| **R5** | **素材备注台并入（`prepare-roughcut`）** | 随 Roughcut 分发单文件离线版 `assets/material-notes.html`（仅执行机本机使用，不做跨局域网远程看片流）。清理私人硬编码路径。导出 JSON 交给 Agent 后，由用户**明确二选一**：① 事务化无覆盖可逆重命名视频文件（先写 `rename_journal.json`、强制内核无覆盖原语、支持硬链双路径中断恢复与全流程外部工程引用保护）+ 生成 `rename_map.json` 与 `material_index.json`；② 不改硬盘原文件名，仅生成 `material_index.json`。无法确认是否被外部工程引用或目标文件系统无原子无覆盖原语时，仅允许选②。 |
| **R6** | **方言命名对齐（零改 Core）、`.XML` 子目录与多主多副组池交接** | 不改 `core/src/roughcut/domain/asr.py:16`（`stem.endswith("__方言")`）及其 4 组测试，仅将 `material-notes.html` 生成的方言后缀置为 stem 末尾 `__方言`，同时 `roughcut-basics` 也支持从 `material_index.json` 的 `dialect: true` 显式写入 `asr:cloud`；保留备注台 `nearbySidecar()` 对同级 `XML/` 子目录的原生读取支持；改名仅改视频文件、不动 `XML/` 伴随文件；`many_to_many_sync_groups` 在改名与回滚后同步真实路径并交由 `create-roughcut` 在该组池内请用户显式确认精确 `source_pairs`；整理完成与 `roughcut-basics` 导入完成时显式提醒用户**进入粗剪后请勿再手动改名或移动硬盘原素材**。 |
| **R7** | **新版初稿互动审阅页（方案 A）+ 解除老页面硬门感** | 以 `script-roughcut` 互动审阅页作为大纲→初稿多轮审稿默认人机审阅面；经用户明确确认当前精确候选版本（并通过 R4 绑定核验）后，Agent 可直接调用 `workflow_action(approve_draft)`，**不再强制启动老版 `roughcut review` 页面**，也不受老页面任何阻塞或报错影响。老版 `review-ui` 与 `roughcut review` 保留不动，退居按需兜底。 |
| **R8** | **脱离 Agent 前台的本机/局域网后台审阅服务（不可变快照 + 服务端修订号合并 + 授权链接交付与脱敏隔离）** | 升级 `serve_review.py` 支持独立后台托管（`start / status / stop / serve`）。每版按 `package_id` 写入**不可变 HTML 快照**与独立状态文件（彻底隔离同名路径覆写并支持无损回滚至旧版 HTML 与旧版状态）；启动采用「先验新包与落盘不可变快照 → 记录旧会话快照 → 子进程 `--ready-json` 回传实际端口 → `/api/health` 核验 → 失败自动清理并恢复旧会话」协议；默认监听 `127.0.0.1`（本机支持 `--open`）；自然语言提出局域网打开时启用 `--lan` 双栈 `[::]`，配随机 `access_token`（`start` 单次 JSON stdout 返回 `authorized_mdns_url`/`authorized_lan_url` 供 Agent 直接交付用户首次点击打开；默认 `status`、`/api/health` 与全部日志严格脱敏不泄令牌；按 session 隔离 Cookie 名支持同主机多会话共存、首页 `?token=` 换 `HttpOnly; SameSite=Strict` Cookie、热切继承同一令牌/模式/端口）；服务端基于单调 `state_revision` 与 `base_rev` 执行无时钟依赖结构化合并，客户端以 `state_revision` 优先判序（同修订号再按请求序号）且独立处理写入确认与冲突，彻底消除双端时钟偏差、保存覆盖与较新 POST 被误丢弃问题。 |
| **R9** | **跨宿主打包、验证脚本与测试闭环** | 扩展 `scripts/validate_agent_skills.py` 支持 8 个 canonical Skills，统一通过 `SKILL_RESOURCE_DIRECTORIES = ("scripts", "assets", "references")` 交付并核对全部资源（与 `references/tool-contract.md` 字节校验一致）；同步 `host-integrations/workbuddy/README.md` 及 `core/tests/packaging/` 既有测试，实际端到端生成并复查 Codex 与 WorkBuddy 两种宿主包，并新增全面专项单测。 |
| **R10** | **开源仓隐私、模型代号与宿主专名彻底脱敏** | 开源仓新增的所有 Skill 文档、参考手册、HTML/JS/CSS、脚本与待公开提交历史均须零个人隐私与零特定模型/宿主绑定：① **全目录个人隐私与模型名扫描**：清除个人路径、外置盘卷标、私人案例名以及未公开内部模型代号和具体厂商模型名（原型 `scene-perception.md` 全部改写为纯能力描述）；② **宿主专名扫描（精确豁免同步合同）**：清除自写文件（`SKILL.md`、自写 `references/*.md`、`material-notes.html`、脚本等）中的宿主/工具专名，唯独与 `docs/agent-tool-contract.md` 逐字节同步的 `references/tool-contract.md` 保留既有合同术语例外（由 `validate_contract_references()` 逐字节校验约束，避免与 `docs/agent-tool-contract.md:682` 的既有术语冲突）；③ **提交历史洁净**：本分支未推送前的本地草稿提交合并为干净单提交，并在公开推送前复核 `git log -p main..HEAD` 确认零个人路径或隐私残留。 |

### 2. 本轮明确不做（Out of Scope）

- **UI 视觉风格统一（灰白极简风）**：本轮暂缓，留待下一轮单独开展；本轮保持 `material-notes.html` 与 `script-roughcut` 互动审阅页现有样式，并保持 `review_template.html` / `review_theme.css` / `review_app.js` 三层解耦。
- **Python Core 代码与契约变更**：不改动 `core/src/roughcut/` 下任何运行时代码、不改动 `docs/agent-tool-contract.md`、不升级 `TOOL_SCHEMA_VERSION`（保持 `33`）、不改动 `docs/architecture/finite-workflow-contract.md`。
- **老版 `review-ui/` 前端代码与构建产物**：不修改、不删除。
- **本机已安装运行时更新**：本轮不执行 `scripts/bootstrap.py` 更新 `~/.roughcut`（当前 `0.2.8`）或刷新宿主的全局 Skills 目录，待本轮实现验证合并后再统一升级。
- **个人偏好配置文件**：不引入任何新的用户级偏好 JSON。
- **历史冻结脚本**：不修改已冻结的旧试产打包脚本 `scripts/build_macos_arm64_code_only_trial.py`。

---

## 二、仓库现状核查与架构约束（已实证）

1. **Core 确认无老页面硬门，且普通改稿 child ref 来自 `receipt.mutation`**：
   - `core/src/roughcut/application/workflows.py:2235-2251,3186-3222`：`approve_draft` 只核对 `stage == "draft_review"`、大纲批准、`content_draft_ref` 与 `draft_anchor_ref` 的祖先关系、以及 `not candidate.confirmed_by_user`。
   - `core/tests/application/test_workflows.py:3341-3362` 明确断言：普通改稿 `submit_draft` 创建新 child 后，`workflow_status` 中的 `draft_anchor_ref` 仍保持原稿锚点不变，新候选精确引用来自 `submit_draft` 的 `receipt.mutation`。因此 V2/V3 审阅页绑定和批准校验必须以 `receipt.mutation` 中的 `content_draft_ref` 为权威来源，绝不能拿它和 `draft_anchor_ref` 判相等。
2. **Core 方言识别、时间码与外部链接素材规则**：
   - `core/src/roughcut/domain/asr.py:13-16` 固定 `Path(filename).stem.endswith("__方言")`。
   - `core/src/roughcut/adapters/source_timecode.py:1,25-58` 按媒体容器内部结构读取时间码，不依赖文件名或 `.XML`。
   - `core/src/roughcut/application/sources.py:64-82` 在 `linked` 模式下直接将外置硬盘绝对路径写入独立 Project 目录的 `project.json`。因此所有会移动硬盘媒体的操作（首次改名、续跑改名、回滚改名）都必须执行外部项目引用扫描与用户确认保护。
3. **Skill 校验器与打包测试硬约束**：
   - 严格三行 YAML frontmatter（`name:` + `description:`），禁止 `FORBIDDEN_MARKERS = (".codex-plugin", "${claude_", "claude code", "workbuddy")` 及特定宿主专名。
   - `scripts/validate_agent_skills.py:34,42-45`、`test_codex_integration.py:366`、`test_workbuddy_integration.py:69` 均运行正则 ``r"`([^`]+\.md)`"``：**`SKILL.md` 中绝不把运行时临时 `.md` 文件名（如 `review_package.md`）用反引号包裹**，仅对技能目录内真实存在的相对 `.md` 路径使用反引号。
   - 每个 canonical Skill 必须包含与 `docs/agent-tool-contract.md` 字节一致的 `references/tool-contract.md`。
   - 既有回归测试精确字符串断言（`test_w5_preflight_workflow.py`、`test_w4_e3_workflow_scenarios.py`、`test_w4_e6b_agent_workflow.py`、`test_agent_skill.py`）须全部保留通过。

---

## 三、详细设计与文件变更清单

### 模块 1：新增 `prepare-roughcut`（素材整理与备注台）

目录：`agent-skill/skills/prepare-roughcut/`

1. **`SKILL.md`**（严格三行 frontmatter，宿主中立）：
   - 定位为 `/roughcut` 总路由下的可选前置素材整理模块，不新增用户斜杠命令，不新增 Core 确认门。
   - **入口 A（看片备注）**：指引用户在本机默认浏览器打开单文件离线 `assets/material-notes.html`（仅执行机本机使用，不提供远程看片流），完成后导出 `local-material-notes` JSON。
   - **入口 B（消费备注 JSON）**：
     1. 调用 `scripts/material_notes_bridge.py inspect --notes <json> [--known-projects-root <dir> ...]` 做只读核验（校验 schema v1/v2、路径 containment 防逃逸、磁盘存在与大小匹配、`XML/` 子目录伴随文件、疑似 Roughcut 项目目录检查、以及扫描已知 Roughcut 工作区 `*/project.json` 中的 `linked` `absolute_path` 引用核对）。
     2. 若存在 `needs_agent_content_summary = true` 的条目，提炼 4–8 字精简内容短名并列「旧名 → 建议新名」对照表。
     3. **改名前置条件与明确二选一**：
        - 若 `inspect` 命中了任何已知 Roughcut 项目的 `linked` 引用，或用户无法确认该批素材尚未被现有 Roughcut / 达芬奇 / FCP 工程引用，或目标文件系统不支持原子无覆盖改名原语，则**禁止重命名硬盘原文件**，仅提供选项 2（生成 `material_index.json`）；
        - 当且仅当未发现外部项目引用、且用户明确确认“这批素材尚未导入现有 Roughcut 或剪辑工程”并显式选择改名时，才允许执行选项 1：
          - **选项 1（事务化可逆重命名原视频文件 + 生成索引）**：先运行 `apply-rename --dry-run` 展示精确对照表，确认后带 `--confirm-no-external-refs` 执行 `apply-rename`，仅改视频文件（保留原相机编号前缀、方言置末尾 `__方言`、不动 `XML/` 伴随文件、保留 `reject` 与未填短名的 `archive` 原名、绝不删文件），在 `<root>/素材整理结果/` 生成 `rename_journal.json`、`rename_map.json` 与路径已同步更新的 `material_index.json`。
          - **选项 2（不改硬盘原文件，仅生成索引）**：运行 `build-index`，零文件改名，原子写出 `material_index.json`。
        - 任何涉及再次移动媒体的中断续跑（`recover-rename --mode complete`）或回滚（`rollback-rename`）同样必须重新执行外部项目引用扫描并取得用户再次确认（`--confirm-no-external-refs`）；仅对账重建索引（`recover-rename --mode reconcile-index`）不移动文件。
     4. **多主多副组池说明**：若存在 `many_to_many_sync_groups`，如实列出组池（采用当前真实磁盘路径），明确它们在导入 Roughcut 后于 `create-roughcut` 多机位分组确认环节由用户指定确切 `source_pairs`，Agent 绝不猜测配对。
     5. **整理后锁定提醒**：交付结果时必须醒目提醒用户：
        > **提醒：素材整理完成后，进入 Roughcut 粗剪起请勿再手动重命名或移动硬盘中的原素材文件，以免导致后续粗剪工程、对轨或 NLE 导出断链。**
     6. 本轮整理即停，不自动转录、不上传云端、不自动创建 Roughcut 项目。

2. **`assets/material-notes.html`**（由本地离线素材备注台原型迁入并通用化改造）：
   - 保持现有灰白极简视觉风格不变。
   - **3 处精准改造**：
     1. 删除私人硬编码路径映射 `KNOWN`、个人盘符示例 placeholder 与默认初始化，改为中性空值与通用占位示例；
     2. 修正 `buildPredictedName(a)`：方言标记统一置于 stem 末尾 `__方言`（如 `<camera_stem> <内容短名>[seq][-景别][-收声][-主轨|副轨]__方言.<ext>`），原生命中 Core `domain/asr.py:16`；
     3. 更新页面内 `AGENT_PROMPT`、`handoff` 说明与使用说明：明确无外部引用确认后二选一改名、支持同级 `XML/` 子目录且改名不动 XML、移除全部宿主专名（如将特定精剪宿主名改为中性的「NLE / 精剪 Agent」）、补充整理后勿再手动改名提醒。

3. **`scripts/material_notes_bridge.py`**（纯 Python 3.11 标准库，零第三方依赖）：
   - **文件身份指纹**：`_file_identity(path)` = `{size_bytes, sha256_edge}`（头 64 KiB + 尾 64 KiB + 总字节长度做 SHA-256）。
   - **严格内核级原子无覆盖改名原语 `_rename_no_clobber(src, dst)`（零 `lexists + rename` 竞态回退）**：
     - 严禁使用 `os.replace`，也严禁在无原子原语时退回 `lexists(dst) + os.rename`；
     - macOS：优先调用 `libc.renamex_np(src, dst, RENAME_EXCL)`（`RENAME_EXCL = 0x00000004`，内核原子无覆盖，兼容 APFS / HFS+ / exFAT）；
     - Linux：优先调用 `renameat2(AT_FDCWD, src, AT_FDCWD, dst, RENAME_NOREPLACE)`（`RENAME_NOREPLACE = 1`），若内核/文件系统不支持再尝试同卷 `os.link(src, dst)` + `os.unlink(src)`；
     - Windows：调用 `os.rename(src, dst)`（原生遇已存在目标抛 `FileExistsError`）；
     - 若上述内核无覆盖原语均不可用（如非 macOS/非 Linux POSIX 无硬链文件系统），立即抛出稳定错误 `no_atomic_noclobber_primitive` 并**保持原文件名不动**（fail-closed），提示改用 `build-index`。
   - **统一外部引用保护 `_scan_external_project_references(target_paths, known_projects_roots)`**：
     - 只读扫描所有传入的 `--known-projects-root` 以及默认 Roughcut 工作区目录（如 `~/Movies/Roughcut Projects`、`~/Videos/Roughcut Projects`、`~/.roughcut/projects`，存在则扫）下的 `*/project.json`；
     - 比对全部 `linked` Source 的 `locator.absolute_path`（规范化后比较）是否命中任意待移动源路径或目标路径；
     - **所有移动媒体的子命令**（`apply-rename` 非 dry-run、`recover-rename --mode complete`、`rollback-rename` 非 dry-run）均强制执行此扫描 **且** 强制要求 `--confirm-no-external-refs`；命中任意引用立即 fail-closed 拒绝移动。
   - **五个确定性子命令**（全部输出结构化 JSON）：
     - **`inspect`** `--notes <json> [--root <override>] [--known-projects-root <dir> ...]`：只读校验 schema、路径 containment、文件存在与大小、`XML/` 伴随文件、根目录项目标记及外部引用扫描，汇总主收声/方言/副机位/显式配对/多主多副组池/待提炼项。
     - **`build-index`** `--notes <json> [--out-dir <dir>] [--summary-map <json>]`：零文件改名，原子写出 `material_index.json`。
     - **`apply-rename`** `--notes <json> [--out-dir <dir>] [--summary-map <json>] [--known-projects-root <dir> ...] [--dry-run] [--confirm-no-external-refs]`：
       - 完整预检（含 `str.casefold()` 大小写碰撞校验、同父目录约束、非符号链接、不碰 `XML/`、保留 `reject` 与未填短名 `archive`、验证方言条目 stem 严格以 `__方言` 结尾）；
       - Write-Ahead `rename_journal.json`（先写全部 `planned` + `identity` 再逐条执行 `_rename_no_clobber` 并实时落盘状态）；全部完成后原子发布 `rename_map.json` 与路径已同步更新（含 `assets`、`sync_groups`、`explicit_source_pairs`、`many_to_many_sync_groups`）的 `material_index.json`。
     - **`recover-rename`** `--journal <rename_journal.json> --notes <json> [--out-dir <dir>] [--mode complete|reconcile-index] [--known-projects-root <dir> ...] [--confirm-no-external-refs]`：
       - 逐条核查磁盘实况并精确处理 4 种物理状态：
         1. `only old_path exists`（身份匹配）→ 尚未改名；
         2. `only new_path exists`（身份匹配）→ 已改名但在写 journal 前中断，修正为 `"renamed"`；
         3. **`both old_path and new_path exist` 且 `os.path.samefile(old, new)` 且身份匹配**（`os.link` 成功与 `os.unlink` 开始之间中断的双路径状态）：`--mode complete` 安全 `os.unlink(old_path)` 完成迁移并记为 `"renamed"`；`--mode reconcile-index` 不擅自删文件，fail-closed 报告存在未收口双链条目并提示显式执行 `--mode complete` 或 `rollback-rename`；
         4. 其他异常（身份不匹配或存在两个不同内容文件）→ fail-closed 报错停止。
       - `--mode complete`（须通过外部引用扫描与 `--confirm-no-external-refs`）续跑剩余项后原子发布最终 `rename_map.json` 与 `material_index.json`；`--mode reconcile-index` 不移动任何媒体，按磁盘现实路径重建一致的 `rename_map.json` 与 `material_index.json`。
     - **`rollback-rename`** `--journal <rename_journal.json> | --rename-map <rename_map.json> [--notes <json>] [--out-dir <dir>] [--known-projects-root <dir> ...] [--dry-run] [--confirm-no-external-refs]`：
       - 非 `--dry-run` 时强制执行外部项目引用扫描（核查待移回的当前路径未被 Roughcut 工程链接）并要求 `--confirm-no-external-refs`；
       - 逆序遍历已更名（或双链中断）条目：若双路径同文件（`samefile` + 身份匹配）则安全 `os.unlink(new_path)`；若仅 `new_path` 存在则先校验 `_file_identity` 匹配再以 `_rename_no_clobber(new_path, old_path)` 还原；任何身份不匹配或原路径被占均 fail-closed 不覆盖；
       - **回滚完成后重新发布索引**：原子更新 `rename_journal.json` / `rename_map.json`（标记已回滚条目）并**重新发布反映当前真实磁盘路径的 `material_index.json`**（所有已回滚项在 `assets`、`sync_groups`、`explicit_source_pairs`、`many_to_many_sync_groups` 中均恢复为原路径）。

4. **`references/tool-contract.md`**：与 `docs/agent-tool-contract.md` 字节一致。

---

### 模块 2：新增 `script-roughcut`（大纲到成稿编导质控、画面感知、独立终审与互动审阅页）

目录：`agent-skill/skills/script-roughcut/`

1. **`SKILL.md`**（基于离线编导质控原型适配入库）：
   - 严格 3 行 frontmatter（移除 `metadata:`）；零宿主专名、零模型型号/内部代号；所有运行时临时文件不使用反引号 `.md` 写法；显式引用 `references/tool-contract.md` 及 4 份编导参考文档。
   - **软护栏、零历史审阅包与如实三态交付回执**：
     - 不新增 Core stage / 硬门；五段闭环为默认路径，保留项目外临时区生成自包含静态审阅包（`review_package.md`，正文不反引号）供零历史只读独立终审、最多 2 轮收敛的核心机制；单会话无子代理宿主可输出静态审阅包供用户另开干净会话审阅，或降级提示跳过；
     - 每次向用户交付初稿或改稿时，摘要顶部必须固定输出三态之一（严禁伪造 `已通过`）：
       - `独立评审：已通过（模型 / 第 N 轮，修复 X 处 P0）`
       - `独立评审：已执行·待导演拍板（模型 / 已完成 2 轮，剩余 M 处待决或未通过项：<逐条列出选项与风险，待导演决定继续改稿或确认>）`
       - `独立评审：已跳过（原因：用户明确要求跳过 / 单处零星微调 / 当前宿主不支持独立子代理）`
   - **精确候选绑定与聊天批准核验（严格对齐 Core `submit_draft` 与 `approve_draft` 契约）**：
     - 每次 `workflow_action(submit_draft)` 后，从该次提交的 **`receipt.mutation`**（见 `core/src/roughcut/domain/workflow.py:1731` `MutationRef`）精确提取 `approve_draft` 唯一接受的三元组字段构建 `content_draft_ref`：**`{artifact_id, schema_version, content_hash}`**（严禁附加未定义字段如 `project_relative_path`，`_artifact_ref` 闭合校验会拒收）；
     - 调用 `content_draft_read(candidate_id)` 读回权威 `blocks`、`duration_acceptance`、`status`、`confirmed_by_user`（该方法仅校候选自身与直系 `parent_draft_id`），并调用 `workflow_status` 读回当前 `run_id` 与 `presented_subjects.draft_anchor_ref`；
     - 用上述精确字段构建 `review_data.json`（含 `draft_id`、`draft_schema_version`、`draft_content_hash`、`run_id`、`version_label` 及可选 `draft_anchor_id`）并调用 `render_review_page.py --require-roughcut-binding`，在页头醒目呈现 `version_label` 与短 `draft_id`（例如 `V2 · draft_7223f4`），同时将该精确三元组 `content_draft_ref` 与 `draft_anchor_id` 记入审阅服务会话元数据与对话交付摘要；
     - **聊天批准前四项核验**（用户说“确认初稿 / 定版”时）：
       1. 调用 `workflow_status` 确认当前仍是同一 `run_id`、处于 `draft_review`、`outline` 批准为 `current`，且存在 `draft_anchor_ref`；同时调用 `content_draft_read(candidate_id)` 确认候选 `status == "current"` 且 `confirmed_by_user == False`（多代改稿如 V3→V2→V1 若需预检祖先，可沿 `parent_draft_id` 向上 `content_draft_read` 校验至 `draft_anchor_ref.artifact_id`；而权威的**完整祖先链与逐代哈希校验**由 Core `workflow_action(approve_draft)` 内的 `_draft_ancestry` 严格执行）；
       2. 核对目标候选的 `artifact_id`、`schema_version`、`content_hash` 三元组与最近交付审阅页绑定的 `receipt.mutation` `content_draft_ref` 完全一致；
       3. 读取该版本对应的实时存档状态文件，确认无未处理的最新保存批注或非空未保存草稿；
       4. **防旧标签页误批**：核实用户明确确认了当前页头可见的 `version_label` / 短 `draft_id`（例如“确认 V2 定版”）；若用户只说了模糊的“确认/定版”且此前发生过同端口热切换，必须先向用户复述当前最新版的 `version_label`、短 `draft_id`、精确时长与最新改动摘要，待用户明确确认该可见版本后，再传入精确三元组 `{"artifact_id": ..., "schema_version": ..., "content_hash": ...}` 调用 `workflow_action(approve_draft)`。
   - **零模型配置文件**：默认当前执行 Agent 组稿，独立评审按宿主能力拉起零历史只读子代理，用户口头指定分工时优先服从。

2. **`references/`**：
   - 迁入并修订 `editorial-principles.md`、`scene-perception.md`、`review-checklist.md`、`roughcut-bridge.md`：
     - `review-checklist.md`：完整保留零历史只读静态审阅包（`review_package.md`）、三维度六类 P0 猎杀与最多 2 轮收敛机制；彻底删除宿主与特定工具专名，并明确单会话无子代理宿主的静态审阅包交付/诚实降级路径；
     - `scene-perception.md`：完整保留 L1/L2/L3 三级降级与只读安全边界；彻底删除未公开内部模型代号及具体厂商模型列表，全部改写为中性的多模态能力描述（原生音视频直读模型 / 静态图像视觉模型 / 纯文本保守兜底）；
     - `roughcut-bridge.md`：同步三态软护栏契约（消除“必须 PASS 才可提交”硬门表述）、`continuous_ranges` 保留、Core `receipt.mutation` 三元组绑定、不可变快照与局域网令牌访问模型；
   - 新增与 `docs/agent-tool-contract.md` 字节一致的 `tool-contract.md`。

3. **`scripts/prep_scene_media.py`**（统一独占目录隔离，消除预检竞态）：
   - 校验 `--out-dir` 及其已存在祖先链路均不含逃逸符号链接，拒绝落在 Roughcut 项目目录或任何源素材目录内；
   - **统一且唯一策略**：每次调用均在 `--out-dir` 下以原子 `os.mkdir` 创建新的独占运行子目录 `run_<YYYYMMDD_HHMMSS>_<rand8>`（绝不复用或覆盖已有目录，不提供仅 `lexists` 预检的弱替代路径）；
   - FFmpeg 命令使用 `-n` 禁止覆盖，Python 写出 `manifest.json` / `index.md` 使用独占创建模式 `"x"`；并校验所有产物路径解析后仍严格位于该独占子目录内。

4. **`scripts/render_review_page.py`**：
   - 保持本轮既有 `assets/review_theme.css` 视觉样式不动（三层解耦留待下轮换肤）；
   - 新增 `--require-roughcut-binding` 校验开关：强制顶层存在非空 `draft_id`、正整数 `draft_schema_version`、合法 sha256 `draft_content_hash`、`run_id`、`version_label`（可选 `draft_anchor_id`），且所有 `type == "同期声"`（以及映射 Core block 的 `解说`）条目具备非空 `draftBlockId`；页头副标题醒目展示 `version_label · 短 draft_id`；标准输出摘要 JSON 返回完整三元组 `content_draft_ref` 与全部绑定字段。

5. **`scripts/serve_review.py`**（不可变快照 + 服务端修订号合并 + 令牌脱敏与多会话 Cookie 隔离 + 完整失败回滚协议）：
   - **向后兼容**：直接传 `--html <path>` 不带子命令时等价于前台 `serve`。
   - **不可变版本 HTML 快照、离线下载保真与独立版本存档（解决同名路径覆写与回滚保真）**：
     - `start` 预检通过后，先读取输入 HTML 字节并校验 `package_id`，将字节原子写入 `<registry_dir>/snapshots/<session>/<safe_pkg_slug>_<sha12>.html`（若已存在则校验字节一致或使用新唯一哈希，绝不覆盖其他版本的不可变快照），同时记录来自调用方原文件名的友好 `download_name`；
     - 后台子进程**只从该不可变快照路径提供 `/` 与 `/download/html`**（保留终稿一键下载离线 HTML 供 NLE 精剪对照的能力，且 `Content-Disposition` 沿用友好 `download_name`），绝不重新读取调用方后续可能覆写的易变 `--html` 路径！
     - 默认 `--state` 按 `package_id` 独立隔离：`<html_dir>/.review_states/<safe_pkg_slug>_state.json` 与 `<html_dir>/.review_backups/<safe_pkg_slug>/`；校验 `state_path`、`backup_dir`、`registry_dir` 均不落在 Roughcut 项目目录内。
   - **基于服务端单调修订号的无时钟依赖并发合并（解决双端时钟偏差）**：
     - `state.json`（`format: "roughcut-annotated-review-live-state-v2"`）维护服务端单调递增 `state_revision: int`（初始 `0`）、`comments[]`（每项含服务端赋值的 `rev: int`）、`deletedIds[]`、`drafts: {entryId: {text, status, quote, rev}}`、`draftClearedRev: {entryId: int}`；
     - **绝不使用客户端 `Date.now()` 裁决跨设备先后顺序！**
     - `POST /api/state` 接收精确客户端变更意图：`{package_id, base_revision, client_ops: {upsertComments, deleteCommentIds, upsertDrafts, clearDrafts}}`（其中每条 `upsertDraft` / `clearDraft` / `upsertComment` 携带客户端编辑前已同步的 `baseRev`，同时向下兼容离线导入的首次全量导入）；
     - 服务端在 `_lock` 内分配 `next_rev = prev.state_revision + 1`：
       1. `deleteCommentIds` 并入 `deletedIds`（删除墓碑恒胜）；
       2. `upsertComments`：未在 `deletedIds` 中的新批注直接写入（`rev = next_rev`）；对已有批注 `id`，仅当 `op.baseRev >= existing.rev` 才更新并赋 `rev = next_rev`，否则保留服务端较新版本并在响应 `conflicts` 中报告；
       3. `upsertDrafts` 与 `clearDrafts`（逐 `entryId` 裁决）：令 `server_entry_rev = max(prev.drafts[k].rev if k in prev.drafts else 0, prev.draftClearedRev.get(k, 0))`；仅当 `op.baseRev >= server_entry_rev` 时才接受编辑或清空（写入 `drafts[k].rev = next_rev` 或 `draftClearedRev[k] = next_rev` 并移除 `drafts[k]`）；若 `op.baseRev < server_entry_rev`，**严格拒绝陈旧写入/复活**，保留服务端权威值并在 `conflicts` 中返回 `{kind: "draft", entryId: k, server_rev: server_entry_rev}`；
       4. 若有实质变化则先轮转备份 `prev` 再递增 `state_revision` 原子落盘，并返回 `{"ok": true, "state_revision": ..., "conflicts": [...], "state": merged_state}`。
   - **局域网访问控制、首次授权链接交付、日志脱敏与同主机多会话 Cookie 隔离**：
     - `--lan` 模式生成 32 字节 URL-safe `access_token`（通过 `0o600` 临时文件或 stdin 传入子进程，绝不放进命令行 argv）；会话注册表文件以 `0o600` 权限落盘，同 session 热切升级继承同一 `access_token`；
     - **首次授权链接交付与常规脱敏边界**：
       - `serve_review.py start --lan` 在启动成功后的单次结构化 JSON stdout 中明确返回无令牌展示地址（`lan_url`、`mdns_url`）以及首次访问专用授权地址（`authorized_mdns_url`、`authorized_lan_url`，形如 `http://<host>.local:<port>/?token=<access_token>` 与 `http://<lan_ip>:<port>/?token=<access_token>`）；Agent 启动 `--lan` 后**必须把 `authorized_mdns_url`（主用）与 `authorized_lan_url`（IP 备用）直接交付给控制 Mac 上的用户点击打开**；
       - 若同一会话运行中用户要求重发链接，仅允许 Agent 显式调用 `serve_review.py status --session <name> --show-authorized-urls` 取回授权地址；**默认 `status` 输出、`/api/health` 响应及一切日志文件绝不输出明文令牌**；
     - **日志严格脱敏**：重写 `log_message()`（及一切请求/错误日志输出）将路径中的 `([?&]token=)[^&\s]+` 替换为 `\1REDACTED`，确保令牌永不进入 stdout、stderr 或 daemon 日志文件；
     - **按 session 隔离 Cookie 名**：Cookie 名固定为 `roughcut_review_session_<session_key>`（独立前台 `serve` 无 `--session` 时按 `package_id` 派生 12 位 hex 后缀），避免同主机不同端口并行打开两个审阅会话时互相覆写 Cookie 导致 `403`；
     - 仅首页入口（`/`、`/index.html`、`/review`）接收 `?token=<access_token>`（`hmac.compare_digest` 校验）并下发 `Set-Cookie: roughcut_review_session_<session_key>=<token>; HttpOnly; SameSite=Strict; Path=/`；`/download/html`、`GET /api/state`、`POST /api/state` 仅认该专属 Cookie 或 `X-Review-Token` Header；`POST /api/state` 额外强制同源与私网/loopback/mDNS Host 校验；
     - `GET /api/health` 对非 loopback 未鉴权请求仅返回 `{ok, mode, package_id, port}`，对 loopback 或持有效 `X-Review-Token` / 专属 Cookie 的请求返回完整脱敏字段（`server_id`、`pid`、`state_path`、`lan_url`、`mdns_url`、`draft_id`、`draft_schema_version`、`draft_content_hash`，不含 `access_token`）。
   - **完整原子后台启动、端口回传与保真回滚协议**：
     - `start` 先验新 HTML 与新 state 合法性并落盘**不可变快照**（失败则绝不停旧服务）→ 通过本机 `/api/health` 校验旧会话 `pid + server_id` 并记录旧恢复快照 `old_spec`（指向**旧版不可变快照路径**、旧 state、旧 mode、旧 port、旧 access_token）→ 停旧实例并等端口释放（上限 3 秒）→ 用 `--ready-json <ready_file>` 拉起新 detached 子进程（优先继承/尝试 `8765`，冲突回退 `0`）→ 父进程轮询 `ready_file`（上限 5 秒）并监控 `proc.poll()` → 向 `http://127.0.0.1:<actual_port>/api/health` 核验 `200 + server_id + package_id + mode`；
     - 若新子进程启动/核验失败：立即清理新子进程与临时文件，若存在 `old_spec` 则基于**旧版不可变快照**重新拉起旧服务并复核旧版 `/api/health`（确保恢复后的页面字节与实时状态均为完整旧版），在错误 JSON 中返回 `rolled_back_to_previous: true|false`；
     - `local` 模式且传 `--open` 时用系统默认浏览器打开 `local_url`；`lan` 模式绝不调用执行机 `open`（由 Agent 按上述交付渠道将 `authorized_mdns_url` / `authorized_lan_url` 发给控制 Mac 上的用户）。
     - `status` / `stop` 均按本机 `/api/health` 核验 `server_id + pid` 后操作，杜绝误杀复用 PID。

6. **`assets/review_app.js`**（配套适配修订号合并、修订号优先乱序防护与写入确认解耦）：
   - 首页初始化检测 URL 含 `?token=` 时立即执行 `history.replaceState(null, '', location.pathname + location.hash)`；
   - **以服务端 `state_revision` 为主导的乱序快照规则（避免较晚返回的更高修订号 POST 被误丢弃）**：
     - 维护 `lastSyncedRevision`（初值 `-1`）与 `lastAppliedSeqAtRevision`（当前 `lastSyncedRevision` 下已采纳的最大请求序号）；
     - 收到任意 `GET /api/state` 或 `POST /api/state` 响应的状态快照时：
       1. 若 `resp.state_revision > lastSyncedRevision`：**无条件采纳**该更新快照，并置 `lastSyncedRevision = resp.state_revision`、`lastAppliedSeqAtRevision = reqSeq`（即使 `reqSeq` 小于此前已返回但修订号更低的 `GET` 响应）；
       2. 若 `resp.state_revision < lastSyncedRevision`：**丢弃**该陈旧快照，绝不回退客户端状态；
       3. 若 `resp.state_revision == lastSyncedRevision`：仅当 `reqSeq >= lastAppliedSeqAtRevision` 时采纳并更新 `lastAppliedSeqAtRevision = reqSeq`；
     - **写入确认与冲突处理独立于快照排序**：`POST /api/state` 采用单在途队列（保存期间的新变更合并进待发队列，按顺序逐批提交并附带批次 ID），其写入回执（清除已确认的 pending ops）与 `resp.conflicts` 提示始终独立处理，不因穿插返回的 `GET` 而漏报冲突或丢弃确认；
   - 上传 `POST /api/state` 发送增量 `client_ops` + `base_revision`，收到服务端权威 `state` 后安全对齐（不打断当前 IME 组合输入）；若 `conflicts` 命中当前正在编辑的草稿，展示非破坏性冲突提示栏（可选保留本端输入并基于新修订号重提，或采纳服务端最新版）；
   - `window` `focus` / `visibilitychange` 切回前台时拉取 `/api/state` 同步另一端更新；
   - 收到 `409 Conflict` 明确提示「检测到新版本已发布，请按 ⌘R / F5 刷新页面载入最新版（当前未保存输入已本机暂存）」；收到 `403` 提示令牌失效请从最新授权链接重新打开。

---

### 模块 3：既有 Roughcut Skills 的精准衔接修改（严守全部回归断言）

1. **`agent-skill/skills/roughcut/SKILL.md`**：
   - Frontmatter `description` 增加口语词：“整理素材”、“素材备注台”、“做初稿并评审”、“审阅初稿”；
   - 路由清单新增第 0 条（`prepare-roughcut`）与第 2b 条（`script-roughcut`），严禁引入任何内部工具名。

2. **`agent-skill/skills/roughcut-basics/SKILL.md`**：
   - 保留全部既有测试必需短语；
   - 新增无强制消费 `prepare-roughcut` 产出 `material_index.json`（未用备注台时照旧直接给目录，零额外负担）：将主收声、`dialect: true` → `asr:cloud`、副机位与 `explicit_source_pairs`、`many_to_many_sync_groups`、显示名与标注映射（`content_label / shot_size / user_note` → Source `display_name / tags / note`）汇总进现有那一次素材确认摘要，并将 `broll / archive / reject` 自动隔离在 ASR 之外、同时保留其 `user_note` 供下游 `script-roughcut` 画面提示卡与 NLE 精剪参考；
   - 澄清前置改名与入库后禁改名边界，并在导入完成摘要中明确提醒后续勿再手动改名或移动原素材；
   - 澄清仅 `script-roughcut` 允许通过 `prep_scene_media.py` 在项目外独占临时子目录只读抽帧/切片。

3. **`agent-skill/skills/create-roughcut/SKILL.md`**：
   - 在 `approve_outline` 后、`submit_draft` 前挂接 `script-roughcut` 软护栏与三态独立评审回执要求；
   - 补全 `many_to_many_sync_groups` 在多机位分组确认环节的精确交接（按当前真实路径映射已导入 `source_id`，由用户显式指定 `source_pairs`，严禁猜测配对）；
   - 更新第 8 步为方案 A 语义（保留全部 `test_w4_e3_workflow_scenarios.py` 断言）：默认通过 `script-roughcut` 互动审阅页交付审阅（绑定 `submit_draft` `receipt.mutation` 返回的精确 child `content_draft_ref`）；经用户明确确认该可见版本并通过四项核验后直接进入第 9 步 `workflow_action(approve_draft)`，不强制打开原生 `roughcut review`；原生 `roughcut review` 保留为按需兜底。

4. **`agent-skill/skills/revise-roughcut/SKILL.md`**：
   - 在“Agent 的初稿局部改稿”部分挂接 `script-roughcut` 软护栏（核对 `package_id`/`draft_id` 与未保存草稿、邻域防断层改稿、零历史独立评审逐条核销、以新 `receipt.mutation` `content_draft_ref` 重新渲染并热切审阅会话、附三态评审回执）；零星单处微调可直接改稿并注明跳过评审原因。

---

### 模块 4：打包脚本、宿主集成文档与自动化测试

1. **`scripts/validate_agent_skills.py`**：
   - `CANONICAL_SKILL_NAMES` 扩充至 8 个；
   - `SKILL_RESOURCE_DIRECTORIES = ("scripts", "assets", "references")`，统一枚举并复制/校验三类目录下全部合法文件（含 `references/tool-contract.md`，排除 `__pycache__`、`.pyc`、`.pyo`），使 `--output --check` 预期清单与 `tool-contract.md` 完全一致；保留 `validate_contract_references()` 字节校验。

2. **`host-integrations/workbuddy/README.md`**：
   - 更新为 8 个 canonical Skills 及其完整名称列表。

3. **同步既有打包测试**：
   - 更新 `test_agent_skill.py`、`test_codex_integration.py`、`test_workbuddy_integration.py` 至 8 个 Skill，并端到端执行 Codex 与 WorkBuddy 两种宿主包生成与 `--check` 漂移校验。

4. **新增专项自动化测试**：
   - **`core/tests/packaging/test_prepare_roughcut_skill.py`**：
     - 开源脱敏与宿主中性静态守卫测试：对 `agent-skill/skills/prepare-roughcut/` **全部文件**断言零个人路径/卷标、零私人案例名、零内部或特定厂商模型名；对除逐字节同步的 `references/tool-contract.md` 外的**全部自写文件**断言零宿主专名（`references/tool-contract.md` 继续由 `validate_contract_references()` 逐字节约束）；
     - `material-notes.html` 静态检查（末尾 `__方言`、支持 `XML/` 子目录、`AGENT_PROMPT` 含无外部引用确认与防改名提醒）；
     - `material_notes_bridge.py` 单测：
       - `inspect`：路径 containment、大小匹配、`XML/` 伴随文件、外部已知 Roughcut 项目 `linked` 引用拦截；
       - `build-index`：零原文件修改产出 `material_index.json`（含 `many_to_many_sync_groups`）；
       - `apply-rename` / `recover-rename` / `rollback-rename`：
         - 未传 `--confirm-no-external-refs` 或命中外部项目引用时，三项移动命令均 fail-closed 拒绝；
         - 无原子无覆盖原语（mock `no_atomic_noclobber_primitive`）时 fail-closed 保留原名；
         - 验证末尾 `__方言` 命名被 Core `source_filename_declares_cloud` 判定 `True`、改名后 `explicit_source_pairs` 与 `many_to_many_sync_groups` 路径同步更新、`XML/` 原封不动、大小写碰撞与已存在同名目标拒绝覆盖；
         - 模拟硬链中断双路径（`samefile(old, new) == True`）与写 journal 前崩溃：`recover-rename --mode complete` 安全去重完成、`--mode reconcile-index` 显式报错不猜测、`rollback-rename` 安全去重还原并**重新发布反映真实磁盘路径的 `material_index.json`**。
   - **`core/tests/packaging/test_script_roughcut_skill.py`**：
     - 开源脱敏、模型代号与宿主中性静态守卫测试：对 `agent-skill/skills/script-roughcut/` **全部文件**断言零个人路径/案例名、零内部/厂商具体模型名；对除逐字节同步的 `references/tool-contract.md` 外的**全部自写文件**断言零宿主或特定工具专名（`references/tool-contract.md` 继续由 `validate_contract_references()` 逐字节约束），且验证保留零历史只读审阅包与 2 轮收敛契约；
     - `render_review_page.py` 单测与 **V2 改稿真实 Core 批准端到端测试**：
       - `--require-roughcut-binding` 强制校验 `draft_id`/`draft_schema_version`/`draft_content_hash`/`run_id`/`version_label`/`draftBlockId`（缺失或非法时 fail-closed），章节/小节秒数派生与转义安全；
       - 在临时 Roughcut 项目中走通完整 V1 锚点 → `submit_draft` 产 V2 改稿（保持 `draft_anchor_ref == V1`）→ 从 V2 `receipt.mutation` 仅提取三元组 `{artifact_id, schema_version, content_hash}` 经 `render_review_page.py --require-roughcut-binding` 绑定渲染 → 使用该三元组调用 `workflow_action(approve_draft)` 真实批准 V2 成功；
     - `serve_review.py` 与前端乱序逻辑单测（临时 `--registry-dir` + 随机空闲端口 + `try/finally` 清理）：
       - `start`（`--ready-json` 回传实际端口 + 不可变快照 + `/api/health` 核验）→ `status` → `stop`（`server_id + pid` 核验）；
       - **同路径覆盖与失败回滚保真测试**：V1 启动后，用损坏 V2 覆盖同一 `--html` 路径触发 `start` → 核实 V1 仍在运行且 `GET /` 与 `/api/state` 仍返回精确 V1 HTML 与 V1 状态；模拟 V2 停旧后新进程启动失败 → 核实自动恢复后 `GET /` 与 `/api/state` 均为精确 V1 HTML 与 V1 状态；
       - **跨设备时钟偏差与乱序并发测试**：模拟设备 A 与设备 B 存在时钟偏差，对**同一条目草稿**及不同批注交错执行新增、编辑、清空 → 验证服务端仅依据 `baseRev` 与单调 `state_revision` 裁决，陈旧编辑绝不复活已清空草稿；并专项验证客户端乱序规则：延迟到达的 `POST(seq=1, rev=1)` 晚于先返回的 `GET(seq=2, rev=0)` 时 **必须采纳 rev=1 且保留写入确认/冲突**，而晚到的 `GET(seq=1, rev=0)` 晚于 `POST(seq=2, rev=1)` 时 **必须丢弃 rev=0**；
       - **局域网 `--lan` 首次授权链接交付、访问控制、日志脱敏与同主机双会话 Cookie 隔离测试**：
         - `start --lan` stdout 返回 `authorized_mdns_url` / `authorized_lan_url`，而 daemon 日志、默认 `status` 与 `/api/health` 均零明文令牌（日志仅显示 `token=REDACTED`）；
         - 模拟全新无 Cookie 浏览器打开 `authorized_lan_url` → 获发专属 HttpOnly Cookie → 不再携带 `?token=` 即可成功 `POST /api/state` 保存并 `GET /` + `GET /api/state` 刷新回读；
         - 未持 token/Cookie 请求读/写全返 `403`、非 loopback 未鉴权 `/api/health` 不泄露 `server_id`/`state_path`、同主机不同端口并行启动两个 `--lan` 会话互不覆盖 Cookie 零 `403`、同会话 V1→V2 热切继承 `mode` + `port` + `access_token` 且旧 `package_id` POST 返回 `409`；
     - `prep_scene_media.py` 安全测试：验证每次必然创建独立独占子目录（无覆盖备选路径）、拒绝 Roughcut 项目目录/源素材目录/祖先符号链接逃逸。

---

## 四、计划验证命令

实施完成后按以下顺序执行完整自动化验证（使用项目兼容的 Python 3.11+ 环境），覆盖源仓校验、双宿主包生成复查及全部单元测试：

```sh
python3 scripts/validate_agent_skills.py --check
python3 scripts/build_host_package.py --check
python3 -m pytest core/tests/packaging/
python3 -m pytest core/tests/domain/test_asr.py core/tests/integration/test_project_import.py
```

---

## 五、已知残余限制

- **多标签未保存草稿的浏览器本地恢复（尽力而为）**：审阅页前端（`agent-skill/skills/script-roughcut/assets/review_app.js`）采用“每实例独立 `localStorage` 恢复桶 + 写后快照比对再清理”策略，以隔离常规多标签与复制标签页。但由于浏览器 Web Storage 原生不提供跨标签原子比较交换（CAS）原语，若同一台电脑同时打开同一稿件的多个标签页，其中一个未关闭标签页在后台挂起超过过期阈值后，又恰在新标签页清理过期桶的瞬时窗口内苏醒写入新未保存内容，仍属于理论上无法在纯 `localStorage` 层穷尽消除的尽力恢复残余边界（默认推荐通过 `serve_review.py` 单实例本地实时存档或单标签操作）。
