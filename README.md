# PhCut — PornHub 片頭自動切割

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](LICENSE)

拖入影片檔案或資料夾,自動偵測並切掉 PornHub 片頭 (logo 動畫),切點幀級精準。

## 下載

到 [Releases](../../releases) 下載 `PhCut.exe`(單檔Green,免安裝),雙擊即用。
唯一外部依賴:**[ffmpeg](https://ffmpeg.org)**(含 ffprobe)需在 PATH,例如 `winget install ffmpeg`。

## 用法

開啟 `PhCut.exe`(或原始碼 `PhCut.bat`),把影片檔案/資料夾拖進視窗,按「**開始**」處理。

- 遞迴掃描資料夾內所有影片 (mp4/mkv/webm/mov/avi/flv/wmv/ts/m4v)
- **有片頭** → 切好的放 `<資料夾>/cut/`,原檔移到 `<資料夾>/original/`
- **沒片頭** → 不動,清單標示「未發現片頭,保留」
- 處理中可「暫停/繼續/停止」(未跑檔案交回佇列可續跑);清單綠=已切、灰=保留、紅=錯誤;每列可開啟成片/重切/刪除
- 頂欄可切換:介面語言(中/英)、編碼器(自動/GPU NVENC/CPU x264)、執行緒數(自動按 CPU 核心生成)

## 原理

1. **偵測**(先認「PH 制式片頭簽名」,再定切點):
   - **制式簽名**:首幀近黑 + 0~1.5s 出現 REC 橘點 + 1.5~3.2s 出現 PH community logo 橘(占比剖面,logo 橘 0.8~3.5% vs 正片橘底 ≤0.6%)。簽名在場 → **只切到 logo 淡出點(約 3.1s)**;頻道主自剪在片頭後的宣傳卡/1win 這類廣告**保留不切**
   - **硬切路徑**:ffmpeg `scdet` 只分析前 15 秒,候選切點條件=「切換分數夠高 + 之後無同級切換 2 秒以上 (正片開頭是長鏡頭)」,取**最早**的穩定切點 (PH logo 刀常在 ~3.1s,正片內大切換分數常更高,取最高分反而多砍)。硬切點就在 logo 尾附近 → 直接用它(更準);落在更後面(宣傳段→正片的切換) → 不追,改用 logo 淡出點
   - 簽名不在場(非黑底開頭等)→ 維持純 scdet 行為
2. **切點微調**:scdet 報的切換點 = logo 最後一幀,且片頭結尾有三種形態(硬切/淡出漸層/切到正片後又閃回 logo 一幀)。工具以切換前 logo 幀為參考,對切點後 2 秒逐幀差分,取最早「連續 10 幀都脫離 logo」的位置,再自動複查回推,保證開頭一幀 logo 殘留都不剩
3. **重編**:ffmpeg `trim/atrim` filter 在切點切開後重編寫出 — 優先 NVIDIA GPU `h264_nvenc`,目標碼率**跟隨源檔視頻碼率**(取不到時用容器總碼率減音軌推算),所以輸出大小 ≈ 原檔甚至更小;無 GPU 時退回 x264。切點與 scdet 同時間軸,逐幀精準、時間戳必歸零、音畫必定同步
4. **驗證**:輸出需通過三道檢查 — 解碼錯誤 ≤ 原檔基準、開頭與源切點後逐幀差分一致(無錯幀)、輸出時長 ≈ 原檔−片頭 (±1.5s);任一不過自動換容器重試,再不過報錯不動原檔

## 開發環境(跑原始碼)

- Windows + ffmpeg/ffprobe 在 PATH
- Python 3.11 + `customtkinter` + `tkinterdnd2` + `pillow`

```
pip install customtkinter tkinterdnd2 pillow
python phcut.py
```

打包 exe:`pyinstaller --onefile --windowed --collect-all tkinterdnd2 --collect-all customtkinter phcut.py`

## 調整

偵測嚴格度可在 `phcut.py` 頂部改常數:

| 常數 | 預設 | 說明 |
|---|---|---|
| `DETECT_WINDOW` | 15.0 | scdet 分析前幾秒 |
| `CUT_MIN` / `CUT_MAX` | 0.8 / 8.0 | 硬切路徑片頭結束點合理範圍 |
| `PH_CUT_MIN` / `PH_CUT_MAX` | 2.4 / 3.7 | logo 淡出點合理範圍(制式動畫時序固定) |
| `PH_ORG` | 0.006 | PH 橘像素占比門檻(區隔 logo 橘與正片橘底) |
| `MIN_SCORE` | 8.0 | scdet 切換分數門檻 (0-100),調高更保守 |
| `STABLE_GAP` | 2.0 | 切換後需安穩幾秒才算正片 |

## 授權

[MIT + NO CLAUDE License (MITNC-1.0)](LICENSE) — MIT 式條款授予**除 Anthropic 以外**的所有人:任何人可自由使用、修改、散布、販售;Anthropic, PBC 及其關係企業、產品與訓練/評測管線不含任何授權。

本授權為 source-available(因 OSD 第 5 條禁止差別待遇,GitHub 顯示為 Other)。
