# 臺北市補習班違規查詢工具

整理自臺北市政府教育局「[補習班查察違規名冊](https://www.doe.gov.taipei/News.aspx?n=DE7996D42897B3BD&sms=69B4E6B26379EE4E)」111 年 1 月至今的每月公開 PDF，提供手機與桌機皆可快速搜尋的互動式查詢網頁。

## 線上使用（手機／桌機瀏覽器）

- **查詢網頁**：https://enhow1108.github.io/taipei-cram-school-violations/
- **原始資料下載**：
  - [`violations.json`](https://enhow1108.github.io/taipei-cram-school-violations/violations.json)
  - [`violations.csv`](https://enhow1108.github.io/taipei-cram-school-violations/violations.csv)（UTF-8 BOM，Excel 可直接開啟）

## 功能特色

- 支援**多關鍵字即時搜尋**（空白分隔、「台／臺」互通）並高亮顯示命中字。
- **查詢結果狀態卡**：有查到即標示筆數、罰鍰總額及是否含持續列管／停招／廢止立案／累犯；查無紀錄顯示安心提示並附教育局官網與「未立案補習班公告」連結。
- 支援**公告月份、行政區、違規項目、改善／裁罰狀態、排序**篩選，搭配互動 KPI 統計卡片與可展開的 Chart.js 統計長條圖。
- 點擊單筆卡片開啟詳情視窗，自動彙整**同班名或同地址**歷次紀錄，並支援一鍵複製摘要與匯出 CSV。

## 自動與手動更新

- **每月自動更新**：已設定 GitHub Actions（`.github/workflows/update-and-deploy.yml`），於每月 15 日與 28 日台灣時間 09:00 自動執行 `update.py` 增量抓取新公告月份、提交回 `main` 並自動重新部署 GitHub Pages；亦可於 GitHub Actions 頁面隨時手動點擊 **Run workflow**。
- **本機手動更新**：
  ```bash
  pip install -r requirements.txt
  python update.py
  ```
