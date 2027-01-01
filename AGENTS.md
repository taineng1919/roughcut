# Roughcut Project Rules (`AGENTS.md`)

项目级工程约束（仅在 Roughcut 仓库内生效）。

## 1. 运行环境与修改边界
- **Python 版本**：Roughcut 需要 Python 3.11+；在 macOS 上不要误用系统默认 `python3`（3.9），运行校验脚本、单测与 `bootstrap.py` 一律显式使用 `python3.11`。
- **目录隔离边界**：
  - `agent-skill/` 是共享技能源，`host-integrations/` 为薄宿主配置；
  - 涉及 `场记`（`prepare-roughcut`）和 `台本`（`script-roughcut`）的纯技能/页面改动，未经明确授权不得改动 `core/src/roughcut/` 或遗留 `review-ui/`。
- **架构定位（单人/小团队本地工具）**：`场记` 与 `台本` 是受信任本地/局域网单人或 1–2 设备协作工具，不做面向公网多租户的过度防御；同时死守原始素材不可误删、本地令牌不泄漏到离线导出等硬底线。

## 2. 原始素材只读红线
- 真机联调、验收或调试时，对用户外置素材盘和正式素材目录严格保持 **100% 只读**：严禁修改、重命名、移动、删除原素材，也严禁向原素材目录写入任何临时 JSON、缓存或日志。
- 所有测试工程、截取的短样本片段、下载文件与浏览器截图一律隔离在 `/tmp/` 沙箱目录；测试结束前必须停止所有启动的测试服务（如 `serve_review.py stop`）与无头浏览器进程。

## 3. 必跑校验与前端真浏览器冒烟门禁
- **基础打包与回归校验**（改动 `agent-skill/` 或 `scripts/` 后必跑）：
  - `python3.11 scripts/validate_agent_skills.py --check`
  - `python3.11 scripts/build_host_package.py --check`
  - `python3.11 scripts/check_privacy.py --mode tracked`（全仓隐私与凭据静态扫描；支持自动读取仓库外本机 `~/.config/roughcut/privacy-denylist.txt`）
  - 对改动的前端 JS / `<script>` 做 `node --check`
  - `python3.11 -m pytest core/tests/packaging/test_prepare_roughcut_skill.py core/tests/packaging/test_script_roughcut_skill.py core/tests/packaging/test_agent_skill.py core/tests/packaging/test_codex_integration.py core/tests/packaging/test_workbuddy_integration.py core/tests/packaging/test_privacy_guard.py -q`
- **开源脱敏与个人配置隔离红线**：
  - 公开仓库（含测试、文档、`AGENTS.md`）中严禁写入本机真实用户名路径、外置硬盘/NAS 真实卷标、真实机器名、真实项目/人物姓名（含 URL 编码形式）或真实拍摄素材编号；回归测试一律使用合成占位符，严禁把真实敏感词硬编码进公开“防泄漏断言”中。
  - 个人敏感词黑名单仅存本机仓库外 `~/.config/roughcut/privacy-denylist.txt`（绝不提交入库）；本地开发环境应运行 `python3.11 scripts/install_privacy_hooks.py` 安装 `pre-commit` / `pre-push` 钩子，在首次公开推送前拦截暂存区与中间提交中的泄漏。
- **真浏览器 E2E 冒烟（改动 `场记` / `台本` HTML/CSS/JS 或交互服务时）**：
  - 合并前不得仅凭 Node VM 模拟 DOM 放行，必须跑一次真实 Chromium 浏览器 CDP/Playwright 冒烟并留关键状态截图，覆盖：核心交互、导出→重导入、多标签并发、关键按钮悬停对比度，以及全程零 `Runtime.exceptionThrown` 与非预期 `console.error`。
  - **macOS 本地踩坑约定**：无头 CDP 自动化优先使用已签名的 `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome` 并附加 `--no-proxy-server`，避免系统代理拦截 `127.0.0.1` 或 Playwright 测试版 Chromium 触发 macOS 本地网络拦截导致超时。

## 4. 生产机更新纪律
- 更新实际执行粗剪工程的本地生产机时，严格遵循 [docs/installation.md](docs/installation.md)：源码仅做 `git merge --ff-only origin/main`（遇脏工作区或分叉立刻停手），Core 走 `scripts/bootstrap.py` 并保留现有媒体模型与组件缓存，宿主插件走 `scripts/build_host_package.py` 刷新，并以 `roughcut health --json` 与 `roughcut diagnostics --json` 验明健康。
