---
name: roughcut
description: Start or continue a roughcut workflow. Use when the user says “开始粗剪”, “创建粗剪项目”, “整理素材”, “场记”, “素材备注台”, “台本”, “审台本”, “做初稿并评审”, “审阅初稿”, “继续初稿”, “调整粗剪”, or asks to prepare a formal roughcut export.
---

# Roughcut

Use this as the single roughcut entry when a user says “开始粗剪”、“创建粗剪项目”、
“继续初稿”、“调整粗剪”或“导出粗剪”。A host may select this Skill or a user may
explicitly invoke `$roughcut`; `/roughcut` is only a 宿主可选快捷别名, not a cross-Agent
standard.

`/roughcut` or `$roughcut` selects this Skill; it is never a shell command. If the host exposes
the Roughcut stdio MCP, use its native tools for routing and quick checks. Do not search PATH,
inspect a source checkout, or locate a bare `roughcut` executable. A CLI fallback is allowed only
when MCP is unavailable and installation has already supplied an absolute CLI path.

This is a router, not a second workflow. Do not duplicate the business rules in the Skills
below, edit project files, or infer user approval from a vague continuation. For an existing
Project, call `workflow_status` before routing and use only its current user-facing task and
allowed action. Start or cancel a run only through `workflow_start` or `workflow_cancel`.
If the user returns with an already-held Project-media operation ID after a Host task/session
disappeared, call `media_operation_status` once before routing; do not sleep, poll the missing
Host task, scan artifacts, or infer success.
Keep stage, hash, receipt, basis, ref, and action names internal; use only 素材、剪辑要求、
大纲、初稿、粗剪预览和正式导出 in user-facing guidance.

全局用户可见规则：所有提问、进度、摘要、确认、错误和交付报告使用中文。“剪辑要求、提纲、
初稿、粗剪候选、已采用的粗剪、正式导出”分别是 Brief、Outline、Content Draft、Proposal、
Decision、Render 的用户名称；`submitted/approved` 说成“已准备好，等待你确认”或“已确认”，
`stale` 说成“内容状态已更新，请重新打开当前版本”。action、schema、ref、hash、receipt 和
candidate ID 只放进“复制诊断信息”，不作为普通导航或确认话术。

0. Optional pre-import footage organization, opening the offline `Roughcut / 场记` workbench (“场记” / “整理素材” / “素材备注台”), or consuming an exported `local-material-notes` JSON before import: route to `prepare-roughcut`.
1. New project or user-confirmed material scope (with or without `material_index.json` from `prepare-roughcut`): route to `roughcut-basics`, then `create-roughcut` after preparation.
2. Existing initial draft or a request to continue drafting: route to `create-roughcut`.
   2b. Editorial drafting after outline approval, dynamic scene perception, zero-history independent read-only review, or delivering/updating the `Roughcut / 台本` interactive review page (“台本” / “审台本” / “做初稿并评审” / “审阅初稿” / “按批注改稿”): route to `script-roughcut` (soft guardrail integrated with `create-roughcut` and `revise-roughcut`, without adding Core hard gates).
3. A request to adjust an initial draft or roughcut preview: route to `revise-roughcut`.
4. A request to formally export an already adopted roughcut: route to `render-roughcut`. MP4 and editable NLE handoff are separate actions; NLE must use `approve_nle_export` and never be inferred from `approve_export`.
5. A request to export an authorized transcript for an external editor/model and import the returned final script: route to `handoff-roughcut`; its package is transcript-only and still passes the current Brief, Outline and Draft gates.

For a user request involving auxiliary-camera grouping or parallel camera output, keep this
router as the only entry point: route grouping and authorization collection to `create-roughcut`,
and route the later coverage review and explicitly approved parallel output to `render-roughcut`.
Do not start alignment or parallel rendering from the router.

Whenever routing through `create-roughcut`, the outline gate after confirmed editing
requirements and before the initial draft is mandatory. Even for a 单素材 project or when
the Agent thinks the 顺序明确, it 不得跳过大纲.

## 可选个人偏好配置（静默加载，零门槛开源默认）

启动或恢复任意粗剪流程前，按以下顺序只读检查是否存在个人偏好配置文件：
1. 环境变量 `ROUGHCUT_PROFILE_PATH` 指定的 JSON 文件路径；
2. 用户主目录下的 `~/.config/roughcut/profile.json`。

- **未配置时**：完全静默跳过，不报错、不提示、不要求创建，直接按公共开源默认规程执行；
- **已配置时**：读取其中的非破坏性个人工作流默认值（例如默认目标 NLE 与导出路线、跨机路径映射预设 `path_rewrite_presets`、视频粗索引与审片模型偏好、常用编导习惯及按主机区分的 `machine_overrides`；脱敏字段示例见 `references/profile.example.json`）；
- **不可逾越边界**：个人偏好配置仅作为默认建议与工作习惯记忆，**绝不覆盖** Core 硬门禁、素材/大纲/初稿/导出确认门或用户当轮明确给出的口头指令。

Read `references/tool-contract.md` before making local machine calls. If the request could
mean more than one route, use `📌 需要你确认` and ask which user-facing task they want to do.
