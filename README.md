# 台股追蹤網站 (TW Stock Tracker)

一個以**臺灣證券交易所（TWSE）公開資料**為唯一資料來源的台股追蹤單頁儀表板。

- 單一 HTML 檔、CSS 全內嵌、**零外部依賴**（除 TWSE API 外）、**零 JavaScript 框架或圖表函式庫**
- 所有圖表皆為**手算座標的 inline SVG**
- 符合台股慣例的**紅漲綠跌**配色
- 響應式設計（RWD），桌機／平板／手機皆可閱讀

---

## 🔗 線上瀏覽

啟用 GitHub Pages 後，可直接開啟：

```
https://<你的帳號>.github.io/tw-stock-tracker/
```

---

## 📁 專案結構

```
.
├── index.html              # 最新版（v6）— GitHub Pages 首頁，由 GitHub Actions 每小時自動更新
├── versions/
│   ├── v1/index.html       # v1：加權指數概況 + 自選股清單（靜態快照）
│   ├── v2/index.html       # v2：+ MA5／MA20 均線 + 成交量柱狀圖
│   ├── v3/index.html       # v3：+ 重新整理／自動更新（前端 fetch TWSE API）
│   ├── v4/index.html       # v4：+ 漲幅前十名／跌幅前十名／2330 台積電
│   ├── v5/index.html       # v5：+ MA5／MA20 黃金交叉／死亡交叉標示
│   └── v6/index.html       # v6：+ 每日自動更新快照（與根目錄 index.html 同內容）
├── scripts/
│   ├── update_snapshot.py  # 抓取 TWSE 公開資料並重寫 index.html 的內建快照
│   └── analyst.py          # 「韭經考驗的台股戰士-宇程君」每日角色評論產生器
├── assets/
│   └── yu_cheng_jun_avatar.png  # 宇程君角色頭像（使用者提供之插圖，等比裁切後隨 repo 版控）
├── tests/
│   ├── fixtures/           # 從 TWSE 實際擷取的原始回應樣本（讓測試可離線重播）
│   ├── capture_fixtures.py # 重新擷取樣本（只連網一次，手動執行）
│   ├── _harness.py         # FakeAPI 假取樣器 + 逐端點故障注入（測試不連網）
│   └── test_update_snapshot.py  # 單元／整合測試
├── .github/workflows/
│   ├── update-snapshot.yml # 排程：每小時（台北時間，週一至週五）自動更新快照（先跑測試）
│   └── tests.yml           # push／PR 時自動執行測試（Python 3.9 / 3.11 / 3.13）
├── LICENSE                 # MIT
├── .nojekyll               # 停用 Jekyll，確保 GitHub Pages 直接原樣輸出
└── README.md
```

各版本皆為**完整可獨立開啟的單檔**，方便逐版對照功能演進。
`versions/vN/index.html` 也可直接以網址瀏覽，例如 `/versions/v5/index.html`。

---

## 🔄 自動更新（GitHub Actions）

`index.html` 的內建快照由 **GitHub Actions 每小時自動更新**，不需人工維護。

### 排程時間

| 項目 | 內容 |
|---|---|
| Cron | `0 * * * 1-5`（每小時整點，UTC） |
| 台北時間 | **每小時 1 次（UTC+8）**，涵蓋台北週一 08:00 至週六 08:00 |
| 說明 | 每個交易日的盤後時段都會被多次涵蓋，資料一釋出就自動更新；不必猜測證交所端點的釋出時間 |

**為什麼改成每小時？** 證交所盤後統計端點的釋出時間不一致且常有延遲：`STOCK_DAY_ALL` 約 13:52–13:54 才換日、`MI_INDEX` 更晚、三大法人 `BFI82U` 約 **15:10** 才公布。若只跑單一固定時間，一旦剛好落在資料尚未釋出時，當天就完全不會更新；改成**每小時重試**可自動吸收這個不確定性，不需要猜時間。

- **排程觸發（每小時）**：帶 `--allow-not-ready`。若端點尚未釋出當日資料，視為「本次略過」——**不寫檔、以 0 結束**（workflow 保持綠燈、不寄失敗通知），下一個整點再試。
- **手動觸發**：不帶該旗標。人工跑就是為了嚴格檢查，資料不齊即**失敗**，以便及早發現真正的異常（端點改版、缺欄位、合計不符…）。

所有執行共用同一組 `concurrency` 群組，不會同時執行而互相覆蓋。

### 手動觸發

1. 前往 repo 的 **Actions** 頁籤
2. 左側選擇 **「Update snapshot」**
3. 點 **「Run workflow」** → 選 `main` 分支 → 執行

也可以用 GitHub CLI：

```bash
github workflow run update-snapshot.yml --repo <你的帳號>/tw-stock-tracker
```

### 腳本

`scripts/update_snapshot.py`（**僅使用 Python 標準函式庫**，無需 `pip install`）

```bash
# 在本機執行，更新 index.html 的內建快照
python3 scripts/update_snapshot.py --file index.html

# 只檢查、不寫入檔案
python3 scripts/update_snapshot.py --file index.html --dry-run

# 端點尚未釋出當日資料時，視為「本次略過」並以 0 結束（不寫檔、輸出 CHANGED=0）
# 供排程觸發使用（手動觸發刻意不帶）；真正的錯誤仍會以非 0 結束
python3 scripts/update_snapshot.py --file index.html --allow-not-ready
```

| 步驟 | 動作 |
|---|---|
| 1 | 抓取 `STOCK_DAY_ALL`（全市場每日收盤行情），以其回傳資料自帶的日期為基準 |
| 2 | 抓取 `MI_INDEX?type=MS`（成交金額、漲跌家數） |
| 3 | 抓取 `FMTQIK`（近 18 個月加權指數歷史日資料） |
| 4 | 抓取 `MI_5MINS_HIST` 並做**一致性驗證**（收盤指數、漲跌點數兩來源比對） |
| 5 | 計算 MA5／MA20、交叉事件、漲跌幅排行榜與全部圖表座標 |
| 6 | 抓取 `BFI82U`（近 20 個交易日三大法人買賣超）並重算法人資金動向 |
| 7 | 抓取總經指標（FRED 6 項 ＋ TWSE `BWIBBU_ALL` 大盤本益比中位數） |
| 8 | 計算台股加權指數 vs 美債 10 年期殖利率的相關性（近 60 個交易日） |
| 9 | 建立市場情緒區塊（VIX 與恐懼貪婪指數並排），並輸出 Step Summary 用的 Markdown |
| 寫入 | 只重寫標記之間的區塊（HTML 區塊用 `<!--SNAP:…-->`；位於 `<script>` 內的區塊用 `/*SNAP:…*/`，因為 HTML 註解在 `<script>` 內會被當成單行註解而破圖 JS），其餘 HTML／CSS／JS 完全不動。這不是獨立步驟，而是上面 9 步的寫入方式 |

### 台股 vs 美債殖利率 相關性

頁面新增「台股 vs 美債殖利率」區塊，用雙軸折線圖對照加權指數（左軸）與美債 10 年期殖利率（右軸），並計算兩個相關係數：

- **水準相關**：兩條線整體同向／反向的程度。
- **日變動相關**：單日變化是否同步（台股用報酬率 %、殖利率用百分點差 pp，各自轉成變動後再算），較不受長期趨勢造成的假性相關影響。

**對齊規則（避免前視偏誤）**：台股 `d` 日 13:30 收盤時，美國 `d` 日的殖利率尚未公布（美國當日收盤在台北時間隔日清晨）。因此台股 `d` 日一律對應**日期嚴格早於 `d` 的最後一筆**美國觀測值，絕不使用同日或未來資料。此規則有單元測試鎖住。

**資料來源**：台股加權指數取自 `FMTQIK`；美債 10 年期殖利率取自 **FRED `DGS10`**（美國聯準會 H.15）。FRED 以 `.` 或空字串表示缺值（假日、未公布），一律略過，不會被當成 0。

**失敗處理**：相關性屬補充資訊，來源與證交所主資料不同步。若 FRED 取不到或可對齊的交易日不足 20 筆，**保留頁面既有區塊並印出警告**，不讓整個每日更新中斷，也絕不寫入空白或 0。

### 市場情緒（VIX 與恐懼貪婪指數）

頁面把 **VIX 恐慌指數**（FRED `VIXCLS`）與**恐懼貪婪指數**（本頁以台股資料編製）**並排**呈現，各含大數字、分區標籤、迷你走勢線與觀測日，並給一句「同向／分歧」的判讀。

**刻意不合成單一分數**：VIX 反映美股 S&P 500 的隱含波動率，恐懼貪婪指數反映台股，兩者衡量不同市場、方法不同。平均成一個數字會製造一個不存在的指標，因此只並列呈現。判讀時把兩者都換算成「恐懼程度 0–100」（恐懼貪婪取 `100 − 值`、VIX 取近期百分位）再比較，相差 20 分以內視為同向。

**恐懼貪婪指數取自頁面 `FG_DATA`**，不另算一份 —— 該指數由前端以 TWSE 即時資料重算，另算會出現兩個互相矛盾的版本。前端重算後也會同步這個面板。

### Step Summary（每日 workflow）

每日 workflow 會把市場情緒摘要寫進 GitHub Actions 的 **Step Summary**，方便每天直接看兩個數字：

```bash
python3 scripts/update_snapshot.py --file index.html --summary-out /tmp/sentiment-summary.md
```

摘要包含：兩個指標的數值／分區／**各自的觀測日**／來源、綜合判讀、恐懼程度換算與 VIX 百分位基準。設計原則：

- 兩個指標來源不同步，**各自標示觀測日**，不假裝同一天。
- 取不到時明說「本次未取得」並帶出失敗原因，**絕不補 0 或沿用舊值假裝成功**。
- 摘要步驟在 workflow 中為 `if: always()`，即使快照更新失敗也照寫，才能看到失敗原因。
- 未指定 `--summary-out` 時不產生任何檔案。

### 更新範圍

腳本會重寫以下內建快照區塊：加權指數概況、漲跌家數、走勢圖（收盤／MA5／MA20／成交量柱）、MA 交叉事件清單、漲幅前十名／跌幅前十名／2330 台積電排行、法人資金動向（三大法人買賣超與 20 日累計），以及頁尾資料時間。

### 資料來源

全部取自**臺灣證券交易所（TWSE）公開資料**，與頁面前端使用的端點相同（見下一節）。

### 非交易日與盤中行為

- **`STOCK_DAY_ALL` 會忽略 `date` 參數，永遠回傳「最後交易日」的資料。** 腳本因此不依賴請求參數，而是**以回傳資料自帶的日期欄位為準**，再用該日期去查其他端點，避免兩個端點落在不同交易日的錯配。
- **端點釋出時間**：證交所盤後統計端點（`STOCK_DAY_ALL`、`FMTQIK`、`MI_INDEX`、`BFI82U`）並非 13:30 收盤即同步，實際釋出時間會往後遞延（`STOCK_DAY_ALL` 約 13:52–13:54、三大法人 `BFI82U` 約 15:10）。因此每小時的排程若遇到端點尚未更新，會以當時可見的最後交易日資料為準而**不建立 commit**（不寫入空白或假資料），並以 0 結束；待端點釋出後的下一個整點即自動寫入，無須人工補跑。
- 排程僅在**週一至週五**執行；遇國定假日時，端點回傳的仍是前一個交易日資料，腳本會據實標註該日期（**不會寫入空白或假資料**）。
- 因此**週末與假日執行是安全的**：結果要嘛無變化（不建立 commit），要嘛正確標註為前一交易日。

### 失敗處理

任一抓取、解析或一致性驗證失敗，腳本會以**非 0 結束且不寫入任何檔案** —— workflow 隨之失敗（會寄送通知），`index.html` 完整保留原樣，**絕不寫入空值或示意數字**。僅在檔案內容確實改變時才建立 commit（無變化則直接結束）。

唯一的例外是「端點尚未釋出當日資料」：帶 `--allow-not-ready` 時（每小時排程）視為本次略過，以 0 結束並輸出 `CHANGED=0`，不建立 commit。真正的錯誤（HTTP 500、壞 JSON、缺欄位、合計不符）在任何情況下都會失敗。

---

## 📊 資料來源（臺灣證券交易所公開資料）

| 顯示項目 | 端點 | 更新頻率／延遲 |
|---|---|---|
| 加權指數（值） | `www.twse.com.tw/rwd/zh/TAIEX/MI_5MINS_INDEX` | **約 5 秒** |
| 加權指數（漲跌、開高低） | `www.twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST` | 當日，隨盤中更新 |
| 成交金額、漲跌家數 | `www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?type=MS` | 盤中約 1 分鐘級 |
| 個股股價／漲跌／成交量（全市場） | `www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY_ALL` | 盤後為當日收盤價 |
| 加權指數歷史日資料（走勢圖／均線／交叉） | `www.twse.com.tw/rwd/zh/exchangeReport/FMTQIK` | 盤後 |

> 上列 `www.twse.com.tw` 端點皆回傳 `Access-Control-Allow-Origin: *`，因此可**由瀏覽器前端直接 fetch**。

### 未採用的來源與原因（誠實揭露）

| 端點 | 原因 |
|---|---|
| `mis.twse.com.tw` / `getStockInfo.jsp`（即時報價 API） | 經真實瀏覽器實測**被 CORS 阻擋**（無 `Access-Control-Allow-Origin`），且加上 `&callback=` **不會回傳 JSONP 包裝**，故無法以 JSONP 繞過。**因此在瀏覽器端不可用。** |
| `openapi.twse.com.tw`（OpenAPI 公開資料） | 同樣**無 CORS 標頭**，瀏覽器端不可用（已於沙盒端實測抓取成功，但無法前端直連）。 |

---

## ✨ 功能清單

### 大盤概況
- 加權指數大字顯示、漲跌點數與漲跌幅
- 開盤／最高／最低／振幅
- 四格 KPI：成交金額、一般股票成交金額、上漲家數、下跌家數
- 市場漲跌家數數字卡 + 堆疊比例條（上漲／下跌／持平百分比）

### 走勢圖（v2 起）
- 近 **60 個交易日**加權指數收盤折線（含面積填色）
- **MA5／MA20 雙均線**（不同顏色 + 圖例 + 各自最新數值）
- **成交量柱狀圖**副圖（與主圖共用 X 軸，紅漲綠跌）
- 格線、雙軸刻度標籤、終點值標註

### 黃金交叉／死亡交叉標示（v5 起）
- 由 `FMTQIK` **260 個交易日**完整歷史計算 MA5／MA20，程式判定交叉（差值由負轉正＝黃金交叉、由正轉負＝死亡交叉）
- 走勢圖上以**垂直虛線 + 圓點 + 日期膠囊**標示，採**交錯高度**避免標籤重疊
- 圖下列出**完整交叉事件清單**（日期／類型／當時指數點位），並標註哪些落在圖表區間內
- 附黃金交叉／死亡交叉的意義說明

### 漲跌幅排行（v4 起）
- **當日漲幅前十名**（依漲跌幅由高到低，紅字）
- **當日跌幅前十名**（依漲跌幅由低到高，綠字）
- **2330 台積電**單獨一檔，固定顯示
- 每檔顯示股票代號、名稱、收盤價、漲跌、漲跌幅，並附漲跌幅比例條
- 另附自選股漲跌幅雙向比較圖

### 即時更新（v3 起）
- 「**重新整理**」按鈕：點擊後即時抓取最新報價
- 「**自動更新**」開關：每 60 秒自動更新（可分頁切回前景時立即重抓）
- 顯示**最後更新時間**與載入中／成功／失敗狀態提示
- **失敗時自動退回內建快照**，並以紅色提示標示目前顯示的是「即時資料」還是「快照資料」

### 視覺與可達性
- 紅漲綠跌（多頭 `rgb(214,43,28)` / 空頭 `rgb(11,143,76)`）符合台股慣例
- 文字對比度全部通過 **WCAG AA（≥ 4.5:1）**
- `prefers-reduced-motion` 無障礙處理、圖表具 `aria-label`、`lang="zh-Hant"`
- 三段 RWD 斷點（1180 / 980 / 760 / 400px）

---

## 🚀 使用方式

1. **直接開啟**：下載 `index.html`，用瀏覽器雙擊即可（無需伺服器、無需建置）
2. **線上瀏覽**：開啟 GitHub Pages 網址
3. **重新整理即時資料**：點右上角「重新整理」按鈕（需網路連線至 `www.twse.com.tw`）

> ⚠️ 若在**離線**或**被封鎖 TWSE 網域**的環境開啟，頁面仍可正常顯示，並會顯示內建的當日快照資料（狀態標示為「快照資料」）。

---

## ⚠️ 已知限制

1. **個股無法取得盤中逐筆即時報價**：`mis.twse.com.tw` 被 CORS 阻擋（見上），個股改走 `STOCK_DAY_ALL`，**盤後即為當日收盤價，盤中該端點可能尚未含當日資料**。真正 5 秒級的即時性**僅適用於大盤指數**。
2. **MA5／MA20 均線、成交量副圖與交叉事件為內建快照**，**不隨「重新整理」變動**（歷史日資料端點為盤後更新）。
3. **均線為落後指標**：訊號必在趨勢形成後才出現，盤整時易反覆交叉產生假訊號（本資料區間即出現連續兩日反轉、連續三次交叉的情形），**僅供參考**。
4. **窄螢幕隱藏圖上日期標籤**：1180px 以下會隱藏 SVG 內的交叉日期膠囊（避免文字縮到不可讀），改以圖下彩色摘要列與交叉事件清單呈現。
5. **本頁為靜態快照**：重新整理僅更新大盤即時值與漲跌幅排行，不重算走勢圖與均線。

---

## 🧪 資料正確性驗證（開發過程實際執行）

- **個股收盤價**：`STOCK_DAY_ALL` 與 `MI_INDEX type=ALL` 兩來源**逐檔比對全市場 1,380 檔，0 筆不符**
- **加權指數**：`MI_5MINS_INDEX`（即時）與 `MI_5MINS_HIST`（當日）與 `FMTQIK`（歷史）三來源交叉驗證一致
- **漲跌家數母體**：以排除規則篩出 1,075 檔，其**上漲 386／下跌 546／持平 140** 與官方股票統計**完全吻合**（差額 9 檔正是官方列為「未成交 6 家」與「無比價 3 家」）
- **均線與交叉**：MA5／MA20 尾點與快照一致；4 個交叉點座標、三組均線數值與原始 `FMTQIK` 重算結果**零誤差**，且皆通過符號翻轉斷言

---

## 🧪 執行測試

`scripts/update_snapshot.py` 附有單元／整合測試，**測試期間完全不連網**：所有 HTTP
請求都會被攔截，改以 `tests/fixtures/` 內、從臺灣證券交易所**實際擷取**的原始回應
樣本重播，並可逐端點注入故障（HTTP 500、timeout、空回應、HTML 錯誤頁、壞 JSON、
欄位缺失、非交易日、欄位格式異常…）。

```bash
python3 -m unittest discover -s tests -t . -v      # 全部執行（建議，共 226 個案例）
python3 -m unittest tests.test_update_snapshot -v  # 同上，指定模組
python3 -m unittest tests.test_update_snapshot.TestNoNetwork -v  # 只驗證「不連網」
python3 -m unittest tests.test_update_snapshot.TestDisclaimerPreservation -v  # 只驗證免責聲明不被覆寫
python3 -m unittest tests.test_update_snapshot.TestVerifyOutputGuards -v  # 只驗證寫檔前閘門
```

> 亦可使用 pytest（`pip install pytest && python3 -m pytest tests/ -v`），但
> **CI 不依賴 pytest**，只使用 Python 標準函式庫的 `unittest`，因此無需 `pip install`。

### 涵蓋範圍

| 情境 | 驗證重點 |
|---|---|
| **正常交易日** | 25 組 SNAP 區塊全部由本次資料重建（以哨兵字串證明）、輸出含 `<svg>` wrapper／折線／量柱／交叉標記、數字與樣本逐一相符 |
| **非交易日／假日** | 資料未變 → `CHANGED=0`、**不寫檔**、檔案位元組不變、時間戳沿用 |
| **缺資料** | 任一端點空陣列／null／缺欄位／HTTP 500／timeout／空回應／HTML 錯誤頁 → **非 0 結束且原檔位元組完全不變**，且不留暫存檔 |
| **資料格式異常** | 千分位逗號、空字串、`--`、Unicode 負號、非數字、HTML 標籤、欄位數不足、除以零 → 個股層級「排除」而非崩潰；**單一壞列不得讓整支程式失敗**（`TestToleratedMalformedRows`） |
| **時間戳邏輯** | 資料未變沿用舊時間戳；資料有變改用本次擷取時間（避免新資料配舊時間戳） |
| **交叉事件計算** | 以可控合成資料驗證 MA5／MA20 黃金／死亡交叉的判定與日期，並確認每一筆都是真實的差值變號 |
| **不連網保證** | 將 `socket.socket` 換成會拋例外者，完整流程仍須成功 |
| **免責聲明保存** | 英文免責聲明必須逐字為指定版本且恰好一次；確認它落在所有 SNAP marker **之外**（否則腳本重寫會覆蓋）；實際跑一次會寫檔的更新，驗證更新後新文字仍在、舊文字（`As an AI Agent`…）不得回來、中文免責聲明保留，且 `.disc` 區塊位元組不變 |
| **寫檔前閘門** | `verify_output()` 的每一條防護分支都必須真的 raise：空白區塊、`idx-val`／`kpi-amt` 非數字、輸出含 `None`／`undefined`／`{{`、區塊過短、未閉合 HTML 註解、`<script>` 內出現 HTML marker、SVG 缺 wrapper／`role="img"`／`viewBox`／`<title>`／`area-f`／`line-ma20`／`cx-dot`／`v-down`（`TestVerifyOutputGuards`） |
| **純函式邊界** | `n2()` 對空字串／`--`／`N/A`／`nan`／`None`／list／dict 皆回 `None`，對千分位／Unicode 負號／HTML 標籤／百分比／`0` 正確解析；`sma()` 窗口未滿回 `None`；`axis_layout()` 對全平序列仍能覆蓋；`vol_layout(0)` 不除以零；`_parse_cnt()` 處理缺值與 `1,234(56)` 格式（`TestHelperEdgeCases`） |
| **故障注入無死碼** | 每個定義的故障注入都必須被至少一個測試引用（`test_no_unused_fault_names`），防止日後新增故障卻忘了接上測試 |
| **宇程君角色文字** | 同一份 `cfg` 重跑必須逐位元組相同、且把時鐘移到隔天仍不得改變（證明無 `random`／`datetime.now` 相依）；改指數或改量能必須使文字改變（證明數字非寫死）；輸出必須含當日指數、漲跌家數、成交金額、MA5／MA20、交叉筆數、2330、漲跌幅榜首等真實數字；必須含「韭齡多年的虛擬分析失／AI 生成虛擬角色／非投資建議」等誠實標示，且不得殘留舊標籤（`TestAnalyst*`） |

### 重新擷取樣本

日後若 TWSE 回應格式變動，可重新擷取（**只有這一步會連網**）：

```bash
python3 tests/capture_fixtures.py
```

> ⚠️ **重要不變量：**`tests/fixtures/` 與版控中的 `index.html` 必須描述**同一個交易日**。
> 整份測試套件預設「版控的 index.html 已是 fixtures 的重播結果」，因此
> `clean_run()`（離線重播）跑完後必須**不改變檔案內容**（`CHANGED=0`）。
> 若以**即時**資料（`python3 scripts/update_snapshot.py`）更新 index.html，
> 卻沒有同時重新擷取 fixtures，那麼 fixtures 會停在較早的交易日，
> 重播就會改寫頁面 —— 這會讓 `test_dry_run_never_writes`、
> `test_force_meta_writes_timestamp_without_data_change` 與
> `TestToleratedMalformedRows` 一併失敗（2026-10-15 實測即發生此情況）。
> 正確順序：**先重擷取 fixtures → 再以 fixtures 重播產生 index.html → 最後跑測試**。
>
> ```bash
> python3 tests/capture_fixtures.py          # 1) 更新樣本（連網）
> python3 -c "                              # 2) 以樣本重播產生 index.html（離線）
> import sys; sys.path.insert(0,'tests'); sys.path.insert(0,'scripts')
> import _harness as H
> with H.FakeAPI(): H.run_cli(['--file','index.html'])
> "
> python3 -m unittest discover -s tests -t .   # 3) 應為全綠
> ```
>
> 正式站仍由 GitHub Actions 以**即時**資料每日更新 index.html（見 `update-snapshot.yml`），
> 該流程與上面的樣本重播互不衝突：CI 在更新前先跑測試，測試永遠用樣本、不連網。

---

## 🎭 宇程君（韭齡多年的虛擬分析失）

頁面上的「韭經考驗的台股戰士-宇程君」是 **AI 生成的虛擬角色**，頁面標示其角色為
**「韭齡多年的虛擬分析失」**，**不是真人**。（「分析失」為指定的諧音寫法，勿改為「分析師」。）

- 每段文字由 `scripts/analyst.py` 於每日自動更新時，依當日自證交所實際抓到的數字，
  以**固定規則（門檻判斷＋模板）**產生：**無隨機成分、無時間相依、無寫死的市場數字**。
  同一份資料重跑必定得到逐字元相同的文字（由 `TestAnalystDeterminism` 守住）。
- 引用內容包含：加權指數收盤與漲跌、成交金額、漲跌家數、MA5／MA20 與最近一次均線交叉、
  台積電 2330、漲幅／跌幅榜首與族群分布、量能變化。
- **開場訊息為使用者指定的固定文案**（`analyst.GREETING`，不隨每日資料變動）：

  > 我是「韭經考驗的台股戰士-宇程君」，是一位韭菜型AI並不智能的硅基生命體
  >
  > 你可以點下面的問題，或直接打字問我

  當日評語仍保留在彈窗內的「今日完整分析」面板（`SNAP:AIANALYST`）中，
  因此開場訊息與分析面板並存、不重複。此文案以 `TestChatEngineHonesty`
  的 `test_greeting_is_the_exact_specified_copy` 逐字守住，且另一測試
  （`test_greeting_is_fixed_and_does_not_track_the_data`）確認改動當日資料不會改變它。
- 頁面上的「市場氛圍分數（0–100）」是本頁**自訂的啟發式分數**，由四個分項加權而成
  （指數漲跌 35%、漲跌家數比 30%、量能變化 20%、均線排列 15%）；四個分項值與權重
  都直接顯示在頁面上供複核。它**不是**市場共識、不是機率、也不是預測值。
- 族群歸類係**依股票代號區間粗略判定**，非證交所官方產業別（頁面已標示）。
- 頭像為**使用者提供之插圖**，以原圖等比正方形裁切（保留頭部中心、不拉伸變形）為 176×176，
  存於 `assets/yu_cheng_jun_avatar.png`，**不依賴任何外部圖片連結**。

---

## ⚖️ 授權

[MIT License](LICENSE)

---

## ⚠️ 投資免責聲明

All data on this page is a compilation and visualization of publicly available information from the Taiwan Stock Exchange; it is provided for informational purposes only and does not constitute investment advice, an offer, or a recommendation. Discrepancies between this data and actual conditions may arise due to corrections by the exchange, delays, or transmission issues; investors should rely on official announcements from the Taiwan Stock Exchange and the Market Observation Post System.

本專案僅為資料視覺化技術示範，所有內容僅供資訊參考，**不構成任何投資建議或推薦**。
資料雖取自臺灣證券交易所公開資料，仍可能存在延遲、缺漏或解析誤差，**請勿作為交易決策的唯一依據**。
使用者應自行查證並諮詢合格財務顧問，投資決策及其風險由使用者自行承擔。
