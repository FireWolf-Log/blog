# Quartz / GitHub Pages 備用發佈通道 — 規劃

> 狀態：MVP 實作完成（待擁有者完成 GitHub secret / Pages 設定與首次手動觸發驗證，2027-01-01）
> 本文件只記錄規劃，不含任何 token 或 secret 值。

## 背景：兩條獨立的發佈通道

個人靜態網站有兩條發佈通道，共用同一個正本，互不取代、互不影響：

| | Cloudflare Pages（主線） | GitHub Pages + Quartz（本文件） |
|---|---|---|
| 定位 | 主要網站，獨立運作 | 備用，暫時性，偶爾分享選定的幾篇筆記 |
| 引擎 | Astro（原規格） | Quartz（現成引擎，notes-only 形態） |
| 媒體 | Cloudflare R2 | 筆記引用的附件隨 build 帶出 |
| 節奏 | 定期部署 | 手動觸發，偶爾發佈 |
| 選文 | `publish_sns` 含 `cf-pages` 且具合法 `id` | `publish_sns` 含 `gh-pages` 且具合法 `id` |

兩條通道共用同一套極簡 Frontmatter Schema（`id` + `publish_sns`），選文與節奏獨立；任何一條都不得發佈未明確標記對應通道的內容。

## 決策摘要（2026-12-30 至 2027-01-02）

1. **Markdown 集中一版（放 `blog-vault` 根目錄）**：所有 Markdown 只存在 private 的
   `FireWolf-Log/blog-vault`，直接放在 repo 根目錄下（不另設 `content/` 子目錄），
   不在 public repo 留第二份副本，避免版本分歧。
2. **引擎用 notes-only 形態**：不把 Quartz 整包程式碼複製進 repo，
   只用 Quartz 官方 GitHub Action 在 CI build；客製限於 config 與樣式。
3. **`blog-vault` 與 GitHub Pages 完全解耦**：所有 GitHub Pages / Quartz 相關檔案
   （`quartz.config.yaml`、`quartz.lock.json`、export script、測試與 deploy workflow）
   全放在本 repo（`blog`）；`blog-vault` 不放任何 GitHub Pages 相關檔案，只當正本來源。
4. **`blog` repo 不放 Markdown、也不 commit artifact**：本 repo 只放設定、腳本、
   假資料測試、workflow 與說明文件；不放任何真實筆記或私人資訊，build 產物只存在
   GitHub Pages 部署裡。
5. **用 read-only PAT 讓 CI 讀 blog-vault**：備用、暫時、偶爾分享的前提下，
   有到期日的 fine-grained PAT 風險可控（見「風險與緩解」）。
6. **手動觸發**：workflow 只用 `workflow_dispatch`，不掛 push / PR。
7. **共用極簡 Frontmatter Schema（2027-01-02 定案）**：兩條通道共用 `id`（必填，
   `YYYYMMDD-HHmmss` 台灣時間 `+08:00`）與 `publish_sns` 陣列（允許值：`cf-pages`、
   `gh-pages`、`fb`、`ig`、`threads`、`kemori`）。本通道僅匯出含 `gh-pages` 的筆記，
   並於 export 階段自動由 `id` 推導 `date`、由檔名推導 `title`（`index.md` 採站名
   `FireWolf Notes`），再注入 `publish: true` 供 Quartz 建置。

## 架構

```text
blog-vault (private，正本，Obsidian vault)
├── *.md / <子資料夾>/          所有 Markdown 筆記（含 private）直接放根目錄下
├── index.md                    公開首頁（標 id + publish_sns: [gh-pages]）
└── （不含任何 GitHub Pages / Quartz 相關檔案）

blog (public，本 repo)
├── PLAN.md                     本文件
├── README.md                   通道說明（實作時改寫）
├── quartz.config.yaml          Quartz 設定（extends: default，只寫差異）
├── quartz.lock.json            plugin 版本鎖定（可選，建議）
├── scripts/                    fail-closed export script + leak check + 假資料測試
└── .github/workflows/deploy.yml

GitHub Actions runner（手動觸發）
  checkout blog（本 repo：workflow、Quartz 設定、export script）
  checkout blog-vault（read-only PAT，只當資料來源）
    → export staging（從 blog-vault 根目錄掃描，套用排除清單，只出 publish_sns 含 gh-pages）
    → staging leak check
    → Quartz build（釘版）
    → artifact leak check
    → deploy 到 GitHub Pages
```

網站位址預計 `https://firewolf-log.github.io/blog/`，
Quartz `baseUrl` 設 `firewolf-log.github.io/blog`（RSS / sitemap 需要）。

## 安全邊界：export，不是 Quartz

安全邊界在 export 步驟。Quartz 的 filter 只擋「不進網站」，
擋不住檔案進 public repo 或其 git history，所以 private 內容永遠不離開
blog-vault 與 CI runner 的暫存區。

Export 規則（fail-closed，2026-12-30 本機原型驗證，2027-01-02 對齊共用 Schema）：

- 掃描來源為 `blog-vault` 根目錄，並套用明確的排除清單（例如 `site/`、`scripts/`、
  `docs/`、`.obsidian/`、`.trash/`、`.github/`、`node_modules/`，以及根目錄系統檔
  `README.md`、`AGENTS.md`、`MEMORY.md` 等），避免系統檔被當成筆記處理或在 leak
  check 造成誤報。
- 只匯出 `publish_sns` 為 YAML 陣列且包含 `gh-pages`（所有陣列值皆在允許清單內）
  並具備合法 `id`（`YYYYMMDD-HHmmss`，不可重複）的筆記；未標記、空陣列或僅標
  `cf-pages`／SNS 平台 = 不匯出。
- Frontmatter 由 export 重新生成極簡欄位：`title`（取自檔名去 `.md` 及可選 `<id>-`
  前綴；`index.md` 固定 `FireWolf Notes`）、`date`（由 `id` 推導 ISO 8601 `+08:00`）、
  `publish: true`；`publish_sns` 與 `id` 等內部欄位絕不進 staging。
- 附件只帶被公開筆記引用到的，路徑以 `blog-vault` 根目錄為基準一併改寫。
- 公開筆記 wikilink 到非公開筆記 → 整批中止，列出連結待修，
  不默默斷鏈、不洩漏 private 標題。
- Leak check 掃 staging 與 build artifact（含搜尋索引、RSS、sitemap）：
  非公開筆記的 ID、標題、檔名、內部欄位字串任一命中就中止、不 deploy。
- Quartz 端第二層：啟用 ExplicitPublish（只 build `publish: true`），
  `publishAssets: referenced`（只公開被引用附件）。

已知限制：leak check 掃 ID/標題/檔名/欄位字串，不掃 private 內文行；
公開內文若手寫 private 內容的句子擋不下來，靠發佈前人工看 diff。
取消公開後重 build 可從網站移除，但已公開內容在 git history / 部署歷史
拿不回來，發佈當下就是不可逆點。

## PAT 與 secret 設定

由 repo 擁有者本人在 GitHub 設定建立與填入，token 不經聊天、不進任何檔案：

- Fine-grained PAT，Resource owner：`FireWolf-Log`
- Repository access：只勾 `blog-vault` 一個 repo
- Permissions：只給 **Contents: Read-only**（Metadata 會自動帶 Read）
- 到期日：先設 **90 天**，與「暫時」定位對齊；到期前設提醒輪替
- 填入本 repo 的 Actions secret，名稱 `BLOG_VAULT_READ_TOKEN`

## Workflow 設計要點

- 觸發：只有 `workflow_dispatch`（手動）。
- 權限：`contents: read`、`pages: write`、`id-token: write`。
- Checkout blog-vault 時 `persist-credentials: false`，
  token 不留在 runner 的 git 設定裡。
- 所有 Actions 與 Quartz 版本釘死（實作時確認當下最新 Quartz 版號再釘），
  不跟 floating latest；升級是主動改版號加一次驗證 build。
- 順序固定：export → staging leak check → Quartz build →
  artifact leak check → upload Pages artifact → deploy。
  任一步失敗都不 deploy，線上維持上一版。
- GitHub Pages 的 Source 設為 **GitHub Actions**。

## 手動發佈流程

1. 在 blog-vault 根目錄（或其筆記子資料夾）把要分享的筆記加上 frontmatter：
   `id: YYYYMMDD-HHmmss` 與 `publish_sns: [gh-pages]`（或 `[cf-pages, gh-pages]`），
   commit 到 blog-vault。
2. 到本 repo 的 Actions 手動觸發 deploy workflow。
3. 看 workflow 的 export 報告（新增/變更/移除清單）與 leak check 結果。
4. 開網站驗證：新筆記在站上；已知 private 筆記不在站上、
   不在搜尋、不在 RSS / sitemap。
5. Cloudflare 那邊不受影響，不需要同步任何東西。

## MVP 實作步驟

1. 本 repo 現有狀態（README、`test_instagram_api.py`）先打 archive tag 保存。
2. Export script 與測試（僅使用假 fixture）從本機原型搬進本 repo `scripts/`，
   掃描來源改為 `blog-vault` 根目錄並加上系統目錄／系統檔排除清單；
   補上首頁來源（`blog-vault` 根目錄一篇標公開的 `index.md`，不在本 repo 手寫）。
3. 在本 repo 寫 `quartz.config.yaml`：pageTitle、baseUrl、ExplicitPublish、
   `publishAssets: referenced`，其餘跟官方預設。
4. 寫本 repo 的 deploy workflow；改寫 README 說明本通道定位。
5. 擁有者建立 PAT 並填入 secret（見上）。
6. 首次手動觸發：用一篇公開測試筆記加一篇 private canary 驗證
   canary 不上站、不進搜尋/RSS；驗證通過才算 MVP 完成。

## 風險與緩解

- **PAT 能讀整個 blog-vault**，不是只讀公開筆記（GitHub 無此粒度）。
  緩解：fine-grained、單 repo、read-only、90 天到期、
  只在手動觸發的 runner 裡短暫出現、`persist-credentials: false`、
  Actions 釘版。備用暫時通道、分享量少，此暴露面可接受；
  若通道變成長期或分享量變大，重新評估改成本機 build（零鑰匙）
  或 workflow 移到 blog-vault 私有側、鑰匙只寫 public repo。
- **Public repo 檔案衛生與 schema 同步**：`quartz.config.yaml`、export script
  與測試放在 public 的 `blog` repo，測試只能使用假 fixture，不可出現真實私人筆記
  名稱、內容或秘密；若 `blog-vault` 變更 frontmatter 欄位或根目錄系統檔清單，
  須同步更新本 repo 的 export script。
- **第三方 Action 供應鏈**：釘版號，不跟浮動 tag。
- **Quartz 升級破壞**：釘版，偶爾發佈的站最怕 latest 默默改預設。
- **PAT 過期忘記**：到期前提醒；過期只會讓 workflow 失敗，不會洩漏。

## 未定事項

- 站名（pageTitle）與是否開 graph / search / explorer 等 Quartz 預設功能。
- 自訂網域：暫時不用，先用 `firewolf-log.github.io/blog`。
- 通道退場條件：備用需求消失或 PAT 到期不續時，停用 workflow、
  撤銷 PAT、視需要下架 Pages。
