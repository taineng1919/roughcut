# Roughcut 管线衔接契约

本文件定义 `script-roughcut` 如何与现有 Roughcut 技能（`roughcut`、`roughcut-basics`、`create-roughcut`、`revise-roughcut`、`render-roughcut`）安全协同，确保**不改动 Python Core 状态机、不新增 Core 硬门、不破坏既有门禁或媒体真值约束**。

---

## 一、管线位置与软护栏进入/退出契约

```text
prepare-roughcut (可选前置素材整理与 Roughcut / 场记)
  → roughcut-basics (导入/ASR)
    → create-roughcut (说话人映射 / Brief / Outline 提交与确认)
      ═══► [进入 script-roughcut（默认软护栏，非 Core 硬门）]：
           大纲交接体检 → 动态现场画面感知（L1/L2/L3） → 成稿编排/局部改稿
           → 零历史独立只读终审（最多 2 轮收敛，按宿主能力降级或经用户跳过）
      ◄═══ [交回 create-roughcut / revise-roughcut]：
           workflow_action(submit_draft) → 从 receipt.mutation 读取精确三元组
           → content_draft_read 真值回读 → Roughcut / 台本交付（附三态独立评审回执）
    → 导演明确确认当前精确可见版本并通过四项核验后，直接 workflow_action(approve_draft)
    → 粗剪生成、多机位对轨与采用 → render-roughcut 正式导出
```

### 1. 输入真值来源（只读）
- 所有同期声候选、精确时间码（`ticks`）、`segment_id` 与人物信息，**只能**来自 Roughcut 官方只读工具（`workflow_status`、`project_open`、`readable_transcript_read`、`agent_context` / `multi_source_context`、`content_draft_read`）。
- 禁止直接修改或绕过工具解析项目内部 `transcripts/*.json` 或 `project.json`；为 Step 3 零历史终审提供只读原始转录参考时，也必须通过 `markdown_export` 导出到项目外临时目录或由具只读工具权限的审阅者调用 `readable_transcript_read`，绝不让审阅者直读内部 `transcripts/*.json`。
- 如存在多机位设置，副机位绝不进入 ASR、Brief、Outline 或 `source_excerpt`；副机位（支持 1–N 个同步副机位）仅在 Step 1 现场画面感知时与主轨联合评估画面可用性（主轨声音可用＋任一同步机位画面可用即可成立），并把切机建议写入展示层画面提示卡供后期精剪参考。
- **外部非转录文字资产（可选条件模块）**：若用户明确提供了书稿、信件、作品等非转录文本资产，仅作只读引用，绝不篡改原始转录；其中需占独立朗读时长的进入 `narration` 并用清晰前缀区分 `[解说]` 与 `[文本配音｜出处]`（展示层映射为 `type: "解说"` 并保留出处与录制状态），仅作叠压呈现的原文卡/事实字卡只进展示层 `字幕` 卡，绝不冒充 `narration`。

### 2. 输出回写、时长真值闭环与精确三元组绑定规范（对齐 Core `submit_draft` / `approve_draft` 契约）
- 本 Skill **不在 Core 中设立“必须独立评审 PASS 才允许提交”的硬门**。正常路径在完成独立终审后（或用户明确跳过、轻量微调、单会话无子代理宿主降级、或 2 轮后仍余待决项转交导演拍板时），通过 `create-roughcut` / `revise-roughcut` 既定的 `workflow_action(submit_draft)` 协议写入不可变子稿：
  - `source_excerpt` 仅包含同一 Source/Transcript 上连续、未跳段的 exact refs，且**省略 `canonical_text`**（由 Core 派生）；跳段或切换素材必须拆分为独立 block；严格保留 `continuous_ranges` 语义（绝不把同一段完整连续讲话切成零碎孤句）；
  - 仅真实发声的解说/文本配音进入 `narration`；纯画面提示、双机位切点备注、叠压信息条与片尾纯花字**保留在展示层审阅卡片中，绝不塞入 `narration` 污染粗剪时长**；
  - **Step 3 预核算 vs Step 4 Core 真值闭环（双口径总账）**：Step 3 审阅包与交付附单同步汇报 **Core 精确时长**与 **含气口/留白的全时间线总账**（精剪减法建议位仅作可选参考，不重复扣减）；其中 Core 预核算严格对齐 Core `playback_groups()` 与解说播放口径（同期声仅对将作为 `continuous_ranges` 合并播放的范围按首尾跨度计入组内气口，其余跨说话人、超 `0.5s` 停顿或显式切开的 `refs` 逐条按 `end_ticks - start_ticks` 累加；已录解说按 `recorded_refs` 精确时长累加；未录解说按估时累加并注明状态；无词级时间码的段内裁切仅标 `待实听定点`）；Step 4 `workflow_action(submit_draft)` 完成后，一律以 `content_draft_read` 返回的 Core `duration_acceptance` 为唯一时长真值。若 Core 回读出现 `over_target` / `under_target`：
    - **导演已明确接受当前精确候选的非阻塞时长偏差时**（仅限 `under_target` 或不含 `continuous_ranges` 且不触发 Core 拒绝的偏差；注意：含 `continuous_ranges` 且超出当前 Brief `+10%` 的 `over_target` 候选会被 Core `approve_draft` 硬拒绝，不能仅凭口头接受放行，须先配平回 `within_target` 或由导演另行调整 Brief 粗剪目标）：按 `create-roughcut` / `revise-roughcut` 规范原样保留 Core `duration_acceptance` 状态与显式接受记录，**不再擅自增删内容或另起收敛子稿**（避免交付稿与已审版本分叉）；
    - **首稿或用户明确授权全稿重排（且未经导演显式接受该偏差）时**：按“优先增删独立备选支线或重复例证、不碎切连续原话”做轻量时长收敛并回写新子稿；仅当收敛引起实质结构或因果变化时才重跑独立终审，避免死循环；
    - **局部定向改稿（`revise-roughcut`，且未经导演显式接受非阻塞偏差）时**：**严格遵守导演点名的 mutable 范围，绝不擅自扩大范围或跨章增删未授权 block 来凑时长**；若点名范围内无法配平或素材不足，遵循 `revise-roughcut` 如实回报 `duration_acceptance` 偏差/缺口并附跨章备选建议，由导演决定是否扩大改稿范围配平或重新调整 Brief 粗剪目标（仅不触发 Core 拒绝确认的 `under_target` 或不含 `continuous_ranges` 的偏差可由导演显式接受当前时长；含 `continuous_ranges` 的 `over_target` 候选不可仅凭口头接受进入 `approve_draft`）；
  - 每次 `workflow_action(submit_draft)` 完成后，**必须从本次提交返回的 `receipt.mutation` 精确提取 `approve_draft` 唯一接受的三元组字段构建 `content_draft_ref`**：`{"artifact_id": ..., "schema_version": ..., "content_hash": ...}`（严禁附加未定义字段，也绝不拿 `workflow_status` 中保持不变的 V1 `draft_anchor_ref` 覆盖 V2/V3 修订子稿）；
  - 随即调用 `content_draft_read(candidate_id)` 读回权威 `blocks`、`duration_acceptance`（`target_duration_ticks`、`actual_duration_ticks`、`delta_ticks`、`status`、`accepted_upper_bound_ticks`）、`status` 与 `confirmed_by_user`（`content_draft_read` 校验候选自身与直系父稿），若大纲存在用户显式顺序要求，同步完成 explicit order acceptance 检查。
- **如实三态交付回执**：每次向用户交付初稿或改稿时，摘要顶部必须固定输出三态之一（严禁伪造 `已通过`）：
  - `独立评审：已通过（模型 / 第 N 轮，结论 PASS 或 PASS WITH POLISH，已处理 X 处硬伤/主编升级项）`
  - `独立评审：已执行·待导演拍板（模型 / 已完成 2 轮，剩余 M 处建设性张力或未通过项：<逐条列出选项与风险>）`
  - `独立评审：已跳过（原因：用户明确要求跳过 / 单处零星微调 / 当前宿主不支持独立子代理）`
- **严禁越权跨越门禁**：审阅页交付或独立终审 `PASS` / `PASS WITH POLISH` 均**不等于**导演批准初稿，严禁自动调用 `approve_draft`、`adopt_roughcut` 或导出动作。

---

## 二、展示层与底层粗剪的双轨解耦约定

| 维度 | 底层 Roughcut Draft（机器真值） | 导演互动审阅页 / 审阅稿（人类可读） |
| :--- | :--- | :--- |
| **同期声原文** | 100% 原始 exact refs，零改写，保留 `continuous_ranges` | 逐句前置发言人（`人物：`）；多说话人回合分行展示 |
| **错别字与存疑词** | 保持底层原转录不变 | 确凿错字仅在展示层校订并标 **`已校字`**；方言/人名/存疑处保留原文并标 **`待核听`** |
| **结构层次与节奏** | 一级 `section_title` | 完整呈现一级大章 + **二级逻辑小节**（如 `1.1 / 1.2`）；可选逐卡声画形态徽标（`avMode`：`现场实拍` / `有声气口` / `画外音` / `坐姿采访`）与顶部声画节奏分布概览（无字段时零破坏降级） |
| **非口播元素** | 不进入音频时间线 | 独立展示 **`画面`** 卡（含双机位建议/完整相对目录＋文件名/素材缺口）与 **`字幕`** 卡（信息条/花字） |
| **溯源与绑定** | `receipt.mutation` 三元组 + `block_id` + exact `refs`（含字级 `start_ticks / end_ticks`） | 顶层绑定 `draft_id`、`draft_schema_version`、`draft_content_hash`、`run_id`、`version_label`（可选 `full_timeline_seconds`）；每张同期声卡绑定 `draftBlockId`、`source`、`stamp`、`paragraph`，优先透传块级/字级 `start_ticks / end_ticks`（含 `audioSegments` 精确 ticks）驱动试听播放器实现“所见即所听”，底部可一键展开前后原始转录上下文 |

---

## 三、审阅面分工（方案 A：`Roughcut / 台本` 为默认主面，老页按需兜底）

1. **`Roughcut / 台本`（`script-roughcut` 默认初稿人机审阅面，兼容“初稿 / 互动审阅页”）**：
   - 使用 `scripts/render_review_page.py --require-roughcut-binding` 渲染（页头醒目呈现 `version_label · 短 draft_id`），由 `scripts/serve_review.py start --project <project_dir>` 以独立后台守护进程托管（脱离 Agent 前台，不卡住对话）：
     - 传入 `--project <project_dir>`（或 `--media-map`）即可通过白名单只读 `/api/audio` 按需切片，支持段级与划词选区原声试听；优先透传块级与字级 `start_ticks / end_ticks`（含单组 `refs` / `continuous_ranges` 与连续 `audioSegments` 精确 ticks，多段非连续 `refs` 严格按 Core `playback_groups()` 语义保真禁拼，绝不播回已剪掉的中间停顿）；默认向 `/api/audio` 请求 `&mode=exact` 物理精确切片（音频文件严格止于精确出点，杜绝浏览器事件延迟导致废字外泄），同时保留进度条前后 2 秒缓冲与一键切换 `+前后2s` 核听（离线单文件 `file://` 自动隐藏试听按钮，零报错）；
     - 零草稿态实时自动保存与跨段批注（每条批注可带可选 `endEntryId` / `entryIds` / `rangeLabel` 与可选状态，删除后支持撤销，并在导入/加载历史存档旧 `drafts` 时提供一键转存为正式批注）；
     - 每版按 `package_id` 落盘**不可变 HTML 快照**与独立状态文件，并保留 `/download/html` 与 `/download/transcripts` 一键下载脱敏离线 HTML（零令牌、零本机绝对路径、沿用友好文件名）供终稿精剪对照；
     - **独立伴生「全部同期声」页（`/transcripts`）**：通过 `scripts/render_transcripts_page.py` 只读调用官方 CLI（`project-open`、`content-draft-read`、`readable-transcript-read`、`transcript-page`）渲染并随 `--transcripts-html` 托管（强校验 `package_id`、`draft_id` 与 `draft_content_hash` 一致性，热切新版不继承旧伴生页，旧标签页打开返回 HTTP 409 刷新提示）；支持跨素材搜索、采用状态筛选（已采用 / 部分采用 / 未采用）、段/选区级只读试听（`/api/audio?kind=transcript`，仅真实台词被截断时标记 `X-Audio-Truncated: 1`），以及按钮复制与原生 `Cmd/Ctrl+C` 自动附带精确 Core 定位坐标；台本页支持“先粘贴同期声再划选台本句”的纯本地预览附引用流（失焦不丢目标、未点击确认前不提前写盘/POST）。
     - 默认监听本机 `127.0.0.1`（`--open` 自动拉起本机默认浏览器，零防火墙弹窗）；
     - 用户用自然语言要求局域网/另一台电脑打开时启用 `--lan` 双栈 `[::]`，配随机 `access_token`（仅 `start --lan` 单次 JSON stdout 返回 `authorized_mdns_url` 与 `authorized_lan_url` 供 Agent 直接在对话中交给控制机用户首次点击，访问后换发按 session 隔离的 `HttpOnly; SameSite=Strict` Cookie 并清掉地址栏 `?token=`；常规 `status`、`/api/health` 与全部日志严格脱敏不泄令牌；同会话 V1→V2 热切换自动继承 `mode`、`port`、`access_token`、`project` / `media_map` / `ffmpeg`）；
     - 服务端基于单调递增 `state_revision` 与逐项 `baseRev` 执行无时钟依赖结构化合并，客户端以 `state_revision` 优先处理乱序响应并独立处理写入确认与冲突提示。
   - **对话批准直通 `approve_draft`**：当导演明确确认当前可见版本，且逐项通过 script-roughcut 主文档第三节「导演对话批准初稿前的四项核验」唯一权威清单（包括确认候选未处于含 `continuous_ranges` 且 `over_target` 的 Core 硬拒状态；不在此另立独立或缩略核验清单）后，Agent 直接传入精确三元组调用 `workflow_action(approve_draft)`，由 Core 内 `_draft_ancestry` 执行权威完整祖先链校验，**不再强制拉起老版 `roughcut review` 页面**。
2. **Roughcut 原生 `roughcut review` 页面（按需兜底）**：
   - 保留完整可用，仅在用户明确要求浏览器内直接拖选删移文字、网页内试听原片视频、或在浏览器中连续播放 Virtual Timeline 粗剪预览时按需启动。

---

## 四、导演批注回读与展示层继承闭环

当导演通知已写完批注（读盘实时存档 `*_state.json`）或导出批注 JSON 时：
1. 先核对 `package_id` / `draft_id` 与当前 Roughcut 活动候选稿精确一致（若不一致立即停止并向导演确认，防止跨版本误改），并确认各端已显示 `已保存` 且无未处理冲突；
2. 同时回读 `comments[]`（含单段与跨段 `endEntryId` / `entryIds` / `rangeLabel` 批注及可选 `quoteRange`）与任何残留旧版 `drafts{}`（若有未转存的非空旧草稿，主动向导演确认是否一并纳入，不默默忽略也不擅自执行）；
   - **「全部同期声」粘贴引用精确回查契约**：若批注正文包含伴生页复制的 `【引用同期声｜...】（定位：p=<pid>[start:end][#occ],...｜src=<sid>｜tv=<tvid>｜seg=<segA..segB>｜vh=<vh12>）「...」`：
     1. 先调用只读 `readable_transcript_read` 核对目标素材当前绑定的 `transcript_version_id` 与 `view_hash` 前 12 位是否与 `tv`、`vh` 一致；若因转录校字或换版导致不一致，**立即停手并向导演报告版本漂移**，绝不盲猜替换；
     2. 整段定位（`p=<pid>`）直接传 `transcript_selection_resolve` 解析；局部定位（`p=<pid>[start:end]` 或带重复次序 `p=<pid>[start:end]#occ`）须**按单段逐次调用 `transcript_selection_resolve`**（Core 拒绝单次跨段局部选区），带 `#occ` 时必须传入 0 基 `occurrence`；
     3. 若 Core 返回 `expanded_to_segments`（缺少可信词级时间戳，自动扩至整句边界），保留对齐后的精确 `refs` 并在展示层与交付回执中明确标注 `[待实听定点]`；
     4. 若台本批注附带 `quoteRange`（`{start, end, occurrence}`），在同卡存在重复短语时按该字符区间与 0 基 `occurrence` 精确定位被替换的台本原句。
3. **继承上一版展示层元数据（防丢二级分层、声画形态与画面卡）**：因 Roughcut Core 仅保存一级 `section_title` 与音频 `blocks`，局部改稿重新构建 `review_data.json` 时，必须同时读回上一版 `review_data.json`（或归档展示快照），对未受改动段落继承其二级小节（`subId / subTitle`）、声画形态（`avMode`）、画面卡、字幕卡及已确认的 `已校字 / 待核听` 标注，只对本轮改稿触及的段落重新生成并更新 `draftBlockId` 与精确 `start_ticks / end_ticks`；
4. 将全部确认批注编号整理为「本轮改稿核销清单」，进入 Step 1（若批注涉及现场画面核验）→ Step 2（局部改稿 + 邻域与跨章防断层）→ Step 3（独立终审逐条核销）→ Step 4（回写不可变子稿、从新 `receipt.mutation` 提取三元组重新渲染并热切审阅会话）。

---

## 五、只读 FFmpeg 规则澄清

Roughcut 既有 Skill 中“不要直接调用 FFmpeg”旨在禁止 Agent 绕过 Core 自行剪辑、转码代理或导出成片。
本 Skill 允许的两处受限只读调用严格限定为：
- `scripts/prep_scene_media.py`：**只读**访问源素材，仅在 **Roughcut 项目目录与源素材目录之外**的外部临时目录中每次新建独占运行子目录（`run_<时间戳>_<随机后缀>`），FFmpeg 强制 `-n` 禁止覆盖、清单以独占 `"x"` 模式写出、拒绝符号链接逃逸；仅服务于 Step 1 画面感知与切点编导决策；
- `scripts/serve_review.py`（`/api/audio`）：**只读**访问白名单源素材，仅在 **Roughcut 项目目录与源素材目录之外**的独立会话缓存目录中按需切取短音频试听片段（`-protocol_whitelist file`、受限于会话缓存配额并在 `stop` 时清理），仅服务于 `Roughcut / 台本` 审阅期原声核听；
- 两者均不产出任何项目交付物，不替代 Roughcut 代理或导出，也不触碰 Roughcut Project 状态。
