# NLE Handoff 生产契约


This contract defines the production handoff projection and export boundary. FCPXML 1.14 has been exercised with Final Cut Pro 12.3 on macOS; FCP7 XML/xmeml v5 has been exercised with Adobe Premiere Pro 14.1.0 Build 116 on Windows. Those are historical application results. The 50p writer policy below is covered by synthetic XML readback and awaits the MacBook Pro application matrix. Vendor XML is not Core timeline truth.

## 1. 唯一生产数据流

```text
Adopted Edit Decision
  + original SourceAssets
  + project timebase / RationalRate
  + exact deliverable Alignment Artifact（仅多机位）
        ↓
  immutable in-memory NleHandoffTimeline
        ├─ roughcut_fcpxml_1_14 writer
        └─ roughcut_fcp7_xml_xmeml_v5 writer
```

`NleHandoffTimeline` 只存在于一次 prepare/write 调用的内存中，不写入新的
canonical Project JSON、Timeline artifact 或 vendor-neutral 文件。它不是新的编辑
真相、内部 NLE 或通用 NLE framework。

### 2.1 Core truth

- 内容剪辑唯一真相：当前 exact Adopted Edit Decision。
- 媒体唯一真相：当前 Project 中的 original SourceAsset 与其 locator/fingerprint。
- 时间基准：Project `timebase` 和 `frame_rate`，核心计算始终使用整数 ticks 与
  `RationalRate`，不使用 float 秒。
- 多机位同步唯一真相：当前 Project/run 可验证的 exact deliverable Alignment
  Artifact。M4 不重新对齐、估 offset、从 MP4/parallel MP4 反推，或建立第二套 mapping。
- 单机位不读取、创建、补齐或伪造 Alignment。

### 2.2 最小 in-memory representation

生产表示由 frozen dataclasses 组成：

- `NleHandoffTimeline`：Project ID、`timebase`、`RationalRate`、项目宽高、音频采样率、
  总 duration ticks、ordered logical tracks。
- `NleHandoffTrack`：stable `track_id`、camera identity、`main|auxiliary` role、
  video/audio capabilities，以及按 timeline 顺序排列的 clip/gap items。
- `NleHandoffClip`：logical clip ID、SourceAsset ID、已验证的 original locator、
  source/timeline 半开区间、camera/track identity、video/audio capabilities、稳定
  A/V link identity，以及直接从 SourceAsset.probe 携带的 source width/height、nominal frame rate、VFR 标志和 audio sample rate。
  这些字段只存在于 transient handoff model；重复引用同一 Source 时由 Timeline 统一校验一致性。
- `NleHandoffGap`：stable gap identity、所属 track/camera、timeline 半开区间；它表示
  明确 absence，不携带黑媒体。

主轨每个 Decision clip 恰好生成一个 handoff clip，顺序完全一致，timeline 从 0
按整数 duration 累计。单机位保留每个 SourceAsset 原有 video/audio relationship。

这条 1:1 规则继续适用于 canonical handoff projection。两个 writer 在序列化前另做
瞬时片段组织（`contiguous_serialized_source_mapping_v2`），不回写 Decision、handoff 输入或
preview/render：只消除同素材、源区间严格相接且所有播放属性兼容的冗余切点。每条
auxiliary track 在切点两侧必须各有一个完整覆盖对应主片的兼容 clip；缺失、局部覆盖、
映射变化或媒体能力变化均保留主副轨切点。不会跨越已跳过的源间隙，不做停顿或重说
识别，也不推断段落边界；即使片段源于不同文字选段，完全连续的播放映射也可以合并。

组织前先按各格式既有规则验证所有原片。FCPXML 比较源起点量化、绝对 timeline 边界
和 connected offset 实际挂接后的播放区间；FCP7 依据 writer 的 frame 字段与
`mixedratesoffset` 读回实际源起点和 sequence frame。只有候选重新投影后，各轨道所有原子区间的源素材、源播放映射和
实际输出范围均完全不变，才消除切点。canonical 零间隙但导出量化产生 gap/overlap 的
切点保留。副轨重挂接不改变 source origin 或同步。合并块保留首个原片 ID 和 A/V link
identity，全部原片 ID 按顺序以逗号分隔写入 note/lognote 的首字段。

批准 request hash 绑定 `clip_organization_policy`、
`export_timing_policy=frame_projection_and_audio_v4` 和 Project 帧率快照。时序策略 v3、v2、
组织策略 v1 及此前未写策略字段的历史回执按各自的 hash 前像和既有输出校验。相同 action 的幂等读回校验源快照、已采用决定、
对轨和字节哈希，跳过 writer。重新序列化用新的 action 和目标文件。Receipt schema
和公开 exporter profile 名称保持原版本。

多机位主轨仍完全来自 Decision；每个 auxiliary track 只把 Alignment 的 `mapped`
interval 投影为 original-source clip。`missing`、`uncertain`、`conflict` 及其余未映射
补集均生成 gap。不能可靠映射时不猜测、不插值、不自动补齐、不生成黑色视频或数字静音。
auxiliary audio 组件保留为可编辑参考声，默认禁用。副画面保持启用。

未配音解说占位的唯一真相是已确认 Content Draft 编译出的 `narration_placeholder` clip：
它在主轨和每个 auxiliary track 的相同 timeline 区间投影为同一个项目管理的生成媒体
（普通 H.264/AAC 文件），因此主轨仍无 gap、主副轨时段一致。导出准备阶段读取（必要时
幂等生成）该媒体并校验记录、fingerprint 与时长；缺失或篡改时 fail closed，不发布成功
的 XML/receipt。

交付时把每个被引用的生成媒体复制到 destination 同级的
`<destination stem>_placeholder_media/` companion 目录（同内容已存在且 hash 一致时复用，
不同内容 fail closed），XML 的 locator 指向交付后的 companion 路径；receipt 可携带
可选 `placeholder_media` 绑定（`media_id/media_version/content_sha256/locator_hash/
duration_ticks`），request hash 与 receipt readback 都覆盖它。无解说或解说已 recorded 的
项目不生成占位媒体、不附带任何新增 companion 文件。

## 3. Frozen exporter profiles

只有以下两个 production profile：

| route | profile | output | status |
|---|---|---|---|
| `fcpxml` | `roughcut_fcpxml_1_14` | `.fcpxml` | 结构继承 FCP 12.3 Spike 修正；不泛化为其他 NLE/version verified |
| `fcp7_xml` | `roughcut_fcp7_xml_xmeml_v5` | `.xml` | xmeml v5 正式 writer；既有 Windows Premiere 14.1.0 Build 116 acceptance PASS；不扩展到其他版本/平台 |

用户不能选择其他 FCPXML 版本、xmeml 版本、编码器、lane、track 或 XML tuning。
两条 writer 共享同一个 projection；writer 不读取 ProjectStore、WorkflowStore、
AlignmentStore、Decision 文件或 ParallelRender artifact。

两种格式的时间线片段显示名称均使用 handoff clip 的 `source_display_name`
（来自 `SourceAsset.display_name`），与素材资源显示名称一致；同一素材的多次引用
保留同一显示名称。原内部标识串
`logical_clip_id | camera_id | source_id` 写入 FCPXML `asset-clip/note`（首个子元素）
或 FCP7 `clipitem/logginginfo/lognote`，不再作为显示名称。原有 source ID、资源引用、
clipitem ID 和 A/V links 保持不变。

### 3.1 FCPXML 1.14

- 根元素为 `fcpxml version="1.14"`，资源通过 `asset` + `media-rep kind="original-media"`
  引用 SourceAsset locator。
- 新 `approve_nle_export` 在验证源指纹、拒绝已有目标之后，对每个被引用的 original
  source（包括 audio-only）执行一次有界、只读的结构探测。结果仅存在内存中：
  `known_origin`（含标准时间码的已知零或非零起点）、`confirmed_absent`（支持的结构中
  确认无标准时间码，显式零）、`unknown`（短文件或尚未识别的封装）、`unsupported`
  （已识别但未支持、损坏或歧义的结构）。后两者不携带 ticks，也不能默认转为 0。
  仅前两者写入 handoff clip 的 `source_timecode_origin_ticks`；由应用拥有和验证的生成
  占位媒体单独保持显式 0。不使用文件名、扩展名、厂商品牌、私有 RTMD、ffprobe tags 或
  container start 推断 Final Cut 时间码。探测直接读取文件，不启动外部媒体程序；若未来
  采用外部工具，仍须通过现有 runtime binding，并有独立的 Final Cut 坐标证据。
- 可选 `target_nle` 接受 `final_cut`（默认）和 `davinci_resolve`。Final Cut 沿用
  既有源起点，包括无标准 tmcd 的 Sony RTMD 封装使用零起点。达芬奇目标同样先校验
  标准 `tmcd` 轨；若容器同时存在标准 `tmcd` 与 Sony `rtmd`，双方均须校验且起点必须一致
  （否则返回结构化错误）；仅在无标准 `tmcd` 轨时识别受支持的 ISO BMFF `rtmd` 样本描述，
  从第一条本地样本读取内嵌时码并按已验证的整数源帧率转换非 drop-frame 起点。两条导出
  路线使用同一起点。缺损或歧义的 RTMD 返回结构化错误；既无标准 `tmcd` 又无 RTMD 的受支持
  容器使用确认无时码后的零起点。
- 达芬奇请求的 `request_hash` 另绑定 `target_nle` 和
  `source_origin_policy=sony_rtmd_first_sample_v1`。历史回执按默认目标读回。同一
  action 从一个目标改到另一个目标会报冲突，切换目标需使用新 action 和目标路径。
- 支持边界与失败行为见下表。这里的“支持”指安全的 origin 解析规则与合成回归，
  不扩展本文开头的 target-NLE/version 实机验收声明。任何 unknown/unsupported 会在
  发布 XML/receipt 前终止，错误码分别是 `nle_export_source_timecode_unknown` 与
  `nle_export_source_timecode_unsupported`，消息含 source 显示名、ID、状态和精确原因。

| source structure（按字节结构，不按扩展名） | 新 FCPXML origin 行为 | 边界 |
|---|---|---|
| 非 fragmented QuickTime / ISO BMFF，包含 vide/soun track 与有效 stsd，无标准时间码 | `confirmed_absent`, 0 | 每条 track 均须为支持的 handler/description 和已验证 self-contained data reference；实际 A/V 类型匹配 SourceAsset probe；支持的 A/V sample codes 由 adapter 的明确集合限定，未知 entry 不充当无时间码证据 |
| 同上，额外有私有 RTMD metadata track | `confirmed_absent`, 0 | RTMD 不作为 Final Cut origin；单独 metadata track 不能冒充正常 A/V movie |
| 一个 `tmcd` handler、一个 32-bit `tmcd` sample、单个本地 chunk | `known_origin`, exact ticks | 一个 sample description（data_reference_index=1）；minf/dinf/dref 恰好一个本地引用；stco/co64；非负计数；缺省或单项恒等 edit list；rate 精确等于源 nominal rate，或非 drop-frame 50p 视频搭配 25 fps tmcd；ticks 精确可表示 |
| `tc64` sample、多个 TC tracks/samples、移位 edits、外部引用、复杂 mapping、未知 handler/sample code、fragmented movie 或损坏 atom | `unsupported` | 正式 tc64 格式尚未实现；绝不能因缺少 tmcd sample 而判为 confirmed_absent |
| audio-only QuickTime / MP4，无标准时间码 | `confirmed_absent`, 0 | 与 video 使用同一结构规则，支持常规 mp4a/lpcm 等明确 sample codes |
| audio-only QuickTime / MP4，含标准 tmcd，但 SourceAsset 无 nominal frame rate | `unsupported` | 不从文本标签/项目 rate 补造 source rate |
| 普通 RIFF/WAVE PCM 或 IEEE float | `confirmed_absent`, 0 | 一个 fmt（tag 1/3、16/18 字节）、一个非空 data；有效 RIFF/chunk extent；允许 JUNK/PAD/fact 与 LIST INFO；跳过音频 payload |
| WAVE bext（含 BWF time reference，即使值为零）、iXML/axml 或其他未验证 metadata；RF64/BW64 | `unsupported` | 不把 sample reference 或其他 clock 直接当 Final Cut 源 origin；WAVE extensible/compressed fmt 本轮也未实现 |
| 可识别 MXF/KLV signature | `unsupported` | 本轮没有实现 MXF 时间码 adapter，也没有证明其与 Final Cut origin 相同 |
| 短文件、未识别结构（包括尚未支持的 MP3、ADTS AAC、AIFF、AVI、Matroska 等） | `unknown` | 不静默默认零；codec 字符串/扩展名不足以确认封装的时间码语义 |
| 应用生成的解说占位媒体 | 显式 0 | 延用应用对内容、fingerprint、时长及 companion delivery 的独立验证 |
| FCP7 XML | 检查同一 source origin 证据 | 50p 同帧率用例需要可核实 origin。旧帧率组合对尚无可用时码适配器的封装保留既有坐标。整数帧率的已知标准时码写入 file timecode。 |

此前 audio-only 与未知封装的宽泛接受来自未检查的默认零，并不是这些封装已通过 origin
验收。此次收窄仅适用于新 FCPXML 正式批准；普通 WAVE 与无时间码的受支持 QuickTime/MP4
保留。新格式需增加有证据的正规 adapter 和回归，不能用 ffprobe 任意 timecode 标签补零。
QuickTime/ISO BMFF 的每条 A/V、metadata 与 timecode track 都必须提供 `minf/dinf/dref`。
本轮只支持 dref version 0 / flags 0、恰好一个 entry，以及该 entry 为 `url ` 或 QuickTime
`alis`、version 0 / self-contained flag 1、无附加 location/alias payload 的明确子集。
所有 sample description 的 data_reference_index 必须为 1；缺失 dref、external URL/alias、
多个引用、未知类型/flags/version 或复杂引用直接 unsupported。`stco/co64` 落在当前文件
mdat 内不能替代 data-reference locality 证据；外部 offset 即使数值碰巧落在当前 mdat，
也绝不作为 origin 读取。支持 alis 的 self-contained 形式不等于支持外部 QuickTime alias
解析，也不会跟随引用打开任何其他文件。Data-reference 字段语义参见
[Apple Data references](https://developer.apple.com/documentation/quicktime-file-format/media_data_reference_atom/data_references)。

标准依据：[Apple TN2174](https://developer.apple.com/library/archive/technotes/tn2174/_index.html)
说明 MP4/MOV 的标准 timecode handler 为 tmcd，而 sample description 可为 tmcd 或 tc64；
[Apple TN2310](https://developer.apple.com/library/archive/technotes/tn2310/_index.html)
区分播放坐标与外部 timecode，且说明单样本与多样本 edited media。当前只实现上述明确的
单样本 32-bit 子集。读 metadata 总量不超过 4 MB、atom/chunk 数不超过 10,000，媒体 payload
除四字节 tmcd sample 外只 seek 跳过；异常边界明确拒绝。

- 时间码 origin 不进入持久 Project/MediaProbe、request hash 或 receipt schema。旧 receipt
  仍校验当前 truth、源指纹及原输出后幂等回读，不重新解析时间码或覆盖旧输出；需修复旧
  文件时使用新的 action 和目标。
- FCPXML 最后序列化时，`asset@start` 使用自身 origin，`asset-clip@start` 在已投影的
  文件局部源坐标上加自身 origin；connected child 的 `offset` 加其父 clip 的 origin。
  主轨全局 `offset`、剪点、时长、target-grid 投影与同步误差计算不受 origin 影响。
- sequence 的 project format 只来自 Project rate/width/height；每个 fixed-rate video
  SourceAsset 使用按 probe 的 nominal frame rate/width/height 建立或复用的 source format，
  并由 `asset@format` 引用。source format 不冒充 project format。
- timeline 中的 main/auxiliary `asset-clip@format` 显式引用各自 SourceAsset 的
  source-specific format；audio-only clip 使用 `FFFrameRateUndefined` format。
  `start` 使用该 clip 的 source/local frame grid，`duration` 使用其 parent timeline 的
  projected project-grid extent，`offset` 使用 Apple 定义的 parent/base-element coordinate。
  这些值都以 rational seconds 输出，不把 source frame rate 重解释成 Project truth。
- 已核实的音轨输出 `audioSources` 和 `audioChannels`。主声立体声组件映射到
  `L, R`。连接片段用 `audio-channel-source enabled="0"` 禁用副声，保留画面和可编辑音频。
  audio-only asset 使用 `FFFrameRateUndefined`。
- VFR video、缺失 fixed source rate/尺寸或不能安全表达的 source metadata fail closed，
  不把 nominal CFR 写成 VFR 的事实。
- main clips 是 primary storyline spine 的直接 `asset-clip`。
- auxiliary mapped clips 是挂在对应 main `asset-clip` 下的合法 connected/anchored
  `asset-clip lane="1..N"`；primary spine 禁止直接包含 nested `spine`。
- unmapped 区间不写 auxiliary clip，也不写 gap generator、black media 或 rendered MP4。

### 3.1.1 M4.5 corrective target-grid projection

M4.5 的 production blocker corrective implementation supersedes only the
FCPXML timing representation choice above; it does not change the canonical
`NleHandoffTimeline`, Decision, SourceAsset or Alignment truth, and it does not
change FCP7 XML semantics. The earlier M4.4 synthetic acceptance and its
historical record remain unchanged.

The FCPXML writer now builds one absolute main-boundary vector
`B = (0, main_clip_1.timeline_out, ..., timeline.duration)`, rounds every
boundary once with the existing round-half-up policy to the Project frame grid,
and derives each main `offset` and `duration` from adjacent projected
boundaries. The sequence duration is the projected final boundary. A collapsed
or inverted projected clip fails closed; no clip duration is independently
rounded or forced to one frame.

For every fixed-rate video clip, a main `start` is rounded nearest/half-up on
that SourceAsset's source frame grid. A connected child is different: its
`offset` and source `start` are one constrained representation pair. The
parent-local raw anchor is first formed from the projected parent source start
and projected timeline positions, then rounded nearest/half-up to the Project
frame grid:

```text
raw_offset = parent projected source start
             + child projected timeline in
             - parent projected timeline in
offset = project_frame_boundary(raw_offset)

canonical_delta = child.source_in
                  - (parent.source_in
                     + child.timeline_in
                     - parent.timeline_in)
desired_child_start = offset + canonical_delta
start = source_frame_boundary(desired_child_start)
```

The connected `offset` is therefore validated on `timeline.frame_rate`, never
on the parent SourceAsset grid. For a fixed-rate child, the serialized
alignment error must satisfy `abs(sync_error) <= half a child source frame`.
The writer checks the serialized start plus shared projected duration is
non-negative, stays within the original Source duration, and ends on the
child source grid. It never clamps, changes playback speed or writes rounded
values back to Alignment. Main and auxiliary clips representing the same
projected Decision interval reuse the same projected timeline boundaries and
therefore the same 1:1 duration. Source-start deltas and relative-sync error
remain transient diagnostics only; they are never persisted as a second
mapping.

Final Cut Pro 12.3 real-project evidence after the first corrective showed
main timing violations, auxiliary starts and durations clean, but 91 auxiliary
connected offsets still not on the 25 fps Project grid. That evidence
supersedes the first corrective assumption that a connected offset should be
validated on the parent/source-format grid. This second corrective changes
only that representation projection; it does not alter the canonical truth.

#### DaVinci Resolve Native Mixed-Rate FCPXML 1.10 (`target_nle="davinci_resolve"`, `frame_projection_and_audio_v6`)

When `route="fcpxml"` and `target_nle="davinci_resolve"`, Core emits Resolve 21
native-importable FCPXML `1.10` under `export_timing_policy="frame_projection_and_audio_v6"`
(while keeping `exporter_profile="roughcut_fcpxml_1_14"` for receipt schema-1 route
identity, and preserving `target_nle="final_cut"` FCPXML `1.14` and `fcp7_xml` on
`frame_projection_and_audio_v4` with zero regression):

- `<resources>` lists all `<format>` elements before `<asset>` elements. Each
  standard landscape broadcast/UHD/DCI `(width, height, nominal_frame_rate)` uses
  its Apple predefined `FFVideoFormat*` name (e.g., `FFVideoFormat1080p25`,
  `FFVideoFormat3840x2160p2997`, `FFVideoFormat1080p50`), while portrait
  (`1080x1920`) and other custom dimensions/rates emit
  `name="FFVideoFormatRateUndefined"` with explicit `width`, `height`, and
  `frameDuration`; `colorSpace` is omitted on DaVinci `<format>` elements.
- `<asset>` omits `uid` and omits zero-valued `hasVideo="0"` / `hasAudio="0"` flags
  (emitting only `hasVideo="1"` / `hasAudio="1"` when the corresponding track exists).
- `<sequence>` sets `audioLayout="stereo"` and `audioRate="48k"` (derived from
  `Project.audio_sample_rate`), keeping `tcStart="0s"` (`00:00:00:00`).
- `<asset-clip>` omits `audioRole` (preserving Resolve track layout) and mutes
  connected auxiliary clips with `<adjust-volume amount="-96dB"/>` instead of
  `<audio-channel-source enabled="0"/>` (retaining `<note>` first per Apple
  FCPXML 1.10 DTD).
- Unrecorded narration placeholders (`is_placeholder=True`) are emitted natively
  on the primary `<spine>` as `<gap name="【占位】..." offset="..." start="0s" duration="..."><marker start="0s" duration="<frameDuration>" value="【占位】..."/></gap>`,
  omitting connected auxiliary placeholders (never `<gap lane=...>`), pruning all
  `asset-phm_*` resources, and skipping `<destination stem>_placeholder_media/`
  companion file publication (recording `placeholder_gap_count` on the receipt
  so pure-placeholder Decisions remain valid).
- Standard QuickTime `tmcd` drop-frame flags (`flags & 1` on NTSC DF rates
  `30000/1001` and `60000/1001`, including half-rate `59.94p → 29.97` and
  `60p → 30` alongside `50p → 25`) propagate onto `<asset-clip tcFormat="DF">`,
  while non-drop-frame sources emit `tcFormat="NDF"`.
- Main timeline boundaries remain quantized once on the Project frame grid
  (`duration_ticks % project_tpf == 0`). Main and connected auxiliary clips
  jointly solve non-negative source-frame starts (`start_ticks % source_tpf == 0`),
  `playable_source_duration_ticks`, and the sync/quantization error budget
  (including source-frame-0 clamping for slightly negative desired child starts
  within half a child frame, and fail-closed EOF step-back verification) across
  both projection and `coalesce_nle_clips`. Mixed-rate clip durations are NOT
  forced to be integer multiples of `source_tpf`.
- Connected children use exact parent-local anchor coordinates
  `offset = parent_origin + parent_start + (child_tl_in - parent_tl_in)`.
- Legacy `target_nle="davinci_resolve"` FCPXML receipts written under
  `frame_projection_and_audio_v5` (with or without `path_rewrite` / `placeholder_media`)
  and `frame_projection_and_audio_v4` (without `fcpxml_version` / `path_rewrite`,
  with or without `placeholder_media`) remain idempotently readable and retain
  companion file validation on legacy `receipt.placeholder_media`.
- Optional `path_rewrite` (`{"from_prefix", "to_prefix"}`) rewrites original
  `SourceAsset` media URIs on exact OS-style path component boundaries
  (`PurePosixPath` / `PureWindowsPath` including Windows drive and UNC targets)
  to RFC 8089 `file://` URIs. For Final Cut 1.14 and FCP7 XML, narration
  placeholder companion clips (`is_placeholder=True`) are never rewritten so XML
  references stay consistent with local companion publication and
  `receipt.placeholder_media[].locator_hash`.

### 3.2 FCP7 XML / xmeml v5

- 根元素为 `xmeml version="5"`。
- sequence rate、`clipitem/rate`、`clipitem start/end/duration` 使用 Project sequence rate；
  `file/rate`、file duration 和 file 内 video sample characteristics rate 使用
  SourceAsset.probe 的 fixed nominal source rate。source width/height 也只来自 probe。
- Apple archived xmeml 语义规定 sequence 中的 `in`/`out` 按 sequence rate 表达；mixed-rate
  source 的 source-frame residual 通过 `mixedratesoffset` 保留。实现以 source exact frame
  为真相，按 sequence grid 取基准 `in/out`，不把所有字段 blanket 替换成 source rate。
- 50p 同帧率复用 FCPXML 的源起点投影和序列边界（保留源入/出点各自 ≤ 2,400 ticks 预算）。
  25p 工程搭配 25p/50p 源（含纯音频）同样使用全局绝对序列边界量化与源帧网格量化，并把独立副轨源起点锚定到主轨 FCP7 序列化位置加 canonical 对轨偏移，通过 `mixedratesoffset` 保留 50p 奇数帧。其他帧率组合（如 24p、NTSC、50p 序列配 25p 源）继续保留 exact-source 规则。所有输出要求 `out - in == end - start`。
  量化为零帧、源有效帧越界、主副轨序列化同步超预算或无法表达的 clip 返回结构化诊断。
- timeline `start/end` 使用全局绝对 ticks 的 half-up boundary quantization，不逐 clip
  累积 rounding；gap 由辅助 track 缺少 clipitem 表达，不生成 generator/black clip。
- 同一 logical clip 的 video/audio clipitems 使用 reciprocal `link` 与稳定 group identity，
  保留原有 A/V relationship。
- `25/1`、`24/1` 使用 integer timebase + `ntsc=FALSE`；`30000/1001`、`24000/1001`
  使用 `30/24` + `ntsc=TRUE`；source rate 按同一规则独立编码。

### 3.3 50p 共同预算

两种格式都按最近帧量化累计序列边界，恰好半帧向上，复用共享边界。50p 同帧率的
输出序列边界相对计划最多 1,200 ticks，源入点和源出点各最多偏 2,400 ticks。
FCP7 的实际文件局部帧从 `in/out` 读回，FCPXML 从 `start` 减源时码 origin 再加
`duration`。两者在同一已支持 50p 用例的读回帧位置相同。

对轨残差是可信验证窗对代表偏移的实测最大偏差，Correlation v2/v3 与 v4 兜底上限为
2,400 ticks。Correlation v1 证据使用已有的聚类跨度作为保守估计。导出量化误差是
实际序列化后主副源映射在同一序列位置的相对偏差，与已持久化的代表偏移相比较。
FCP7/FCPXML 各自量化误差最多半个子源帧（50p 源为 1,200 ticks，25p 源为 2,400 ticks），且 50p 同帧率满足
`对轨残差 + abs(导出量化误差) <= 2,400 ticks`。25p/50p 覆盖的全部组合（含 25p×25p 与 25p×50p）均从实际序列化后的 `start/in/mixedratesoffset` 复算主副源相对同步偏差，混帧组合额外检查不超过半个目标帧。25p/50p FCP7 与 50p 同帧率视频的有效边界统一使用 CFR 源帧数或精确 video stream duration 证据（缺证据时只读补探测，仍缺失则以 `nle_export_source_frame_extent_unknown` 拒绝；含音轨但缺失声道数证据时以 `nle_export_source_audio_channels_unknown` 拒绝），长音轨尾部不能当成可剪视频。25p/50p 工程中 FCP7 纯音频文件长度仅计完整帧，
可播放的剪点继续遵循量化规则。FCP7 同一逻辑轨混排单声道和立体声时，已知
单声道的源通道 1 同时送入输出 L 和 R。容器时长与源指纹照旧用于身份与回执校验。

## 4. 独立 Core-owned NLE approval boundary

现有 `approve_export` 仍只批准并执行 MP4 Render Plan；它不批准 NLE 文件。
普通 Decision adoption、粗剪采用、MP4 approval 或历史 receipt 都不自动授权 handoff。

M4 新增一个薄的、独立的 `approve_nle_export` action/application entry。一次调用同时
承载用户明确批准后的 exact action context 与同步写入，但拥有自己的 request hash、
receipt 和 idempotency namespace，不进入既有九项 finite-workflow action enum，也不改变
WorkflowRun stage/lifecycle。

调用必须绑定：

- `project_path`、exact `run_id`、fresh `action_id`；
- exact current Adopted Decision `edit_version_id`、schema version、content hash；
- current Project revision；
- current SourceAsset snapshot bundle（每个 source 的 snapshot hash、fingerprint、
  duration、locator identity），以及占位生成媒体的 `placeholder_media` 绑定（如存在）；
- route 与 Core 固定 exporter profile；
- canonical destination/output identity；
- 单机位 `alignment_artifact_id: null`；多机位 exact Alignment ID 与 content hash。

Core 只接受 active `export_review` 或已完成 MP4 export 的 current `exporting` run，且
必须重新验证 current adoption、Project/source snapshot、源文件 fingerprint、Alignment
producer/deliverable 状态和 destination。改变任一关键输入（Decision、revision、source
snapshot、route/profile、destination 或 Alignment）都会使旧 action/receipt 失效；同
`action_id` 不得对新的 request 复用。

输出安全规则：

1. destination 必须明确、规范化、父目录安全且不能是已有文件、symlink 或 hardlink；
2. writer 先返回 deterministic UTF-8 bytes，application 在 destination 同目录写入
   action-owned temp，flush/fsync 后以 no-replace atomic publish；
3. 仅最终文件完成 hash readback 后写 immutable handoff receipt；receipt 自身也采用
   no-replace atomic write；
4. 同 action/同 request 只回读已有 receipt 与同 hash output；receipt readback 同时校验
   companion 占位媒体存在、locator 与 content hash 未变；同 action/不同 request、
   output/companion conflict、stale truth、writer/publish/receipt failure 均 fail closed；
   失败清理只删除本 action 创建的 companion 文件，不覆盖既有交付；
5. 失败不产生成功 receipt。若 publish 后 receipt 写入失败，只能在 output 仍与本 action
   的 hash/inode 完全一致时清理；否则保留现场并报告 recovery conflict，不声称成功。

这不是第二套复杂审批系统，也不让 Host/Agent 自行计算批准 hash。用户/Agent 必须在
调用前展示 route、profile、destination、Decision/素材摘要和多机位 Alignment 摘要，并
取得明确的 NLE export approval；Core 负责绑定与拒绝错绑。

## 5. CLI/MCP surface

固定公开入口：

```text
roughcut approve-nle-export \
  --project <path> --run-id <id> --action-id <id> \
  --edit-version-id <id> --expected-revision <revision> \
  --route <fcpxml|fcp7_xml> --destination <path> \
  [--alignment-artifact-id <id>] [--target-nle <final_cut|davinci_resolve>] \
  [--path-rewrite-from <abs-prefix> --path-rewrite-to <abs-prefix>] --json
```

MCP 等价工具为 `approve_nle_export`，显式传 `alignment_artifact_id`，可选传
`path_rewrite: {"from_prefix": ..., "to_prefix": ...}`（默认不重写，仅作用于原始
`SourceAsset` URI，不改写解说占位片 companion 路径）。单机位传 JSON
`null`，多机位传非空 exact ID。CLI 可省略单机位的 `--alignment-artifact-id`。入口
不接受版本选择、绝对 source locator、rendered MP4、ParallelRender ref、native
multicam 或 vendor 私有字段。

公开响应只报告 route/profile、项目/Decision/Alignment identity 摘要、destination 和
receipt/output hash 等必要诊断，不把 XML 当作新的业务 artifact；原始媒体路径不写入
提交、测试快照或普通日志。

## 6. 明确不进入本轮

- 不重新实现 Alignment，不从 rendered MP4 或 parallel MP4 反推；
- 不生成 native `mc-clip`；
- 不建设 Jianying private/native draft；
- 不建设 AAF、OTIO canonical model、通用 NLE framework、plugin/registry 或 vendor DSL；
- 不复制 Spike synthetic MP4、大型 fixture 或 Spike writer 到 production branch；
- 不进入新的 M4.5 real-project validation 或 M4.6 target-application revalidation；W7 仅做
  Windows artifact-generation/static validation，不改变 M4.6 的既有 acceptance。
