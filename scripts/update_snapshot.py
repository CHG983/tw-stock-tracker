#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
update_snapshot.py — 以臺灣證券交易所（TWSE）公開資料更新 index.html 的內建快照。

設計原則
--------
1. 只改寫 <!--SNAP:NAME--> ... <!--/SNAP:NAME--> 之間的内容；marker 之外的位元組保證不變，
   因此 HTML 結構、CSS、前端 JS 全部不受影響。
2. 所有數字都取自 TWSE 實際回應。任何一步抓取、解析或一致性驗證失敗 → 直接 raise，
   程式以非 0 結束且「不寫入任何檔案」（workflow 隨之失敗、原檔完整保留）。
   絕不以空值、0 或示意數字取代真實資料。
3. 日期一致性：STOCK_DAY_ALL 會忽略 ?date= 並回傳「最後交易日」，
   故一律以其回傳資料自帶的日期為準，再以該日期查 MI_INDEX／FMTQIK，
   避免非交易日或盤中出現兩個端點不同交易日的錯配。
4. 寫入採 tempfile + os.replace，為原子操作。

Usage:
    python3 scripts/update_snapshot.py [--file index.html] [--dry-run]
"""
from __future__ import annotations

import argparse
import bisect
import csv
import io
import json
import math
import os
import re
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone

import analyst

# --------------------------------------------------------------------------
# 常數：座標系統完全沿用 v5（viewBox 0 0 1000 420，60 點等距）
# --------------------------------------------------------------------------
BASE = "https://www.twse.com.tw"
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

# --------------------------------------------------------------------------
# 股票代號 → 產業別名稱（證交所官方產業別）
# --------------------------------------------------------------------------
# 唯一來源在 analyst.py（與 ROLE_LABEL 相同慣例），此處僅轉出，避免兩份對照漂移。
# 它是**靜態分類表**、不是市場數字，因此不需要新增任何網路抓取或 fixture。
STOCK_INDUSTRY = analyst.STOCK_INDUSTRY
UNCLASSIFIED = analyst.UNCLASSIFIED
industry_of = analyst.industry_of

X0, X1 = 62.0, 984.0                    # x 範圍
N_WINDOW = 60                           # 走勢圖交易日數
HISTORY_DAYS = 260                      # 均線／交叉計算區間（交易日）
# FMTQIK 要抓幾個月。不能只抓 14 個月：日曆月數不等於交易日數，2026-10 實測 14 個曆月
# 只換到 271 個交易日，低於均線完整計所需的 279（HISTORY_DAYS + 19），每日更新因此直接失敗。
# 18 個月約 356 個交易日，留有充足安全邊際。此值須與 tests/fixtures 的 months 一致。
HISTORY_MONTHS = 18
# 「法人資金動向」快照要重算幾個交易日。前端圖表固定以 20 個交易日為一組
# （長條圖 60 根、外資累計線 20 點），故此值必須與頁面前端契約一致。
INST_WINDOW = 20
PRICE_LO_Y, PRICE_HI_Y = 240.8, 57.7    # 主圖最下／最上格線
AREA_FLOOR_Y = 250.0
VOL_BASE_Y = 380.0
VOL_BUDGET = 94.0                       # 成交量可用高度 380 → 286
LABEL_ROWS = (18.0, 38.0)               # 標籤交錯高度：先試上排，再試下排
LABEL_MIN_GAP = 70.0                    # 同排最小水平間距（標籤寬 58）
LABEL_HALF = 29.0
CROSS_COLOR = {"g": "#a35f05", "d": "#0b6b7e"}
CROSS_TEXT = {"g": "#8a4f04", "d": "#0a5f70"}
WEEK_CN = ["一", "二", "三", "四", "五", "六", "日"]
MINUS = "\u2212"                        # U+2212，頁面統一使用的負號

# 位於 <script> 內的區塊必須用 JS 區塊註解標記：HTML 註解（<!-- -->）在
# <script> 內會被瀏覽器視為「單行註解」，會把整個 JS 敘述註解掉而使頁面失效。
JS_REGIONS = {"JS_SNAPAT", "JS_STATINIT", "AI_CHAT_DATA", "UNIVERSE_DATA",
              "INST_DATA"}

TZ_TAIPEI = timezone(timedelta(hours=8))

_SSL_OK = ssl.create_default_context()
_SSL_LAX = ssl.create_default_context()
_SSL_LAX.check_hostname = False
_SSL_LAX.verify_mode = ssl.CERT_NONE


# --------------------------------------------------------------------------
# 例外：端點「尚未釋出當日資料」
# --------------------------------------------------------------------------
class NotReadyError(RuntimeError):
    """TWSE 端點尚未釋出「當日」資料（不是錯誤，只是還沒到公布時間）。

    證交所盤後統計端點並非 13:30 收盤即同步：STOCK_DAY_ALL 約 13:52–13:54 才換日、
    MI_INDEX 更晚、三大法人 BFI82U 約 15:10 才公布。因此每小時的排程必然經常
    遇到「當日資料還沒出來」。

    這必須與真正的錯誤（HTTP 500、壞 JSON、缺欄位、合計不符）區分：

    - 真正的錯誤 → ``RuntimeError`` → 程式以非 0 結束、workflow 失敗（要有人知道）。
    - 尚未釋出 → ``NotReadyError`` → 由 ``--allow-not-ready`` 轉為「本次略過、
      不寫檔、以 0 結束」，下一個整點再試。

    繼承 ``RuntimeError``，因此既有「任何失敗都不寫檔」的保護完全不變。
    """


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
def fetch(path: str, params: dict | None = None, *, tries: int = 3) -> str:
    q = "" if not params else "?" + "&".join(f"{k}={v}" for k, v in params.items())
    url = BASE + path + q
    last: Exception | None = None
    for attempt in range(1, tries + 1):
        for ctx in (_SSL_OK, _SSL_LAX):
            try:
                req = urllib.request.Request(url, headers={
                    "User-Agent": UA,
                    "Accept": "application/json, text/csv, text/plain, */*",
                    "Accept-Language": "zh-TW,zh;q=0.9",
                })
                with urllib.request.urlopen(req, timeout=90, context=ctx) as r:
                    if r.status != 200:
                        raise urllib.error.HTTPError(url, r.status, "non-200", r.headers, None)
                    raw = r.read()
                if not raw:
                    raise RuntimeError("空回應")
                return raw.decode("utf-8-sig", errors="replace")
            except Exception as e:  # noqa: BLE001
                last = e
        if attempt < tries:
            time.sleep(1.5 * attempt)
    raise RuntimeError(f"TWSE 端點取得失敗：{url}（{type(last).__name__}: {last}）")


def fetch_json(path: str, params: dict | None = None) -> dict:
    txt = fetch(path, params)
    if txt.lstrip().startswith("<"):
        raise RuntimeError(f"TWSE 回傳非 JSON（疑似 HTML 錯誤頁）：{path}")
    try:
        return json.loads(txt)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"TWSE JSON 解析失敗：{path}（{e}）") from e


# --------------------------------------------------------------------------
# 數值 / 格式（必須與頁面內嵌 JS 的輸出格式完全一致）
# --------------------------------------------------------------------------
def n2(x) -> float | None:
    if x is None:
        return None
    s = re.sub(r"<[^>]*>", "", str(x))
    s = s.replace(",", "").replace(MINUS, "-").replace("%", "").strip()
    if s in ("", "-", "--", "nan", "NaN", "None"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def f2(x: float | None) -> str:
    return "0.00" if x is None else f"{x:,.2f}"


def f0(x: float | None) -> str:
    return "0" if x is None else f"{int(round(x)):,d}"


def sgn(x: float | None) -> str:
    if x is None or x == 0:
        return "flat"
    return "up" if x > 0 else "down"


def pts(x: float | None) -> str:
    if x is None:
        return "0.00"
    return ("+" if x > 0 else (MINUS if x < 0 else "")) + f2(abs(x))


def pct(x: float | None) -> str:
    if x is None:
        return "0.00%"
    return ("+" if x > 0 else (MINUS if x < 0 else "")) + f"{abs(x):.2f}%"


def yn(x: float) -> str:
    return f"{x:.1f}"


def esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def roc_to_ad(s: str) -> str:
    m = re.fullmatch(r"(\d{3})[/-]?(\d{2})[/-]?(\d{2})", str(s).strip())
    if not m:
        raise RuntimeError(f"無法解析民國日期：{s!r}")
    return f"{int(m.group(1)) + 1911:04d}/{int(m.group(2)):02d}/{int(m.group(3)):02d}"


def ad_to_dt(ad: str) -> date:
    y, m, d = (int(v) for v in ad.split("/"))
    return date(y, m, d)


# --------------------------------------------------------------------------
# 抓取
# --------------------------------------------------------------------------
def get_stock_day_all() -> tuple[list[list[str]], str]:
    """全市場每日收盤行情（CSV）。回傳 (資料列, 資料日期 AD)。"""
    txt = fetch("/rwd/zh/afterTrading/STOCK_DAY_ALL", {"response": "json"})
    rows = list(csv.reader(io.StringIO(txt)))
    if len(rows) < 2:
        raise RuntimeError("STOCK_DAY_ALL 回傳空白")
    data = [r for r in rows[1:] if r and len(r) >= 10]
    if len(data) < 500:
        raise RuntimeError(f"STOCK_DAY_ALL 資料列過少（{len(data)}），疑似端點異常")
    return data, roc_to_ad(data[0][0])


def rank_universe(rows: list[list[str]]) -> list[dict]:
    """上市普通股母體。規則與頁面內嵌 JS 的 rankUniverse() 完全一致。"""
    out: list[dict] = []
    for r in rows:
        if not r or len(r) < 10:
            continue
        code = str(r[1] or "").strip()
        name = str(r[2] or "").strip()
        if not re.fullmatch(r"\d{4}", code):
            continue
        if re.fullmatch(r"0\d{3}", code):
            continue
        if re.search(r"-DR$", name):
            continue
        vol, amt, close, chg = n2(r[3]), n2(r[4]), n2(r[8]), n2(r[9])
        if vol is None or vol <= 0 or close is None or chg is None:
            continue
        prev = close - chg
        if not prev > 0:
            continue
        out.append({"code": code, "name": name, "close": close, "chg": chg, "prev": prev,
                    "pct": chg / prev * 100.0, "vol": vol, "amt": amt,
                    "open": n2(r[5]), "high": n2(r[6]), "low": n2(r[7])})
    return out


def universe_rows(rows: list[list[str]]) -> list[dict]:
    """上市普通股母體（**含**當日無成交／無收盤價者）。

    排除規則與 rank_universe 完全相同（非 4 碼、0xxx ETF/ETN、名稱結尾 -DR 之
    TDR），但**不**套用「必須有可用報價」這一條 —— 那些股票仍存在於市場上，
    只是當日無成交。保留它們，前端才能誠實顯示「無當日資料」，而不是讓它們
    從搜尋結果中憑空消失。
    """
    out: list[dict] = []
    for r in rows:
        if not r or len(r) < 10:
            continue
        code = str(r[1] or "").strip()
        name = str(r[2] or "").strip()
        if not re.fullmatch(r"\d{4}", code):
            continue
        if re.fullmatch(r"0\d{3}", code):
            continue
        if re.search(r"-DR$", name):
            continue
        vol, amt, close, chg = n2(r[3]), n2(r[4]), n2(r[8]), n2(r[9])
        prev = (close - chg) if (close is not None and chg is not None) else None
        quoted = (vol is not None and vol > 0 and close is not None
                  and chg is not None and prev is not None and prev > 0)
        out.append({"code": code, "name": name, "quoted": quoted,
                    "close": close, "chg": chg, "prev": prev,
                    "pct": (chg / prev * 100.0) if quoted else None,
                    "vol": vol, "amt": amt})
    return out


def build_universe_payload(cfg: dict) -> str:
    """全市場搜尋用的資料：代號／名稱／產業別／當日報價。

    以「陣列 + 產業別索引」壓縮（1,081 檔約 68 KB），避免把產業別名稱重複
    1,081 次。純函式：只依 cfg，不讀系統時間、不用隨機數 —— 同一份資料重跑
    逐位元組相同。

    當日無成交者，報價欄位一律輸出 null（前端顯示「無當日資料」），
    **不補 0、不沿用前一日**，以免用假數字冒充即時報價。
    """
    rows = universe_rows(cfg["rows"])
    inds = sorted({analyst.STOCK_INDUSTRY.get(u["code"], analyst.UNCLASSIFIED)
                   for u in rows})
    idx = {n: i for i, n in enumerate(inds)}
    data: list[list] = []
    for u in rows:
        i = idx[analyst.STOCK_INDUSTRY.get(u["code"], analyst.UNCLASSIFIED)]
        if u["quoted"]:
            data.append([u["code"], u["name"], i, f2(u["close"]), pts(u["chg"]),
                         pct(u["pct"]), f"{u['vol'] / 1000:,.0f}",
                         f"{u['amt'] / 1e8:,.2f}"])
        else:
            data.append([u["code"], u["name"], i, None, None, None, None, None])
    payload = {"date": cfg["date"], "inds": inds, "s": data}
    return ("var UNIVERSE_DATA="
            + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + ";")


def _parse_cnt(s) -> tuple[int | None, int | None]:
    m = re.match(r"\s*([\d,]+)\s*(?:\(([\d,]+)\))?", str(s))
    if not m:
        return None, None
    return (int(m.group(1).replace(",", "")),
            int(m.group(2).replace(",", "")) if m.group(2) else None)


def get_market_stats(ad_date: str) -> dict:
    """MI_INDEX type=MS：成交金額、漲跌家數（整體市場 + 股票）。"""
    j = fetch_json("/rwd/zh/afterTrading/MI_INDEX",
                   {"date": ad_date.replace("/", ""), "type": "MS", "response": "json"})
    # 非交易日／端點異常時 TWSE 會回傳 stat != "OK"。此類回應不得沿用舊值，
    # 必須直接失敗（workflow 隨之失敗、原檔保留），以免把非當日數字寫進快照。
    if "stat" in j and j.get("stat") != "OK":
        raise NotReadyError(f"MI_INDEX stat={j.get('stat')!r}（非 OK，"
                            f"可能為非交易日或當日資料尚未釋出）")
    stat = breadth = None
    for t in (j.get("tables") or []):
        if not (t and t.get("data")):
            continue
        cols = [str(c) for c in (t.get("fields") or []) if c is not None]
        first_cells = [str(c) for c in t["data"][0] if c is not None]
        # The identifying label lives in `title` for some tables and in the
        # first column header / first cell for others, so match against all.
        sig = "|".join([str(t.get("title") or "")] + cols + first_cells)
        if stat is None and ("成交統計" in sig or "成交金額(元)" in sig):
            stat = t["data"]
        if breadth is None and ("漲跌證券數合計" in sig or "漲跌證券數" in sig
                                or "整體市場" in sig):
            breadth = t["data"]
    if not stat or not breadth:
        raise RuntimeError("MI_INDEX type=MS 缺少成交統計或漲跌家數表")

    total_amt = ordinal_amt = None
    for r in stat:
        nm = str(r[0])
        if nm.startswith("總計") or nm.startswith("證券合計"):
            total_amt = n2(r[1])
        elif nm.startswith("1.一般股票"):
            ordinal_amt = n2(r[1])
    if total_amt is None:
        raise RuntimeError("MI_INDEX 成交統計缺少「總計」列")
    if ordinal_amt is None:
        raise RuntimeError("MI_INDEX 成交統計缺少「1.一般股票」列")

    out: dict = {"total_amt": total_amt, "ordinal_amt": ordinal_amt}
    # 第 1 欄＝整體市場、第 2 欄＝股票
    for r in breadth:
        key = str(r[0])
        if len(r) < 3:
            continue
        if key.startswith("上漲"):
            out["mkt_up"], out["mkt_up_stop"] = _parse_cnt(r[1])
            out["up"], out["up_stop"] = _parse_cnt(r[2])
        elif key.startswith("下跌"):
            out["mkt_down"], out["mkt_down_stop"] = _parse_cnt(r[1])
            out["down"], out["down_stop"] = _parse_cnt(r[2])
        elif key.startswith("持平"):
            out["mkt_flat"], _ = _parse_cnt(r[1])
            out["flat"], _ = _parse_cnt(r[2])
    need = ("mkt_up", "mkt_down", "mkt_flat", "up", "down", "flat")
    missing = [k for k in need if out.get(k) is None]
    if missing:
        raise RuntimeError(f"MI_INDEX 漲跌家數表缺少欄位：{missing}")
    return out


def get_index_history() -> list[dict]:
    """FMTQIK：近 HISTORY_MONTHS 個月的加權指數歷史日資料。

    以「月」而非「交易日」向 TWSE 取資料，因此必須多抓幾個月，才能確保交易日數
    達到 HISTORY_DAYS + 19（詳見 HISTORY_MONTHS 的說明）。
    """
    today = datetime.now(TZ_TAIPEI).date()
    acc: dict[str, dict] = {}
    for back in range(HISTORY_MONTHS - 1, -1, -1):
        y, m = today.year, today.month - back
        while m <= 0:
            m += 12
            y -= 1
        j = fetch_json("/rwd/zh/afterTrading/FMTQIK",
                       {"date": f"{y}{m:02d}01", "response": "json"})
        if j.get("stat") != "OK":
            raise RuntimeError(f"FMTQIK {y}-{m:02d} stat={j.get('stat')!r}")
        for r in (j.get("data") or []):
            close = n2(r[4])
            if close is None:
                raise RuntimeError(f"FMTQIK {r[0]} 收盤指數無法解析：{r[4]!r}")
            # FMTQIK「成交金額」單位為元；走勢圖副圖以億元為單位，必須在此換算，
            # 否則成交量軸會多出 8 個數量級。
            amt_yuan = n2(r[2])
            if amt_yuan is None:
                raise RuntimeError(f"FMTQIK {r[0]} 成交金額無法解析：{r[2]!r}")
            ad = roc_to_ad(r[0])
            acc[ad] = {"date": ad, "close": close, "amt": amt_yuan / 1e8, "chg": n2(r[5])}
    rows = sorted(acc.values(), key=lambda x: ad_to_dt(x["date"]))
    # MA20 needs 19 prior days before the HISTORY_DAYS window can be fully valued.
    if len(rows) < HISTORY_DAYS + 19:
        raise RuntimeError(f"FMTQIK 歷史資料不足（僅 {len(rows)} 筆，"
                           f"至少需要 {HISTORY_DAYS + 19} 筆）")
    return rows


def get_today_ohlc(ad_date: str) -> dict:
    """MI_5MINS_HIST：當月逐日開高低收，取指定日期（用於交叉驗證）。"""
    j = fetch_json("/rwd/zh/TAIEX/MI_5MINS_HIST", {"response": "json"})
    for r in (j.get("data") or []):
        if roc_to_ad(r[0]) == ad_date:
            o, h, l, c = n2(r[1]), n2(r[2]), n2(r[3]), n2(r[4])
            if None in (o, h, l, c):
                raise RuntimeError(f"MI_5MINS_HIST {ad_date} OHLC 無法解析：{r}")
            return {"open": o, "high": h, "low": l, "close": c}
    raise NotReadyError(f"MI_5MINS_HIST 找不到 {ad_date} 的資料（當日尚未釋出）")


def inst_buy_sell(ad_date: str) -> dict | None:
    """BFI82U：三大法人買賣金額統計表，回傳各法人買賣超（單位：元）。

    非交易日或當日尚未公布時，TWSE 回傳 HTTP 200 但 ``stat != "OK"``；
    此情況回傳 ``None``（＝該日無資料），由呼叫端與 FMTQIK 的交易日清單交叉確認，
    絕不以 0 或前一日數字代替。端點異常（連線失敗、壞 JSON、缺列）則直接 raise，
    讓整支程式失敗並保留原檔。
    """
    j = fetch_json("/rwd/zh/fund/BFI82U",
                   {"dayDate": ad_date.replace("/", ""), "type": "day",
                    "response": "json"})
    if j.get("stat") != "OK":
        return None
    out: dict = {}
    for r in (j.get("data") or []):
        key = str(r[0])
        val = n2(r[3]) if len(r) > 3 else None
        if key.startswith("外資及陸資"):
            out["foreign"] = val
        elif key.startswith("投信"):
            out["trust"] = val
        elif key.startswith("自營商(自行"):
            out["self"] = val
        elif key.startswith("自營商(避險"):
            out["hedge"] = val
        elif key.startswith("合計"):
            out["total"] = val
    for k, label in (("foreign", "外資及陸資"), ("trust", "投信"),
                     ("self", "自營商(自行買賣)"), ("hedge", "自營商(避險)"),
                     ("total", "合計")):
        if out.get(k) is None:
            raise RuntimeError(f"BFI82U {ad_date} 缺少或無法解析「{label}」列")
    # 自營商＝自行買賣＋避險，先以原始元相加，換算與四捨五入留到輸出階段。
    out["dealer"] = out["self"] + out["hedge"]
    return out


def build_inst_snapshot(hist: list[dict]) -> dict:
    """以 FMTQIK 的交易日為基準，逐日抓取 BFI82U，組成 INST_DATA 的內容。

    - 交易日清單一律取自 FMTQIK（與頁面走勢圖同一來源），確保日期不錯位。
    - BFI82U 無資料（stat != OK）→ 直接失敗：該日既在 FMTQIK 的交易日清單中，
      就必須有買賣超統計；静默以 0 代替會讓圖表出現假數字。
    - 抓滿 INST_WINDOW 日；可用交易日不足則失敗並保留原檔。
    """
    days = [r["date"] for r in hist]
    if len(days) < INST_WINDOW:
        raise RuntimeError(f"FMTQIK 交易日不足 {INST_WINDOW} 日（僅 {len(days)} 日）")
    by_date = {r["date"]: r for r in hist}
    rows: list[dict] = []
    cum: list[float] = []
    run = 0.0
    for d in days[-INST_WINDOW:]:
        g = inst_buy_sell(d)
        if g is None:
            raise NotReadyError(f"BFI82U {d} 無資料（該日為 FMTQIK 交易日，"
                                f"應有買賣超統計；三大法人約 15:10 才公布）")
        f_yi = round(g["foreign"] / 1e8, 1)
        t_yi = round(g["trust"] / 1e8, 1)
        dl_yi = round(g["dealer"] / 1e8, 1)
        tot_yi = round(g["total"] / 1e8, 1)
        parts = round(f_yi + t_yi + dl_yi, 1)
        if abs(parts - tot_yi) > 0.3:
            raise RuntimeError(
                f"BFI82U {d} 不一致：外資 {f_yi:+.1f} ＋ 投信 {t_yi:+.1f} ＋ "
                f"自營商 {dl_yi:+.1f} ＝ {parts:+.1f}，但交易所「合計」為 {tot_yi:+.1f}")
        # 累計以「已四捨五入的每日值」相加，與頁面前端顯示的每日數字一致。
        run = round(run + f_yi, 1)
        rows.append({"d": d.replace("/", ""), "f": f_yi, "t": t_yi, "dl": dl_yi,
                     "tot": tot_yi, "amt": round(by_date[d]["amt"], 1),
                     "ix": round(by_date[d]["close"], 2)})
        cum.append(run)
    return {"asOf": rows[-1]["d"], "rows": rows, "cumF": cum}


def build_inst_payload(cfg: dict) -> str:
    """法人資金動向的內建快照（INST_DATA），供頁面前端圖表重繪。

    前端契約（與頁面內嵌 JS 完全一致）：
        {"asOf":"YYYYMMDD",
         "rows":[{"d","f","t","dl","tot","amt","ix"}],"cumF":[...]}

    - ``d``   交易日（YYYYMMDD）
    - ``f``／``t``／``dl``／``tot``  外資及陸資／投信／自營商／三大法人合計
      買賣超（億元，1 位小數）；正為買超、負為賣超
    - ``amt`` 成交金額（億元）、``ix`` 發行量加權股價指數收盤（點）
    - ``cumF`` 外資買賣超累計（億元），逐日四捨五入後累加

    純函式：只依 cfg，不讀系統時間、不用隨機數 —— 同一份資料重跑逐位元相同。
    """
    return ("var INST_DATA="
            + json.dumps(cfg["inst"], ensure_ascii=False,
                         separators=(",", ":")) + ";")


# --------------------------------------------------------------------------
# 總經指標（MACRO）
# --------------------------------------------------------------------------
OPENAPI = "https://openapi.twse.com.tw/v1/exchangeReport"
FRED_CSV = "https://fred.stlouisfed.org/graph/fredgraph.csv?id="

# (key, 顯示名稱, FRED series id, 單位, 小數位, 來源說明)
MACRO_SERIES = (
    ("usdtwd", "美元／新臺幣", "DEXTAUS", "元", 2, "FRED DEXTAUS（聯準會 H.10，每日）"),
    ("ust10y", "美債 10 年殖利率", "DGS10", "%", 2, "FRED DGS10（每日）"),
    ("vix", "VIX 恐慌指數", "VIXCLS", "", 2, "FRED VIXCLS（每日）"),
    ("dxy", "美元指數（廣義）", "DTWEXBGS", "", 2, "FRED DTWEXBGS（每週）"),
    ("wti", "WTI 原油", "DCOILWTICO", "美元", 2, "FRED DCOILWTICO（每日）"),
    ("t10y2y", "10Y−2Y 利差", "T10Y2Y", "%", 2, "FRED T10Y2Y（每日）"),
)


def fetch_url(url: str, *, tries: int = 3, timeout: int = 60) -> str:
    """抓取任意 URL（非 TWSE 端點）。

    FRED 對「帶 User-Agent」的請求會直接斷線（實測 RemoteDisconnected），
    但「不帶 UA」可正常回應，因此先以不帶 UA 嘗試，再退回帶 UA；
    兩者皆失敗才進入重試。
    """
    last: Exception | None = None
    for attempt in range(1, tries + 1):
        for hdrs in ({}, {"User-Agent": UA, "Accept": "*/*"}):
            try:
                req = urllib.request.Request(url, headers=hdrs)
                with urllib.request.urlopen(req, timeout=timeout, context=_SSL_OK) as r:
                    if r.status != 200:
                        raise RuntimeError(f"HTTP {r.status}")
                    raw = r.read()
                if not raw:
                    raise RuntimeError("空回應")
                return raw.decode("utf-8-sig", errors="replace")
            except Exception as e:  # noqa: BLE001
                last = e
        if attempt < tries:
            time.sleep(1.5 * attempt)
    raise RuntimeError(f"取得失敗：{url}（{type(last).__name__}: {last}）")


def fred_last(series_id: str) -> tuple[str, float, float | None]:
    """回傳 FRED 序列的（最新觀測日, 最新值, 前一個有效值）。

    FRED 的 CSV 以 "." 或空字串表示缺值（假日、未公布），必須略過，
    否則會把缺值當成 0 而產生錯誤的漲跌。
    """
    txt = fetch_url(FRED_CSV + series_id)
    lines = [ln for ln in txt.strip().splitlines() if ln.strip()]
    if len(lines) < 2:
        raise RuntimeError(f"FRED {series_id} 回應過短（{len(lines)} 行）")
    if len(lines[0].split(",")) < 2:
        raise RuntimeError(f"FRED {series_id} 表頭異常：{lines[0]!r}")
    obs: list[tuple[str, float]] = []
    for ln in lines[1:]:
        parts = ln.split(",")
        if len(parts) < 2:
            continue
        raw = parts[1].strip()
        if raw in ("", ".", "NA", "NaN", "nan"):
            continue
        try:
            obs.append((parts[0].strip(), float(raw)))
        except ValueError:
            continue
    if len(obs) < 2:
        raise RuntimeError(f"FRED {series_id} 有效觀測值不足（{len(obs)} 筆）")
    return obs[-1][0], obs[-1][1], obs[-2][1]


def roc_to_iso(s: str) -> str:
    """民國 7 碼日期（如 1151127）轉 ISO（2026-11-27）。"""
    s = (s or "").strip()
    if len(s) != 7 or not s.isdigit():
        raise RuntimeError(f"無法解析民國日期：{s!r}")
    return f"{int(s[:3]) + 1911:04d}-{s[3:5]}-{s[5:7]}"


def _median(vals: list[float]) -> float:
    v = sorted(vals)
    n = len(v)
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


def twse_pe() -> tuple[str, float]:
    """台股大盤本益比：以 BWIBBU_ALL 全部上市個股的本益比取中位數。

    證交所並未直接提供「大盤本益比」單一數值，故此處以個股本益比
    **中位數** 代表，並在頁面明確標示為中位數，避免被誤讀為官方大盤本益比。
    取中位數而非平均，是因為少數極端值（例如 PE 數百倍）會嚴重扭曲平均。
    """
    txt = fetch_url(OPENAPI + "/BWIBBU_ALL")
    try:
        rows = json.loads(txt)
    except json.JSONDecodeError as e:
        raise RuntimeError(f"BWIBBU_ALL JSON 解析失敗（{e}）") from e
    if not isinstance(rows, list) or not rows:
        raise RuntimeError("BWIBBU_ALL 回應格式異常（非陣列或為空）")
    date = roc_to_iso(rows[0].get("Date", ""))
    pes = [v for v in (n2(r.get("PEratio")) for r in rows) if v is not None and v > 0]
    if len(pes) < 100:
        raise RuntimeError(f"BWIBBU_ALL 有效本益比過少（{len(pes)} 檔）")
    return date, _median(pes)


def build_macro_snapshot() -> dict:
    """總經指標快照：FRED 6 項 ＋ TWSE 大盤本益比（中位數）。

    純函式（除網路抓取外）：同一份回應重跑逐位元相同，無隨機、無時間相依。
    任一序列抓取或解析失敗即 raise，由呼叫端決定是否保留頁面既有區塊。
    """
    items: list[dict] = []
    for key, name, sid, unit, dp, src in MACRO_SERIES:
        d, v, p = fred_last(sid)
        items.append({"k": key, "n": name, "v": round(v, dp),
                      "p": round(p, dp), "d": d, "u": unit, "dp": dp, "src": src})
    d, v = twse_pe()
    items.append({"k": "pe", "n": "台股大盤本益比（中位數）", "v": round(v, 2),
                  "p": None, "d": d, "u": "倍", "dp": 2,
                  "src": "TWSE BWIBBU_ALL（每日收盤後）"})
    return {"asOf": max(it["d"] for it in items), "items": items}


def _macro_card(it: dict) -> str:
    dp, unit = it["dp"], it["u"]
    v, p = it["v"], it["p"]
    if p is None:
        chg = '<span class="macro-chg is-flat">—</span>'
        prev = '<span class="macro-prev">前值 —</span>'
    else:
        d = v - p
        if abs(d) < 0.5 * 10 ** (-dp):
            chg = '<span class="macro-chg is-flat">持平</span>'
        else:
            cls = "is-up" if d > 0 else "is-down"
            arrow = "▲" if d > 0 else "▼"
            # 箭頭已表示方向，數值一律取絕對值，避免出現「▼ −0.06」的雙重負號。
            chg = f'<span class="macro-chg {cls}">{arrow} {abs(d):,.{dp}f}</span>'
        prev = f'<span class="macro-prev">前值 {p:,.{dp}f}</span>'
    unit_html = f"<small>{esc(unit)}</small>" if unit else ""
    return (
        '      <div class="macro-fig">\n'
        f'        <div class="macro-fig-t"><b>{esc(it["n"])}</b>'
        f'<span>{esc(it["d"])}</span></div>\n'
        f'        <div class="macro-v">{v:,.{dp}f}{unit_html}</div>\n'
        f'        <div class="macro-meta">{chg}{prev}</div>\n'
        '      </div>')


def build_macro_html(macro: dict) -> str:
    """總經指標區塊的靜態 HTML（SNAP:MACRO）。

    直接由伺服器端渲染，不依賴前端 JS，因此即使瀏覽器無法連外也看得到數字。
    """
    cards = "\n".join(_macro_card(it) for it in macro["items"])
    return (
        f'    <p class="macro-asof" id="macro-sub">各指標最新觀測日不同（見卡片右上）；'
        f'最新一筆為 {esc(macro["asOf"])}。單位與小數位依各指標慣例。</p>\n'
        f'    <div class="macro-grid" id="macro-grid">\n{cards}\n    </div>')


# --------------------------------------------------------------------------
# 台股 vs 美債殖利率 相關性（CORR）
# --------------------------------------------------------------------------
# 觀察「資金流向與利率的連動」：把加權指數（台股）與美債 10 年期殖利率畫在同一張
# 雙軸圖上，並計算兩個相關係數。
#
# 對齊規則（避免前視偏誤 look-ahead bias）：
#   台股 d 日 13:30 收盤時，美國 d 日的 10 年期殖利率尚未公布（美國當日收盤在台北
#   時間隔日清晨）。因此台股 d 日一律對應「日期嚴格早於 d 的最後一筆美國觀測值」，
#   絕不使用同日或未來的美國資料，否則相關係數會被未來資訊污染。
CORR_WINDOW = 60          # 相關係數與圖表的視窗（台股交易日）
CORR_MIN_PAIRS = 20       # 對齊後至少要有這麼多筆，否則視為資料不足
CORR_X0, CORR_X1 = 62.0, 984.0
CORR_Y0, CORR_Y1 = 34.0, 232.0


def get_us10y_series() -> list[tuple[str, float]]:
    """FRED DGS10 全序列（ISO 日期, 殖利率 %），已排序並剔除缺值。

    FRED 以 "." 或空字串表示缺值（假日、未公布），必須略過，否則會被當成 0
    而產生假的變動與假的相關係數。
    """
    txt = fetch_url(FRED_CSV + "DGS10")
    lines = [ln for ln in txt.strip().splitlines() if ln.strip()]
    if len(lines) < 2:
        raise RuntimeError(f"FRED DGS10 回應過短（{len(lines)} 行）")
    obs: list[tuple[str, float]] = []
    for ln in lines[1:]:
        parts = ln.split(",")
        if len(parts) < 2:
            continue
        raw = parts[1].strip()
        if raw in ("", ".", "NA", "NaN", "nan"):
            continue
        try:
            obs.append((parts[0].strip(), float(raw)))
        except ValueError:
            continue
    if len(obs) < CORR_MIN_PAIRS:
        raise RuntimeError(f"FRED DGS10 有效觀測值不足（{len(obs)} 筆）")
    obs.sort()
    return obs


def _pearson(a: list[float], b: list[float]) -> float | None:
    """皮爾森相關係數。任一序列為常數（標準差 0）時回傳 None，不假裝是 0。"""
    n = len(a)
    if n < 3 or n != len(b):
        return None
    ma, mb = sum(a) / n, sum(b) / n
    sa = math.sqrt(sum((x - ma) ** 2 for x in a))
    sb = math.sqrt(sum((y - mb) ** 2 for y in b))
    if sa == 0 or sb == 0:
        return None
    return sum((x - ma) * (y - mb) for x, y in zip(a, b)) / (sa * sb)


def _nice_axis(lo_v: float, hi_v: float, n: int = 4) -> tuple[float, float, float, list[float]]:
    """把 [lo_v, hi_v] 擴張到「好讀」的刻度（1/2/2.5/5/10 × 10^k）。"""
    span = hi_v - lo_v
    if span <= 0:
        span = max(abs(hi_v) * 0.02, 1.0)
    raw = span / n
    mag = 10 ** math.floor(math.log10(raw))
    step = 10 * mag
    for m in (1, 2, 2.5, 5, 10):
        if m * mag >= raw:
            step = m * mag
            break
    lo = math.floor(lo_v / step) * step
    hi = math.ceil(hi_v / step) * step
    ticks: list[float] = []
    v = lo
    guard = 0
    while v <= hi + step * 1e-9 and guard < 40:
        ticks.append(round(v, 6))
        v += step
        guard += 1
    return lo, hi, step, ticks


def build_corr_snapshot(hist: list[dict]) -> dict:
    """台股加權指數 vs 美債 10 年期殖利率的對齊序列與相關係數。

    純函式（除網路抓取外）：同一份回應重跑逐位元相同，無隨機、無時間相依。
    """
    us = get_us10y_series()
    us_d = [d for d, _ in us]
    us_v = [v for _, v in us]

    pairs: list[dict] = []
    for r in hist:
        d = r["date"].replace("/", "-")
        # 嚴格早於台股當日 → 台股收盤時「已知」的最後一筆美國觀測值。
        i = bisect.bisect_left(us_d, d) - 1
        if i < 0:
            continue
        pairs.append({"d": d, "ix": r["close"], "y10": us_v[i]})
    if len(pairs) < CORR_MIN_PAIRS:
        raise RuntimeError(f"台股與美債 10Y 可對齊的交易日不足（{len(pairs)} 筆，"
                           f"至少需要 {CORR_MIN_PAIRS} 筆）")

    w = pairs[-CORR_WINDOW:]
    ix = [p["ix"] for p in w]
    y10 = [p["y10"] for p in w]
    r_lvl = _pearson(ix, y10)
    # 日變動：台股用報酬率（%），殖利率用百分點差（pp）。兩者單位不同，因此必須
    # 各自轉成「變動」再算相關，不能直接拿水準值混算。
    d_ix = [(w[i]["ix"] / w[i - 1]["ix"] - 1) * 100 for i in range(1, len(w))]
    d_y10 = [w[i]["y10"] - w[i - 1]["y10"] for i in range(1, len(w))]
    r_chg = _pearson(d_ix, d_y10)
    if r_lvl is None:
        raise RuntimeError("台股或美債 10Y 序列為常數，無法計算相關係數")

    return {"asOf": w[-1]["d"], "start": w[0]["d"], "n": len(w),
            "rLvl": round(r_lvl, 4),
            "rChg": (None if r_chg is None else round(r_chg, 4)),
            "rows": w,
            "ixLast": w[-1]["ix"], "y10Last": w[-1]["y10"],
            "ixChg": w[-1]["ix"] - w[0]["ix"],
            "y10Chg": w[-1]["y10"] - w[0]["y10"]}


def _corr_strength(r: float) -> str:
    """依 |r| 給中文強度描述（僅描述統計強度，不代表因果）。"""
    a = abs(r)
    if a >= 0.7:
        return "高度"
    if a >= 0.4:
        return "中度"
    if a >= 0.2:
        return "低度"
    return "極低"


def _corr_label(r: float) -> str:
    """完整的中文相關性描述，例如「低度正相關」「極低負相關」。"""
    sign = "正" if r > 0 else ("負" if r < 0 else "零")
    return f"{_corr_strength(r)}{sign}相關"


def build_corr_svg(corr: dict) -> str:
    """雙軸折線圖：左軸台股加權指數、右軸美債 10 年期殖利率。"""
    rows = corr["rows"]
    n = len(rows)
    ix = [p["ix"] for p in rows]
    y10 = [p["y10"] for p in rows]

    ix_lo, ix_hi, _, ix_ticks = _nice_axis(min(ix), max(ix), 4)
    y_lo, y_hi, _, y_ticks = _nice_axis(min(y10), max(y10), 4)

    def x_of(i: int) -> float:
        return CORR_X0 + i * (CORR_X1 - CORR_X0) / (n - 1)

    def y_ix(v: float) -> float:
        return CORR_Y1 - (v - ix_lo) / (ix_hi - ix_lo) * (CORR_Y1 - CORR_Y0)

    def y_y10(v: float) -> float:
        return CORR_Y1 - (v - y_lo) / (y_hi - y_lo) * (CORR_Y1 - CORR_Y0)

    out: list[str] = []
    out.append(f'        <svg class="corr-svg" viewBox="0 0 1000 300" role="img" '
               f'aria-label="台股加權指數與美債 10 年期殖利率走勢對照">')
    out.append(f'          <title>台股加權指數（左軸）與美債 10 年期殖利率（右軸）'
               f'，{corr["start"]} 至 {corr["asOf"]}，共 {n} 個交易日</title>')

    # 水平格線 + 左右軸刻度
    for t in ix_ticks:
        y = y_ix(t)
        out.append(f'          <line class="corr-grid" x1="{CORR_X0:.1f}" y1="{y:.1f}" '
                   f'x2="{CORR_X1:.1f}" y2="{y:.1f}"/>')
        out.append(f'          <text class="corr-ax" x="{CORR_X0 - 8:.1f}" y="{y + 4:.1f}" '
                   f'text-anchor="end">{t:,.0f}</text>')
    for t in y_ticks:
        y = y_y10(t)
        out.append(f'          <text class="corr-ax corr-ax-r" x="{CORR_X1 + 8:.1f}" '
                   f'y="{y + 4:.1f}" text-anchor="start">{t:.2f}</text>')

    # 兩條折線
    pts_ix = " ".join(f"{x_of(i):.1f},{y_ix(v):.1f}" for i, v in enumerate(ix))
    pts_y10 = " ".join(f"{x_of(i):.1f},{y_y10(v):.1f}" for i, v in enumerate(y10))
    out.append(f'          <polyline class="corr-line-ix" points="{pts_ix}"/>')
    out.append(f'          <polyline class="corr-line-y10" points="{pts_y10}"/>')

    # 末端標記
    out.append(f'          <circle class="corr-dot" cx="{x_of(n - 1):.1f}" '
               f'cy="{y_ix(ix[-1]):.1f}" r="4.2" fill="#2b6094"/>')
    out.append(f'          <circle class="corr-dot" cx="{x_of(n - 1):.1f}" '
               f'cy="{y_y10(y10[-1]):.1f}" r="4.2" fill="#c2760b"/>')

    # X 軸標籤：起、中、迄
    def md(d: str) -> str:
        return d[5:7] + "/" + d[8:10]

    mid = n // 2
    out.append(f'          <text class="corr-ax" x="{CORR_X0:.1f}" y="256" '
               f'text-anchor="start">{md(rows[0]["d"])}</text>')
    out.append(f'          <text class="corr-ax" x="{x_of(mid):.1f}" y="256" '
               f'text-anchor="middle">{md(rows[mid]["d"])}</text>')
    out.append(f'          <text class="corr-ax" x="{CORR_X1:.1f}" y="256" '
               f'text-anchor="end">{md(rows[-1]["d"])}</text>')
    out.append('        </svg>')
    return "\n".join(out)


def build_corr_html(corr: dict) -> str:
    """相關性區塊的統計摘要與解讀（全部由資料現算，無寫死數字）。"""
    r_lvl = corr["rLvl"]
    r_chg = corr["rChg"]
    lvl_label = _corr_label(r_lvl)

    if r_chg is None:
        chg_txt = "日變動相關係數無法計算（其中一序列為常數）"
    else:
        chg_txt = (f"改看<b>每日變動</b>，相關係數為 <b>{r_chg:+.2f}</b>"
                   f"（{_corr_label(r_chg)}）")

    ix_dir = "上漲" if corr["ixChg"] > 0 else ("下跌" if corr["ixChg"] < 0 else "持平")
    y_dir = "走高" if corr["y10Chg"] > 0 else ("走低" if corr["y10Chg"] < 0 else "持平")

    return (
        f'    <div class="corr-stats" id="corr-stats">\n'
        f'      <div class="corr-stat"><span class="corr-k">水準相關係數 r</span>'
        f'<b class="corr-v">{r_lvl:+.2f}</b>'
        f'<span class="corr-d">{lvl_label}</span></div>\n'
        f'      <div class="corr-stat"><span class="corr-k">日變動相關係數 r</span>'
        f'<b class="corr-v">{"—" if r_chg is None else f"{r_chg:+.2f}"}</b>'
        f'<span class="corr-d">{"—" if r_chg is None else _corr_label(r_chg)}</span></div>\n'
        f'      <div class="corr-stat"><span class="corr-k">期間</span>'
        f'<b class="corr-v corr-v-s">{corr["n"]} 個交易日</b>'
        f'<span class="corr-d">{corr["start"]} – {corr["asOf"]}</span></div>\n'
        f'      <div class="corr-stat"><span class="corr-k">最新</span>'
        f'<b class="corr-v corr-v-s">{corr["ixLast"]:,.2f}</b>'
        f'<span class="corr-d">10Y {corr["y10Last"]:.2f}%</span></div>\n'
        f'    </div>\n'
        f'    <p class="corr-read" id="corr-read">'
        f'近 <b>{corr["n"]}</b> 個交易日（{corr["start"]} 至 {corr["asOf"]}），'
        f'台股加權指數與美債 10 年期殖利率的<b>水準相關係數為 {r_lvl:+.2f}</b>'
        f'（{lvl_label}）；{chg_txt}。'
        f'期間台股由 {corr["rows"][0]["ix"]:,.2f} {ix_dir}至 {corr["ixLast"]:,.2f}，'
        f'10 年期殖利率由 {corr["rows"][0]["y10"]:.2f}% {y_dir}至 {corr["y10Last"]:.2f}%。'
        f'</p>')


# --------------------------------------------------------------------------
# 市場情緒（SENTIMENT）：VIX 與恐懼貪婪指數並排
# --------------------------------------------------------------------------
# 兩個指標量的是不同市場、不同方法：
#   · VIX 是 CBOE 以 S&P 500 選擇權隱含波動率編製的官方指數（此處取 FRED VIXCLS）
#   · 恐懼貪婪指數是本頁自行以台股資料編製（見該區塊說明），非官方指數
# 因此本區塊**不把兩者合成單一分數**（那會製造一個不存在的指標），
# 而是並排呈現、各自標示來源與觀測日，再給一句「同向／分歧」的判讀。
SENT_WINDOW = 30          # 走勢圖與「近期」統計的觀測筆數
SENT_PCTL_MAX = 252       # 百分位最多回看筆數（約一年交易日）
SENT_MIN_OBS = 20         # 少於此筆數視為資料不足，寧可失敗也不給假數字

# VIX 分區。門檻為市場慣用的粗略分界，**非官方定義**，僅供閱讀輔助。
VIX_ZONES = (
    (12.0, "極度平靜", "#0a7d43"),
    (20.0, "平靜", "#17694a"),
    (30.0, "警戒", "#54606d"),
    (40.0, "恐慌", "#9a3a24"),
    (float("inf"), "極度恐慌", "#a82417"),
)


def vix_zone(v: float) -> tuple[str, str]:
    """回傳（分區名稱, 顏色）。門檻為慣用分界，非官方定義。"""
    for hi, name, color in VIX_ZONES:
        if v < hi:
            return name, color
    return VIX_ZONES[-1][1], VIX_ZONES[-1][2]


def fg_color(v: float) -> str:
    """與頁面前端 colorOf() 相同的分級配色（0–24 極度恐懼 … 76–100 極度貪婪）。"""
    if v <= 24:
        return "#0a7d43"
    if v <= 44:
        return "#17694a"
    if v <= 55:
        return "#54606d"
    if v <= 75:
        return "#9a3a24"
    return "#a82417"


def _fred_series(sid: str, min_obs: int) -> list[tuple[str, float]]:
    """FRED 序列（ISO 日期, 值），已排序並剔除缺值。

    FRED 以 "." 或空字串表示缺值（假日、未公布），必須略過，否則會被當成 0
    而產生假的變動與假的百分位。
    """
    txt = fetch_url(FRED_CSV + sid)
    lines = [ln for ln in txt.strip().splitlines() if ln.strip()]
    if len(lines) < 2:
        raise RuntimeError(f"FRED {sid} 回應過短（{len(lines)} 行）")
    obs: list[tuple[str, float]] = []
    for ln in lines[1:]:
        parts = ln.split(",")
        if len(parts) < 2:
            continue
        raw = parts[1].strip()
        if raw in ("", ".", "NA", "NaN", "nan"):
            continue
        try:
            obs.append((parts[0].strip(), float(raw)))
        except ValueError:
            continue
    if len(obs) < min_obs:
        raise RuntimeError(f"FRED {sid} 有效觀測值不足（{len(obs)} 筆，"
                           f"至少需要 {min_obs} 筆）")
    obs.sort()
    return obs


def get_vix_series() -> list[tuple[str, float]]:
    return _fred_series("VIXCLS", SENT_MIN_OBS)


def read_fg_snapshot(src: str) -> dict:
    """從頁面讀出 FG_DATA 快照（恐懼貪婪指數）。

    刻意「讀頁面」而不是另外算一份：恐懼貪婪指數由前端以 TWSE 即時資料重算，
    頁面內的 FG_DATA 就是它唯一的快照來源。另算一份會出現兩個版本互相矛盾。
    """
    m = re.search(r"/\*SNAP:FG_DATA\*/\s*var FG_DATA\s*=\s*(\{.*?\});\s*/\*SNAP:/FG_DATA\*/",
                  src, re.S)
    if not m:
        raise RuntimeError("頁面缺少 FG_DATA 快照，無法建立市場情緒區塊")
    try:
        d = json.loads(m.group(1))
    except json.JSONDecodeError as e:
        raise RuntimeError(f"FG_DATA 不是合法 JSON：{e}") from e
    if not isinstance(d, dict) or "value" not in d or "asOf" not in d:
        raise RuntimeError("FG_DATA 缺少 value／asOf 欄位")
    return d


def build_sentiment_snapshot(fg: dict) -> dict:
    """VIX（FRED）與恐懼貪婪指數（頁面快照）的並排資料。

    純函式（除網路抓取外）：同一份回應重跑逐位元相同，無隨機、無時間相依。
    """
    obs = get_vix_series()
    last_d, last_v = obs[-1]
    prev_v = obs[-2][1]

    hist = obs[-SENT_WINDOW:]
    pctl_win = obs[-SENT_PCTL_MAX:]
    below = sum(1 for _, v in pctl_win if v <= last_v)
    pctl = below / len(pctl_win) * 100.0

    zone, color = vix_zone(last_v)

    fg_v = float(fg["value"])
    fg_hist = [{"d": str(h["d"]), "v": float(h["v"])}
               for h in (fg.get("history") or []) if "d" in h and "v" in h]

    # 同向／分歧：把兩者都換成「恐懼程度 0–100」（越高越恐懼）再比。
    #   · 恐懼貪婪指數本身 0=極度恐懼、100=極度貪婪 → 恐懼程度 = 100 − 值
    #   · VIX 用「在近期觀測中的百分位」代表相對高低，避免硬套絕對門檻
    fear_fg = 100.0 - fg_v
    fear_vix = pctl
    diff = abs(fear_fg - fear_vix)
    avg = (fear_fg + fear_vix) / 2.0
    if diff <= 20:
        if avg >= 60:
            agree, tone = "兩者同向偏恐懼", "fear"
        elif avg <= 40:
            agree, tone = "兩者同向偏平靜／貪婪", "greed"
        else:
            agree, tone = "兩者同向、情緒中性", "neutral"
    else:
        agree, tone = "兩者訊號分歧", "mixed"

    return {
        "vix": {"d": last_d, "v": last_v, "prev": prev_v, "chg": last_v - prev_v,
                "hist": [{"d": d, "v": v} for d, v in hist],
                "pctl": pctl, "n": len(pctl_win),
                "start": pctl_win[0][0], "end": pctl_win[-1][0],
                "lo": min(v for _, v in hist), "hi": max(v for _, v in hist),
                "zone": zone, "color": color},
        "fg": {"d": str(fg["asOf"]), "v": fg_v,
               "label": str(fg.get("label") or ""), "color": fg_color(fg_v),
               "hist": fg_hist},
        "agree": {"diff": diff, "txt": agree, "tone": tone,
                  "fearFg": fear_fg, "fearVix": fear_vix},
    }


def _spark(hist: list[dict], lo: float, hi: float,
           x0: float = 10.0, x1: float = 290.0,
           y0: float = 74.0, y1: float = 10.0) -> dict:
    """迷你走勢線的座標（viewBox 300×90）。"""
    n = len(hist)
    if n < 2:
        return {"line": "", "area": "", "lx": x0, "ly": y0}
    span = hi - lo
    if span <= 0:
        span = max(abs(hi) * 0.02, 1.0)
    pts_: list[tuple[float, float]] = []
    for i, h in enumerate(hist):
        x = x0 + i * (x1 - x0) / (n - 1)
        y = y0 - (h["v"] - lo) / span * (y0 - y1)
        pts_.append((x, y))
    line = "M" + " L".join(f"{x:.1f} {y:.1f}" for x, y in pts_)
    area = (line + f" L{pts_[-1][0]:.1f} {y0:.1f} L{pts_[0][0]:.1f} {y0:.1f} Z")
    return {"line": line, "area": area, "lx": pts_[-1][0], "ly": pts_[-1][1]}


def _sent_panel(kind: str, title: str, src_note: str, val: float, dp: int,
                unit: str, color: str, chip: str, asof: str,
                meta: str, spark: dict, foot: str) -> str:
    unit_html = f"<small>{esc(unit)}</small>" if unit else ""
    return (
        f'      <div class="sent-panel sent-{kind}">\n'
        f'        <div class="sent-head"><b>{esc(title)}</b>'
        f'<span class="sent-src">{esc(src_note)}</span></div>\n'
        f'        <div class="sent-main">\n'
        f'          <div class="sent-val num" id="sent-{kind}-val" '
        f'style="color:{color}">{val:,.{dp}f}{unit_html}</div>\n'
        f'          <span class="sent-chip" id="sent-{kind}-chip" '
        f'style="color:{color};border-color:{color}">{esc(chip)}</span>\n'
        f'        </div>\n'
        f'        <div class="sent-meta" id="sent-{kind}-meta">{meta}</div>\n'
        f'        <svg class="sent-spark" viewBox="0 0 300 90" role="img" '
        f'aria-label="{esc(title)} 近期走勢">\n'
        f'          <path class="sent-area" id="sent-{kind}-area" d="{spark["area"]}"/>\n'
        f'          <path class="sent-line" id="sent-{kind}-line" d="{spark["line"]}" '
        f'style="stroke:{color}"/>\n'
        f'          <circle class="sent-dot" id="sent-{kind}-dot" '
        f'cx="{spark["lx"]:.1f}" cy="{spark["ly"]:.1f}" r="3.6" fill="{color}"/>\n'
        f'        </svg>\n'
        f'        <div class="sent-foot" id="sent-{kind}-foot">{foot}</div>\n'
        f'      </div>')


def build_sentiment_html(sent: dict) -> str:
    """市場情緒區塊的靜態 HTML（SNAP:SENTIMENT）。

    直接由伺服器端渲染，因此即使瀏覽器無法連外也看得到數字。
    """
    vx, fg, ag = sent["vix"], sent["fg"], sent["agree"]

    chg = vx["chg"]
    if abs(chg) < 0.005:
        chg_html = '<span class="sent-chg is-flat">持平</span>'
    else:
        cls = "is-up" if chg > 0 else "is-down"
        arrow = "▲" if chg > 0 else "▼"
        chg_html = f'<span class="sent-chg {cls}">{arrow} {abs(chg):.2f}</span>'
    vix_meta = (f'{chg_html}<span class="sent-prev">前值 {vx["prev"]:.2f}</span>'
                f'<span class="sent-prev">近 {vx["n"]} 筆百分位 {vx["pctl"]:.0f}%</span>')
    vix_foot = (f'觀測日 {esc(vx["d"])}　·　近期區間 {vx["lo"]:.2f} – {vx["hi"]:.2f}'
                f'（{len(vx["hist"])} 筆）')

    fg_meta = (f'<span class="sent-prev">總分 0 – 100</span>'
               f'<span class="sent-prev">恐懼程度 {ag["fearFg"]:.0f}／100</span>')
    fg_foot = (f'資料日期 {esc(fg["d"][:4])}/{esc(fg["d"][4:6])}/{esc(fg["d"][6:8])}'
               f'　·　本頁自行編製，非官方指數')

    vix_spark = _spark(vx["hist"], vx["lo"], vx["hi"])
    fg_lo = min((h["v"] for h in fg["hist"]), default=0.0)
    fg_hi = max((h["v"] for h in fg["hist"]), default=100.0)
    fg_spark = _spark(fg["hist"], fg_lo, fg_hi)

    panels = "\n".join([
        _sent_panel("vix", "VIX 恐慌指數", "FRED VIXCLS", vx["v"], 2, "",
                    vx["color"], vx["zone"], vx["d"], vix_meta, vix_spark, vix_foot),
        _sent_panel("fg", "恐懼貪婪指數", "本頁編製", fg["v"], 1, "",
                    fg["color"], fg["label"], fg["d"], fg_meta, fg_spark, fg_foot),
    ])

    tone_cls = {"fear": "is-fear", "greed": "is-greed",
                "neutral": "is-neutral", "mixed": "is-mixed"}[ag["tone"]]
    read = (
        f'    <p class="sent-read {tone_cls}" id="sent-read">'
        f'<b>綜合判讀：</b>{esc(ag["txt"])}。'
        f'把兩者都換算成「恐懼程度 0–100」（越高越恐懼）後，'
        f'恐懼貪婪指數為 <b>{ag["fearFg"]:.0f}</b>、'
        f'VIX 百分位為 <b>{ag["fearVix"]:.0f}</b>，'
        f'相差 <b>{ag["diff"]:.0f}</b> 分'
        f'（相差 20 分以內視為同向）。'
        f'兩者衡量的是<b>不同市場</b>：VIX 反映美股 S&amp;P 500 的隱含波動率，'
        f'恐懼貪婪指數反映台股本身的價量與法人行為，'
        f'因此出現分歧是正常現象，不代表任一數據有誤。</p>')

    return f'    <div class="sent-grid" id="sent-grid">\n{panels}\n    </div>\n{read}'


# --------------------------------------------------------------------------
# 計算
# --------------------------------------------------------------------------
def sma(vals: list[float], n: int) -> list[float | None]:
    out: list[float | None] = []
    s = 0.0
    for i, v in enumerate(vals):
        s += v
        if i >= n:
            s -= vals[i - n]
        out.append(s / n if i >= n - 1 else None)
    return out


def find_crossovers(rows: list[dict], ma5: list, ma20: list, scan_from: int) -> list[dict]:
    out: list[dict] = []
    diff = [None if (a is None or b is None) else a - b for a, b in zip(ma5, ma20)]
    for i in range(1, len(rows)):
        d0, d1 = diff[i - 1], diff[i]
        if d0 is None or d1 is None or i < scan_from:
            continue
        if d0 < 0 and d1 >= 0:
            kind = "g"
        elif d0 > 0 and d1 <= 0:
            kind = "d"
        else:
            continue
        out.append({"date": rows[i]["date"], "kind": kind, "close": rows[i]["close"],
                    "ma5": ma5[i], "ma20": ma20[i]})
    return out


def axis_layout(values: list[float]) -> dict:
    """
    價格軸：沿用 v5 的「等距多格線」語法（原為 step 2000、5 格、底 240.8、頂 57.7），
    但依實際資料位移／擴張，確保任何點都不超出圖面。格子數一律為偶數，
    使圖面中心線落在一條格線上。
    """
    lo_v, hi_v = min(values), max(values)
    span, mid = hi_v - lo_v, (hi_v + lo_v) / 2.0
    chosen = None
    for k, step in ((4, 2000.0), (6, 2000.0), (8, 2000.0),
                    (4, 5000.0), (6, 5000.0), (8, 5000.0),
                    (10, 5000.0), (6, 10000.0), (8, 10000.0), (10, 10000.0)):
        if k * step >= span * 1.04:
            chosen = (k, step)
            break
    if chosen is None:
        k, step = 10, 20000.0
    else:
        k, step = chosen
    centre = round(mid / step) * step
    lo = centre - (k / 2.0) * step
    hi = centre + (k / 2.0) * step
    guard = 0
    while (lo > lo_v or hi < hi_v) and guard < 50:
        if lo > lo_v:
            lo -= step
            hi -= step
        else:
            lo += step
            hi += step
        guard += 1
    if lo > lo_v or hi < hi_v:
        raise RuntimeError(f"價格軸無法覆蓋資料區間（{lo_v}–{hi_v}）")
    return {"lo": lo, "hi": hi, "step": step,
            "ticks": [lo + i * step for i in range(k + 1)]}


def price_y(p: float, ax: dict) -> float:
    return PRICE_LO_Y - (p - ax["lo"]) / (ax["hi"] - ax["lo"]) * (PRICE_LO_Y - PRICE_HI_Y)


def vol_layout(max_amt: float) -> dict:
    vmax = None
    for cand in (5000.0, 10000.0, 15000.0, 20000.0, 25000.0, 30000.0,
                 40000.0, 50000.0, 75000.0, 100000.0):
        if cand >= max_amt * 1.02:
            vmax = cand
            break
    if vmax is None:
        vmax = float(int(max_amt * 1.02 // 5000 + 1) * 5000)
    scale = VOL_BUDGET / vmax
    return {"vmax": vmax, "scale": scale,
            "ticks": [vmax / 3.0, vmax / 3.0 * 2, vmax],
            "y_of": lambda a, s=scale: VOL_BASE_Y - a * s}


def x_of(i: int) -> float:
    return X0 + i * (X1 - X0) / (N_WINDOW - 1)


def assign_label_rows(crosses_in_win: list[dict]) -> dict[int, float]:
    """
    貪婪交錯：每個交叉先試上排（y=18），與同排既有標籤水平距離不足時改試下排（y=38）。
    輸入已按 wi 升序排序，確保結果穩定可重現。
    """
    used: dict[float, list[float]] = {r: [] for r in LABEL_ROWS}
    out: dict[int, float] = {}
    for c in crosses_in_win:
        x = x_of(c["wi"])
        for row in LABEL_ROWS:
            if all(abs(x - px) >= LABEL_MIN_GAP for px in used[row]):
                used[row].append(x)
                out[c["wi"]] = row
                break
        else:  # 兩排都太近 → 選「最空」的一排
            row = max(LABEL_ROWS,
                      key=lambda r: min((abs(x - px) for px in used[r]), default=1e9))
            used[row].append(x)
            out[c["wi"]] = row
    return out


# --------------------------------------------------------------------------
# SVG
# --------------------------------------------------------------------------
def svg_region(win, win_ma5, win_ma20, win_prev, crosses, ax, vl, rows) -> str:
    import html as _html

    xs = [x_of(i) for i in range(N_WINDOW)]
    ys_c = [price_y(r["close"], ax) for r in win]
    ys_5 = [price_y(v, ax) for v in win_ma5]
    ys_20 = [price_y(v, ax) for v in win_ma20]
    L: list[str] = []
    A = L.append

    # --- <svg> wrapper -----------------------------------------------------
    # NOTE: the wrapper must be emitted HERE. The injector marks the whole
    # <svg>...</svg> block, so this function's output replaces it entirely —
    # omitting the wrapper would leave every chart child as a bare, unknown
    # HTML element with nothing painted.
    lo = min(r["close"] for r in win)
    hi = max(r["close"] for r in win)
    up_days = sum(1 for i, r in enumerate(win)
                  if win_prev[i] is not None and r["close"] > win_prev[i])
    dn_days = sum(1 for i, r in enumerate(win)
                  if win_prev[i] is not None and r["close"] < win_prev[i])
    amax = max((r["amt"] for r in win if r.get("amt") is not None), default=0.0)
    xt = [(c["date"], "黃金" if c["kind"] == "g" else "死亡") for c in crosses]
    parts = [
        f"針對加權指數近 {N_WINDOW} 個交易日（{win[0]['date']} 至 {win[-1]['date']}）"
        f"的收盤走勢、MA5／MA20 均線與成交量圖。最新收盤 {f2(win[-1]['close'])} 點，"
        f"MA5 {f2(win_ma5[-1])} 點、MA20 {f2(win_ma20[-1])} 點。"
        f"期間最低 {f2(lo)} 點、最高 {f2(hi)} 點。"
        f"下方柱狀圖為每日成交金額，最高 {f0(amax)} 億元，"
        f"紅柱代表收盤較前一日上漲、綠柱代表下跌，{up_days} 天上漲、{dn_days} 天下跌。"
    ]
    if xt:
        parts.append("圖上另以垂直虛線與圓點標示區間內 " + str(len(xt)) + " 次均線交叉："
                     + "、".join(f"{d} {k}交叉" for d, k in xt)
                     + "，日期標籤採交錯高度以避免重疊。")
    else:
        parts.append("此區間內 MA5 與 MA20 未發生交叉。")
    aria = _html.escape("".join(parts), quote=True)

    A(f'<svg viewBox="0 0 1000 420" role="img" aria-label="{aria}">')
    A(f'        <title>加權指數近 {N_WINDOW} 個交易日收盤走勢、MA5／MA20 均線、'
      f'均線交叉標示與成交量（成交金額）</title>')

    A("        <!-- ===== 主圖：水平格線與 Y 軸標籤（指數點） ===== -->")
    for t in reversed(ax["ticks"]):
        y = yn(price_y(t, ax))
        A(f'        <line class="grid-l" x1="62" y1="{y}" x2="984" y2="{y}"/>')
    for t in reversed(ax["ticks"]):
        A(f'        <text class="axis-t" x="54" y="{yn(price_y(t, ax) + 4.0)}" '
          f'text-anchor="end">{f0(t)}</text>')

    A("")
    A(f'        <!-- ===== 均線交叉垂直導引線（區間內 {len(crosses)} 次） ===== -->')
    A('        <g class="cx-guides" aria-hidden="true">')
    for c in crosses:
        y1 = 34.0 if rows[c["wi"]] == LABEL_ROWS[0] else 54.0
        kind = "golden" if c["kind"] == "g" else "death"
        A(f'          <line class="cx-guide is-{kind}" x1="{yn(xs[c["wi"]])}" '
          f'y1="{yn(y1)}" x2="{yn(xs[c["wi"]])}" y2="238"/>')
    A("        </g>")

    A("")
    A('        <!-- ===== 收盤指數：面積與折線 ===== -->')
    A(f'        <path class="area-f" d="M {yn(xs[0])},{yn(AREA_FLOOR_Y)} L '
      + " ".join(f"{yn(x)},{yn(y)}" for x, y in zip(xs, ys_c))
      + f' L {yn(xs[-1])},{yn(AREA_FLOOR_Y)} Z"/>')
    A('        <polyline class="line-p" points="'
      + " ".join(f"{yn(x)},{yn(y)}" for x, y in zip(xs, ys_c)) + '"/>')

    A("")
    A("        <!-- ===== MA20（長均線，底層） ===== -->")
    A('        <polyline class="line-ma20" points="'
      + " ".join(f"{yn(x)},{yn(y)}" for x, y in zip(xs, ys_20)) + '"/>')
    A(f'        <circle class="dot-ma20" cx="{yn(xs[-1])}" cy="{yn(ys_20[-1])}" r="3.6"/>')

    A("")
    A("        <!-- ===== MA5（短均線，上層） ===== -->")
    A('        <polyline class="line-ma5" points="'
      + " ".join(f"{yn(x)},{yn(y)}" for x, y in zip(xs, ys_5)) + '"/>')
    A(f'        <circle class="dot-ma5" cx="{yn(xs[-1])}" cy="{yn(ys_5[-1])}" r="3.6"/>')

    A("")
    A("        <!-- ===== 均線交叉點標記與日期標籤（交錯高度避免重疊） ===== -->")
    A('        <g class="cx-marks">')
    for c in crosses:
        t = "黃金交叉" if c["kind"] == "g" else "死亡交叉"
        A('          <g class="cx-mark">')
        A(f'            <title>{c["date"]} {t}，當日收盤 {f2(c["close"])} 點，'
          f'MA5 {f2(c["ma5"])} 點、MA20 {f2(c["ma20"])} 點</title>')
        A(f'            <circle class="cx-dot" cx="{yn(xs[c["wi"]])}" cy="{yn(ys_c[c["wi"]])}" '
          f'r="5.4" fill="{CROSS_COLOR[c["kind"]]}"/>')
        A("          </g>")
    A("        </g>")
    A('        <g class="cx-labels">')
    for c in crosses:
        row = rows[c["wi"]]
        A(f'          <g class="cx-lb is-{"golden" if c["kind"] == "g" else "death"}">')
        A(f'            <rect class="cx-pill" x="{yn(xs[c["wi"]] - LABEL_HALF)}" y="{yn(row)}" '
          f'width="58" height="16" rx="4" style="stroke:{CROSS_COLOR[c["kind"]]}"/>')
        A(f'            <text class="cx-pill-t" x="{yn(xs[c["wi"]])}" y="{yn(row + 11.4)}" '
          f'text-anchor="middle" style="fill:{CROSS_TEXT[c["kind"]]}">{c["date"]}</text>')
        A("          </g>")
    A("        </g>")

    A("")
    A("        <!-- ===== 起點與終點標註 ===== -->")
    A(f'        <circle cx="{yn(xs[0])}" cy="{yn(ys_c[0])}" r="3.4" fill="#2b6094"/>')
    A(f'        <circle class="last-d" cx="{yn(xs[-1])}" cy="{yn(ys_c[-1])}" r="4.6"/>')
    # 終點標註：放在折線終點「下方」的空白處。
    # 原本放在 top-43.2（圖頂），會與下方的交叉日期標籤在水平方向重疊（實測
    # 2026/09/21 的標籤與本數值框 overlap 38x9 px）。移到終點下方可完全避開，
    # 且仍緊鄰折線終點、易於對照。
    badge_y = min(240.0, ys_c[-1] + 21.0)
    A(f'        <text class="axis-t" x="978.0" y="{yn(badge_y)}" '
      f'text-anchor="end" style="font-weight:700;fill:#14304f">{f2(win[-1]["close"])}</text>')

    A("")
    A("        <!-- ===== 副圖：成交量（成交金額，億元） ===== -->")
    A('        <text class="axis-t sub-chart-t" x="62" y="273.0">成交量（成交金額，億元）</text>')
    A(f'        <line class="vol-base" x1="62" y1="{yn(VOL_BASE_Y)}" x2="984" y2="{yn(VOL_BASE_Y)}"/>')
    for t in reversed(vl["ticks"]):
        A(f'        <line class="grid-l" x1="62" y1="{yn(vl["y_of"](t))}" x2="984" y2="{yn(vl["y_of"](t))}"/>')
    for t in reversed(vl["ticks"]):
        A(f'        <text class="axis-t" x="54" y="{yn(vl["y_of"](t) + 4.0)}" '
          f'text-anchor="end">{f0(t)}</text>')
    for i, r in enumerate(win):
        if r.get("amt") is None:
            raise RuntimeError(f'{r["date"]} 缺少成交金額，無法繪製成交量柱')
        y = vl["y_of"](r["amt"])
        h = VOL_BASE_Y - y
        if h < 0:
            raise RuntimeError(f'{r["date"]} 成交金額 {r["amt"]} 超出成交量軸上限 {vl["vmax"]}')
        pc = win_prev[i]
        cls = "v-up" if (pc is not None and r["close"] > pc) else "v-down"
        A(f'        <rect class="{cls}" x="{yn(xs[i] - 4.7)}" y="{yn(y)}" width="9.4" '
          f'height="{yn(h)}"><title>{r["date"].replace("/", "-")} 成交金額 '
          f'{f2(r["amt"])} 億元</title></rect>')

    A("")
    A("        <!-- ===== X 軸標籤（主副圖共用） ===== -->")
    for idx in (0, 12, 24, 36, 48, N_WINDOW - 1):
        anchor = "start" if idx == 0 else ("end" if idx == N_WINDOW - 1 else "middle")
        A(f'        <text class="axis-t" x="{yn(xs[idx])}" y="404.0" '
          f'text-anchor="{anchor}">{win[idx]["date"][5:]}</text>')

    A("      </svg>")
    return "\n".join(L)


# --------------------------------------------------------------------------
# 其它區塊
# --------------------------------------------------------------------------
def rl_row(rank: int, r: dict) -> str:
    k = sgn(r["chg"])
    bar = min(100.0, abs(r["pct"]) / 10 * 100)
    return (f'      <div class="rl-row" data-code="{esc(r["code"])}" data-pct="{r["pct"]:.2f}"'
            f' data-industry="{esc(industry_of(r["code"]))}">'
            f'<span class="rl-no num">{rank}</span>'
            f'<span class="rl-id"><span class="num">{esc(r["code"])}</span>'
            f'<b>{esc(r["name"])}</b></span>'
            f'<span class="rl-px num {k}">{f2(r["close"])}</span>'
            f'<span class="rl-dl num {k}">{pts(r["chg"])}</span>'
            f'<span class="rl-pc"><span class="chip {k} num">{pct(r["pct"])}</span></span>'
            f'<span class="rl-bar" aria-hidden="true"><i class="{k}" '
            f'style="width:{bar:.1f}%"></i></span></div>')


def tsmc_block(r: dict) -> str:
    k = sgn(r["chg"])
    bar = min(50.0, abs(r["pct"]) * 5)
    amt_yi = (r["amt"] or 0) / 1e8
    return (
        '      <div class="wl-head" aria-hidden="true">\n'
        '          <span>代號</span><span>名稱 / 產業</span>\n'
        '          <span class="r">收盤價</span><span class="r">漲跌</span>'
        '<span class="r">漲跌幅</span>\n'
        '          <span class="r">成交量</span><span class="r amt">成交金額</span>\n'
        '        </div>\n'
        f'      <div class="stock" data-code="{esc(r["code"])}"'
        f' data-industry="{esc(industry_of(r["code"]))}"><div class="stock-main">\n'
        f'        <span class="s-code num">{esc(r["code"])}</span>\n'
        f'        <span class="s-name"><b>{esc(r["name"])}</b><em>{esc(industry_of(r["code"]))}</em></span>\n'
        f'        <span class="s-price num {k}">{f2(r["close"])}</span>\n'
        f'        <span class="s-delta num {k}">{pts(r["chg"])}</span>\n'
        f'        <span class="s-pct"><span class="chip {k} num">{pct(r["pct"])}</span></span>\n'
        f'        <span class="s-vol num">{f0(r["vol"] / 1000)}<small>張</small></span>\n'
        f'        <span class="s-amt num">{amt_yi:.2f}<small>億</small></span>\n'
        f'      </div><div class="stock-sub">'
        f'<span>開 <b>{f2(r["open"])}</b></span><span>高 <b>{f2(r["high"])}</b></span>'
        f'<span>低 <b>{f2(r["low"])}</b></span><span>昨收 <b>{f2(r["prev"])}</b></span>'
        f'<span>成交金額 <b>{amt_yi:.2f} 億</b></span></div>\n'
        f'      <div class="rbar" aria-hidden="true"><i class="{k}" '
        f'style="width:{bar:.2f}%"></i></div></div>')


def rank_bar(records: list[dict]) -> str:
    out = []
    for r in records:
        k = sgn(r["chg"])
        w = min(50.0, abs(r["pct"]) * 5)
        out.append(
            f'      <div class="rk" data-code="{esc(r["code"])}" data-pct="{r["pct"]:.2f}"'
            f' data-industry="{esc(industry_of(r["code"]))}">'
            f'<span class="rk-id"><span>{esc(r["code"])}</span>{esc(r["name"])}</span>\n'
            f'        <span class="rk-track"><i class="{k}" style="width:{w:.2f}%"></i></span>\n'
            f'        <span class="rk-v num {k}">{pct(r["pct"])}</span></div>')
    return "\n".join(out)


# --------------------------------------------------------------------------
# 組裝 marker 內容
# --------------------------------------------------------------------------
def build_regions(cfg: dict) -> dict[str, str]:
    rows, ad = cfg["rows"], cfg["date"]
    dt = ad_to_dt(ad)
    hist = cfg["hist"]
    win, win_ma5, win_ma20 = cfg["win"], cfg["win_ma5"], cfg["win_ma20"]
    win_prev, prev_close, prev_ad = cfg["win_prev"], cfg["prev_close"], cfg["prev_ad"]
    close, ohlc, mkt = cfg["today_close"], cfg["ohlc"], cfg["mkt"]
    c_all, c_win = cfg["crosses_all"], cfg["crosses_in_win"]
    gain, lose, tsmc, uni_n = cfg["gain"], cfg["lose"], cfg["tsmc"], cfg["uni_n"]
    ax, vl, lrows = cfg["ax"], cfg["vl"], cfg["label_rows"]
    last5, last20 = win_ma5[-1], win_ma20[-1]
    hist_dates = [r["date"] for r in hist]
    h_start, h_end = hist_dates[0], hist_dates[-1]

    chg = close - prev_close
    pchg = chg / prev_close * 100
    k = sgn(chg)
    R: dict[str, str] = {}

    R["TITLE"] = f"<title>台股追蹤・加權指數與當日漲跌幅排行（{ad}）</title>"
    R["HEROTAG"] = ('<span class="tag" id="hero-tag">集中市場・收盤</span>')

    R["IDXROW"] = (
        '    <div class="idx-row">\n'
        f'      <div class="idx-val num is-{k}" id="idx-val">{f2(close)}</div>\n'
        '      <div class="idx-delta">\n'
        f'        <span class="d1 num is-{k}" id="idx-delta">{pts(chg)}\u3000{pct(pchg)}</span>\n'
        f'        <span class="d2" id="idx-prev">較前一交易日（{prev_ad[5:]} 收 '
        f'{f2(prev_close)}）</span>\n'
        '      </div>\n'
        '    </div>\n'
        f'    <p class="hero-note" id="idx-note">當日振幅 '
        f'{f2(ohlc["high"] - ohlc["low"])} 點\u3000|\u3000開盤 {f2(ohlc["open"])}'
        f'\u3000最高 {f2(ohlc["high"])}\u3000最低 {f2(ohlc["low"])}</p>')

    up, up_stop = mkt["up"], mkt["up_stop"]
    dn, dn_stop = mkt["down"], mkt["down_stop"]
    fl = mkt["flat"]
    tot_n = up + dn + fl
    wu, wd, wf = up / tot_n * 100, dn / tot_n * 100, fl / tot_n * 100

    R["KPIS"] = (
        '    <dl class="kpis">\n'
        '      <div class="kpi">\n'
        '        <dt>成交金額（集中市場總計）</dt>\n'
        f'        <dd class="num" id="kpi-amt">{mkt["total_amt"] / 1e8:,.2f}<small>億元</small></dd>\n'
        '      </div>\n'
        '      <div class="kpi">\n'
        '        <dt>其中一般股票</dt>\n'
        f'        <dd class="num" id="kpi-stock">{mkt["ordinal_amt"] / 1e8:,.2f}<small>億元</small></dd>\n'
        '      </div>\n'
        '      <div class="kpi">\n'
        '        <dt>上漲家數（上市股票）</dt>\n'
        f'        <dd class="num is-up" id="kpi-up">{f0(up)}<small>家</small></dd>\n'
        '      </div>\n'
        '      <div class="kpi">\n'
        '        <dt>下跌家數（上市股票）</dt>\n'
        f'        <dd class="num is-down" id="kpi-down">{f0(dn)}<small>家</small></dd>\n'
        '      </div>\n'
        '    </dl>')

    R["BRDATE"] = f'<span class="sub" id="br-date">上市股票・{ad}</span>'
    R["BREADTH"] = (
        '    <div class="breadth-top">\n'
        '      <div class="bstat">\n'
        '        <span class="lb">上漲</span>\n'
        f'        <span class="vv num up" id="br-up">{f0(up)}</span>\n'
        f'        <span class="xs" id="br-up-x">含漲停 {f0(up_stop or 0)} 家</span>\n'
        '      </div>\n'
        '      <div class="bstat">\n'
        '        <span class="lb">下跌</span>\n'
        f'        <span class="vv num down" id="br-down">{f0(dn)}</span>\n'
        f'        <span class="xs" id="br-down-x">含跌停 {f0(dn_stop or 0)} 家</span>\n'
        '      </div>\n'
        '      <div class="bstat" style="margin-left:auto">\n'
        '        <span class="lb">持平</span>\n'
        f'        <span class="vv num" style="color:var(--flat)" id="br-flat">{f0(fl)}</span>\n'
        f'        <span class="xs" id="br-flat-x">合計 {f0(tot_n)} 家</span>\n'
        '      </div>\n'
        '    </div>\n'
        '\n'
        f'    <div class="bbar" id="bbar" role="img" aria-label="上市股票漲跌家數比例：'
        f'上漲 {f0(up)} 家（{wu:.1f}%）、下跌 {f0(dn)} 家（{wd:.1f}%）、'
        f'持平 {f0(fl)} 家（{wf:.1f}%）">\n'
        f'      <div class="b-up" id="bbar-up" style="width:{wu:.1f}%">{wu:.1f}%</div>\n'
        f'      <div class="b-down" id="bbar-down" style="width:{wd:.1f}%">{wd:.1f}%</div>\n'
        f'      <div class="b-flat" id="bbar-flat" style="width:{wf:.1f}%">{wf:.1f}%</div>\n'
        '    </div>\n'
        '    <div class="bscale"><span>0%</span><span>50%</span><span>100%</span></div>\n'
        '\n'
        '    <p class="bfoot" id="br-market">\n'
        '      <b>整體市場</b>（含 ETF、權證、ETN、受益證券等全部上市有價證券）：'
        f'上漲 <b class="num is-up">{f0(mkt["mkt_up"])}</b> 家'
        f'（漲停 {f0(mkt["mkt_up_stop"] or 0)}）、'
        f'下跌 <b class="num is-down">{f0(mkt["mkt_down"])}</b> 家'
        f'（跌停 {f0(mkt["mkt_down_stop"] or 0)}）、'
        f'持平 <b class="num">{f0(mkt["mkt_flat"])}</b> 家。\n'
        '    </p>')

    n_up_days = sum(1 for i in range(N_WINDOW)
                    if win_prev[i] is not None and win[i]["close"] > win_prev[i])
    n_dn_days = N_WINDOW - n_up_days
    R["CHARTSUB"] = (f'<span class="sub">近 {N_WINDOW} 個交易日收盤'
                     f'（{win[0]["date"]} – {win[-1]["date"]}）・'
                     f'區間內 {len(c_win)} 次均線交叉</span>')
    R["SVG"] = svg_region(win, win_ma5, win_ma20, win_prev, c_win, ax, vl, lrows)

    order = ("收盤 &gt; MA5 &gt; MA20（多頭排列）" if close > last5 > last20 else
             "收盤 &lt; MA5 &lt; MA20（空頭排列）" if close < last5 < last20 else
             "均線糾結（多空未明）")
    recent = c_all[-1] if c_all else None
    if recent:
        r_txt = f'{recent["date"]} {"黃金交叉" if recent["kind"] == "g" else "死亡交叉"}'
        r_col = "#a35f05" if recent["kind"] == "g" else "#0b6b7e"
    else:
        r_txt, r_col = "無（區間內未出現交叉）", "#65717e"
    R["MASTRIP"] = (
        '    <div class="ma-strip">\n'
        f'      <span><i class="sw" style="background:#2b6094"></i>最新收盤 '
        f'<b class="num">{f2(close)}</b></span>\n'
        f'      <span><i class="sw" style="background:#c2760b"></i>MA5 '
        f'<b class="num">{f2(last5)}</b></span>\n'
        f'      <span><i class="sw" style="background:#0f7f8b"></i>MA20 '
        f'<b class="num">{f2(last20)}</b></span>\n'
        f'      <span class="pos">{order}</span>\n'
        f'      <span class="cx-recent"><i class="sw" style="background:{r_col}"></i>'
        f'最近一次交叉 <b>{r_txt}</b>'
        f'（{win[0]["date"]}–{win[-1]["date"]} 區間內共 {len(c_win)} 次）</span>\n'
        '    </div>')

    if c_win:
        items = []
        for c in c_win:
            cls = "g" if c["kind"] == "g" else "d"
            lbl = "黃金" if c["kind"] == "g" else "死亡"
            items.append(f'<span class="k {cls}"><i aria-hidden="true"></i>'
                         f'{c["date"][5:]} {lbl}</span>')
        R["CXMKEY"] = (f'    <p class="cx-mkey" aria-label="圖上標示的 {len(c_win)} 次均線'
                       f'交叉日期，由左至右">圖上 {len(c_win)} 次交叉（由左至右）：\n      '
                       + "\n      ".join(items) + '\n    </p>')
    else:
        R["CXMKEY"] = ('    <p class="cx-mkey" aria-label="走勢圖區間內沒有均線交叉">'
                       f'走勢圖區間（{win[0]["date"]}–{win[-1]["date"]}）內沒有 '
                       f'MA5／MA20 交叉。</p>')

    in_win = {c["date"] for c in c_win}
    body = []
    for c in sorted(c_all, key=lambda x: ad_to_dt(x["date"]), reverse=True):
        cls = "g" if c["kind"] == "g" else "d"
        lbl = "黃金交叉" if c["kind"] == "g" else "死亡交叉"
        win_cls = " win" if c["date"] in in_win else ""
        flag = ('<span class="cx-flag on">已標示</span>' if c["date"] in in_win
                else '<span class="cx-flag">區間外</span>')
        body.append(
            f'      <div class="cx-row{win_cls}">\n'
            f'        <span class="cx-dt">{c["date"]}</span>\n'
            f'        <span class="cx-type {cls}"><span class="dot" aria-hidden="true">'
            f'</span>{lbl}</span>\n'
            f'        <span class="cx-close">{f2(c["close"])}</span>\n'
            f'        <span class="cx-ma">MA5 {f2(c["ma5"])} · MA20 {f2(c["ma20"])}</span>\n'
            f'        {flag}\n'
            '      </div>')
    rows_html = (['      <div class="cx-row hd">', '        <span>交叉日期</span>',
                  '        <span>類型</span>', '        <span>當日收盤</span>',
                  '        <span>均線數值（交叉當日）</span>', '        <span>走勢圖</span>',
                  '      </div>'] + body)
    R["CXLIST"] = ('    <div class="cx-list" role="group" aria-label="MA5 與 MA20 交叉事件清單，'
                   f'共 {len(c_all)} 筆，其中 {len(c_win)} 筆落在走勢圖區間內">\n'
                   + "\n".join(rows_html) + '\n    </div>')

    n_gold = sum(1 for c in c_all if c["kind"] == "g")
    R["CXNOTE"] = (
        '      <div class="cx-note">\n'
        '      <p><b>交叉如何判定：</b>以加權指數<b>每日收盤值</b>計算 MA5（5 日簡單移動平均）'
        '與 MA20（20 日簡單移動平均），逐日比較兩者差值。差值<b>由負轉正</b>'
        '（MA5 由下往上穿越 MA20）記為<b class="tg">黃金交叉</b>——短期均線轉強、'
        '上漲動能增強，市場多解讀為偏多訊號；差值<b>由正轉負</b>'
        '（MA5 由上往下穿越 MA20）記為<b class="td">死亡交叉</b>——短期均線轉弱、'
        '下跌動能增強，市場多解讀為偏空訊號。</p>\n'
        '      <p><b>重要提醒：</b>MA5／MA20 皆為<b>落後指標</b>，訊號必然出現在趨勢形成之後，'
        '且短均線與長均線在盤整區間容易反覆交叉，產生假訊號。均線交叉僅供參考，'
        '不宜單獨作為買賣依據。</p>\n'
        f'      <p><b>資料來源與計算區間：</b>臺灣證券交易所 <code>exchangeReport/FMTQIK</code> '
        f'加權指數歷史日資料 <b>{len(hist_dates)} 個交易日</b>（{h_start} – {h_end}）。'
        f'MA5／MA20 以全部 {len(hist_dates)} 日計算後，於走勢圖呈現 '
        f'{win[0]["date"]} – {win[-1]["date"]} 區間。上表列出該 {len(hist_dates)} 日內的'
        f'<b>全部 {len(c_all)} 筆</b>交叉事件（黃金交叉 {n_gold} 筆、'
        f'死亡交叉 {len(c_all) - n_gold} 筆），其中 <b>{len(c_win)} 筆</b>'
        f'落在走勢圖區間內並於圖上標示（標籤採交錯高度避免重疊）；其餘 '
        f'{len(c_all) - len(c_win)} 筆以「區間外」標註，未畫在圖上。</p>\n'
        '      <p><b>自動更新：</b>本區塊由 <code>scripts/update_snapshot.py</code> 於 '
        'GitHub Actions 排程執行時，以證交所實際資料重新計算並寫回，非人工輸入。</p>\n'
        '      <p><b>關於走勢圖：</b>圖上的日期標籤為 SVG 內部座標，會隨圖表等比縮放；'
        '視窗寬度小於 <b>1180px</b> 時字級會小於約 9.4px 而難以閱讀，因此於該寬度以下'
        '<b>隱藏圖上標籤</b>，改以圖表下方的交叉摘要（彩色點＋日期＋類型）與上方清單閱讀'
        '交叉日期與數值。視窗寬度足夠時則直接於圖上顯示日期標籤。</p>\n'
        '    </div>')

    R["RANKNOTE"] = (
        '    <p class="note-src">排名依據：臺灣證券交易所「每日收盤行情」之個股<b>收盤價</b>與<b>漲跌價差</b>，'
        '以<b>漲跌幅百分比</b>由高至低（漲幅）／由低至高（跌幅）排序。母體為'
        f'<b>上市普通股</b>，排除 ETF、ETN、受益證券與 TDR，並排除'
        f'<b>無成交、無收盤價或無漲跌價差</b>之個股，共 '
        f'<b id="uni-n">{f0(uni_n)}</b> 檔。資料日期 <b id="uni-d">{ad}</b>。'
        '本區塊由 GitHub Actions 每日自動以證交所資料重新抓取與排序。</p>')
    R["LISTGAIN"] = ('\n      <div class="rl-list" id="list-gain" aria-label="當日漲幅前十名">'
                      + "\n" + "\n".join(rl_row(i + 1, r) for i, r in enumerate(gain))
                      + "\n      </div>")
    R["LISTLOSE"] = ('\n      <div class="rl-list" id="list-lose" aria-label="當日跌幅前十名">'
                      + "\n" + "\n".join(rl_row(i + 1, r) for i, r in enumerate(lose))
                      + "\n      </div>")
    R["LISTTSMC"] = ('\n      <div class="wl" id="list-tsmc">'
                     + "\n" + tsmc_block(tsmc) + "\n\n      </div>")

    seen, uq = set(), []
    for r in gain + lose + [tsmc]:
        if r["code"] not in seen:
            seen.add(r["code"])
            uq.append(r)
    uq.sort(key=lambda x: (-x["pct"], x["code"]))
    R["RANKBAR"] = '\n      <div class="rank" id="rank-list">' + "\n" + rank_bar(uq) + "\n    </div>"

    R["FOOTA"] = (
        '        <h3>資料時間</h3>\n'
        f'        <p>{ad}（星期{WEEK_CN[dt.weekday()]}）13:30 收盤</p>\n'
        f'        <p>資料擷取時間：{cfg["fetched"]}（UTC+8）</p>\n'
        f'        <p>前一交易日：{prev_ad}</p>\n'
        f'        <p>走勢圖區間：{win[0]["date"]} – {win[-1]["date"]}（{N_WINDOW} 個交易日）</p>\n'
        f'        <p>MA 交叉計算區間：{h_start} – {h_end}（{len(hist_dates)} 個交易日）</p>\n'
        '      </div>')

    R["FOOTB"] = (
        '        <h3>資料處理說明</h3>\n'
        '        <p><b>漲跌幅排行</b>取 <b>STOCK_DAY_ALL</b>（每日收盤行情），以個股'
        '<b>收盤價</b>與<b>漲跌價差</b>換算漲跌幅百分比後排序。母體為<b>上市普通股</b>，'
        '排除 ETF／ETN／受益證券與 TDR，並排除無成交、無收盤價、無漲跌價差者，共 '
        f'<b>{f0(uni_n)}</b> 檔；排序為漲幅由高至低、跌幅由低至高，'
        '同名次以股票代號升冪為次要鍵。</p>\n'
        '        <p>成交量為「成交股數 ÷ 1,000」換算為張；成交金額為'
        '「成交金額 ÷ 10<sup>8</sup>」換算為億元。</p>\n'
        f'        <p>走勢圖取 <b>近 {N_WINDOW} 個交易日</b>'
        f'（{win[0]["date"]}–{win[-1]["date"]}）之收盤指數與成交金額，來源為 <b>FMTQIK</b>；'
        f'收盤指數並與 <b>MI_5MINS_HIST</b> 逐日交叉驗證。</p>\n'
        f'        <p><b>MA5／MA20</b> 為簡單移動平均，以完整歷史（{len(hist_dates)} 個交易日，'
        f'{h_start}–{h_end}）計算後取最近 {N_WINDOW} 日呈現，因此區間內每一點都有值，'
        f'無起點斷線。均線單位為指數點。</p>\n'
        f'        <p><b>MA 交叉事件</b>同樣由上述 {len(hist_dates)} 日歷史計算：以每日收盤值'
        f'求 MA5 與 MA20，逐日比較其差值，差值由負轉正（MA5 上穿 MA20）記為'
        f'<b>黃金交叉</b>、由正轉負（MA5 下穿 MA20）記為<b>死亡交叉</b>，共 '
        f'<b>{len(c_all)} 筆</b>，全數由實際收盤資料算出，未經人工指定；其中 '
        f'{len(c_win)} 筆落在走勢圖的 {N_WINDOW} 日區間內並於圖上以垂直虛線、圓點與'
        f'日期標籤標示。</p>\n'
        f'        <p>成交量副圖採<b>成交金額（億元）</b>作為量能指標，柱色依'
        f'<b>當日收盤相對前一交易日</b>漲跌著色（紅漲、綠跌，台股慣例）；'
        f'本區間 {n_up_days} 天上漲、{n_dn_days} 天下跌。</p>\n'
        '        <p><b>即時更新：</b>點「重新整理」後，前端以 <code>fetch</code> 直接呼叫上列 '
        '<code>www.twse.com.tw</code> 端點。實測 <code>mis.twse.com.tw</code>'
        '（getStockInfo.jsp）未回傳 <code>Access-Control-Allow-Origin</code>，'
        '瀏覽器跨來源 <code>fetch</code> 會被 CORS 阻擋，且該端點不支援 JSONP callback'
        '（回傳內容不會包成 callback(...)），故<b>不採用</b>；本頁改用同樣由證交所提供、'
        '且具 CORS 標頭的 <code>www.twse.com.tw</code> 端點。盤中為'
        '<b>延遲約 5 秒至 1 分鐘</b>之資料，非逐筆即時報價。</p>\n'
        '        <p><b>大盤即時</b>採 MI_5MINS_INDEX 期間最後一筆之發行量加權股價指數；'
        '<b>個股即時</b>採 STOCK_DAY_ALL 之收盤價、漲跌價差、成交股數與成交金額'
        '（換算為張與億元），並<b>重新計算漲跌幅排行</b>；漲跌家數與成交金額採 '
        'MI_INDEX type=MS。</p>\n'
        '        <p><b>排行排除規則：</b>非 4 碼代號（ETF／ETN／受益證券）、'
        '<code>0xxx</code> ETF、名稱結尾 <code>-DR</code> 之 TDR、成交股數為 0 或空白、'
        '收盤價空白（官方列為「未成交」或「無比價」），以及漲跌價差無法解析者，'
        '一律不納入排行。</p>\n'
        '        <p><b>MA5／MA20 均線與成交量副圖仍為內建快照</b>，不隨「重新整理」變動'
        '（歷史日資料端點於盤後更新，非盤中即時）；但會由 GitHub Actions 每日排程'
        '自動更新，因此重新載入頁面即可看到最新收盤的均線與成交量。</p>\n'
        '        <p>若 API 無法連線（離線、證交所端點異常或 CORS 變更），頁面會自動'
        '<b>退回內建快照</b>並以紅色提示標示，不會顯示空白或錯誤數字。</p>\n'
        '      </div>')

    R["FOOTCOPY"] = (
        '    <p class="copy">台股追蹤｜加權指數＆自選股概況（即時更新）\u3000·\u3000'
        '資料來源：臺灣證券交易所（TWSE）公開資料\u3000·\u3000'
        f'內建快照最後更新：{cfg["fetched"]}（由 GitHub Actions 每日自動更新）</p>')

    R["HTML_STATUS"] = (f'<span id="status-text">目前顯示 <b>靜態快照</b>（內建，{ad} 13:30 收盤）'
                        f'— 點右上角「重新整理」取得最新報價</span>')
    R["HTML_LASTUPD"] = (f'<b class="upd" id="last-updated">{cfg["fetched"]}</b>')
    # --- 宇程君（韭齡多年的虛擬分析失）角色評論----------------------------------
    # 由 scripts/analyst.py 依當日實際抓到的資料，以固定規則（門檻判斷＋模板）產生。
    # 無隨機成分、無時間相依、無寫死的市場數字 → 同一份資料重跑文字逐字元相同。
    # 角色為 AI 生成的虛擬角色，頁面標示為「韭齡多年的虛擬分析失」，非投資建議（區塊內已明示）。
    # 「今日完整分析」不再獨立成頁面區塊，而是嵌入彈窗內的可收合面板。
    # 注意：AIANALYST 的 marker 位於 AI_CHAT 的內容內，因此 AI_CHAT 必須先套用，
    # 否則套用 AIANALYST 時頁面上還找不到它的 marker（apply_regions 依插入順序處理）。
    brief = analyst.build(cfg, f0=f0, f2=f2, pct=pct, pts=pts, esc=esc)
    R["AI_CHAT"] = analyst.build_chat_ui(brief_html=brief, data_date=ad)
    R["AIANALYST"] = brief
    # 對話視窗的當日資料（quick replies、開場評語、關鍵字主題答案）
    R["AI_CHAT_DATA"] = analyst.build_chat_data(
        cfg, f0=f0, f2=f2, pct=pct, pts=pts, esc=esc)

    R["JS_SNAPAT"] = f"var SNAPSHOT_AT = '{cfg['fetched']}';"
    R["JS_STATINIT"] = f"setStatus('', '{R['HTML_STATUS']}');"
    # 全市場搜尋資料（代號／名稱／產業別／當日報價），供前端搜尋結果區塊比對。
    R["UNIVERSE_DATA"] = build_universe_payload(cfg)
    # 法人資金動向：由 BFI82U（三大法人買賣超）＋ FMTQIK（成交金額／指數）重算。
    R["INST_DATA"] = build_inst_payload(cfg)
    # 總經指標：由 FRED（6 項）＋ TWSE BWIBBU_ALL（大盤本益比中位數）產生。
    # 取得失敗時 cfg["macro"] 為 None → 不列入 regions，頁面既有區塊原樣保留；
    # 絕不以空白、0 或前一日數字覆寫（與本檔一貫的 fail-closed 原則一致）。
    if cfg.get("macro"):
        R["MACRO_DATA"] = build_macro_html(cfg["macro"])
    # 台股 vs 美債殖利率相關性：圖表與解讀全部由資料現算（無寫死數字）。
    # 取得失敗時 cfg["corr"] 為 None → 不列入 regions，頁面既有區塊原樣保留。
    if cfg.get("corr"):
        R["CORR_DATA"] = (build_corr_svg(cfg["corr"]) + "\n"
                          + build_corr_html(cfg["corr"]))
    # 市場情緒：VIX（FRED）與恐懼貪婪指數（頁面 FG_DATA 快照）並排。
    # 取得失敗時 cfg["sent"] 為 None → 不列入 regions，頁面既有區塊原樣保留。
    if cfg.get("sent"):
        R["SENTIMENT"] = build_sentiment_html(cfg["sent"])
    return R


def _region_styles(name: str):
    """Marker syntax depends on the host language: regions inside <script> must
    use JS block comments, because an HTML comment inside a <script> element is
    treated as a LINE comment by browsers and would silently break the JS."""
    js = (r"/\*SNAP:" + re.escape(name) + r"\*/",
          r"/\*SNAP:/" + re.escape(name) + r"\*/")
    htm = (r"<!--SNAP:" + re.escape(name) + r"-->",
           r"<!--/SNAP:" + re.escape(name) + r"-->")
    if name in JS_REGIONS:
        return [js, htm]
    return [htm, js]


def _region_body(html: str, name: str):
    """Return the body between a region's markers, or None."""
    for o, c in _region_styles(name):
        m = re.search(r"(" + o + r")(.*?)(" + c + r")", html, re.S)
        if m:
            return m
    return None


def apply_regions(html: str, regions: dict[str, str]) -> str:
    for name, content in regions.items():
        rx = re.compile(r"(" + _region_styles(name)[0][0] + r")(.*?)("
                        + _region_styles(name)[0][1] + r")", re.S)
        html, n = rx.subn(lambda m, c=content: m.group(1) + c + m.group(3), html)
        if n != 1:
            raise RuntimeError(f"marker {name} 出現 {n} 次（預期 1 次）")
    return html


def verify_output(html: str, regions: dict[str, str]) -> None:
    # 頁面可能含多個 <script>（例如宇程君的當日對話資料區塊），
    # 因此必須逐一檢查每一個 script 區塊，不能只看第一個。
    for script in re.findall(r"<script[^>]*>(.*?)</script>", html, re.S):
        if "<!--SNAP:" in script:
            raise RuntimeError("<script> 內出現 HTML 註解 marker，會使 JS 變成註解")
    for name in regions:
        body = _region_body(html, name)
        if body and not body.group(2).strip():
            raise RuntimeError(f"偵測到空白 marker 區塊：{name}")
    for tag in ("<html", "</html>", "<style", "</style>", "<script", "</script>", "</svg>"):
        if tag not in html:
            raise RuntimeError(f"輸出缺少必要標籤：{tag}")
    m = re.search(r'id="idx-val">([^<]*)<', html)
    if not m or not re.fullmatch(r"[\d,]+\.\d{2}", m.group(1).strip()):
        raise RuntimeError(f"idx-val 數值異常：{m.group(1) if m else '缺失'!r}")
    m = re.search(r'id="kpi-amt">([^<]*)<', html)
    if not m or not re.fullmatch(r"[\d,]+\.\d{2}", m.group(1).strip()):
        raise RuntimeError(f"kpi-amt 數值異常：{m.group(1) if m else '缺失'!r}")
    for tag in ("None", "nan", "NaN", "undefined", "{{"):
        if tag in "".join(regions.values()):
            raise RuntimeError(f"輸出內容含異常字串：{tag}")
    for region in ("SVG", "CXLIST", "LISTGAIN", "LISTLOSE", "LISTTSMC", "RANKBAR",
                   "FOOTB", "INST_DATA", "MACRO_DATA", "CORR_DATA",
                   "SENTIMENT"):
        body = _region_body(html, region)
        if not body or len(body.group(2).strip()) < 50:
            raise RuntimeError(f"{region} 內容過短或空白")


    # --- 圖表完整性 -------------------------------------------------------
    # 這幾項是回歸防護：整個 SVG 區塊必須自帶 <svg>/</svg> wrapper 與必要元素。
    # 少了 wrapper，所有圖表子元素會變成未知的 HTML 元素而完全不繪製；未閉合的
    # HTML 註解則會吞掉後續元素。兩者都會讓圖表空白，但元素「數量」仍可能正確，
    # 因此必須逐項檢查類別是否存在。
    svg = _region_body(html, "SVG")
    if svg is None:
        raise RuntimeError("缺少 SNAP:SVG 區塊")
    body = svg.group(2)
    if "<svg" not in body or "</svg>" not in body:
        raise RuntimeError("SVG 區塊缺少 <svg> 或 </svg> wrapper，圖表將無法繪製")
    for need, label in (('viewBox="0 0 1000 420"', "viewBox"),
                        ("<title>", "SVG <title>（無障礙）"),
                        ('role="img"', 'role="img"'),
                        ('class="area-f"', "收盤面積 area-f"),
                        ('class="line-p"', "收盤折線 line-p"),
                        ('class="line-ma5"', "MA5 折線"),
                        ('class="line-ma20"', "MA20 折線"),
                        ('class="cx-dot"', "均線交叉標記"),
                        ('class="v-up"', "紅色量柱"),
                        ('class="v-down"', "綠色量柱")):
        if need not in body:
            raise RuntimeError(f"SVG 區塊缺少 {label}（{need}）")
    if body.count("<rect") < N_WINDOW:
        raise RuntimeError(f"成交量柱不足：{body.count('<rect')} 根（預期 {N_WINDOW}）")
    if body.count("<polyline") < 3:
        raise RuntimeError(f"折線不足：{body.count('<polyline')} 條（預期 3）")
    if not re.search(r'<svg[^>]*role="img"', body):
        raise RuntimeError("<svg> 缺少 role=\"img\"（無障礙）")

    # 未閉合的 HTML 註解（例如 "<!-- ===== 標題 =====" 少了 -->）會把後面整段
    # 標記吞進註解，造成元素消失卻不報錯。
    for m in re.finditer(r"<!--", html):
        if "-->" not in html[m.start():m.start() + 400]:
            raise RuntimeError("偵測到未閉合的 HTML 註解，會吞掉後續元素："
                               + html[m.start():m.start() + 60].replace("\n", " "))

def meta_stripped(html: str) -> str:
    """Remove the volatile "last updated" values so two runs on the same
    trading day compare equal (otherwise every run would look changed and
    create an empty commit)."""
    return re.sub(r"\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}", "<TS>", html)


def atomic_write(path: str, text: str) -> None:
    d = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".snapshot-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def collect(src: str | None = None) -> dict:
    """抓取並計算所有區塊資料。

    src 為「目前頁面內容」：市場情緒區塊需要讀出頁面內的 FG_DATA 快照
    （恐懼貪婪指數的唯一來源）。未提供時該區塊為 None，頁面既有內容原樣保留。
    """
    print("[1/7] 抓取 STOCK_DAY_ALL（全市場每日收盤行情）…")
    rows, ad = get_stock_day_all()
    print(f"      → {len(rows):,d} 檔，資料日期 {ad}")

    print("[2/7] 抓取 MI_INDEX type=MS（成交金額、漲跌家數）…")
    mkt = get_market_stats(ad)
    print(f"      → 總成交金額 {mkt['total_amt'] / 1e8:,.2f} 億元、"
          f"整體 上漲 {mkt['mkt_up']:,d} / 下跌 {mkt['mkt_down']:,d} / "
          f"持平 {mkt['mkt_flat']:,d}；股票 上漲 {mkt['up']:,d} / "
          f"下跌 {mkt['down']:,d} / 持平 {mkt['flat']:,d}")

    print(f"[3/7] 抓取 FMTQIK（近 {HISTORY_MONTHS} 個月加權指數歷史）…")
    hist = get_index_history()
    hd = [r["date"] for r in hist]
    print(f"      → {len(hist):,d} 個交易日（{hd[0]} – {hd[-1]}）")

    print("[4/7] 抓取 MI_5MINS_HIST（當日開高低收）並做一致性驗證…")
    # STOCK_DAY_ALL 與 FMTQIK／MI_5MINS_HIST 由 TWSE 非同步更新：盤中可能出現其中一端已到
    # 當日、另一端尚停在前一交易日的情況（2026-10-15 13:5x 實測即撞上：STOCK_DAY_ALL 已到
    # 10/15，FMTQIK 最後一日仍為 10/14），造成整支程式 direct 失敗。相差 1 個日曆日內視為
    # 端點非同步的正常情況，此收盤交叉驗證一律以「兩者共有的最後交易日」為基準。
    if hd[-1] != ad:
        gap = (ad_to_dt(ad) - ad_to_dt(hd[-1])).days
        if gap != 1:
            raise RuntimeError(f"FMTQIK 最後一日 {hd[-1]} 與 STOCK_DAY_ALL 日期 {ad} 不一致（相差 {gap} 日）")
        print(f"      ! FMTQIK 最後一日 {hd[-1]} 較 STOCK_DAY_ALL 落後 {gap} 日（端點非同步更新），"
              f"收盤驗證改用 {hd[-1]}")
    ohlc = get_today_ohlc(hd[-1])
    if abs(hist[-1]["close"] - ohlc["close"]) > 0.005:
        raise RuntimeError(f"收盤指數不一致：FMTQIK {hist[-1]['close']} vs "
                           f"MI_5MINS_HIST {ohlc['close']}")
    calc_chg = hist[-1]["close"] - hist[-2]["close"]
    if hist[-1]["chg"] is None or abs(hist[-1]["chg"] - calc_chg) > 0.02:
        raise RuntimeError(f"{ad} 漲跌點數與前後收盤差不符：FMTQIK {hist[-1]['chg']} vs "
                           f"{calc_chg:.2f}")
    print(f"      → 開 {ohlc['open']:,.2f} 高 {ohlc['high']:,.2f} "
          f"低 {ohlc['low']:,.2f} 收 {ohlc['close']:,.2f}；"
          f"前一日 {hist[-2]['date']} 收 {hist[-2]['close']:,.2f}"
          f"（漲跌 {hist[-1]['chg']:+.2f} 點 一致）")

    closes = [r["close"] for r in hist]
    ma5, ma20 = sma(closes, 5), sma(closes, 20)
    c_all = find_crossovers(hist, ma5, ma20, max(0, len(hist) - HISTORY_DAYS))
    win_i = list(range(len(hist) - N_WINDOW, len(hist)))
    win = [hist[i] for i in win_i]
    win_ma5, win_ma20 = [ma5[i] for i in win_i], [ma20[i] for i in win_i]
    win_prev = [(hist[i - 1]["close"] if i > 0 else None) for i in win_i]
    if any(v is None for v in win_ma5 + win_ma20):
        raise RuntimeError("走勢圖區間內仍有均線空值，歷史長度不足")

    pos = {r["date"]: n for n, r in enumerate(win)}
    c_win = []
    for c in c_all:
        if c["date"] in pos:
            c2 = dict(c)
            c2["wi"] = pos[c["date"]]
            c_win.append(c2)
    c_win.sort(key=lambda x: x["wi"])
    lrows = assign_label_rows(c_win)

    print("[5/7] 計算母體、漲跌幅排行與圖表座標 …")
    uni = rank_universe(rows)
    if len(uni) < 100:
        raise RuntimeError(f"可用個股母體過少（{len(uni)} 檔）")
    gain = sorted(uni, key=lambda x: (-x["pct"], x["code"]))[:10]
    lose = sorted(uni, key=lambda x: (x["pct"], x["code"]))[:10]
    if len(gain) < 10 or len(lose) < 10:
        raise RuntimeError(f"排行結果不足（漲 {len(gain)} / 跌 {len(lose)}）")
    tsmc = next((r for r in uni if r["code"] == "2330"), None)
    if tsmc is None:
        raise RuntimeError("母體中找不到 2330 台積電")

    ax = axis_layout([v for v in (closes[-N_WINDOW:] + win_ma5 + win_ma20) if v is not None])
    amts = [r["amt"] for r in win if r["amt"] is not None]
    if len(amts) != N_WINDOW:
        raise RuntimeError(f"走勢圖區間成交金額不完整（{len(amts)}/{N_WINDOW}）")
    vl = vol_layout(max(amts))

    print(f"[6/7] 抓取 BFI82U（近 {INST_WINDOW} 個交易日三大法人買賣超）…")
    inst = build_inst_snapshot(hist)
    last_inst = inst["rows"][-1]
    print(f"      → {len(inst['rows'])} 個交易日（{inst['rows'][0]['d']} – {last_inst['d']}）；"
          f"外資 {last_inst['f']:+,.1f}、投信 {last_inst['t']:+,.1f}、"
          f"自營商 {last_inst['dl']:+,.1f}、合計 {last_inst['tot']:+,.1f} 億元；"
          f"區間外資累計 {inst['cumF'][-1]:+,.1f} 億元")

    print(f"      → 母體 {len(uni):,d} 檔；漲幅首 {gain[0]['code']} "
          f"{gain[0]['pct']:+.2f}%；跌幅首 {lose[0]['code']} {lose[0]['pct']:+.2f}%；"
          f"2330 收 {tsmc['close']:,.2f}（{tsmc['pct']:+.2f}%）")
    print(f"      → 走勢圖 {win[0]['date']}–{win[-1]['date']}；"
          f"MA5 {win_ma5[-1]:,.2f}、MA20 {win_ma20[-1]:,.2f}；"
          f"區間內交叉 {len(c_win)} 筆／全期 {len(c_all)} 筆；"
          f"價格軸 {ax['lo']:,.0f}–{ax['hi']:,.0f}（{len(ax['ticks'])} 格）；"
          f"量軸上限 {vl['vmax']:,.0f} 億")

    print("[7/9] 抓取總經指標（FRED 6 項 ＋ TWSE 大盤本益比）…")
    try:
        macro = build_macro_snapshot()
        for it in macro["items"]:
            print(f"      → {it['n']}：{it['v']:,.{it['dp']}f} {it['u']}（{it['d']}）")
    except Exception as e:  # noqa: BLE001
        # 總經指標屬補充資訊，來源（FRED／openapi）與證交所主資料不同步。
        # 失敗時保留頁面既有區塊並印出警告，不讓整個每日更新因此中斷；
        # 但也絕不寫入空白或 0 —— 既有數字與其觀測日會原樣留著。
        macro = None
        print(f"      ! 總經指標取得失敗（{type(e).__name__}: {e}）"
              f" → 保留頁面既有區塊，不覆寫")

    print(f"[8/9] 計算台股 vs 美債 10 年期殖利率相關性（近 {CORR_WINDOW} 個交易日）…")
    try:
        corr = build_corr_snapshot(hist)
        print(f"      → {corr['n']} 個交易日（{corr['start']} – {corr['asOf']}）；"
              f"水準 r={corr['rLvl']:+.4f}、日變動 r="
              f"{('—' if corr['rChg'] is None else format(corr['rChg'], '+.4f'))}；"
              f"指數 {corr['ixLast']:,.2f}、10Y {corr['y10Last']:.2f}%")
    except Exception as e:  # noqa: BLE001
        # 相關性圖屬補充資訊，來源（FRED）與證交所主資料不同步。失敗時保留頁面既有
        # 區塊並印出警告，不讓整個每日更新中斷；也絕不寫入空白或 0。
        corr = None
        print(f"      ! 相關性計算失敗（{type(e).__name__}: {e}）"
              f" → 保留頁面既有區塊，不覆寫")

    print("[9/9] 建立市場情緒區塊（VIX 與恐懼貪婪指數並排）…")
    sent_err = None
    try:
        if src is None:
            raise RuntimeError("未提供頁面內容，無法讀取 FG_DATA 快照")
        sent = build_sentiment_snapshot(read_fg_snapshot(src))
        vx, fg, ag = sent["vix"], sent["fg"], sent["agree"]
        print(f"      → VIX {vx['v']:.2f}（{vx['zone']}，{vx['d']}，"
              f"近 {vx['n']} 筆百分位 {vx['pctl']:.0f}%）；"
              f"恐懼貪婪 {fg['v']:.1f}（{fg['label']}，{fg['d']}）；"
              f"{ag['txt']}（相差 {ag['diff']:.0f} 分）")
    except Exception as e:  # noqa: BLE001
        # 市場情緒屬補充資訊，來源（FRED）與證交所主資料不同步。失敗時保留頁面既有
        # 區塊並印出警告，不讓整個每日更新中斷；也絕不寫入空白或 0。
        sent = None
        sent_err = f"{type(e).__name__}: {e}"
        print(f"      ! 市場情緒區塊建立失敗（{sent_err}）"
              f" → 保留頁面既有區塊，不覆寫")

    return {"rows": rows, "date": ad, "mkt": mkt, "hist": hist, "ohlc": ohlc,
            "today_close": ohlc["close"], "prev_close": hist[-2]["close"],
            "prev_ad": hist[-2]["date"], "win": win, "win_ma5": win_ma5,
            "win_ma20": win_ma20, "win_prev": win_prev, "crosses_all": c_all,
            "crosses_in_win": c_win, "label_rows": lrows, "uni_n": len(uni),
            "gain": gain, "lose": lose, "tsmc": tsmc, "ax": ax, "vl": vl,
            "inst": inst, "macro": macro, "corr": corr, "sent": sent,
            "sent_err": sent_err}


def _write_summary(path: str | None, md: str) -> None:
    """寫出 Step Summary。失敗不影響主流程（摘要只是輔助資訊）。"""
    if not path:
        return
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(md)
        print(f"已寫出 Step Summary：{path}")
    except OSError as e:  # noqa: BLE001
        print(f"WARN: 無法寫出 Step Summary（{e}），不影響快照更新。",
              file=sys.stderr)


def build_step_summary(cfg: dict) -> str:
    """產生 GitHub Actions Step Summary 的 Markdown（市場情緒區塊）。

    設計原則：
      · 只呈現「實際抓到的數字」，並各自標示觀測日 —— 兩個指標來源不同步，
        不可假裝同一天。
      · 取不到就明說「本次未取得」，**絕不補 0 或沿用舊值假裝成功**。
      · 不合成單一分數（VIX 與恐懼貪婪衡量不同市場、不同方法）。
    """
    sent = cfg.get("sent")
    lines: list[str] = ["### 市場情緒（VIX 與恐懼貪婪指數）", ""]

    if not sent:
        err = cfg.get("sent_err") or "未取得"
        lines += [f"> ⚠️ 本次未取得市場情緒資料（`{err}`）。",
                  "> 頁面既有區塊已保留，未覆寫。", ""]
        return "\n".join(lines)

    vx, fg, ag = sent["vix"], sent["fg"], sent["agree"]

    def _iso(d: str) -> str:
        """把 20261127 這種緊湊日期正規化成 2026-11-27，與 VIX 的格式一致。

        只做顯示正規化，不改動資料本身；無法辨識就原樣輸出。
        """
        s = str(d).strip()
        if re.fullmatch(r"\d{8}", s):
            return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"
        return s

    lines += [
        "| 指標 | 數值 | 分區 | 觀測日 | 來源 |",
        "| --- | ---: | --- | --- | --- |",
        f"| VIX 恐慌指數 | **{vx['v']:.2f}** | {vx['zone']} | {_iso(vx['d'])} | FRED `VIXCLS` |",
        f"| 恐懼貪婪指數 | **{fg['v']:.1f}** | {fg['label'] or '—'} | {_iso(fg['d'])} | 本頁以台股資料編製 |",
        "",
        f"**綜合判讀：{ag['txt']}**",
        "",
        f"- 換算成「恐懼程度 0–100」：恐懼貪婪 **{ag['fearFg']:.0f}**、"
        f"VIX 百分位 **{ag['fearVix']:.0f}**（相差 {ag['diff']:.0f} 分，20 分以內視為同向）",
        f"- VIX 百分位基準：近 {vx['n']} 筆觀測（{vx['start']} – {vx['end']}）",
        f"- VIX 前期值 {vx['prev']:.2f}（變動 {vx['chg']:+.2f}）；"
        f"近期區間 {vx['lo']:.2f} – {vx['hi']:.2f}",
        "",
        "<sub>VIX 反映美股 S&amp;P 500 隱含波動率；恐懼貪婪指數反映台股。"
        "兩者衡量不同市場、方法不同，故並列呈現而不合成單一分數。"
        "VIX 分區門檻為市場慣用粗略分界，非官方定義。</sub>",
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default="index.html")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force-meta", action="store_true",
                    help="也重新寫入「資料擷取時間」（即使資料本身無變化）")
    ap.add_argument("--allow-not-ready", action="store_true",
                    help="端點尚未釋出當日資料時，視為「本次略過」並以 0 結束"
                         "（不寫檔、輸出 CHANGED=0）；真正的錯誤仍會失敗。"
                         "供排程觸發使用；手動觸發刻意不帶此旗標。")
    ap.add_argument("--summary-out", default=None, metavar="PATH",
                    help="把市場情緒摘要以 Markdown 寫入指定檔案（供 GitHub Actions "
                         "Step Summary 使用）。未指定則不寫。")
    args = ap.parse_args()

    path = args.file
    if not os.path.exists(path):
        print(f"ERROR: 找不到 {path}", file=sys.stderr)
        return 2
    src = open(path, encoding="utf-8").read()
    if "SNAP:SVG" not in src:
        print(f"ERROR: {path} 缺少 SNAP marker，請先執行 inject_markers.py", file=sys.stderr)
        return 2

    try:
        cfg = collect(src)

        # 市場情緒摘要（VIX 與恐懼貪婪指數）→ Step Summary。
        # 寫在 collect() 之後、建置之前：即使後續驗証失敗，摘要仍能說明本次抓到的數字。
        _write_summary(args.summary_out,
                       build_step_summary({"sent": cfg.get("sent"),
                                           "sent_err": cfg.get("sent_err")}))

        # 檔案中「目前」的快照時間：只取 JS_SNAPAT 區塊的值。
        # （先前用「檔案中所有日期取 min」，會抓到快取日期字串，永遠是舊值。）
        m_old = re.search(r"var SNAPSHOT_AT = '([^']*)'", src)
        existing = m_old.group(1) if m_old else None
        now_stamp = datetime.now(TZ_TAIPEI).strftime("%Y/%m/%d %H:%M:%S")

        def build_with(stamp: str):
            cfg["fetched"] = stamp
            regs = build_regions(cfg)
            return regs, apply_regions(src, regs)

        # 兩段式：先以「本次擷取時間」產生一次，判斷資料本身是否變更；
        # 再決定要保留哪個時間戳。因為 meta_stripped() 會把時間戳正規化，
        # 所以 data_changed 與時間戳無關，這樣判斷才正確。
        regions, out = build_with(now_stamp)
        data_changed = meta_stripped(out) != meta_stripped(src)

        # 資料沒變（例如週末／假日重跑，STOCK_DAY_ALL 回傳同一交易日）→ 沿用檔案
        # 中既有的時間戳，避免產生「實質無變化」的 commit。
        # 資料有變 → 一定要用本次擷取時間，否則頁面會以舊時間標示新資料。
        if not data_changed and existing and not args.force_meta:
            regions, out = build_with(existing)
            why = "沿用檔案中既有時間戳（資料未變）"
        elif args.force_meta:
            why = "--force-meta（強制更新時間戳）"
        else:
            why = "本次擷取時間（資料已變更）"
        print(f"      資料擷取時間：{cfg['fetched']}（{why}）")
        verify_output(out, regions)
    except NotReadyError as e:
        # 端點尚未釋出當日資料：這在每小時的排程是「預期內」的情況，
        # 不是故障。帶 --allow-not-ready 時以 0 結束（不寫檔、CHANGED=0），
        # 讓 workflow 保持綠燈，下一個整點再試；
        # 未帶旗標（手動觸發）則維持失敗，以便及早發現異常。
        if not args.allow_not_ready:
            print(f"\nERROR: {type(e).__name__}: {e}", file=sys.stderr)
            print("未寫入任何檔案（原檔保留）。", file=sys.stderr)
            return 1
        print(f"\nNOT-READY: {e}", file=sys.stderr)
        print("端點尚未釋出當日資料 → 本次略過，不寫入任何檔案（原檔保留）；"
              "待下一個整點再試。", file=sys.stderr)
        print("CHANGED=0")
        _write_summary(args.summary_out,
                       "### 市場情緒（VIX 與恐懼貪婪指數）\n\n"
                       f"> ⏭️ 本次略過：端點尚未釋出當日資料（`{type(e).__name__}`）。\n"
                       "> 未寫入任何檔案，頁面既有區塊保留。\n")
        return 0
    except Exception as e:  # noqa: BLE001
        print(f"\nERROR: {type(e).__name__}: {e}", file=sys.stderr)
        print("未寫入任何檔案（原檔保留）。", file=sys.stderr)
        return 1

    data_changed = meta_stripped(out) != meta_stripped(src)
    meta_changed = out != src
    changed = data_changed or meta_changed
    print(f"\n輸出 {len(out):,d} bytes（原 {len(src):,d}）；"
          f"資料{'已變更' if data_changed else '無變更'}、"
          f"時間戳{'已變更' if meta_changed else '相同'}")
    if args.dry_run:
        print("dry-run：不寫入檔案。")
    else:
        if changed:
            atomic_write(path, out)
            print(f"已更新 {path}")
        else:
            print(f"{path} 內容無變化，未寫入。")
    # CHANGED=1 代表「有實際資料變更」，workflow 只在 CHANGED=1 時建立 commit。
    print(f"CHANGED={'1' if data_changed else '0'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
