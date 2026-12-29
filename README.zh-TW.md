# Agents Reports（繁體中文）

**專為 AI 程式代理打造的本地優先版本化審閱工作台與 Markdown 檢閱器。**

[線上互動展示](https://jamie-z-jianmin.github.io/agents-reports/) · [English README](README.md) · [設計規格](DESIGN.md) · [安全模型](SECURITY.md) · [社群討論](https://github.com/Jamie-z-Jianmin/agents-reports/discussions)

---

## 核心特色

當 AI 代理輸出架構提案、系統審計或長篇技術規格時，單純在終端機閱讀很難追蹤版本演進、對段落或圖片逐點批注、並讓代理精準讀取已拍板的決策。

`agents-reports` 將純文字 `report.md` 編譯為獨立可攜的 HTML 審閱工作台：

- **不可變版本軌跡（`v1`, `v2`, `v3`, ...）**：完整保留歷代草稿，支援最新版、前一版與差異比對。
- **決策拍板卡與內嵌視覺元件**：支援 `:::decision`、`:::details`、`viz-bars`、`viz-flow`、`viz-compare` 與 `viz-ab`。
- **精準文字標記與圖面燈箱標註**：支援拖選螢光筆、段落錨點批注，以及圖片燈箱內的落針、框選與手繪圈選。
- **雙運作模式**：
  1. **純靜態離線模式（`file://` 或 GitHub Pages）**：無需常駐服務即可檢閱並匯出可重播的補丁 JSON。
  2. **強化型 `127.0.0.1` 本地橋（`agents-reports serve`）**：直接落盤 `comments.json`、支援剪貼簿貼圖 / 拖放 / 檔案選取（macOS 額外支援原生框選截圖）、透過 `--on-submit` 觸發安全外部回呼（嚴格 `shell=False` 與 JSON `stdin`），並整合 `/md` 獨立 Markdown 預覽與原地編輯。
- **跨平台零門檻**：原生支援 macOS 與 Linux（Python `>= 3.10`），以 `markdown-it-py`、`Pygments` 與 `nh3` 白名單淨化為核心。

---

## 快速開始

```bash
# 1. 建立一份新的版本化報告草稿
uvx agents-reports init my-project api-migration --title "API Gateway 遷移提案"

# 2. 編譯 report.md 並建立總覽書架
uvx agents-reports publish ./reports/my-project/*/v1/report.md

# 3. 啟動本地 127.0.0.1 橋並自動開啟瀏覽器
uvx agents-reports serve --reports-dir ./reports --open
```

若需要離線渲染 Mermaid 圖表，可下載具 SHA-256 校驗的快取版本（不進入 Git 倉）：

```bash
agents-reports fetch-mermaid
```

---

## 安全設計摘要

- **嚴格 XSS 淨化**：所有 Markdown 編譯結果皆先通過 `nh3.clean(...)` 白名單過濾，剝除 `<script>`、`<svg>`、事件處理屬性與 `javascript:` 連結，之後才還原受信任的視覺卡片插槽。
- **本地回環防護**：全域檢查 `Host` 標頭防範 DNS Rebinding、拒絕 `Origin: null`、設定 `X-Frame-Options: DENY` 與嚴格 CSP、`.svg` 強制沙箱附件下載、`X-AR-Token` 僅注入受信任的 `index.html` / `view.html` / `/md`，且 `/md` 嚴格限制於顯式授權目錄（`--reports-dir` 與 `--allow-dir`）。
- **零 Shell 注入回呼**：`--on-submit` 於啟動時透過 `shlex.split` 解析一次並以 `shell=False` 執行，事件 JSON 經由 `stdin` 傳遞，不拼接任何不可信字串。

詳細威脅模型請參閱 [SECURITY.md](SECURITY.md)。

---

## 授權

MIT License. Copyright (c) 2026 Jamie-z-Jianmin.
