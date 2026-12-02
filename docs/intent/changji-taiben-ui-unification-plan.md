# Roughcut「场记」与「台本」界面统一及核心交互升级方案（v5 · 定稿待执行）

## 1. 背景与最终锁定结论

在 PR #8（commit `929ff64`）将 `prepare-roughcut` 与 `script-roughcut` 合入主干后，两套面向用户的网页界面存在视觉体系割裂、交互负担偏重以及多机位「收声 vs 主轨」口径不统一等问题。经多轮真实数据原型审阅与交互验证，以下产品与体验决策已由用户全部拍板锁定：

1. **统一命名（对外极简片场概念，底层路径与触发词全兼容）**
   - `prepare-roughcut` 页面定名：**`Roughcut / 场记`**（文件路径保持 `agent-skill/skills/prepare-roughcut/assets/material-notes.html`，不破坏既有打包与宿主集成契约）。
   - `script-roughcut` 页面定名：**`Roughcut / 台本`**（文件路径保持 `agent-skill/skills/script-roughcut/assets/review_template.html`、`review_theme.css`、`review_app.js`）。
   - Skill 路由与自然语言触发词新增「场记 / 台本 / 审台本」，同时完整保留「素材整理 / 素材备注台 / 初稿 / 审阅初稿 / 改稿」等兼容表达。
2. **统一视觉设计系统（灰白墨黑极简）**
   - 两页 100% 共用同一套低噪灰白墨黑 Design Tokens（去掉高饱和亮蓝/海军金配色）：
     - `--bg:#f7f7f7`、`--surface:#ffffff`、`--subtle:#fafafa`、`--line:#e6e6e6`、`--line-soft:#efefef`
     - `--ink:#1f1f1f`、`--ink-2:#404040`、`--muted:#7a7a7a`、`--muted-2:#a0a0a0`、`--primary:#1f1f1f`
     - 克制低饱和语义色（主收声青绿 `#11766d`、副轨石板蓝 `#3f5e7a`、空镜苔绿 `#3d6b35`、资料灰紫 `#6447b8`、警示琥珀 `#9a5a12` / `#fdf8f0`、错误暗红 `#a63232`）。
   - **顶栏完全同规格**：高度 `56px`、白底 `1px solid #e6e6e6` 底线、左侧 `24×24px (radius 6px)` 墨黑品牌图标（`场记` 胶片图标 / `台本` 文稿图标）+ 同基线 `13px` 面包屑 `Roughcut / <页面名>` + 状态绿点；右侧仅放按钮，统一 `32px` 高、`8px` 圆角、次级操作收进单下拉菜单（`导出 ▾` / `更多 ▾`）、最右侧单一墨黑主 CTA。
   - **控件同规格**：搜索框 `32px / 8px / #f4f4f4`；分段筛选条 `#f1f1f1` 槽 + 白底激活胶囊；右侧审阅区 `#fafafa` 底 + `#ffffff / 1px #e6e6e6 / 10px` 卡片。
3. **绝对范围红线（Out of Scope）**
   - **零改动 `core/src/roughcut/`**，`TOOL_SCHEMA_VERSION` 保持 `33`，不新增 Core 硬门或新斜杠命令。
   - **零改动 `review-ui/`**（遗留界面保持冻结）。
   - **零改动本机 `~/.roughcut` 或全局宿主已安装目录**（本分支仅改仓库源码与测试）。

---

## 2. 运行边界（Operating Boundaries）

1. **支持环境与并发**：单导演或小团队 1–2 台设备（macOS / Windows；Chrome / Safari / Edge / iPad Safari），支持本机 `127.0.0.1` 与局域网 `--lan`（双栈 `[::]`）访问、多会话各自隔离、同会话 V1→V2 热切换、多标签页防丢与跨端并发修改冲突提示。并发限流（`Semaphore(2)`）与磁盘缓存 LRU 限额（`64 MiB`）均为**单会话/单守护进程级**保护；个人电脑上同时开 2 个会话亦仅占轻量空间，明确不做跨进程全局缓存锁（显式 Non-Goal）。
2. **信任边界与故障场景**：
   - 局域网访问沿用随机 32-byte `access_token` 首次换发 `HttpOnly; SameSite=Strict` 按 session 隔离 Cookie、地址栏 `?token=` 立即清除、日志与状态接口脱敏、写接口严格同源校验。
   - **离线 HTML 零令牌零绝对路径**：`render_review_page.py` 强制剥离任意 `authorized_*` / `access_token` 字段及 `lan_url` / `mdns_url` 中的 `token` 查询参数，并对 `original_file` 脱敏；`serve_review.py` 在 `/download/html` 下发前对任意历史快照执行**结构化 JSON 感知脱敏**（先经 `DATA_EMBED_RE` 解析 `const DATA = {...};`、删除 `authorized_*` / `access_token` 并用 `urllib.parse` 剥离 URL 值中的 `token` 查询参数后经 `_safe_inline_json` 安全回写，再对正文外部用定界符感知正则清洗残余 `?token=`），严禁对整份 HTML 直接运行会截断 JSON 闭合引号/花括号的日志正则，既阻断跨会话令牌外泄又保证下载的离线台本 100% 可解析、可正常打开。
   - 新增只读音频切片接口 `GET /api/audio?package_id=<pkg>&v=<snapshot_sha12>&entry=<entry_id>` 仅接受 HTML 内已声明的 `entry_id` 白名单映射，同时强校验 `package_id` 与**页面自身承载的不可变快照哈希 `v`**（服务端启动时一次性冻结快照字节、注入 `<meta name="roughcut-snapshot-sha" content="<snapshot_sha12>">`，前端始终读取自身页面 DOM 中的哈希且永不被 `/api/health` 覆写；同 `package_id` 热切换或更换快照后旧标签页请求一律返回 `409 Conflict`），严禁接收任意文件路径参数，严禁未鉴权读取；FFmpeg 限制 `-protocol_whitelist file` 并在执行前再次校验目标为存在的常规文件。鉴于本工具面向用户可信个人电脑上的自拍素材，明确不做操作系统级 `O_NOFOLLOW` FD 传参或恶意 `concat` 解复用器防线（显式 Non-Goal）。
   - 当离线打开（`file://`）、未传入项目/媒体映射、FFmpeg 不可用或源素材离线缺失时，优雅隐藏或诚实提示，绝不伪造播放或阻塞台本批注。
3. **硬不变量（Zero-Tolerance Invariants）**：
   - 绝不修改、覆盖或删除用户原始媒体文件（`场记` 重命名仍须经用户明确二选一与 `--confirm-no-external-refs`）。
   - 绝不向 Roughcut 项目目录或已映射的源素材目录写入审阅状态、快照、日志或音频切片缓存。
   - 离线下载的台本 HTML 绝不嵌入本机绝对路径（`/Users/...`、`/Volumes/...`、`C:\...`）或访问令牌；所有 Skill 资源严格保持开源脱敏与宿主中立。
   - `台本` 保留 `ReviewStateStore` 服务端单调 `state_revision` + `baseRev` 无时钟并发合并与全部防丢保护；`场记` 交接索引绝不产出 `main_asr_assets` 与 `aux_sync_assets` 重叠或含双收声冲突的矛盾数据；任何自定义标签绝不能使未标方言的素材误触发 Core 的 `__方言` 云转录路由。
4. **Best-Effort 与显式非目标**：
   - 离线 `file://` 打开的台本页仅支持阅读、搜索、划词引用、本地批注与导入导出，不提供 FFmpeg 原声试听。
   - 台本内试听仅提供轻量单声道纯音频切片快速核听；划词「听选区」依赖条目提供的真实分段时间戳（`audioSegments`），缺乏分段时间戳的条目仅支持整段试听并如实隐藏「听选区」，不做无证据的字数比例猜时间。
   - 不自动混音、自动切机，不修改 Roughcut 底层转录文本或剪点。
   - **升级前旧版 `rename_journal.json`（不含 `notes_sha256`）的恢复边界（显式 Non-Goal）**：新版本 `apply-rename` 写出的所有日志均记录规范化 `notes_sha256`，可完整阻断包括同角色换配（如 `A1–B1`/`A2–B2` 互换）在内的任何场记漂移；升级前遗留的旧版 v2 日志本身未存储对轨关系快照，因此在 `recover-rename` 兼容旧日志恢复时仅做 `sync_audio_conflicts` 与素材身份/语义轨道角色校验并显式输出 `legacy_notes_unverified: true` 提醒用户/Agent 复核对轨配对，**不对升级前遗留无摘要日志追求事后证明「同角色未换配」**。

---

## 3. 模块一：`Roughcut / 台本`（`script-roughcut`）详细设计

### 3.1 目标文件

- `agent-skill/skills/script-roughcut/assets/review_template.html`
- `agent-skill/skills/script-roughcut/assets/review_theme.css`
- `agent-skill/skills/script-roughcut/assets/review_app.js`
- `agent-skill/skills/script-roughcut/scripts/render_review_page.py`
- `agent-skill/skills/script-roughcut/scripts/serve_review.py`
- `agent-skill/skills/script-roughcut/SKILL.md`
- `agent-skill/skills/script-roughcut/references/roughcut-bridge.md`

### 3.2 前端版式与交互定版（`review_template.html` / `review_theme.css` / `review_app.js`）

1. **顶栏与提示条**
   - **左侧**：`24×24px` 墨黑文稿图标 + `Roughcut / 台本` + `title` + `version_badge` + `总长 · 目标区间 · 达标状态` + 动态绿/黄圆点保存态（仅在服务端已确认、无在途/排队待写操作且无未解决冲突时显示 `已保存`；其余情况如实显示 `保存中…` / `待同步` / `存在冲突` / `离线暂存`）。
   - 右侧：`导出 ▾` 下拉菜单（下载离线 HTML［仅在线服务可见］、导出完整文字稿、导出批注 Markdown、导出批注 JSON、导入批注 JSON）+ 墨黑主按钮 `复制全部批注`。
   - 保留 `#iframeBanner`（嵌入窗格防语音输入丢焦点提示）与 `#conflictBanner`（多端并发冲突提示，含冲突条数、保留本端重提 / 采纳服务端两操作），统一到灰白墨黑样式体系。
2. **左栏导航与搜索**
   - 搜索框：完整处理中文输入法 `compositionstart` / `compositionend`；自动剔除末尾语音输入标点（`。，！？`等）；支持大小写不敏感多词空格与搜索、支持 `#24` 或 `24-28` 段号范围搜索；正文命中词以 `<mark class="hl">` 高亮；命中变化时正文自动回顶；显示命中统计与一键清除 `×`；若当前「有批注 / 待核」筛选隐藏了搜索命中，展示一键「切换到全部查看」。
   - 分段筛选：`全部` / `有批注`（显示计数）/ `待核`（显示计数）。
   - 章节列表：展示章节编号、标题、章节精确时长、章节批注数；仅展开当前活动章的二级小节锚点。
3. **中栏正文卡片**
   - **左侧段落编号**：连续 1-based 编号（`1, 2, 3…`）位于卡片左外侧 `left: -44px`；点击或 `Shift+点击` / `Shift+↑/↓` 支持连续跨段范围选择（如 `第 24–28 段`）；**单选与多选统一使用墨黑边框**（不额外画左侧竖线）。
   - **正文中不显示批注内容**：有批注的卡片仅在左缘呈现 `3px` 墨黑竖条 + 卡片头部 `💬 N` 图标计数。
   - **说话人与台词排版**：说话人名称与台词统一 `15px` 字号、`1.85` 行高、`grid-template-columns: max-content minmax(0,1fr); column-gap: 14px; align-items: start`；说话人使用 6 色低饱和圆点 + 同色中字重文字（无框、无冒号；编导/记者/主持使用中性灰 `#8c8c8c`）。
   - **卡片类型差异**：`字幕卡` 无论字数长短一律左对齐（`#fafafa` 底 + 加粗正文）；`画面建议` 为虚线边框轻提示卡；`待核听` 条目展示克制琥珀底提示条。
   - **正文划词浮条与规范化双端 DOM 句段定位**：正文文字强制 `cursor: text`；当条目携带来自 Core 真实分段的 `audioSegments` 时，渲染器在 DOM 句段节点上直接绑定 `data-seg-idx="<i>"`。划词时严格使用文档规范顺序的 `const range = sel.getRangeAt(0)`，将 `range.startContainer` 与 `range.endContainer` 统一转为元素（`node.nodeType === 1 ? node : node.parentElement`，绝不对 `Text` 节点直接调 `.closest()`），校验起止两端均落在同一 `.entry-card[data-id]` 内，分别解析起止 `[data-seg-idx]`（若端点落在卡内父容器上则用 `range.intersectsNode(el)` 收集命中的 `[data-seg-idx]` 节点），按 `[audioSegments[minIdx].startSeconds, audioSegments[maxIdx].endSeconds]` 确定精确播放区间（无论从左到右还是从右到左拖选、单句还是同卡跨句、甚至命中搜索 `<mark class="hl">` 内部文本，均零异常且结果一致，同卡重复短句也绝不串位）；跨卡选区或无 `audioSegments` 时浮条如实隐藏 `▶ 听选区`，仅保留 `引用到批注`。
   - **单选展开区（极简零冗余，移除旧版冗余的「素材」「位置」「项目内名」行）**：
     1. **直接内嵌原声播放条**（无需二次展开）：仅当服务端 `audio_enabled === true` 且该条目在服务端具备有效单一连续音频区间（非多段不连续剪点）时渲染；包含固定双 SVG 播放/暂停按钮（永久驻留 `<svg class="ic-play">` 与 `<svg class="ic-pause">`，`pointer-events: none`，播停仅切 `.playing` class）、无手柄可点击/拖拽进度条（展示前后 2s 缓冲底轨与选区高亮条）、当前/结束时码、选区标记（可点 `×` 清除选区）；支持 `Space` 播停与 `←`/`→` ±2s；当 `audioSegments` 存在且用户划中对应句段时，点击浮条 `▶ 听选区` 或底部 `▶` / `Space` 均从该句段精确 `startSeconds` 开播并记住该选区，直到点 `×` 或拖出选区。页面启动时从自身 `<meta name="roughcut-snapshot-sha">` 读取不可变的 `PAGE_SNAPSHOT_SHA`，每次 `GET /api/audio` 均携带 `v=<PAGE_SNAPSHOT_SHA>`（绝不采用 `/api/health` 返回值覆盖 `PAGE_SNAPSHOT_SHA`）；无论是在首次 `/api/health` 握手阶段还是播放 `<audio>` 触发 `error` 后复检 `/api/health`，一旦发现 `health.package_id !== DATA.package_id` 或 `health.snapshot_sha12 !== PAGE_SNAPSHOT_SHA`，立即停用播放条并明确提示「台本已更新到新版本，请刷新页面」，否则如实提示原声暂不可用。
     2. **单行元数据**：左列 `原文件`（展示 `original_file` 安全相对路径/文件名，点击可一键复制文件名）；右侧为 `展开原始转录上下文` 折叠开关（点击才展开前后原始转录文本）。
     3. 可选辅助行：`校字`、`本版改动`、`依据`，均对齐统一 `56px` 标签列。
4. **右栏批注区（零草稿态、原地编辑、去掉类型下拉）**
   - 顶部显示当前选区（`第 N 段` 或 `第 A–B 段`），**移除「批注类型」下拉框**与**移除「保存/添加」按钮**。
   - 列出覆盖当前选区的全部已有批注：每条批注可展示引用片段、时间与删除按钮；点击批注正文直接在原地 `<textarea>` 编辑并实时自动保存；清空正文即删除。
   - **删除与「撤销」事务边界（兼容服务端永久删除墓碑）**：删除一条批注将原 ID 写入 `deleteCommentIds`（符合服务端墓碑永久优先语义）；若用户点击 Toast 中的「撤销」，客户端**以全新唯一 ID** 重新插入该批注（完整恢复原正文、引用与跨段范围字段），绝不复用已被墓碑标记的旧 ID，确保撤销永远不会被服务端吞掉。
   - 列表下方常驻虚线新批注输入框（含已引用片段展示与清除按钮）：输入第一个字符立即生成新评论记录进入 `comments[]` 并触发防抖同步，彻底消除「既有自动保存又有未保存草稿」的割裂感。
   - **历史旧版 `drafts` 全路径安全过渡（在线服务端 / 离线本地 / JSON 导入全覆盖）**：新版前端不再产生新 `drafts`。若载入旧存档或导入旧 JSON 时发现非空 `drafts`，**不做启动自动转存**，而在右栏顶部展示清晰的只读提示条「检测到旧版未提交草稿（N 段）」，由用户在对应段落显式一键「转为正式批注」或「丢弃草稿」，并按来源分流处理：
     1. **在线服务端已有草稿**（来自 `/api/state` `state.drafts`）：前端生成**全新唯一 `commentId`** 并调用服务端原子操作 `client_ops.convertDrafts`（不再拆分发送 `upsertComments` + `clearDrafts`），由服务端在单一锁与同一 `state_revision` 内校验并原子完成「写入新批注 + 清除该段草稿 + 写入 `draftClearedRev`」，确保草稿绝不会在批注未写入时被误清、两台设备同点转存绝不产生重复批注、删评后再次导入也绝不会被旧墓碑吞掉；
     2. **离线 `file://` 本地草稿**（来自 `localStorage` 或离线导入 JSON）：点击「转为正式批注」直接在本地以全新唯一 `commentId` 追加到 `comments[]`、从本地 `drafts` 移除并写入 `localStorage`，不依赖任何服务端接口；
     3. **在线导入旧 JSON 中的 `drafts`**：`importJson` 同步识别非空 `drafts` 并保存在独立本地待处理池 `importedLegacyDrafts`（不直接覆写服务端 `state.drafts`）；点击「转为正式批注」时以全新唯一 `commentId` 通过 `client_ops.upsertComments` 写入服务端正式批注并在服务端确认后从 `importedLegacyDrafts` 移除，点击「丢弃草稿」仅从 `importedLegacyDrafts` 移除。
   - 底部仅展示**「第 X 章的其他批注」**（点击可直达对应段落并展开）。
5. **跨段范围字段全链路贯穿与底层并发原语保留**
   - 所有评论的跨段范围字段（`endEntryId`、`entryIds`、`rangeLabel`）必须完整贯穿：
     - 服务端 `/api/state` 合并与规范化；
     - 客户端 `makeConflictKey(cf)`（纳入 `entryId / endEntryId / entryIds / rangeLabel`，防止同文本不同范围被误判为同冲突）；
     - `reconcileBatchAck`、`refreshConflictsWithRemote`、多标签页恢复桶（`createTabRecoveryManager`）；
     - JSON 导出与 JSON 导入（不再丢弃跨段范围字段）以及 Markdown 导出（保留 `第 A–B 段` 范围标注）。
   - 完整保留既有核心同步与并发保护原语导出函数签名：`createSyncOrderTracker()`、`makeConflictKey(cf)`、`reconcileBatchAck(params)`、`refreshConflictsWithRemote(unresolvedConflicts, remoteState)`、`createTabRecoveryManager()`、`getSafeLocalStorage()`、`RECOVERY_BUCKET_PREFIX`、`TAB_INSTANCE_ID`、`"存在并发冲突待处理"`、`"deletedIds.includes(cf.commentId)"` 及零可执行 `sessionStorage` 引用。

### 3.3 `render_review_page.py` 扩展与脱敏设计

1. **条目可选字段规范化**（全部可选，向后兼容旧 `review_data.json`）：
   - `source_id`：可选字符串，用于关联 Roughcut `project.json` 中的精确 Source。
   - `original_file`：可选字符串，用于展示给导演反查原素材的文件名/目录（如 `A机-广角/C0011.MP4`）。渲染期强制安全清洗：若含绝对路径前缀（`/`、Windows 盘符 `C:\`、UNC `\\`）或 `..`，自动截取为最多最后两级安全相对路径（`<父目录>/<文件名>` 或 `<文件名>`），杜绝本机绝对路径进入离线 HTML。
   - `startSeconds` / `endSeconds`：可选非负浮点数（校验 `endSeconds >= startSeconds`）；未提供时从 `stamp` 推导。
   - `audioSegments`：可选列表 `[{startSeconds, endSeconds, text?}]`（来自 Core 真实 `refs`/分段时间戳，校验有序非负且区间合法），供前端「听选区」精确定位；同时可携带可选 `nonContiguousAudio: bool`（当块包含多段不连续播放区间时显式标出，前端据此降级不播整段以免带入已剪除内容）。
   - `changeNote` / `evidence`：原样透传（供单选展开区对齐显示）。
2. **离线 HTML 零令牌强制净化（封堵 P0 令牌泄漏路径）**：
   - 在 `normalize_and_validate` 中：
     - 删除输入 JSON 中任何 `authorized_lan_url` / `authorized_mdns_url` / `authorized_local_url` / `access_token` 字段；
     - 对 `lan_url` / `mdns_url`（包括通过 `--lan-url` CLI 传入的值）解析 URL 并**剥离所有 `token` 查询参数（含大小写与编码变体）**；仅保留无令牌的基础访问地址，确保渲染产物与 `/download/html` 永远不会携带可用 LAN 令牌。
3. **模板占位符、合规内嵌 JSON 转义与默认标题**：
   - 保持 `__PAGE_TITLE__`、`__STYLE_CSS__`、`__DATA_JSON__`、`__APP_JS__` 单遍正则替换防注入机制不变；同时将 `_safe_inline_json` 中 `<!--` 的转义从非标准 JSON 的 `<\!--` 升级为标准 RFC 8259 JSON 转义 `<\u0021--`（保留 `<\/`、`\u2028`、`\u2029`），既安全阻止 `</script>` / HTML 注释注入，又保证内嵌字符串可直接被标准 `json.loads` 解析。
   - 更新 `SCHEMA_EXAMPLE` 默认版本文案为 `V1｜台本审阅版（独立终审通过）`，补入 `source_id`、`original_file`、`audioSegments` 示例字段。

### 3.4 `serve_review.py` 状态扩展与只读原声切片端点设计

1. **状态结构扩展与原子旧草稿转存（`roughcut-annotated-review-live-state-v2` 完全向后兼容）**
   - 评论记录新增并规范化可选范围字段：`endEntryId`（默认等于 `entryId`）、`entryIds`（去重保序字符串列表）、`rangeLabel`（字符串）；`status` 允许为 `""`。
   - `apply_client_ops` 在新增、更新、变更检测与 `_normalize_loaded_state` 中完整保留上述字段；既有 `drafts`、`clearDrafts`、`upsertDrafts`、`deletedIds`、`baseRev` 冲突与滚动备份逻辑全部保留不变。
   - **新增原子操作 `client_ops.convertDrafts`**：接收列表 `[{entryId, baseRev, commentId, text, quote, status, created, createdTs, endEntryId?, entryIds?, rangeLabel?}]`。在 `self._lock` 内按批次前权威 `_prev_draft_rev(entryId)` 校验：
     - 若 `baseRev < s_rev`（例如另一端已转存、修改或清空该草稿）：登记 `{kind: "draft", action: "convert", entryId, baseRev, server_rev: s_rev, server_value}` 冲突，**既不写入评论也不删除草稿**；
     - 若 `entryId not in drafts_map`（该草稿已被清空且无更新冲突）：视作幂等空操作，绝不额外新增重复评论；
     - 若 `commentId` 为空、已在 `deleted_set` 或 `comments_by_id` 中，或 `text.strip()` 为空：拒绝该条转换（抛出 `ValueError` 返回 `400`），**绝不删除草稿**；
     - 校验全部通过时，在同一锁与同一 `next_rev` 内**原子**写入 `comments_by_id[commentId]`、删除 `drafts_map[entryId]` 并置 `cleared_map[entryId] = next_rev`。
2. **`/download/html` 结构化 JSON 感知脱敏（兼容旧转义，绝不损坏内嵌 JSON）**
   - 抽取共享解析辅助 `_parse_embedded_data_json(raw_json: str) -> Dict[str, Any]`，与既有 `extract_metadata_from_bytes`（`serve_review.py:196`）保持一致，在 `json.loads` 前先还原旧渲染器的 `<\/` 与 `<\!--` 转义（`.replace("<\\/", "</").replace("<\\!--", "<!--")`），确保含 `<!--` 正文的旧快照 100% 可解析。
   - 新增 `_sanitize_html_for_download(html_bytes: bytes, access_token: Optional[str] = None) -> bytes`：
     1. 通过 `DATA_EMBED_RE` 精准定位 `const DATA = {...};` 并调用 `_parse_embedded_data_json` 解析，递归删除任何 `authorized_lan_url` / `authorized_mdns_url` / `authorized_local_url` / `access_token` 键，并对对象内 URL 字段及任意含 `token=` 的字符串值使用 `urllib.parse` 剥离 `token` 查询参数（含大小写与编码变体），再以合规 JSON 转义的 `_safe_inline_json`（使用 `<\u0021--` 与 `<\/`）重新序列化并用 lambda 替换安全写回 `const DATA = <json>;\n`；
     2. 仅对 `const DATA = ...;` 之外的其余 HTML 文本运行定界符安全正则 `([?&])([^=&\s"'<>]+)=([^&\s"'<>#;)]+)` 清洗残余 `token=` 及精确替换当前 `access_token`（含 URL 编码形式），绝不触碰 JSON 闭合引号、花括号或分号；
     3. 下载响应从服务启动时冻结的不可变内存快照生成，保证即使托管含 `<\!--` 与尾字段 `lan_url` 的旧渲染器历史 HTML，下载产物也既无任何会话令牌又 100% 保持标准可解析的内嵌 JSON 与页面可打开性。
3. **只读原声切片端点：`GET /api/audio?package_id=<pkg>&v=<snapshot_sha12>&entry=<entry_id>`**
   - **不可变快照冻结与页面自持 `snapshot_sha12`（`start` 与前台 `serve` 均生效）**：
     - `_run_server_loop` 启动时一次性读取 `snapshot_path.read_bytes()` 冻结为进程内不可变 `raw_snapshot_bytes`（前台 `serve` 亦不再每次请求重读磁盘源 HTML，避免源 HTML 被覆写导致页面与音频索引漂移），计算 `snapshot_sha12 = hashlib.sha256(raw_snapshot_bytes).hexdigest()[:12]`；
     - 启动时同步构造 `served_html_bytes`：在 `</head>` 前（大小写不敏感，缺失时前置）注入 `<meta name="roughcut-snapshot-sha" content="<snapshot_sha12>">`，并在托管 HTML 响应头附加 `X-Roughcut-Snapshot-Sha: <snapshot_sha12>`；`/download/html` 对冻结的 `raw_snapshot_bytes` 执行 `_sanitize_html_for_download` 后下发。
   - **启动参数（`start` 与前台 `serve` 均支持，均为可选，向后兼容）**：
     - `--project <RoughcutProjectDir>`：只读解析 `<project>/project.json` 中的 `sources[]`：
       - `import_mode == "linked"` → 读取 `locator["absolute_path"]`；
       - `import_mode == "copied"` → 读取 **`locator["project_relative_path"]`**（严格对齐 `core/src/roughcut/application/sources.py:70`），并校验解析路径位于 `<project>` 目录之内且无符号链接逃逸；
     - `--media-map <json_path>`：可选显式只读映射表（JSON 对象，键为 `source_id` 或 `source` 显示名，值为媒体文件绝对路径）；
     - `--ffmpeg <path>`：可选显式 FFmpeg 可执行路径；默认发现顺序严格与 `prep_scene_media.py` 一致：**显式 `--ffmpeg` → 环境变量 `ROUGHCUT_FFMPEG` → `~/.roughcut/runtime.json` → `PATH`**；
     - 前台 `serve` 子命令同步支持可选 `--registry-dir`（默认 `~/.roughcut/review-sessions`），统一 `audio_cache` 存放位置。
     - 同会话热切换（`start` 覆盖已有 session）：若命令行未显式覆写 `--project` / `--media-map` / `--ffmpeg`，自动继承 `old_spec` 中的配置，回滚时同样恢复。
   - **全输出写路径隔离（覆盖状态、备份、缓存、快照、日志与 `--ready-json`）**：
     - 除既有 `_assert_not_inside_roughcut_project` 检查外，当提供了 `--project` 或 `--media-map`（含热切换继承后）时，统一校验 `state_path`、`backup_dir`、`registry_dir`（含快照/日志/缓存）以及显式 `--ready-json` **均不得位于任何已映射源素材文件所在目录树之下**，落盘前全部 fail-closed。
   - **白名单与精确快照版本校验**：
     - 启动时计算不可变 HTML 快照的 `snapshot_sha12 = hashlib.sha256(snapshot_bytes).hexdigest()[:12]`，并解析内嵌 `DATA.entries`，仅对 `type in ("同期声", "解说")`、`nonContiguousAudio` 不为 `True`、具备有效起止秒数且能精确唯一匹配白名单源文件的条目登记：`audio_allowlist[entry_id] = { "media_path": Path, "is_copied": bool, "project_root": Optional[Path], "clip_start": max(0.0, core_start - 2.0), "clip_end": min(core_end + 2.0, max(0.0, core_start - 2.0) + 180.0), "truncated": bool }`。
     - `media_path` 匹配优先级：`entry.source_id` → `entry.source`（仅当 `project.json` 中 `display_name` 唯一匹配时）→ `entry.original_file` basename（仅唯一命中时匹配，重名不猜）。
     - **鉴权与版本绑定**：
       1. 严格调用 `self._is_authenticated_non_entry()`（LAN 无 Cookie / `X-Review-Token` 返回 `403`）；
       2. 必须携带 `package_id` 与 `v`（`snapshot_sha12`）查询参数且均匹配当前服务快照，不匹配立即返回 `409 Conflict`（无论换 `package_id` 还是同 `package_id` 覆盖快照均绝不串播）；
       3. `entry` 不在 `audio_allowlist` 返回 `404` JSON；FFmpeg 缺失返回 `503` JSON。
   - **执行期再校验、FFmpeg 进程回收与完整 RFC 9110 单区间 Range 响应**：
     - 每次触发 FFmpeg 切片前再次校验目标文件：真实路径存在、为常规文件（`copied` 素材再次校验 `resolve().relative_to(project_root.resolve())`）。
     - FFmpeg 固定参数：
       - `-nostdin -hide_banner -loglevel error -protocol_whitelist file -ss <clip_start> -t <dur> -i <resolved_media_path> -vn -ac 1 -ar 24000 -c:a aac -b:a 64k -movflags +faststart -f mp4 <tmp_path>`
       - 显式 `-f mp4` 避免 `.tmp` 扩展名导致容器格式识别失败；若当前 FFmpeg 不含 AAC 编码器则回退 `-c:a pcm_s16le -f wav <tmp_path>`（对应 `audio/wav`）。
       - 单进程 `threading.Semaphore(2)` 并发限流 + 按缓存键 per-key lock 去重 + 活跃 FFmpeg 子进程注册表（独立进程组启动，单次超时 `15s`，守护进程 `SIGTERM`/停机退出时统一终止残留 FFmpeg 子进程并清理 `.tmp`）+ 原子 `os.replace(tmp_path, cache_path)`（权限 `0o600`）。
     - 缓存位于 `registry_dir / "audio_cache" / _stable_id_slug(session_key) / _stable_id_slug(package_id)`；单文件上限 `16 MiB`，本会话缓存目录按 mtime LRU 限额 `64 MiB`；`cmd_stop` 清理本会话缓存目录时使用宽容清理（`ignore_errors=True`，兼容 Windows 短暂句柄占用）。
     - **完整单区间 Byte Range 支持（RFC 9110 §14.1.2）**：
       - 常规 GET 返回 `200 OK`、`Accept-Ranges: bytes`、`Content-Length`、`X-Clip-Start`、`X-Clip-End`（若截断附 `X-Audio-Truncated: 1`）；
       - 带 `Range` 头时支持三种标准单区间：`bytes=start-end`（若 `start < total` 且 `end >= total` 按 RFC 9110 合法截断至 `total - 1`）、`bytes=start-`（开区间至文件尾）、`bytes=-suffix`（后缀字节），返回 `206 Partial Content` 与准确 `Content-Range: bytes <first>-<last>/<total>`；仅起点越界（`start >= total`）或语法非法返回 `416 Range Not Satisfiable` 与 `Content-Range: bytes */<total>`（多区间请求按标准回退 `200` 整文件）。
   - **`/api/health` 扩展**：
     - 仅在 `can_see_full`（本机或已鉴权）响应中新增 `"audio_enabled": bool(audio_allowlist and ffmpeg_path)` 与 `"snapshot_sha12": snapshot_sha12`；未鉴权外部探测保持最小脱敏字段不变。

---

## 4. 模块二：`Roughcut / 场记`（`prepare-roughcut`）详细设计

### 4.1 目标文件

- `agent-skill/skills/prepare-roughcut/assets/material-notes.html`
- `agent-skill/skills/prepare-roughcut/scripts/material_notes_bridge.py`
- `agent-skill/skills/prepare-roughcut/SKILL.md`

### 4.2 前端版式与交互定版（`material-notes.html`）

1. **统一视觉与定名**
   - 顶栏：`24×24px` 墨黑胶片图标 + `Roughcut / 场记` + `已整理 X / Y · <保存状态>` + `+ 加机位` + `对轨 N` + `打开目录` + `更多 ▾`（`导入场记 JSON…`、`交给 Agent（复制指令）`、`使用说明`）+ 墨黑主按钮 `导出场记`。
   - 无任何演示数据，保持纯单文件离线零依赖，严格保留既有 HTML 契约（无 `const KNOWN=`、`dialectSuffix=a.dialect?'__方言':''`、`nearbySidecar`、`xml|metadata|sidecars?` 与防改名提醒）。
2. **机位中性命名与「只认收声定主轨」**
   - 左侧栏位移除「主机位 / 副机位」切换按钮，统一中性标签 `机位 1` / `机位 2` / `机位 3`；顶栏新增按钮为 `+ 加机位`。
   - 每个 `sync_group` 记录分边成员 `camera_sides: [[asset_id...], ...]`，通过 `reconcileSyncGroup(group)` 实时计算：
     - **仅 1 边标了「收声」且该边全部成员均标了「收声」**：该边自动成为本组主轨（`main_asset_ids`、`role='main'`），其余边自动成为副轨（`aux_asset_ids`、`role='aux'`）；
     - **若同一边内既有标「收声」又有未标「收声」**（多段连录只标了其中一条）：标出 `partial_audio_side` 警告提示补齐该边「收声」或拆组，防止未标收声的片段混入主轨配对；
     - **绑定前预览与绑定后实时翻转**：右侧对轨卡片实时展示 `主轨(收声) <stem> ↔ 副轨 <stem>`；绑定后随时开关「收声」/「方言」自动翻转主/副轨并 Toast 提醒；
     - **两边均未标「收声」**：暂默认靠前机位作展示主侧（仅用于 NLE 精剪参考，**不进入 Roughcut ASR/对轨交接**），提示「标『收声』可进入 Roughcut 主轨对轨」；
     - **同组 ≥ 2 边均标了「收声」**：标记 `audio_conflict: true`，在文件行、对轨卡片与「已绑定对轨」弹窗醒目展示黄色「双收声冲突」。
3. **「用途」与「景别」自定义标签（完整重载与路由安全契约）**
   - 原有 5 个默认用途标签（`收声 / 方言 / 空镜 / 资料 / 不用`）与 5 个默认景别标签（`远景 / 全景 / 中景 / 近景 / 特写`）锁定不可改删。
   - 两行采用两列网格对齐（`grid-template-columns: 30px minmax(0,1fr)`），末尾提供 `+ 添加` 虚线胶囊原地输入。
   - **样式完全统一**：自定义标签在未选中态和选中态下均与默认标签同款（选中态统一为柔和浅灰底 `#eceef2` + 墨黑粗字 + `#b5bcc6` 边框，并显式限定各 `.on-*` 的 `:hover` 规则彻底杜绝白字撞底）。
   - **简洁交互**：悬停右上角浮出圆形 `×` 删除（绝对定位无抖动）；单击立即应用/取消（DOM 节点在简单开关切换时原位更新不重建，确保双击 100% 稳定）；双击自动还原单击快照并原地编辑重命名（回车同步更新全项目所有素材）；右键弹出 `重命名标签 / 删除标签` 菜单；删已用标签走弹窗确认。
   - **重载与路由安全不变量**：
     - 修复 `ensureProjectDefaults`：保留所有经清洗的非空自定义 `shot_size` 与 `custom_usage_tags` 并自动补录进 `p.custom_tags`，绝不在刷新或导入 JSON 时清空自定义景别；
     - `sanitizeTagLabel` 对自定义用途与自定义景别**统一过滤非法文件名字符并禁止包含或结尾为 `__方言`**，确保未标方言的素材绝不会因为自定义标签意外触发 Core 的 `source_filename_declares_cloud()` 云转录路由；
     - 自定义用途标签（`custom_usage_tags`）可与「收声 / 空镜」自由叠加，**绝不影响 `is_audio_main`（进 Roughcut 转录只认「收声」）**。

### 4.3 `material_notes_bridge.py` 扩展与一致性修复

1. **修复 Core 复制素材定位字段读取（P1 缺陷修复）**
   - `_scan_external_project_references` 在检查 `import_mode == "copied"` 时，按 Core 真实契约优先读取 `locator.get("project_relative_path")`（兼容旧夹具可接受 `locator.get("relative_path")`），避免合法 copied 工程被误报为清单损坏而阻断改名/恢复；同步修正 `test_prepare_roughcut_skill.py` 中测试夹具使用 `project_relative_path`。
2. **统一、一致的「只认收声」归位与冲突 fail-closed 契约**
   - 新增 `_reconcile_sync_groups(notes, assets_by_id)`，统一服务 `inspect`、`_plan_renames`、`_build_material_index` 与 `_compute_target_filename`：
     - 有 `camera_sides` 时按 `camera_sides` 分边；旧版 JSON 无 `camera_sides` 时按 `[main_asset_ids, aux_asset_ids]` 分两方。
     - **三种明确状态**：
       1. **单边全收声（合法 Roughcut 多机位组）**：恰有 1 边含 `is_audio_main == True` 且该边全部成员均为 `is_audio_main == True` → 该边自动归位为有效 `main_asset_ids`，其余边为 `aux_asset_ids`，正常产出 `explicit_source_pairs`（或 `many_to_many_sync_groups`）与 `aux_sync_assets`；保证 `main_asr_assets ∩ aux_sync_assets == ∅` 且所有 `explicit_source_pairs.main_*` 均属于 `main_asr_assets`。
       2. **冲突组（`sync_audio_conflicts`）**：① 同组 ≥ 2 边均含 `is_audio_main == True`（`dual_audio_sides`），或 ② 某一边内既有 `is_audio_main == True` 又有 `is_audio_main == False`（`partial_audio_side`）。
       3. **无收声组（非 ASR 多机位参考，如空镜对轨）**：组内无任何 `is_audio_main == True` → 保留在顶层 `sync_groups` 供 NLE 精剪参考，**不写入 `derived_roughcut_handoff.explicit_source_pairs` / `aux_sync_assets` / `many_to_many_sync_groups`**，避免把无 ASR 主轨的组送进 Roughcut Core 触发拒绝。
   - **全命令一致 fail-closed 与恢复/回滚全路径闭合**：
     - `inspect`：返回 `sync_audio_conflicts`；非空时 `rename_eligible = False`。
     - `build-index` 与 `apply-rename`：若 `sync_audio_conflicts` 非空，**两者均 fail-closed 返回 `error_code = "sync_audio_conflict"`**，拒绝发布矛盾的 `material_index.json` 或改名。`apply-rename` 写出 `rename_journal.json` 与 `rename_map.json` 时同时记录规范化 JSON 的 `notes_sha256`（`sha256(json.dumps(notes, sort_keys=True, ensure_ascii=False, separators=(",", ":")))`）。
     - `recover-rename`（**同时覆盖 `--mode complete` 与 `--mode reconcile-index`**）：在 `_tx_lock` 内、**早于任何磁盘移动、日志状态改写或索引写入之前**统一执行前置校验：
       1. 若传入 `--notes` 存在 `sync_audio_conflicts`，立即 fail-closed 返回 `error_code = "sync_audio_conflict"`；
       2. 若日志含 `notes_sha256`（新版日志）：强校验传入 `--notes` 的规范化 SHA-256 与日志 `notes_sha256` 完全一致，不一致立即返回 `error_code = "journal_notes_mismatch"`；
       3. 若日志不含 `notes_sha256`（升级前遗留的旧版 v2 日志，兼容既有恢复事务与 `test_prepare_roughcut_skill.py:454,517`）：按**身份与语义角色兼容规则**校验：① 每条日志 `entry["asset_id"]` 必须存在于传入 `--notes` 且 `old_relative_path` 匹配；② 日志 `new_relative_path` 文件名中的语义标记（`-主轨` / `-副轨` / `-收声` / `__方言`）须与传入 `--notes` 经 `_reconcile_sync_groups` 归位后的 `role`、`is_audio_main`、`dialect` 一致（否则返回 `error_code = "journal_notes_mismatch"`）；通过后继续完成文件恢复与索引发布，但在 CLI 返回与 `material_index.json` 中显式标记 `"legacy_notes_unverified": true` 及 `warnings: ["legacy_journal_missing_notes_sha256"]`，并将 `derived_roughcut_handoff` 中的 `explicit_source_pairs` 与 `many_to_many_sync_groups` 的 `confirmation` 降级标为 `"needs_reconfirmation"`（而非 `"user_explicit"`），交由下游现有素材确认环节一并复核后再作为已确认配对交接（无需新增确认轮次，对升级前无摘要旧日志不做同角色换配的事后证明）。
       4. 通过上述校验后再执行既有 `hardlink_dual_path_present`（`reconcile-index`）、`external_refs_unconfirmed` / 外部工程引用扫描（`complete`）、剩余移动与索引发布。
     - `rollback-rename`：始终优先把磁盘文件安全还原回原始路径并更新 `rename_journal.json` / `rename_map.json`（绝不因场记冲突而卡死文件回滚）；文件还原后的索引发布分两种情况单独校验交接依据：
       1. 若存在可用 `--notes`（或日志记录的 `notes_path`）：若该 notes 无 `sync_audio_conflicts`，按还原后的真实磁盘路径重新发布干净的 `material_index.json`；若该 notes 含 `sync_audio_conflicts`，则**拒绝发布矛盾交接**——将既有 `material_index.json` 中路径同步修补回原始路径并清空 `derived_roughcut_handoff = None`（附 `handoff_blocked_reason = "sync_audio_conflict"` 与 `sync_audio_conflicts`），同时在回滚返回结果中标明 `index_warning`（磁盘文件已成功回滚，交接已阻断待修正）；
       2. 若无 `--notes` 仅走 `_republish_existing_index_after_rollback` 修补既有 `material_index.json` 路径：修补路径后校验 `main_asr_assets ∩ aux_sync_assets == ∅` 且所有 `explicit_source_pairs` 主轨均属于 `main_asr_assets`，发现任何矛盾同样清空 `derived_roughcut_handoff = None` 并标注 `handoff_blocked_reason = "invalid_legacy_handoff"` 与 `index_warning`，绝不悄悄重发矛盾交接。
3. **整条命名清洗对齐与 `__方言` 路由防误触**
   - 前端 `material-notes.html` 的 `buildPredictedName` 对 **`content_label`、自定义 `shot_size` 与 `custom_usage_tags`** 统一套用与后端 `_sanitize_label` 完全一致的非法字符清除与空白压缩规则（杜绝 `采访:第一段` 预览带冒号而实际改名删冒号的差异），并禁止自定义标签包含或结尾为 `__方言`；同时后端 `_compute_target_filename` 生成最终 `candidate` 后二次断言：当 `dialect is False` 时 `not Path(candidate).stem.endswith("__方言")`，从结构上彻底杜绝误触发云端转录。
   - `_compute_target_filename` 与前端 `buildPredictedName` 保持字节级一致顺序：`shot_size` → `custom_usage_tags` → `收声` → `主轨/副轨/空镜` → `__方言`。
   - `material_index.json` 顶层透传清洗后的 `custom_tags`，每条素材记录透传 `custom_usage_tags`（默认 `[]`）。

---

## 5. 模块三：跨 Skill 文档与路由协同

严格遵守 `scripts/validate_agent_skills.py` 三行 YAML frontmatter、本地引用与宿主中立校验：

- `agent-skill/skills/roughcut/SKILL.md`：description 与路由项补充「场记」「台本」「审台本」。
- `agent-skill/skills/prepare-roughcut/SKILL.md`：主称更新为 `Roughcut / 场记`（兼容「素材整理 / 素材备注台」），补充「只认收声定主轨」、双收声/半边收声冲突 fail-closed 处理与自定义标签说明。
- `agent-skill/skills/script-roughcut/SKILL.md` 与 `references/roughcut-bridge.md`：主称更新为 `Roughcut / 台本`（兼容「初稿 / 互动审阅页」），说明 `serve_review.py start --project <project_dir>` 开启只读原声试听、零草稿态实时保存、跨段批注回读与「批准前需确认各端均显示已保存且无冲突」。
- `agent-skill/skills/roughcut-basics/SKILL.md`：在只读 FFmpeg 豁免条款中并列写入 `serve_review.py` 只读原声试听切片边界（严格位于项目与源素材之外，不替代代理或导出）；同时在现有素材范围确认步骤补充 1 条读取规则——若 `material_index.json` 含 `legacy_notes_unverified: true` 或配对的 `confirmation != "user_explicit"`，在现有素材确认中将对应多机位配对一并列为待复核，待用户确认后再作为已确认配对交接（不新增确认轮次），保持 `test_agent_skill.py` 所有既有断言不变。
- `agent-skill/skills/create-roughcut/SKILL.md`：第 8 步补充传 `--project` 启动台本审阅服务开启原声试听；第 9 步同步“确认各审阅端已显示已保存、实时存档无未处理批注或残留旧草稿”核验口径。

---

## 6. 验证与测试计划

### 6.1 新增与回归自动化测试

1. **`core/tests/packaging/test_script_roughcut_skill.py`**
   - 保留全部既有测试全绿，并将原 Node VM 多冲突恢复用例（原点击 `#save` 两次）平滑迁移到新版「保留本端冲突 → 原地落为正式批注」交互，完整保留「连续保留两条不同冲突批注均不丢并进入导出」与跨标签恢复保护断言；同时补测跨段范围字段（`endEntryId` / `entryIds` / `rangeLabel`）在 `makeConflictKey`、JSON 导入导出与跨标签恢复中的完整保留。
   - 新增测试：
     - **离线 HTML 零令牌零绝对路径与旧转义 JSON 完整性**：`render_review_page.py` 自动清洗绝对路径 `original_file`、剥离 `--lan-url` 与 JSON 中的 `token=` 及 `authorized_*`；`/download/html` 对同时包含旧版 `<\!--` 转义正文与尾字段 `"lan_url": "http://.../?token=SECRET"` 的历史 HTML 脱敏后，响应中不含任何活跃/历史令牌，且 `DATA_EMBED_RE` 提取的内嵌 `const DATA = {...};` 可被标准 `json.loads` 与 `extract_metadata_from_bytes` 双重成功解析；
     - **批注、删除撤销与旧草稿全路径转存边界**：跨段范围批注（`endEntryId` / `entryIds` / `rangeLabel`）与空 `status` 批注通过 `/api/state` 合并、持久化及冲突检测；已同步删除后的撤销改用新 ID 成功落盘不被墓碑吞掉；`client_ops.convertDrafts` 原子转存服务端旧草稿（单端一步建评清稿、双端并发仅成功一次无重复、冲突/失败绝不清稿、删评后重导再转存用新 ID 不被墓碑吞掉），同时在 Node VM 覆盖离线 `file://` 本地旧草稿一键转存与在线 `importJson` 带入旧 `drafts` 转存两条前端路径；
     - **划词双端 Range 与 `Text` 节点安全（Node VM）**：验证正向拖选、反向拖选、起止节点为 `Text` 节点及同卡跨 `[data-seg-idx]` 选区均零异常且产出一致的 `[minStart, maxEnd]`；跨卡选区优雅隐藏「听选区」；
     - **`/api/audio` 契约、页面自持快照版本与安全测试**：
       - 纯 Python 单元测试（不依赖外部 FFmpeg，确保 Windows CI `W4` 步骤在安装 Node/FFmpeg 前亦 100% 实跑）：验证 `project.json` 同时解析 `linked` (`absolute_path`) 与 `copied` (`project_relative_path`)、托管页面内嵌 `<meta name="roughcut-snapshot-sha">` 且前台 `serve` 覆盖源 HTML 不漂移、LAN 未鉴权 `403`、热切换后旧 `package_id` 或旧 `snapshot_sha12` 返回 `409`（含 V1 送达后即热切换 V2 再探测 `/api/health` 场景）、非白名单 `entry` 返回 `404`、三种 RFC 9110 单区间 Range（`bytes=0-15`、`bytes=10-`、`bytes=-8`）返回 `206` 与越界返回 `416`、写路径隔离拒绝把状态/缓存/日志/`--ready-json` 放入源素材目录或 Roughcut 项目目录、热切换继承与回滚恢复、`stop` 清理缓存；
       - 真实 FFmpeg 端到端转码测试（本机及装有 FFmpeg 环境实跑）：使用 FFmpeg 生成极短合成音频，验证 `-protocol_whitelist file` + `-f mp4` `.tmp` 原子落盘生成可播 `.m4a` 并通过 `206` Range 读取，源文件缺失返回 `404`，未配置媒体映射时 `/api/health` 返回 `audio_enabled: false`。
   - **关于 Windows CI（`windows-core-quick.yml`）的说明**：`W4` 步骤先于 `setup-node` 与 FFmpeg 配置运行，因此纯 Python `/api/audio` 与协议测试在 `W4` 必定实跑；若需在 Windows CI 也实跑 Node VM 断言，保持既有 `shutil.which("node")` 兼容（不修改 `.github/workflows/windows-core-quick.yml` 除非确认需要；本机 macOS 实跑全量 Node + FFmpeg 覆盖）。
2. **`core/tests/packaging/test_prepare_roughcut_skill.py`**
   - 保留全部既有测试全绿，并将既有 `copied` 夹具修正为 Core 真实字段 `project_relative_path`（同时补测旧字段兼容）。
   - 新增测试：
     - 机位 2（副侧）标「收声」时，`inspect` / `build-index` / `apply-rename` 自动翻转该组主/副轨（验证 `main_asr_assets ∩ aux_sync_assets == ∅`、`explicit_source_pairs.main_*` 精确为收声素材、重命名为 `-收声-主轨` 与 `-副轨`）；
     - 无收声对轨组保留在 `sync_groups` 但不进入 `derived_roughcut_handoff.explicit_source_pairs` / `aux_sync_assets`；
     - 双边均标「收声」或同边仅部分标「收声」时：`inspect` 报告 `sync_audio_conflicts` 且 `rename_eligible=False`，**`build-index`、`apply-rename`、`recover-rename`（`complete` 与 `reconcile-index`）均在动磁盘前 fail-closed 返回 `sync_audio_conflict`**；换入不同场记的 `recover-rename`（`complete` 与 `reconcile-index`）在动磁盘前返回 `journal_notes_mismatch`；不含 `notes_sha256` 的既有 v2 日志夹具仍可正常完成恢复；`rollback-rename` 始终优先安全还原原文件且在含冲突 `--notes` 或旧矛盾索引场景下清空 `derived_roughcut_handoff` 绝不重发矛盾交接；
     - 自定义用途与自定义景别标签（含非法字符与 `__方言` 防误触测试）：验证前端 `material-notes.html`（通过 Node VM 验证 `ensureProjectDefaults` 重载不丢自定义景别、`buildPredictedName` 预测值）与 `material_notes_bridge.py` (`_compute_target_filename`) 对同一组输入输出**完全一致**的文件名，且未标方言素材的最终文件名 `source_filename_declares_cloud(...) is False`。

### 6.2 必跑验证命令

```sh
python3 scripts/validate_agent_skills.py --check
python3 scripts/build_host_package.py --check
node --check agent-skill/skills/script-roughcut/assets/review_app.js
python3 -m pytest \
  core/tests/packaging/test_script_roughcut_skill.py \
  core/tests/packaging/test_prepare_roughcut_skill.py \
  core/tests/packaging/test_agent_skill.py \
  core/tests/packaging/test_codex_integration.py \
  core/tests/packaging/test_workbuddy_integration.py
git diff --stat core/src/roughcut/ review-ui/
```
