# Agents Reports（简体中文）

**专为 AI 编程代理打造的本地优先版本化审阅工作台与 Markdown 查看器。**

[在线交互演示](https://jamie-z-jianmin.github.io/agents-reports/) · [English](README.md) · [繁體中文](README.zh-TW.md) · [设计规格](DESIGN.md) · [安全模型](SECURITY.md) · [更新日志](CHANGELOG.md) · [社区讨论](https://github.com/Jamie-z-Jianmin/agents-reports/discussions)

---

## 核心特性

当 AI 代理输出架构提案、系统审计或长篇技术规格时，单纯在终端里阅读很难追踪版本演进、对段落或图片逐点批注，也难以让代理精准读取已拍板的决策。

`agents-reports` 将纯文本 `report.md` 编译为独立便携的 HTML 审阅工作台：

- **不可变版本轨迹（`v1`, `v2`, `v3`, ...）与原地核对 Diff**：二阶段 Block IR Diff 搭配行级/中英词级 `<del>`/`<ins>` 细粒度对照、`待复核清单 (Still to Judge)` 展开原地比对并单击 `验证并结案 (Verify & Resolve)`、书架 `新版 vN` 未读徽章，以及 `sealed` / `voided` 封板冻结。
- **决策拍板卡与内嵌视觉组件**：支持 `:::decision`、`:::details`、`viz-bars`、`viz-flow`、`viz-compare` 与 `viz-ab`，并提供 `publish --strict` 图片魔数/重复检测与未决封板拦截。
- **精准文本标记（W3C `TextQuoteSelector`）、原生高亮与键盘流**：前后文锚点搭配 `CSS.highlights` 零孤儿重叠标记、窄屏自动折叠目录与移动端底部批注栏、完整键盘审批（`J`/`K`、`N`/`P`、`R`、`F`、`1`..`9`、`?`、`Cmd+Enter`），以及图片灯箱落针、框选、手绘圈选。
- **繁 / 简 / EN 三语言实时切换**：书架、报告页与 `/md` 内置一键切换 `繁` / `简` / `EN`（零重载、跨标签页同步），也支持 `--locale zh-Hans|zh-Hant|en`。
- **零外泄单文件脱敏导出**：`agents-reports export <bundle> --standalone --redact` 生成单一 HTML（图片内嵌、严格 SHA-256 `<meta>` CSP `connect-src 'none'`、导出后 7 规则闭环防漏验证）。
- **双运行模式**：
  1. **纯静态离线模式（`file://` 或 GitHub Pages）**：`index.html` 零 `fetch(`，离线即可审阅并导出可重放补丁 JSON。
  2. **强化型 `127.0.0.1` 本地桥（`agents-reports serve`）**：单一 Leader SSE（`navigator.locks` + `BroadcastChannel`）、乐观并发 `409 Conflict` 版本锁（`expected_rev` / `expected_sha256`）、`client_send_id` 幂等落盘与离线 `review_patch.md` 收件匣、截图贴附、`--on-submit` 安全回调（`shell=False` + JSON `stdin`）、`status --json` 全局队列查询与 `/md` 原地编辑。
- **跨平台与严格安全底座**：原生支持 macOS 与 Linux（Python `>= 3.10`），以 `markdown-it-py`、`Pygments`、`nh3` 白名单净化与逐响应 SHA-256 `script-src` CSP（脚本零 `'unsafe-inline'`）为核心。

---

## 快速开始

```bash
# 1. 创建一份新的版本化报告草稿
uvx agents-reports init my-project api-migration --title "API Gateway 迁移提案"

# 2. 编译 report.md 并构建总览书架（启用严格检查与简体界面）
uvx agents-reports publish ./reports/my-project/*/v1/report.md --strict --locale zh-Hans

# 3. 启动本地 127.0.0.1 桥并自动打开浏览器
uvx agents-reports serve --reports-dir ./reports --open

# 4. 导出可对外分享的脱敏单文件 HTML
uvx agents-reports export my-project/<date>_api-migration --standalone --redact --locale zh-Hans
```

若需离线渲染 Mermaid 图表，可下载带 SHA-256 校验的缓存版本（不进入 Git 仓，所有报告共享书架根 `_vendor/mermaid.min.js`）：

```bash
agents-reports fetch-mermaid
```

---

## 安全设计与发布门禁

- **严格 XSS 与 CSP 防护**：Markdown 先经 `nh3.clean(...)` 再还原受信任插槽；数据块采用 `<script type="application/json">` 与全量脚本转义；HTTP 响应动态计算 SHA-256 `script-src` CSP，`.svg` 强制沙箱附件下载。
- **本地回环防护**：全局校验 `Host` 防范 DNS Rebinding、拒绝 `Origin: null`、设置 `X-Frame-Options: DENY`、`/md` 严限显式白名单目录。
- **双层非嵌套文件锁**：`.bundle.lock` 写毕释放后再获取 `.catalog.lock` 原子更新 `catalog.js`，防止跨进程并发覆盖。
- **开源洁净门禁**：`python3 scripts/oss_gate.py --pre-push` 强制核查跟踪文件白名单、断链、残留防回潮与本地仓外私有过滤名单。

详细威胁模型请参阅 [SECURITY.md](SECURITY.md)。

---

## 许可证

MIT License. Copyright (c) 2026 Jamie-z-Jianmin.
