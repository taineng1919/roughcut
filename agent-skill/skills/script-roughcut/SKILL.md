---
name: script-roughcut
description: Editorial drafting, dynamic scene visual perception, zero-history independent read-only review, and Roughcut / 台本 interactive review page delivery for Roughcut. Use when the user asks to write or refine an initial draft with editorial review (台本 / 审台本 / 做初稿并评审 / 按大纲组初稿 / 审阅初稿 / 按批注改稿), inspect live scene footage before choosing cut points, or open the Roughcut / 台本 review page locally or over LAN.
---

# Script Roughcut（`Roughcut / 台本` · 大纲到成稿编导质控与互动审阅）

本 Skill 是 **Roughcut 粗剪管线的编导成稿、独立质控与默认 `Roughcut / 台本`（兼容“初稿 / 互动审阅页”）伴生模块**，不是第二套粗剪状态机，也不在 Core 中新增硬门。它服务于「大纲已确认 → 多轮审稿定版」阶段，并始终以 `references/tool-contract.md` 的 Roughcut 工具与工作流契约为准。

## 一、核心边界（不可逾越）

1. **软护栏而非 Core 硬门**：Core 的 stage、门禁与 `submit_draft` / `approve_draft` 契约零改动。本 Skill 的五段闭环是默认主路径；若用户明确要求跳过独立评审、仅做单处零星机械微调、或当前宿主不支持独立子代理，允许诚实降级或跳过，并在交付回执中如实写明原因。
2. **绝对模型中立、公共仓零内置模型绑定，按通用能力画像与可选外部偏好适配**：**严禁在公共 Skill 中写死任何厂商或具体模型型号**，也不把审片升格为一票否决硬门。默认由当前执行 Agent 担任主组稿；独立评审按通用能力画像（零历史只读、重叙事逻辑与口语听感、严守反代码审计豁免纪律）由宿主灵活调度（有异构/强推理模型时优先异构搭配，单模型宿主开全新干净上下文，无子代理宿主输出静态审阅包供用户另开干净会话或诚实降级提示）；若用户通过本机可选外部偏好文件（`ROUGHCUT_PROFILE_PATH` / `~/.config/roughcut/profile.json`）或当轮口头指令指定分工，优先服从当轮口头指令，其次参考外部偏好文件。
3. **展示层与底层严格双轨解耦**：
   - **底层回写（`submit_draft`）**：100% 原始 exact refs、连续不跳段（省略 `canonical_text`）、保留 `continuous_ranges` 语义；纯画面提示与叠压字卡绝不冒充 `narration` 占时长；以 `content_draft_read` 返回的 `duration_acceptance` 为唯一时长真值。
   - **导演展示层（`Roughcut / 台本`）**：章内二级分层、逐句发言人色标、展示层 `已校字` / `待核听`、画面卡、字幕卡、前后原始转录上下文展开、只读原声试听、零草稿态实时保存与跨段批注，并与底层精确三元组及 `draftBlockId` 绑定。
4. **只读 FFmpeg 隔离边界**：仅允许通过 `scripts/prep_scene_media.py`（Step 1 画面感知）与 `scripts/serve_review.py`（台本审阅期按需切取只读短音频片段供原声试听）只读源素材，所有输出严格落在 Roughcut 项目目录与源素材目录之外的独立临时/会话缓存目录，绝不替代 Roughcut 代理或导出。

---

## 二、五段式标准闭环

按需加载参考文档（不要一次盲读无关细节）：
- Roughcut 双轨解耦、三元组绑定与审阅服务边界 → `references/roughcut-bridge.md`
- 通用编导原则（60 分底线＋85 分生命线、两阶段解耦组稿、三层素材红绿灯与防断层） → `references/editorial-principles.md`
- 动态现场画面感知与 L1 / L2 / L3 降级规程 → `references/scene-perception.md`
- 零历史只读静态审阅包、防跑崩底线、电视主编三棱镜与最多 2 轮收敛 → `references/review-checklist.md`

### Step 0｜大纲交接、脱纲金矿打捞与素材分轨体检
大纲确认后、写初稿或大幅调整架构前，先完成内部准备：
1. **Pass 1 脱纲盲捞三色金矿**：对照大纲编排前，先按 `references/editorial-principles.md` 通读完整授权转录，脱纲捞出 A 类核心燃料（具体小事 / 低谷摩擦 / 态度锋芒）与少量 B 类胶水、淘汰 C 类流水账与抽象泛论（若采访本身客观薄弱，顺手记录客观质地观察，绝不把空话硬拔高）；
2. **大纲主线与素材属性初分**：核对逐章必达核心节拍、Brief 明确「必须保留」内容与章内二级分层（如 `1.1 / 1.2`），并优先依据场记 `material_index.json` 或项目元数据将主收声素材分为 `采访`、`现场`、`混合`（无场记时据转录保守初分），统筹采访与现场交替节奏及三类短现场过桥位；
3. **时长预算与宽进策略**：对齐已确认 Brief 的粗剪目标时长区间（`target .. target + 10%`；若用户在 Brief 阶段已将宽进余量前置计入粗剪目标，充分利用该 `+10%` 区间保住 A 类好故事并同步规划附单「精剪减法建议位」；含 `continuous_ranges` 的候选绝不可超出 Brief `+10%` 以免触发 Core `approve_draft` 硬拒）；
4. **红线词与全库核查**：核清敏感/避讳红线词清单及删后因果自洽，跨全部已授权素材与全部说话人做全库事实检索（绝不只查单人采访下结论）。

### Step 1｜动态现场多机位画面感知与无声反应实帧核验（L1 → L2 → L3 无阻降级）
固定/稳态坐谈 **`采访`** 默认跳过本步（但存在两类强制例外：① 多人说话人混乱或疑似口误截点；② **凡台本或画面卡拟写入作为同期声成立前提或关键情绪/动作推进节点的无声反应（如点头、微笑、落泪、眼神交流）或关键道具动作，即使属于常规坐谈采访也必须强制触发该时间窗的实帧核验，严禁脑补画面存在**）；涉及 **`现场` / `混合`** 选材、章节破冰/过桥、多机位同步切点或疑似穿帮时，按 `references/scene-perception.md` 执行**情绪/氛围主标签先行 ＋ 多机位联合可用性判定**（带同期声现场以**主观情绪与现场氛围主标签**为第一维度，客观音频能量 dB/语态仅作辅证；后拍现场前置到早先章节时抽帧查背景人物/日期/光线穿帮；画面注与切机建议写全相对目录＋文件名以消歧跨机位同名文件；主副机位严格以项目/场记显式对轨及收声关系为准，支持 3 机位及以上、绝不以开机先后判主副；主轨声音可用＋任一同步副机位画面可用即可成立；若全机位画面单调或拍不到所指实物，则果断压短长现场，不凭文字硬塞）。L1 → L2 → L3 既用于初始能力选择，也用于本级执行失败时的顺次自动降级：
- **L1（首选 · 原生音视频多模态）**：按各机位真实重叠源时间运行 `scripts/prep_scene_media.py clip`（通过 `--aux` 与非负 `--aux-start` 传入副机位，晚开机导致换算 `< 0` 时改取主副共同重叠窗口，多副机位时差或重叠窗口不同时分次调用；个别副机位不可读时先剔除不可读路径就可读机位切片）在项目外独占子目录生成 480p 轻量预览片，由当前多模态 Agent 直接观看聆听或派只读多模态子代理实看音画；本级无法取得证据时顺次降级至 L2/L3；
- **L2（视觉看图兜底 · 静态图片多模态）**：对主轨与各覆盖该窗口的可读同步副机位分别传入各自换算并经非负重叠钳制的起点运行 `scripts/prep_scene_media.py storyboard`，读取 stdout 返回的实际 `manifest_path`、`index_md_path` 与故事板 PNG 路径审图并如实注明音频与口型边界；本级失败（如缺少 `drawtext` 滤镜）时顺次降级至 L3；
- **L3（纯文本/无原片/L1·L2 失败保守兜底 · 零阻塞完剪）**：完全不阻塞流程，依据完整转录上下文（有场记则互证，无场记不设门槛）保守选句并对长段现场讲解保守控时长，同时在画面卡与附单中强制醒目标注 `[⚠️ 未做画面感知核验（L3保守兜底），需导演实看原片确认画面支撑、入出点与穿帮边界]`。

### Step 2｜Pass 2 金矿撑骨、两条通用硬门禁与局部改稿执行
按 `references/editorial-principles.md` 执行 Pass 2 编排或按导演批注局部改稿：
- **A 类金矿先行、两条通用硬门禁与轻量编导提示**：用 Pass 1 捞出的 A 类一手小事、低谷摩擦与态度锋芒撑起大纲主线，同一事实有 A 类具体经历绝不用 B/C 类概括句顶替；严守 **① 陌生观众因果连读**（不砍前因、不留悬空指代且不替受访者脑补未证实主语、不硬拼说教句、戒多余人物/时间拐杖字卡）与 **② 采访与有声现场节奏平衡**（避免纯坐姿采访长堆砌、重定性节奏不死抠 60s/4s 僵硬数字公式、动作/鼓掌/欢呼/推门/拨号等现场保留前后自然声效气口、双口径汇报 Core 时长与含气口/留白的全时间线总账且精剪建议位不重复扣减）；同空间视觉转场、公开荣誉/时间交叉核验、情绪蒙太奇边界、公共传播观感软提示与长支线终剪精剪备选包作为轻量非阻塞提醒。
- **解说触发校准与三渠道补料对齐协议**：**严禁按题材复杂度自动触发微解说**，默认严格尊重导演偏好；仅当组稿实测现有同期声客观断续、无法拼通核心因果时，主动向导演建议极克制桥接微解说或极轻解释字幕并由导演拍板（若获导演授权，坚持平实人话、反俯视、锁准下段主语、与导视不重复，并在审阅包注明覆盖初始 Brief 零解说条文的导演授权依据）。严禁 PPT 说明书字幕补丁，严格遵守三层素材红绿灯（🔴 禁编造与补拍/补采、🟢 粗剪正文立足已有实拍与原声、🔵 后期精剪辅助素材须显式挂标 `[后期精剪可选配料·非现有实拍]`）；存在真实视觉缺口时按**「三渠道补料对齐协议」**先与导演对齐（主人公/受访方一手资料、公开报道或官方影像引用、AI 生成意境画面），确认后输出附粗剪期现有实拍兜底画的结构化《待补素材清单》。
- **分轨套尺与防碎切护栏**：严格区分 **① 信息口述（严查逻辑单轴、背景锚点、本人自述优先、先作品/证据后评价、闭合反转出点、上下文前后 1–2 段回看）** 与 **②–⑤ 现场动作/互动问答/情绪状态/指物演示（不按主谓宾硬删，重声画合体与临场节奏；L3 下统一遵循 `references/editorial-principles.md`「L3 现场保守保留统一口径」）**；自然口语整段保留，仅对严重绕圈啰嗦作克制段级跳接（单段原则上 ≤1–2 次、严禁孤句孤岛、跳接与重排后强制盲听连读防悬空指代）；
- 删改、移动、替换任意段落时，立即回查新旧位置前后各 2 句及跨章伏笔回收，**导演明令“去掉”的段落必须真删干净、绝不变相留存或改写为“精剪再压”**；超长时优先砍独立支线、重复例证与空泛评价，附单必列 2–4 块不伤核心戏眼的「精剪减法建议位」；局部定向改稿严守导演点名的 mutable 范围，绝不擅自跨章扩改凑时长；
- 核算精确时长配平（Step 3 前对齐 Core `playback_groups()` / `continuous_ranges` 与已录/未录解说口径预核算并附含气口/留白的全时间线总账；Step 4 提交后以 Roughcut Core `duration_acceptance` 为唯一真值闭环，若导演已显式接受当前候选的非阻塞时长偏差——仅限 `under_target` 或不含 `continuous_ranges` 且不触发 Core 拒绝确认的偏差——则保留原样不再另起收敛子稿；含 `continuous_ranges` 且超出 Brief `+10%` 的 `over_target` 候选仍会被 Core `approve_draft` 硬拒绝，须先配平或另行调整 Brief 粗剪目标）。

### Step 3｜零历史独立只读电视主编审片闭环（默认必跑，最多 2 轮收敛，支持无阻降级）
按 `references/review-checklist.md` 执行：
1. 在项目外临时目录生成自包含静态审阅包 Markdown 文件（命名如 review_package 文本，含预核算时长与减法位、大纲主线、**Pass 1 三色金矿表**、上轮全部导演批注原文、带素材属性/功能分类/多机位感知结论的完整稿本正文，以及通过 `markdown_export` 导出或 `readable_transcript_read` 提供的合规只读转录参考——严禁直读内部 `transcripts/*.json`），严禁灌入主线程对话历史；
2. 宿主支持子代理/独立会话时，派零历史、严格只读电视主编按**两层解耦规程**（第一层：5 条防跑崩硬底线 ＋ 反代码审计/反过度清洗豁免条令；第二层：电视主编三棱镜审片，对照金矿表给出带素材号与段号的成对 A→B 替换、清剿 PPT 补丁、提炼 2–3 组建设性张力）输出 `PASS`、`PASS WITH POLISH` 或 `REVISE`；最多跑 2 轮收敛，2 轮后仍余主观取舍直接整理成建设性张力交导演拍板；
3. 宿主不支持独立子代理时，仍生成静态审阅包并由主模型按规程精简自检，在交付回执中如实标注跳过原因，绝不卡死流程。

### Step 4｜精确三元组提交、`Roughcut / 台本` 托管与如实三态回执

1. **回写与精确三元组提取**：
   - 调用 `workflow_action(submit_draft)` 后，**必须从本次返回的 `receipt.mutation` 精确提取 `approve_draft` 唯一接受的三元组**：`{"artifact_id": ..., "schema_version": ..., "content_hash": ...}`（严禁附加未定义字段如路径字段，也绝不拿 `workflow_status` 中保持不变的 V1 `draft_anchor_ref` 替代 V2/V3 修订子稿）；
   - 调用 `content_draft_read(candidate_id)` 读回权威 `blocks`、`duration_acceptance`、`status`、`confirmed_by_user`（校验候选自身与直系父稿），并调用 `workflow_status` 读回当前 `run_id` 与 `presented_subjects.draft_anchor_ref`。
2. **渲染绑定 `Roughcut / 台本` 审阅页与伴生「全部同期声」页**：
   - 构造 `review_data.json`（含 `draft_id`、`draft_schema_version`、`draft_content_hash`、`run_id`、`version_label`、可选 `draft_anchor_id` 与 `full_timeline_seconds`，且所有同期声与映射 Core block 的解说条目携带非空 `draftBlockId`；可选填 `avMode` 声画形态徽标如 `现场实拍` / `有声气口` / `画外音` / `坐姿采访` 以开启顶部声画节奏分布统计；需要原声试听时补充每段 `source_id` / `original_file` 及优先透传块级/字级精确 `start_ticks` / `end_ticks` 或 `audioSegments` 精确 ticks 以实现所见即所听），调用：
     ```sh
     python3 "<skill-dir>/scripts/render_review_page.py" \
       --input "<review_data.json>" \
       --output "<review.html>" \
       --require-roughcut-binding
     ```
   - 同步以只读官方 CLI 渲染绑定同版本的伴生「全部同期声」页（便于导演跨素材搜索、试听并复制带精确坐标的同期声回贴进台本批注框；只调用 `project-open` / `content-draft-read` / `readable-transcript-read` / `transcript-page`，绝不调用 `workflow-status`）：
     ```sh
     python3 "<skill-dir>/scripts/render_transcripts_page.py" \
       --project "<project_dir>" \
       --content-draft-id "<draft_id>" \
       --review-data "<review_data.json>" \
       --output "<transcripts.html>"
     ```
3. **启动或热切换独立后台审阅服务（脱离 Agent 前台，传入 `--project` 与 `--transcripts-html`）**：
   - **默认本机模式**：
     ```sh
     python3 "<skill-dir>/scripts/serve_review.py" start \
       --session "<session_key>" \
       --html "<review.html>" \
       --transcripts-html "<transcripts.html>" \
       --project "<project_dir>" \
       --open
     ```
   - **局域网跨电脑模式**（当用户自然语言要求在另一台电脑/局域网打开时追加 `--lan`，绝不传 `--open`）：
     ```sh
     python3 "<skill-dir>/scripts/serve_review.py" start \
       --session "<session_key>" \
       --html "<review.html>" \
       --transcripts-html "<transcripts.html>" \
       --project "<project_dir>" \
       --lan
     ```
     启动成功后，必须从 `start` 返回的单次 JSON stdout 中取出 `authorized_mdns_url`（主用）与 `authorized_lan_url`（IP 备用），**直接交给控制机上的用户点击在系统默认浏览器打开**（后续同一会话热切新版时，服务自动继承 `mode`、`port`、`access_token`、`project` / `media_map` / `ffmpeg`，新版台本须同步重渲并传入新版 `--transcripts-html`，否则服务自动禁用旧伴生页以防版本错位；若用户要求重发链接，显式调用 `serve_review.py status --session <session_key> --show-authorized-urls`）。
   - 查看或停止会话：`serve_review.py status --session <session_key>` / `serve_review.py stop --session <session_key>`（停止时自动清理会话音频试听缓存）。
4. **交付摘要顶部固定三态评审回执（严禁伪造 `已通过`）**：
   - `独立评审：已通过（模型 / 第 N 轮，结论 PASS 或 PASS WITH POLISH，已处理 X 处硬伤/主编升级项）`
   - `独立评审：已执行·待导演拍板（模型 / 已完成 2 轮，剩余 M 处建设性张力或未通过项：<逐条列出选项与风险，待导演决定继续改稿或确认>）`
   - `独立评审：已跳过（原因：用户明确要求跳过 / 单处零星微调 / 当前宿主不支持独立子代理）`
   摘要中同时写明当前 `version_label`、短 `draft_id`、权威精确时长与主要改动，并停在初稿审阅阶段等待导演批注或确认。

---

## 三、导演对话批准初稿前的四项核验（直通 `approve_draft`）

当用户在对话中表示“确认初稿 / 确认台本 / 定版”时，**不需要强制打开老版 `roughcut review` 页面**，但调用 `workflow_action(approve_draft)` 前必须完成以下四项核验：

1. 调用 `workflow_status` 确认当前仍是同一 `run_id`、处于 `draft_review`、`outline` 批准为 `current` 且存在 `draft_anchor_ref`；同时调用 `content_draft_read(candidate_id)` 确认候选 `status == "current"`、`confirmed_by_user == False`，且未处于“含 `continuous_ranges` 且 `duration_acceptance.status == "over_target"`（超出 Brief `+10%`）”的 Core 硬拒状态（若处于该状态不得调用 `approve_draft`，须先配平回目标 `+10%` 内或重新确认粗剪目标后提交对应新候选；多代改稿如 V3→V2→V1 若需预检祖先，可沿 `parent_draft_id` 向上 `content_draft_read` 校验至 `draft_anchor_ref.artifact_id`；权威的完整祖先链与逐代哈希校验由 Core `workflow_action(approve_draft)` 执行）；
2. 核对目标候选的 `artifact_id`、`schema_version`、`content_hash` 三元组与最近交付 `Roughcut / 台本` 绑定的 `receipt.mutation` `content_draft_ref` 完全一致；
3. 确认各审阅端页头均已显示 `已保存` 且无未解决并发冲突，并读取该版本对应的实时存档状态文件（含单段与跨段 `endEntryId` / `entryIds` / `rangeLabel` 批注），确认无未处理的最新保存批注或残留旧草稿（若有，先列出请用户确认是否先改稿或明确忽略）；
4. **防旧标签页误批**：核实用户明确确认了当前页头可见的 `version_label` / 短 `draft_id`（例如“确认 V2 定版”）；若用户只说了模糊的“确认/定版”且此前发生过同会话热切换，必须先复述最新版的 `version_label`、短 `draft_id`、精确时长与最新改动摘要，待用户明确确认该可见版本后，再传入精确三元组 `{"artifact_id": ..., "schema_version": ..., "content_hash": ...}` 调用 `workflow_action(approve_draft)`。
