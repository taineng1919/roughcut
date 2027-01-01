# 连续原声与 50p 可编辑工程交付

状态为「已通过自动化、Windows CI 与双机实机验收（开发测试机 + 验收测试机）」。Remote 为
`origin/feat/roughcut-continuity-nle-export`，起点为计划提交
`8239292d6612ce53927c00d7967320a18960e03c`，实机终验锁定代码提交为
`7f7bc64372c696ef14ff33d67467ffd0a2d81ae8`（生产代码最终变更提交为
`56a680146516456158505294f34dfbe1b9792c83`）。每组复验均创建新的对轨 operation 或新的
验收工作流，以便实际执行两级策略。

## 独立构建与安装

实机基线是 `3708c54c627ec6937b87197b79c7296b2b951215`。其已通过的连续原声、
DJI 半速 tmcd、单双声道路由、音频尾帧和 Final Cut 直导用例继续纳入回归。
本次复验使用同一台实机验证环境的原片、应用和已安装组件，记录两个对轨组及
Sony 双目标的独立结果。

以 Python 3.11、Node 22、FFmpeg/FFprobe 和本地 `xmllint` 为验证基准。
从现有仓库创建新工作树。将实现 SHA 和路径设为验收用值。

```sh
git fetch origin refs/heads/feat/roughcut-continuity-nle-export
git worktree add --detach ../roughcut-50p-verify <实现完整 SHA>
cd ../roughcut-50p-verify
python3.11 -m venv .venv
.venv/bin/python -m pip install 'setuptools>=68' wheel -e 'core[dev]'
python3 scripts/build_review_ui.py
git diff --exit-code -- core/src/roughcut/review/static
shasum -a 256 core/src/roughcut/review/static/index.html core/src/roughcut/review/static/assets/*
```

| 审阅静态文件 | SHA-256 |
| --- | --- |
| `index.html` | `cbcd638e6b7556cd506bb4009554bbb0c0f392f32ad9af6bc4aa5870e4d595bd` |
| `assets/index-ATHO8ei0.css` | `841927b2ab232f47d099bf3b77dcaa5c358d675e69ad6de9fe3ce337bc52b045` |
| `assets/index-W1S-YOvq.js` | `f40bbb7b68a2a1a8c97adcb6943434dee4e8b453309889ec9850a7adf428d52c` |

从提交构建 wheel 和源码包，安装到单独运行环境。输出目录须为空。

```sh
roughcut_release_dir="$(mktemp -d)"
.venv/bin/python scripts/build_core_release.py --output "$roughcut_release_dir" \
  --source-commit "$(git rev-parse HEAD)"
(cd "$roughcut_release_dir" && shasum -a 256 -c CORE-SHA256SUMS)
.venv/bin/python scripts/bootstrap.py --install-dir <独立验收安装目录> \
  --core-wheel "$roughcut_release_dir/roughcut-0.2.10-py3-none-any.whl" --json
```

CLI 与测试 MCP 使用同一验收环境中的绝对启动路径。CLI 运行 `roughcut health --json`，
测试 MCP 调用 `health`，两边都记录实际命令路径、`tool_schema_version=33`、
`core_version=0.2.10` 和与交付 SHA 一致的 `source_commit`。源码模式可读到空的
`source_commit`，此时记录该进程的 `sys.executable`、`roughcut.__file__` 和工作树 HEAD。
审阅页实际加载的 JS、CSS 文件名和响应内容要与上述校验值一致。核对受管 FFmpeg、
FFprobe、Audalign 1.3.1 和 runtime 绑定后再进入素材验收。 [安装文档](../installation.md)

## 自动化复现

独立审查后在独立源码工作树重跑验证。环境使用 Python 3.11.15、Node 22.22.3、
FFmpeg/FFprobe 8.1.1 和锁定的 Audalign 1.3.1。定向 Core 回归 286 项、Domain 343 项、
打包 85 项、前端 198 项和 Chromium 交互 42 项均通过。Skill 契约镜像、Host 包、
FCPXML DTD 和发布版 Review 静态字节一致性检查通过。

新增回归用受管 Audalign 验证 v1 常规跨麦主路径、双向长短分卷、
−15 dB 电平差和频响变化、片尾静音、无重叠和真实采样漂移。
另用 67 分钟等长的合成包络验证两条分卷的全 lag 搜索。
Sony 合成样本覆盖两种 XML 的目标时码和历史回执隔离；新稿覆盖 0.5 秒边界、
说话人变化、未知说话人、修订继承和显式保留切点。

定向回归包含 40 ms 停顿和纯停顿 trim 拒绝、50p H.264/AAC 主分卷音轨短 150 ms 时
的三窗精配、主机位解码失败归因、历史 Correlation v1/v2 任务收尾，以及两种 XML 的
50p 剪点、25 fps tmcd、新旧回执幂等和混帧音频读回。FCP7 和 FCPXML 合成读回的
量化同步误差均卡在半个 50p 源帧以内，两个导出器的文件局部源帧位置一致。

在已配置的 macOS 测试环境运行以下命令。第一组使用仓库锁定的 Audalign 运行环境，
DTD 使用 FCPXML 1.14 版本。用于验证的 DTD SHA-256 为
`33bb44530790be145d87ed2d5c347166aab945c90f1cfbc03c8be545aaf73cb5`。
[DTD 参考来源](https://github.com/CommandPost/CommandPost/blob/54750e571a427340775028a75e10d17ae0c58f34/src/extensions/cp/apple/fcpxml/dtd/FCPXMLv1_14.dtd)

```sh
uv venv --python 3.11 /tmp/roughcut-continuity-audalign
uv pip sync --python /tmp/roughcut-continuity-audalign/bin/python --require-hashes \
  core/src/roughcut/component_catalog/audalign/audalign-macos-arm64-py311.lock
export ROUGHCUT_TEST_AUDALIGN_PYTHON=/tmp/roughcut-continuity-audalign/bin/python
export ROUGHCUT_TEST_FCPXML_DTD=/path/to/FCPXMLv1_14.dtd

.venv/bin/python -m pytest -q \
  core/tests/application/test_content_drafts.py \
  core/tests/application/test_alignment_overlap.py \
  core/tests/application/test_multicam_alignment_continuation.py \
  core/tests/application/test_nle_handoff.py \
  core/tests/adapters/test_nle_50p_fixture.py \
  core/tests/adapters/test_fcp7_xml.py \
  core/tests/adapters/test_fcpxml.py \
  core/tests/adapters/test_fcpxml_source_origin.py \
  core/tests/adapters/test_source_timecode.py \
  core/tests/adapters/test_nle_clip_organization.py \
  core/tests/test_project_output_presets.py \
  core/tests/test_nle_export_contract.py
.venv/bin/python -m pytest -q core/tests/packaging
.venv/bin/python scripts/validate_agent_skills.py --check
.venv/bin/python scripts/build_host_package.py --check
xmllint --noout --dtdvalid "$ROUGHCUT_TEST_FCPXML_DTD" fixtures/nle-50p/50p-synthetic.fcpxml
npm --prefix review-ui exec -- playwright install chromium
npm --prefix review-ui run test:real-drag
```

全量 Core 命令如下。Domain 与 Application 有同名的 `test_nle_handoff.py`，需分开收集。
打包测试使用干净 Git 工作树与已安装 pip 的测试环境。

```sh
.venv/bin/python -m pytest -q core/tests --ignore=core/tests/domain --ignore=core/tests/packaging
.venv/bin/python -m pytest -q core/tests/domain
```

既有 narration 集成样本从 `core/.venv/bin/roughcut` 启动 CLI，可在 `core/.venv/` 下将 `bin`
链接到当前测试环境的 `bin`。所有生成媒体和应用工程都放在验收目录。

| 序列／来源 | 自动化覆盖 |
| --- | --- |
| 50p／50p | 两种 XML，单机位和双机位，非整帧剪点，50p 视频配非 drop-frame 25 fps tmcd，连接段，源入出点及共享同步预算。附纯音频非整帧尾长及同轨单声道、立体声路由用例 |
| 25p／25p | 两种 XML 的现有单机位与辅助轨回归 |
| 25p／50p | 两种 XML 的可表示单机位剪点，FCP7 的奇数源帧 residual 和 FCPXML 的混帧连接锚点回归 |
| 50p／25p | 两种 XML 的源与目标范围均可表达的单机位小样，含同一 50p 序列混入 25p 视频及纯音频尾帧读回 |
| 24p、23.976p、29.97p | 既有 FCP7 同帧率回归，另有 29.97p／59.94p 的精确 mixed-rate residual 用例 |

两份 [50p 合成输出](../../fixtures/nle-50p) 共用
[帧读回记录](../../fixtures/nle-50p/frame-readback.json)。源文件用
`core/tests/nle_synthetic_media.py` 生成。样本 XML 的绝对媒体 URI 用
`/roughcut-synthetic-fixture/` 占位。单独导入样本时，把测试副本中的 URI 改为生成
媒体所在位置或在剪辑软件内重连。

## NLE 实机核对

记录 Final Cut Pro 12.3（450152）与达芬奇 Studio 21.1.1（21.1.10010）的实际启动版本。
在新目录建独立 50p 测试工程。需要验证混帧时另建 25p 对照工程。原片以 linked 模式
引用，正式工程和既有交付只作对照。每次 XML 输出用新 action ID 和新路径。

1. **原声切点。** 用 `project-create --frame-rate 50` 建项。在同一句跨转录行
   的位置选取相邻的同说话人引用，在首稿提交时省略 `continuous_ranges`，核对 Core 已生成
   保留范围。另用 `continuous_ranges: []` 验证明确切开。分别整篇试听和框选该句试听，
   听见相同的自然停顿，
   核对停顿被计入总时长和审批范围。选中局部文字时核对播放入出点。修改、拆分或重排
   该句后重新试听，确认已删内容没有回来。两种 XML 导入后对照同一段原声，检查
   粗剪预览和局部 trim。纯停顿范围应被拒绝，当前剪辑版本维持原样。
2. **长副机位与主机位分卷。** 为同一副机位精确声明两对 `source_pairs`，采用
   初稿后查 `workflow_status` 的 Alignment 结果。对两条主分卷分别抽检头尾和分卷
   切换点，检查 50p 实际同步偏差至多一源帧，副机位真实未录位置保持空档。
   另选一条音频短于画面的主分卷核对尾窗精配结果。常规 DJI + Sony 组核对被采用
   的 v1 探针证据。长副对双主组记录每个配对采用的分支及兜底活跃窗起止、支持数和
   残差，按镜次记录未录和不可验证区间。
3. **分别导入达芬奇。** 用两个独立 50p 时间线分别导入 Roughcut 的 FCP7 XML v5 与
   FCPXML 1.14。两份都以 `--target-nle davinci_resolve` 导出，确认 Sony 的
   file timecode / asset start 来自内嵌 RTMD。登记导入错误或成功状态，设置后读回时间线帧率、回放帧率、零起始
   时码、两轨源入出点和连接段位置。50p 同帧率两份 XML 读回帧位置应完全一致。
   分别试听主声 L/R、检查副画面与默认禁用的副声，并拉长一处有原片余量的剪辑。
   用同轨混排的单声道、立体声片段核对声像，并检查带非整帧尾部的纯音频片段入出点。
   25/50 混帧对照单独记录，量化同步误差最多半个目标帧。
4. **直接导入 Final Cut。** 使用新 action 和新路径以 `--target-nle final_cut`
   导出并导入 FCPXML 1.14，核对 Sony RTMD-only 资源 `start="0s"`。对含
   25 fps tmcd、Sony RTMD 容器和中途起始的连接段分别抽帧。检查已验证的源时码、源帧范围、立体声、
   连接位置、音画关系和剪辑手柄。若达芬奇拒收 1.14，保留原始错误和 XML。
   兼容版本要通过语法和实际播放验证，再作为独立策略交付。
5. **达芬奇转 Final Cut。** 从达芬奇导出并在 Final Cut 导入，检查 Sony 时码重定位、
   晚起的真实连接位置、媒体重连、主副声音启停和音画合一。将时间线重设为
   `00:00:00:00`，对照重设前后相对剪点、源范围及标记。按既有章标清单回填丢失
   章节，核对名称、数量和相对位置。记录首帧与复合片段告警的触发操作和复测结论。

每份结果记录应用版本、导入入口、XML 格式版本、输出文件与 SHA-256、项目帧率、
读回帧位置、试听结果及任一原始错误。达芬奇的两种入口、Final Cut 直接入口与
外部往返各自记录通过情况。 [原施工计划](continuous-speech-and-nle-export-plan.md)

## 返修与双机实机验收记录（`a01fff0` → `56a6801` → `7f7bc64`）

### 1. 开发测试机实机复验与唯一剩余 P0 定位（`a01fff04b4f7c2541e05d6574da83286d1c87433`）

- **已通过项（后续返修保持零改动）**：
  - 连续原声默认推导（同说话人间隔 `<= 0.5s`）、显式 `continuous_ranges: []` 拆切、Review 跨 ref 标点修改 / 章节拆分 / 整句移动 / 删中间 ref / 撤销重做 / 选区解析，以及 `edit_change(trim)` 纯停顿拒绝；
  - 常规双机位对照组完整回归 Correlation v1 主路径，映射偏移、展宽与覆盖结果与 `0.2.8` 基线逐 tick 一致；
  - `target_nle` 双目标导出：`davinci_resolve` 写入 Sony 原生 RTMD 起始时码，DaVinci Resolve Studio `21.1.1` 导入 FCP7 v5 与 FCPXML 1.14 零报错且 V1/V2 逐帧 0 帧差异；`final_cut` 写入 `start="0s"` 并通过 Apple `FCPXMLv1_14.dtd`；25p/50p 混帧同步误差小于 `0.1` 帧；单/双声道路由与半帧尾拒导通过；
  - 长卷对照后半卷（约 30 分钟主分卷 ↔ 约 67 分钟长副机位）经 v4 fallback 映射覆盖 `> 99.9%`，独立 GCC-PHAT 同步误差小于 `1` 个 50p 帧。
- **唯一 P0 阻断与双层根因**：长卷对照前半卷（约 36 分钟主分卷 ↔ 约 67 分钟长副机位）整卷判 `missing / no_candidate`（`mapped_ticks = 0`）：
  1. **粗定位绝对峰值过严**：`overlap_worker.py` 已命中真实 lag（误差 `< 20ms`）且主次峰区分度显著（`peak ~ 0.42`、`margin > 0.15`），但因 `peak < 0.50` 硬门限被直接丢弃；
  2. **三窗精验证容差与首窗代表值**：绕过粗门限后，三个 15s 活跃窗（跨度约 25 分钟）单窗精峰全部高分通过（`peak > 0.70`、`margin > 0.55`），呈民用相机正常 `~20 ppm` 级晶振温漂（三窗总展宽约 `3,500 ticks`）；但 v4 硬卡 `2,400 ticks` 且取首窗 `offsets[0]` 作代表值，把对称漂移单边放大。

### 2. 定向返修与 Windows CI 闭环（`56a6801` → `29181db` → `7f7bc64`）

- **`56a680146516456158505294f34dfbe1b9792c83`（两级对轨 fallback 升级至 v5）**：
  - 仅修改两级对轨 fallback 边界（`overlap_worker.py`、`domain/alignment.py`、`application/alignments.py`、`application/multicam_continuation.py`、`docs/architecture/multicam-alignment-contract.md` 及对应单测），Correlation v1 主路径、连续原声、审阅编辑与 NLE 导出代码零改动；
  - 粗定位采用联合准入门限：`peak >= 0.50 & margin >= 0.06` 或 `0.30 <= peak < 0.50 & margin >= 0.10`；
  - 冻结 v4（`1.3.1+roughcut.4`）只读兼容，新写入升至 **v5**（`1.3.1+roughcut.5` / `verification_profile.version = 5`）：代表偏移改取三窗中位数 `sorted(offsets)[1]`；三窗一致性改由 `fallback_windows_consistent` 逐对校核 `(0,1)/(1,2)/(0,2)` 满足 `abs(b_j - b_i) <= min(12_000, 2_400 + span_ij // 20_000)` 且中位最大局部残差 `<= 6_000 ticks`（兼防相邻窗拼接跳变与长卷晶振漂移）；单窗 `distinct_peak_distance_ticks` 保持 `2,400 ticks`；
  - 独立审计与回归：独立审阅 Round 2 `VERDICT: PASS`；对轨与领域回归（含真实 Audalign `1.3.1`）`406 passed`；Python 3.11 干净工作树打包/发布/安装测试 `318 passed, 3 skipped, 0 failed`。
- **`29181db288355f87aa6336bc707943ff97c70a3d` & `7f7bc64372c696ef14ff33d67467ffd0a2d81ae8`（Windows CI 测试闭环，零生产代码变更）**：
  - `29181db`：同步 `core/tests/windows/test_w7_nle_export.py` 的立体声双轨 FCP7 XML 断言（`len(audio_tracks) == 2`、`numOutputChannels == "2"`、`outputchannelindex` 1/2、双声道互链、`channelcount == "2"` 与 FCPXML `audioChannels == "2"`）；
  - `7f7bc64`：在 `core/tests/application/test_nle_handoff.py` 与 `core/tests/adapters/test_nle_50p_fixture.py` 显式绑定 `ffprobe`（`ROUGHCUT_FFPROBE_COMMAND` / `ffprobe_command`），消除在无 `~/.roughcut/runtime.json` 干净 CI Runner 上的隐式依赖；
  - GitHub Actions `Windows Core Quick Gate`（`windows-latest` / Python 3.11 / Gyan FFmpeg 9.0 / Ruff 0.16.5）**39/39 steps 全绿**（W7 组：`2 + 255 + 9 + 52 + 4 = 322 passed`）；隔离无 `runtime.json` 环境下 `test_nle_50p_fixture.py` 单独运行 `7 passed`；两轮独立审阅均为 `VERDICT: PASS`。

### 3. 验收测试机终验实测结果（`7f7bc64372c696ef14ff33d67467ffd0a2d81ae8`）

- **环境与隔离验证**：
  - 主机与工具：`macOS`（`arm64`）、`Python 3.11.15`、`FFmpeg/FFprobe 9.0`、`Audalign 1.3.1`、`FunASR 1.3.14`；
  - NLE 版本：`DaVinci Resolve Studio 21.1.1`（`21.1.10010`）、`Final Cut Pro 12.3`（`450152`）；
  - 独立目录构建并 `bootstrap.py` 安装后，`roughcut health --json` 返回 `core_version: "0.2.10"`、`tool_schema_version: 33`、`source_commit: "7f7bc64372c696ef14ff33d67467ffd0a2d81ae8"`，Review 静态文件 3 个 SHA-256 与上表逐字节一致；原片只读 `linked` 引用，既有 `~/.roughcut/runtime.json` 与正式工程零改动。
- **验收 A — 长副机位对双主分卷对照（双主分卷 ↔ 约 67 分钟长副机位）**：
  - 产物命中 v5（`algorithm.version: "1.3.1+roughcut.5"`、`verification_profile.version: 5`），双主分卷总覆盖 **`> 99.9%`**（`uncertain_ticks = 0`，`conflict_ticks = 0`，仅片头极短未重叠段记为 `missing`）：
    - 前半主分卷与后半主分卷均经三窗精验（`support_probe_count = 3`）稳定命中，三窗展宽与中位局部残差均落在 v5 晶振漂移预算内（`< 6,000 ticks`）；
  - 独立 GCC-PHAT 线性漂移复核确认约 `15–20 ppm` 级民用相机线性温漂，两卷首尾及中段抽检误差均在目标阈值内。
- **验收 B — 常规双机位零退化对照**：
  - 命中 **Correlation v1 主路径**（`verification_profile.version = 1`，`support_probe_count = 2`，`uncertain = 0`，`conflict = 0`），映射结果与历史基线逐 tick 一致。
- **验收 C — 长卷样本全流程编排、双目标导出与双 NLE 实机核对**：
  - 真实 FunASR 转写 → 工作流推进至 `adopt_roughcut` → 跨两段主分卷共 4 个连续片段（约 `10s` / `50p`）导出 3 份 XML，全部顺利通过 50p `2,400 ticks` 联合同步预算：
    - `sample-davinci-fcp7.xml`（`xmllint --nonet --noout` OK）；
    - `sample-davinci.fcpxml`（`FCPXMLv1_14.dtd` OK）；
    - `sample-finalcut.fcpxml`（`FCPXMLv1_14.dtd` OK）。
  - **DaVinci Resolve Studio `21.1.1`**：3 个素材全部在线识别为 `50.0 fps`（带原片机内时码）；`TL_FCP7_XML`（`2V + 4A`，`A1/A2` 启用、`A3/A4` 副机位静音）与 `TL_FCPXML`（`2V + 2A`）V1/V2 全部 4 段坐标 **0 帧差异**；Deliver 实机渲染成品 FCP7 vs FCPXML 音频延迟 **`0` 采样**，V1↔V2 逐段音频 GCC-PHAT 同步残差全部 `< 0.8` 帧。
  - **Final Cut Pro `12.3`**：隔离资源库实机导入 `sample-finalcut.fcpxml` 全程零弹窗报错/警告，序列为 `50p` / `NDF`，3 个原片链接与波形/缩略图生成正常。
