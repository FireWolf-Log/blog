# FireWolf-Log / blog

Quartz + GitHub Pages **備用發佈通道**（手動觸發、只發佈精選公開筆記）。

> 完整規劃與安全邊界請見 [`PLAN.md`](./PLAN.md)。
> 原 `sns-archiver` 時期的檔案已保存於 Git tag `archive/pre-quartz`。

## 定位與邊界

- **正本在 `FireWolf-Log/blog-vault`（private）**：本 repo 不放任何真實 Markdown 筆記、不留私人資料，也不 commit build artifact。
- **手動觸發（`workflow_dispatch`）**：不掛 `push` / `pull_request` 自動部署。
- **Fail-closed 匯出 + 雙重 Leak Check**：
  1. 只匯出 `visibility: public` 且非 `draft: true` 的筆記（須具備 `title` 與 `date` / `created`）。
  2. Frontmatter 採 allowlist 重建（`title`、`date`、`created`、`tags`、`aliases`、`description`）並寫入 `publish: true`，剝除 `visibility`、`syndicate`、`posted` 等內部欄位。
  3. 公開筆記連結到非公開筆記或系統檔時整批中止。
  4. 匯出完成後立即刪除私有 `blog-vault` checkout，再交由釘版 Quartz（`v5.6.0`）建置。
  5. Staging 與最終建置產物（HTML、搜尋索引 `contentIndex.json`、RSS、sitemap）皆通過 leak check 後才上傳與部署 GitHub Pages。
  6. CI log 預設不印出任何私人筆記的檔名或標題。

## 目錄結構

```text
.
├── .github/workflows/deploy.yml   # 手動部署 workflow（Actions 與 Quartz 全釘版）
├── quartz.config.yaml             # Quartz 5 設定（extends: default）
├── scripts/
│   ├── export_notes.py            # Fail-closed export + staging/artifact leak check
│   ├── test_export_notes.py       # 假資料單元測試
│   └── requirements.txt           # PyYAML 版本鎖定
├── PLAN.md                        # 規劃文件
└── README.md
```

## GitHub 首次設定（一次性）

1. **建立 Fine-grained PAT**：
   - Resource owner：`FireWolf-Log`
   - Repository access：只勾選 `blog-vault`
   - Permissions：**Contents: Read-only**（Metadata 會自動帶 Read）
   - Expiration：建議 90 天並設到期提醒
2. **填入 Actions Secret**：
   - 到本 repo 的 **Settings → Secrets and variables → Actions** 新增 `BLOG_VAULT_READ_TOKEN`。
3. **開啟 GitHub Pages**：
   - 到本 repo 的 **Settings → Pages**，將 **Source** 設為 **GitHub Actions**。
4. **手動觸發部署**：
   - 到 **Actions → Deploy Quartz site to GitHub Pages → Run workflow**。

## 本機測試

```bash
# 執行單元測試（使用假資料）
python3 -m unittest discover -s scripts -p "test_*.py" -v

# 本機試跑 export 與 staging leak check（可加 --verbose-private 方便除錯）
python3 scripts/export_notes.py export \
  --source ../blog-vault \
  --staging /tmp/quartz-staging \
  --manifest /tmp/quartz-manifest.json \
  --verbose-private

python3 scripts/export_notes.py check-staging \
  --staging /tmp/quartz-staging \
  --manifest /tmp/quartz-manifest.json \
  --verbose-private
```
