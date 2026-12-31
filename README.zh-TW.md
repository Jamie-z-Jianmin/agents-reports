# Agents Reports（繁體中文）

**專為 AI 程式代理打造的本地優先版本化審閱工作台與 Markdown 檢閱器。**

[線上互動展示](https://jamie-z-jianmin.github.io/agents-reports/) · [English](README.md) · [简体中文](README.zh-CN.md) · [設計規格](DESIGN.md) · [安全模型](SECURITY.md) · [更新日誌](CHANGELOG.md) · [社群討論](https://github.com/Jamie-z-Jianmin/agents-reports/discussions)

---

## 核心特色

當 AI 代理輸出架構提案、系統審計或長篇技術規格時，單純在終端機閱讀很難追蹤版本演進、對段落或圖片逐點批注、並讓代理精準讀取已拍板的決策。

`agents-reports` 將純文字 `report.md` 編譯為獨立可攜的 HTML 審閱工作台：

- **不可變版本軌跡（`v1`, `v2`, `v3`, ...）與二階段 Block IR Diff**：支援任意 `vA -> vB` 語義差異比對、頁頂 `待覆核清單 (Still to Judge)` 追蹤上輪批注、書架 `新版 vN` 未讀徽章，以及 `sealed` / `voided` 封板防誤重編凍結。
- **決策拍板卡與內嵌視覺元件**：支援 `:::decision`、`:::details`、`viz-bars`、`viz-flow`、`viz-compare` 與 `viz-ab`，並提供 `publish --strict` 圖片魔數/重複偵測與未決封板檢查。
- **精準文字標記（W3C `TextQuoteSelector`）與燈箱標註**：螢光標記保存前後文錨點與脫鉤兜底橫幅；支援段落批注與圖片燈箱落針、框選、手繪圈選。
- **繁 / 簡 / EN 三語言即時切換**：書架、報告頁與 `/md` 內建一鍵切換 `繁` / `简` / `EN`（零重載、跨分頁同步），亦支援 `--locale zh-Hant|zh-Hans|en`。
- **零外洩單檔脫敏外發**：`agents-reports export <bundle> --standalone --redact` 產出單一 HTML（圖片內嵌、嚴格 SHA-256 `<meta>` CSP `connect-src 'none'`、自動剝離本機路徑與會話 ID）。
- **雙運作模式**：
  1. **純靜態離線模式（`file://` 或 GitHub Pages）**：`index.html` 零 `fetch(`，離線即可檢閱並匯出可重播補丁 JSON。
  2. **強化型 `127.0.0.1` 本地橋（`agents-reports serve`）**：單一 Leader SSE（`navigator.locks` + `BroadcastChannel`，避免 HTTP/1.1 6 連線死鎖與休眠後殭屍重連）、`client_send_id` 冪等落盤與離線 `review_patch.md` 收件匣、截圖貼附、`--on-submit` 安全回呼（`shell=False` + JSON `stdin`）與 `/md` 原地編輯。
- **跨平台與嚴格安全底座**：原生支援 macOS 與 Linux（Python `>= 3.10`），採 `markdown-it-py`、`Pygments`、`nh3` 白名單淨化與逐回應 SHA-256 `script-src` CSP（腳本零 `'unsafe-inline'`）。

---

## 快速開始

```bash
# 1. 建立一份新的版本化報告草稿
uvx agents-reports init my-project api-migration --title "API Gateway 遷移提案"

# 2. 編譯 report.md 並建立總覽書架（啟用嚴格檢查與繁體介面）
uvx agents-reports publish ./reports/my-project/*/v1/report.md --strict --locale zh-Hant

# 3. 啟動本地 127.0.0.1 橋並自動開啟瀏覽器
uvx agents-reports serve --reports-dir ./reports --open

# 4. 匯出可對外分享的脫敏單檔 HTML
uvx agents-reports export my-project/<date>_api-migration --standalone --redact --locale zh-Hant
```

若需要離線渲染 Mermaid 圖表，可下載具 SHA-256 校驗的快取版本（不進入 Git 倉，所有報告共享書架根 `_vendor/mermaid.min.js`）：

```bash
agents-reports fetch-mermaid
```

---

## 安全設計與發佈門禁

- **嚴格 XSS 與 CSP 防護**：Markdown 先過 `nh3.clean(...)` 再還原受信任插槽；資料區塊採 `<script type="application/json">` 與全量腳本轉義；HTTP 回應動態計算 SHA-256 `script-src` CSP，`.svg` 強制沙箱附件下載。
- **本地回環防護**：全域檢查 `Host` 防範 DNS Rebinding、拒絕 `Origin: null`、設定 `X-Frame-Options: DENY`、`/md` 嚴限顯式白名單目錄。
- **雙層非嵌套檔案鎖**：`.bundle.lock` 寫畢釋放後才取得 `.catalog.lock` 原子更新 `catalog.js`，避免跨進程併發覆寫。
- **開源潔淨門禁**：`python3 scripts/oss_gate.py --pre-push` 強制檢核追蹤檔白名單、斷鏈、殘留防回潮與本機倉外私有過濾名單。

詳細威脅模型請參閱 [SECURITY.md](SECURITY.md)。

---

## 授權

MIT License. Copyright (c) 2026 Jamie-z-Jianmin.
