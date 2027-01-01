---
name: prepare-roughcut
description: Optional pre-import media organization and offline Roughcut / 场记 workbench for Roughcut. Use when the user asks to organize footage first, open Roughcut / 场记 (场记 / 整理素材 / 素材备注台), consume an exported local-material-notes JSON, optionally apply reversible video renaming, or build material_index.json before starting roughcut import.
---

# Prepare Roughcut Media (`prepare-roughcut` · `Roughcut / 场记`)

本 Skill 是 `roughcut` 总入口下的**可选前置素材整理模块**（主称 `Roughcut / 场记`，兼容“素材整理 / 素材备注台”），服务于「进入 Roughcut 粗剪项目之前」的看片场记、主副机位文件级配对分组、可选可逆重命名与全库素材索引产出。场记阶段仅记录**文件级配对关系**（`sync_groups` / `explicit_source_pairs`），不计算也不存储时间偏移量；真正的**声音帧级对轨**在后续 Roughcut 采用粗剪（`adopt_roughcut`）后由 Core 自动执行。本 Skill 不新增对外斜杠命令，也不新增 Core 确认门。

开始涉及 Roughcut 协议字段或后续导入衔接时，始终以 `references/tool-contract.md` 为准；本阶段**不创建 Roughcut 项目、不调用 `source_add`、不启动转录、不上传任何素材**。

## 入口 A：用户想先看片整理素材（打开 `Roughcut / 场记`）

当用户说“打开场记 / 先整理素材 / 打开素材备注台 / 给素材做备注和对轨”时：

1. 告诉用户本 Skill 内置了单文件离线版 `assets/material-notes.html`（`Roughcut / 场记`，仅在存放素材的本机浏览器中离线打开，不上传文件、不修改原片、不做跨局域网远程视频流）。
2. 提供 `assets/material-notes.html` 的本地路径（本机交互环境可直接用系统默认浏览器打开该文件）。
3. 简明提醒 4 个要点：
   - 填写「素材根目录」真实绝对路径，使用 1–3 栏中性机位（`机位 1 / 2 / 3`，可点 `+ 加机位`）绑定对轨；**只认「收声」定本组主轨**——同一对轨组中，恰有一边全部成员标了「收声」时，该边自动成为本组主轨，其余边自动成为副轨；两边都未标「收声」的组仅作精剪参考，不进入 Roughcut ASR/对轨交接；若两边均标了「收声」（`dual_audio_sides`）或同边仅部分标了「收声」（`partial_audio_side`），页面会醒目报黄提醒先修正再导出；
   - 进文件名的规范标签支持内容短名、内置用途（`收声 / 方言 / 空镜 / 资料 / 不用`）、内置景别（`远景 / 全景 / 中景 / 近景 / 特写`），以及末尾 `+ 添加` 的**自定义用途与自定义景别标签**（悬停右上角 `×` 删除、双击或右键重命名；自定义用途可与收声/空镜叠加且绝不影响转录范围，禁止含 `__方言` 以防误触发云端转录）；
   - 同级 `XML/`（或 `xml` / `metadata` / `sidecar`）子目录内的伴随 `.XML` 会被页面自动读取用于拍摄时间排序，无需混放回视频目录；
   - 详细口述写在「详细备注」区（不进文件名），整理完点「导出场记」得到 `local-material-notes` JSON 并交给 Agent。对于**带同期声的现场素材**，建议在详细备注开头先标明**主观情绪与现场氛围主标签**（如 `平静` / `欢快` / `兴奋高昂` / `紧张对抗` / `哽咽动容` / `温情松弛` 等），音频能量或语态（如低声克制、高亢呐喊）仅在音量与台词字面语义可能反差时作为辅证；跨机位或跨子目录出现同名文件时，依赖 `material_index.json` 保留的完整相对目录＋文件名（如 `CamB/C0001.MP4`）消歧，不在备注里只写裸文件名。

## 可选前置：批量视频视觉粗索引（两层漏斗第 1 层）

当项目包含较多动态现场、副机位或空镜/B-roll，用户希望在进入台本或精剪前快速建立可检索的画面索引时，可按 `references/video-perception-guide.md` 执行轻量化 **V2 视频视觉粗索引**（产出项目外/整理目录内的 `perception_results.jsonl`）：
- **范围与并行**：优先覆盖非坐谈现场与空镜，每批严格 `10–15` 条、最多 `4` 组并行只读处理，开跑前配 3–5 行极简人物衣着卡与 3–4 条校准锚点；
- **V2 子片段规范**：废除 1–5 综合打分；`>= 12–15 秒` 或含动作/运镜/干站转折的长镜头必须拆出精确子起止秒数（杜绝 `00:00–全长` 笼统打标），每段先写客观 `reason` 再从 **6 选 1 事实主标签**（`情绪瞬间` / `现场金句` / `核心动作` / `纯空镜环境` / `干站/等开拍` / `废段NG`）中择一，技术瑕疵独立记入 `tech_notes` 绝不误杀纪实金料；
- **模型中立无阻降级**：支持 L1（原生音视频）→ L2（时间戳故事板）→ L3（纯文本跳过，直用人工场记备注），绝不阻塞流程；所有拟入选镜头进入台本或精剪前仍须走第 2 层实看核验。

## 入口 B：用户交来导出的 `local-material-notes` JSON

按以下 6 步严格执行，所有磁盘校验与文件操作均通过 `scripts/material_notes_bridge.py` 完成（零第三方依赖，纯 Python 标准库）：

### 第 1 步：只读核验、收声冲突检查与外部工程引用扫描

运行：

```sh
python3 "<skill-dir>/scripts/material_notes_bridge.py" inspect \
  --notes "<notes.json>" \
  [--root "<用户补充的绝对目录>"] \
  [--known-projects-root "<额外已知Roughcut工程目录>"]
```

如实向用户汇报：
- 总素材数、主收声数（含方言条数）、副机位数、显式对轨数、多主多副组池数、空镜/资料/不用数，以及自定义标签（如有）；
- `sync_audio_conflicts`（双收声 `dual_audio_sides` 或半边收声 `partial_audio_side` 冲突）：**若非空，`rename_eligible` 自动为 `false`，`build-index`、`apply-rename` 与 `recover-rename` 均会 fail-closed 返回 `sync_audio_conflict`**，必须先请用户在 `Roughcut / 场记` 中修正收声标记并重新导出后再继续；
- 缺失或大小不匹配的文件（原样保留并报告，绝不用同名文件替代）；
- 检测到的同级目录或 `XML/` 子目录伴随文件；
- `project_markers_in_root` 与 `external_project_references` 扫描结果。

### 第 2 步：处理留空内容短名的条目（如有）

若 `needs_agent_content_summary` 非空（用户只写了详细备注 `user_note`、留空了 `content_label`）：
- 从每条 `user_note` 提炼 4–8 字精简内容短名，先输出「旧文件名 → 建议新文件名」对照表请用户确认；
- 确认后写入临时 `summary_map.json` 传给后续 `--summary-map`，绝不擅自把长句口述塞进文件名。

### 第 3 步：明确二选一与外部引用红线

在执行任何磁盘改名之前，必须核对以下前置条件，并在**同一次简洁确认**中请用户确认是否已被其他剪辑工程引用及作出明确二选一：

- **禁止改名情形**（满足任一条即禁止重命名原文件，仅提供「仅生成索引」）：
  1. `inspect` 在根目录发现 Roughcut 项目标记（如 `project.json`）或在已知 Roughcut 工作区命中任何 `linked` 外部引用，或存在无法读取/校验的已知项目清单（`unreadable_project_manifests` 非空）；
  2. 用户无法确认这批素材尚未导入现有 Roughcut / 达芬奇 / FCP 等剪辑工程；
  3. 目标文件系统不支持内核级原子无覆盖改名原语（脚本返回 `no_atomic_noclobber_primitive`）。
- **明确二选一**（未命中禁止改名情形时，只提供以下两个选择）：
  - **选项 1（仅生成索引，不改硬盘原文件名）**：
    - 执行 `build-index`，零文件修改，在 `<root>/素材整理结果/` 原子产出 `material_index.json`。
  - **选项 2（重命名原视频文件并生成索引）**：
    1. 先执行 `apply-rename --dry-run` 展示精确「旧路径 → 新路径」对照表（仅改视频文件；保留原相机编号前缀；方言后缀严格位于扩展名前末尾 `__方言` 以原生对接 Roughcut 云端转录；不动同级或 `XML/` 子目录的伴随文件；保留 `reject` 与未填内容短名的 `archive` 原名；绝不删除任何文件）；
    2. 取得用户确认这批素材尚未导入现有剪辑工程并明确选择重命名后，带 `--confirm-no-external-refs` 执行 `apply-rename`，在 `<root>/素材整理结果/` 原子产出 `rename_journal.json`、`rename_map.json` 与路径已同步更新的 `material_index.json`。
- **严禁额外要求备份原素材**：`scripts/material_notes_bridge.py` 仅做同目录无覆盖重命名，并已内置写前日志（`rename_journal.json`）、文件指纹校验与 `rollback-rename` 一键还原；只要未命中上述禁止改名情形、且用户已确认无外部工程引用并明确选择重命名，**必须直接按流程执行，严禁额外要求用户“先备份/拷贝原素材”或以“未备份”为由拒绝重命名、强制降级为仅生成索引**。

### 第 4 步：中断恢复与可逆回滚边界

- 若改名过程意外中断（例如 Windows 上有浏览器预览页或播放器正占用待改名视频导致文件锁报错），**无需备份原素材**；先请用户关闭占用文件的页面或播放器，再按 `<root>/素材整理结果/rename_journal.json` 中的 `state` 精确处理：
  - 若 `state == "aborted_no_changes"`（零文件变动），可直接重新执行 `apply-rename`（同样遵守外部引用确认与 `--confirm-no-external-refs`）；
  - 若 `state == "in_progress"`（写前日志已开启，可能已有部分文件完成改名或尚未开始首个改名；直接重跑 `apply-rename` 会被事务保护拒绝），按用户意图调用 `recover-rename --journal <rename_journal.json> --notes <notes.json> --mode complete|reconcile-index` 或 `rollback-rename`：
  - `--mode reconcile-index` 不移动任何媒体，仅按磁盘实况重建一致的 `rename_map.json` 与 `material_index.json`（若存在硬链中断双路径会显式报错不擅自删文件）；
  - `--mode complete` 与 `rollback-rename`（非 `--dry-run`）均会移动磁盘媒体，**必须重新执行外部项目引用扫描并要求用户再次确认（`--confirm-no-external-refs`）**；
  - `rollback-rename` 还原后会同步重新发布反映真实磁盘路径的 `material_index.json` 与 `rename_map.json`。

### 第 5 步：多主多副组池交接说明

若 `many_to_many_sync_groups` 非空：
- 如实列出每组的当前真实磁盘路径（改名或回滚后均为同步更新后的真实路径）；
- 明确告知用户：进入 Roughcut 导入后，会在多机位分组确认环节由用户在该组池内显式指定精确 `source_pairs`，Agent 绝不凭时间或序号猜测配对。

### 第 6 步：交付整理结果与防改名锁定提醒

交付产出文件路径与关键统计后，向用户明确说明：场记已保存的是**文件级主副机位配对关系**（非声音时间偏移），真正的声音帧级对轨会在进入 Roughcut 并采用粗剪后由 Core 自动执行；同时**必须醒目提示用户**：

> **提醒：素材整理完成后，进入 Roughcut 粗剪起请勿再手动重命名或移动硬盘中的原素材文件，以免导致后续粗剪工程、对轨或 NLE 导出断链。**

本轮整理至此结束，等待用户后续发出“用整理结果开始粗剪”等明确指令后再转交 `roughcut-basics` 与 `create-roughcut`。
