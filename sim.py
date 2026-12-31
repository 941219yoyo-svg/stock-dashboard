# -*- coding: utf-8 -*-
"""
每日 2 萬模擬 vs 0050
規則：
- 每個推薦日都假設有一筆新的 2 萬元
- 當天推薦的股票，在下一個交易日開盤用零股買進
- 出場照推薦的規則：收盤跌破停損價 / 漲到停利價 / 從最高點回落超過移動停利 % / 持有滿最多天數，當天收盤賣出
- 如果某檔股票之前已經買進、還在持有中（重複推薦），以第一次出現為準，這次不再買
- 2 萬元平分給「當天實際買進」的股票（重複的不算）
- 同一筆 2 萬（實際投入金額）在同一天開盤買 0050、同一天收盤賣出，當對照組
- 歷史部分讀「歷史推薦.csv」（backtest.py 產生），之後讀每天的「明日推薦_YYYYMMDD.xlsx」
- 結果存成 模擬結果.xlsx
"""
import sys, os, glob, re, pickle, shutil
from datetime import datetime, date, timedelta
import numpy as np
import pandas as pd
import warnings
warnings.filterwarnings('ignore')
if sys.platform.startswith('win'):
    try: sys.stdout.reconfigure(encoding='utf-8')
    except: pass

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "price_cache.pkl")

# ================= 設定區 =================
DAILY_BUDGET = 20000      # 每個推薦日假設可用的資金
DEFAULT_HOLD = 10         # 推薦檔沒寫時，預設最多持有幾個交易日
BUY_FEE      = 0.001425   # 買進手續費
SELL_COST    = 0.001425 + 0.003   # 賣出手續費 + 證交稅
MIN_FEE      = 1          # 零股最低手續費
BENCH        = "0050.TW"
START_FROM   = date(2026, 11, 18)   # 只模擬並顯示這天以後的推薦（改成 None 會顯示 2020 年起的全部歷史）
# ==========================================


def _num(v):
    try:
        v = float(v)
        return v if np.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def _params(row, close=None):
    """從推薦資料取出出場規則：停損 / 停利 / 移動停利（小數）與最多持有天數"""
    hold = _num(row.get("持有天數"))
    if hold is None:
        mm = re.search(r"(\d+)", str(row.get("預計賣出", "")))
        hold = int(mm.group(1)) if mm else DEFAULT_HOLD
    sl = _num(row.get("停損%"))
    sl = sl / 100 if sl else None
    if sl is None and close:                       # 舊版推薦檔：用「建議停損價」換算
        sp = _num(row.get("建議停損價(約)"))
        sl = (1 - sp / close) if sp else None
    tp = _num(row.get("停利%"))
    tr = _num(row.get("移動停利%"))
    return {"sl": sl, "tp": tp / 100 if tp else None, "tr": tr / 100 if tr else None, "hold": int(hold)}


def load_picks():
    """回傳 {推薦日: [dict(ticker, code, name, src, 出場規則)...]}，實際推薦會覆蓋同一天的歷史推薦"""
    picks = {}
    h = os.path.join(HERE, "歷史推薦.csv")
    if os.path.exists(h):
        df = pd.read_csv(h, dtype={"代號": str}, encoding="utf-8-sig")
        df["推薦日"] = pd.to_datetime(df["推薦日"]).dt.date
        df["名稱"] = df["名稱"].fillna("").astype(str)
        for d, g in df.sort_values(["推薦日", "排名"]).groupby("推薦日"):
            picks[d] = [dict(tk=r["ticker"], code=r["代號"], name=r["名稱"], src="歷史回推", **_params(r))
                        for _, r in g.iterrows()]
    log = os.path.join(HERE, "推薦紀錄.csv")      # 每天的實際推薦（舊的 Excel 會被刪掉，內容存在這裡）
    if os.path.exists(log):
        df = pd.read_csv(log, dtype={"代號": str}, encoding="utf-8-sig")
        df["推薦日"] = pd.to_datetime(df["推薦日"]).dt.date
        df["名稱"] = df["名稱"].fillna("").astype(str)
        for d, g in df.sort_values(["推薦日", "排名"]).groupby("推薦日"):
            picks[d] = [dict(tk=str(r["代號"]) + (".TWO" if str(r.get("市場", "")) == "上櫃" else ".TW"),
                             code=str(r["代號"]), name=r["名稱"], src="實際推薦", **_params(r, _num(r.get("收盤價"))))
                        for _, r in g.iterrows()]
    for f in sorted(glob.glob(os.path.join(HERE, "明日推薦_*.xlsx"))):
        m = re.search(r"明日推薦_(\d{8})\.xlsx$", os.path.basename(f))
        if not m:
            continue
        d = datetime.strptime(m.group(1), "%Y%m%d").date()
        try:
            df = pd.read_excel(f, sheet_name="明日推薦", dtype={"代號": str})
        except Exception as e:
            print(f"⚠️ 讀不到 {os.path.basename(f)}：{e}")
            continue
        if df.empty or "排名" not in df.columns:
            continue
        lst = []
        for _, r in df.sort_values("排名").iterrows():
            code = str(r["代號"]).strip()
            tk = code + (".TWO" if str(r.get("市場", "")) == "上櫃" else ".TW")
            nm = r.get("名稱", "")
            lst.append(dict(tk=tk, code=code, name="" if pd.isna(nm) else str(nm), src="實際推薦",
                            **_params(r, _num(r.get("收盤價")))))
        if lst:
            picks[d] = lst
    return picks


def load_prices(tickers, start):
    O = C = None
    if os.path.exists(CACHE):
        try:
            with open(CACHE, "rb") as f:
                data = pickle.load(f)["data"]
            O, C = data["Open"], data["Close"]
            cnt = C.notna().sum(axis=1)
            good = cnt >= cnt.rolling(20, min_periods=1).max() * 0.5
            O, C = O[good], C[good]
        except Exception:
            pass
    need = [t for t in tickers if C is None or t not in C.columns]
    stale = C is None or C.index[-1].date() < date.today() - timedelta(days=4)
    if need or stale:
        import yfinance as yf
        dl = tickers if (stale or C is None) else need
        print(f"⬇️  從網路下載 {len(dl)} 檔股價...")
        d = yf.download(dl, start=start, end=date.today() + timedelta(days=1),
                        auto_adjust=True, progress=False, threads=True)
        o2, c2 = d["Open"], d["Close"]
        if isinstance(c2, pd.Series):
            o2, c2 = o2.to_frame(dl[0]), c2.to_frame(dl[0])
        for x in (o2, c2):
            x.index = pd.to_datetime(x.index)
            if x.index.tz is not None:
                x.index = x.index.tz_localize(None)
        if C is None:
            O, C = o2, c2
        else:
            O = o2.combine_first(O) if stale else O.join(o2, how="outer")
            C = c2.combine_first(C) if stale else C.join(c2, how="outer")
    cols = [t for t in tickers if t in C.columns]
    return O[cols].sort_index(), C[cols].sort_index()


def buy_cost(px, sh):
    return px * sh + (max(MIN_FEE, round(px * sh * BUY_FEE)) if sh else 0)


def exit_path(r, op, c_win):
    """照停損 / 停利 / 移動停利 / 最多天數，逐日用收盤價判斷出場。回傳 (出場日, 出場價, 原因, 是否已結束)"""
    peak = 1.0
    for i, (x, px) in enumerate(c_win.items(), 1):
        ret = px / op - 1
        peak = max(peak, 1 + ret)
        if r["sl"] is not None and ret <= -r["sl"]:
            return x, px, "停損", True
        if r["tp"] is not None and ret >= r["tp"]:
            return x, px, "停利", True
        if r["tr"] is not None and (1 + ret) / peak - 1 <= -r["tr"]:
            return x, px, "移動停利", True
        if i >= r["hold"]:
            return x, px, "到期賣出", True
    x = c_win.index[-1]
    return x, float(c_win.iloc[-1]), "持有中", False


def run(picks, O, C):
    cal = C.index                       # 交易日：大部分股票都有資料的日子（Yahoo 偶爾會漏掉個別股票某一天）
    holding = {}          # ticker -> 出場日（還沒出場的用預計最晚出場日）
    pos_rows, day_rows = [], []
    for d in sorted(picks):
        later = cal[cal > pd.Timestamp(d)]
        lst = picks[d]
        src = lst[0]["src"]
        names = "、".join(f"{p['code']}{p['name']}" for p in lst)
        if len(later) == 0:
            day_rows.append({"推薦日": d, "來源": src, "推薦股票": names, "實際買進": "", "狀態": "等待進場"})
            continue
        entry = later[0]
        buy, skipped = [], []
        for p in lst:
            tk = p["tk"]
            if tk in holding and holding[tk] >= entry:
                skipped.append(f"{p['code']}{p['name']}")
                continue
            if tk not in O.columns or not np.isfinite(O[tk].get(entry, np.nan)):
                skipped.append(f"{p['code']}{p['name']}(無報價)")
                continue
            buy.append(p)
        if not buy:
            day_rows.append({"推薦日": d, "來源": src, "推薦股票": names, "實際買進": "",
                             "重複/略過": "、".join(skipped), "狀態": "全部重複，未買進"})
            continue
        per = DAILY_BUDGET / len(buy)
        inv = pnl = bpnl = 0.0
        bought, exits, all_done = [], [], True
        for p in buy:
            tk = p["tk"]
            op = float(O[tk][entry])
            sh = int(per // (op * (1 + BUY_FEE)))
            while sh > 0 and buy_cost(op, sh) > per:
                sh -= 1
            if sh == 0:
                skipped.append(f"{p['code']}{p['name']}(買不起1股)")
                continue
            win_days = later[:p["hold"]]
            c_win = C[tk].reindex(win_days).ffill().dropna()
            if c_win.empty:
                skipped.append(f"{p['code']}{p['name']}(無報價)")
                continue
            # 資料檢查：持有期間單日跳動超過 25%，多半是減資、分割或資料錯誤，排除不算
            full = C[tk].dropna()
            seg = full[(full.index >= entry - pd.Timedelta(days=10)) & (full.index <= c_win.index[-1])]
            jumps = (seg / seg.shift(1) - 1).loc[seg.index >= entry].abs()
            prev = full[full.index < entry]
            gap = abs(op / prev.iloc[-1] - 1) if len(prev) else 0
            if (jumps > 0.25).any() or gap > 0.25:
                skipped.append(f"{p['code']}{p['name']}(資料異常)")
                continue
            x_day, x_px, why, done = exit_path(p, op, c_win)
            all_done &= done
            cost = buy_cost(op, sh)
            pl = x_px * sh * (1 - SELL_COST) - cost
            inv += cost; pnl += pl
            holding[tk] = x_day if done else (later[p["hold"] - 1] if len(later) >= p["hold"] else pd.Timestamp("2100-01-01"))
            # 對照組：同樣金額、同一天開盤買 0050、同一天收盤賣
            b_ret = None
            if BENCH in C.columns:
                bo = O[BENCH].get(entry, np.nan)
                if not np.isfinite(bo):                      # 0050 當天缺資料：用前一天收盤價代替
                    prevb = C[BENCH].loc[:entry - pd.Timedelta(days=1)].dropna()
                    bo = float(prevb.iloc[-1]) if len(prevb) else np.nan
                bc = C[BENCH].loc[:x_day].dropna()
                if np.isfinite(bo) and len(bc):
                    b_ret = (float(bc.iloc[-1]) * (1 - SELL_COST)) / (float(bo) * (1 + BUY_FEE)) - 1
                    bpnl += cost * b_ret
            bought.append(f"{p['code']}{p['name']}")
            exits.append(x_day)
            pos_rows.append({
                "推薦日": d, "來源": src, "代號": p["code"], "名稱": p["name"], "股數": sh,
                "進場日": entry.date(), "進場價": round(op, 2),
                "停損價": round(op * (1 - p["sl"]), 2) if p["sl"] else "不設",
                "停利價": round(op * (1 + p["tp"]), 2) if p["tp"] else "不設",
                "移動停利%": round(p["tr"] * 100, 1) if p["tr"] else "不設",
                "最多持有天數": p["hold"],
                "出場/最新日": x_day.date(), "出場/最新價": round(x_px, 2),
                "實際持有天數": int((c_win.index <= x_day).sum()),
                "出場原因": why,
                "投入(元)": round(cost), "損益(元)": round(pl),
                "報酬率%": round(pl / cost * 100, 2),
                "同期0050報酬%": round(b_ret * 100, 2) if b_ret is not None else None,
            })
        if inv == 0:
            day_rows.append({"推薦日": d, "來源": src, "推薦股票": names, "實際買進": "",
                             "重複/略過": "、".join(skipped), "狀態": "未買進"})
            continue
        day_rows.append({
            "推薦日": d, "來源": src, "推薦股票": names, "實際買進": "、".join(bought),
            "重複/略過": "、".join(skipped), "進場日": entry.date(), "出場/最新日": max(exits).date(),
            "投入(元)": round(inv), "策略損益(元)": round(pnl), "策略報酬%": round(pnl / inv * 100, 2),
            "0050損益(元)": round(bpnl), "0050報酬%": round(bpnl / inv * 100, 2),
            "差距%": round((pnl - bpnl) / inv * 100, 2),
            "狀態": "已結算" if all_done else "持有中",
        })
    return pd.DataFrame(day_rows), pd.DataFrame(pos_rows)


def summarize(days, label):
    v = days.dropna(subset=["策略報酬%"]) if "策略報酬%" in days else days.iloc[0:0]
    if v.empty:
        return {"期間": label, "交易天數": 0}
    inv, pnl = v["投入(元)"].sum(), v["策略損益(元)"].sum()
    b = v.dropna(subset=["0050報酬%"])
    bpnl = b["0050損益(元)"].sum()
    return {
        "期間": label, "起": v["推薦日"].min(), "迄": v["推薦日"].max(), "交易天數": len(v),
        "累計投入(元)": int(inv), "策略總損益(元)": int(pnl), "策略報酬%": round(pnl / inv * 100, 2),
        "0050總損益(元)": int(bpnl), "0050報酬%": round(bpnl / b["投入(元)"].sum() * 100, 2) if len(b) else None,
        "差距%": round(pnl / inv * 100 - bpnl / b["投入(元)"].sum() * 100, 2) if len(b) else None,
        "策略賺錢天數%": round((v["策略損益(元)"] > 0).mean() * 100, 1),
        "贏過0050天數%": round((v["差距%"] > 0).mean() * 100, 1) if len(b) else None,
        "單日最好%": v["策略報酬%"].max(), "單日最差%": v["策略報酬%"].min(),
        "獲利因子": round(v.loc[v["策略損益(元)"] > 0, "策略損益(元)"].sum()
                        / max(-v.loc[v["策略損益(元)"] < 0, "策略損益(元)"].sum(), 1), 2),
        "累計損益最大回落(元)": int((v.sort_values("推薦日")["策略損益(元)"].cumsum()
                                 - v.sort_values("推薦日")["策略損益(元)"].cumsum().cummax().clip(lower=0)).min()),
    }


def exit_stats(pos):
    if pos.empty:
        return pd.DataFrame()
    g = pos.groupby("出場原因").agg(筆數=("報酬率%", "size"), 平均報酬=("報酬率%", "mean"),
                                  總損益=("損益(元)", "sum"), 平均持有天數=("實際持有天數", "mean")).reset_index()
    g["占比%"] = (g["筆數"] / g["筆數"].sum() * 100).round(1)
    g = g.rename(columns={"平均報酬": "平均報酬%", "總損益": "總損益(元)"}).round(2)
    return g[["出場原因", "筆數", "占比%", "平均報酬%", "總損益(元)", "平均持有天數"]]


def onedrive_dir():
    """手機同步用：OneDrive\\飆股推薦（沒有 OneDrive 就回傳 None）"""
    od = os.environ.get("OneDrive") or os.environ.get("OneDriveConsumer")
    if not od or not os.path.isdir(od):
        return None
    d = os.path.join(od, "飆股推薦")
    os.makedirs(d, exist_ok=True)
    return d


def save_excel(path, sheets):
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    red, green = Font(color="C00000"), Font(color="008000")   # 台股習慣：漲紅跌綠
    head = PatternFill("solid", fgColor="DDEBF7")
    with pd.ExcelWriter(path, engine="openpyxl") as w:
        for name, df in sheets:
            df.to_excel(w, sheet_name=name, index=False)
            ws = w.sheets[name]
            ws.freeze_panes = "B2"
            for c in ws[1]:
                c.font = Font(bold=True); c.fill = head
                c.alignment = Alignment(horizontal="center", wrap_text=True)
            for i, col in enumerate(df.columns, 1):
                width = max([len(str(col))] + [len(str(v)) for v in df[col].head(300)]) * 1.5 + 2
                ws.column_dimensions[get_column_letter(i)].width = min(max(width, 8), 45)
                if any(k in str(col) for k in ["%", "損益"]):
                    for (cell,) in ws.iter_rows(min_row=2, min_col=i, max_col=i):
                        v = cell.value
                        if isinstance(v, (int, float)):
                            cell.font = red if v > 0 else green if v < 0 else Font()
                            if "%" in str(col):
                                cell.number_format = '0.00'
                            else:
                                cell.number_format = '#,##0'
                elif "投入" in str(col):
                    for (cell,) in ws.iter_rows(min_row=2, min_col=i, max_col=i):
                        cell.number_format = '#,##0'


def main():
    print("=" * 64)
    print(f"📈 每日 {DAILY_BUDGET:,} 元模擬：照推薦買 3 檔 vs 同樣金額買 0050")
    print("=" * 64)
    picks = load_picks()
    if START_FROM:
        picks = {d: v for d, v in picks.items() if d >= START_FROM}
    if not picks:
        print("❌ 找不到 歷史推薦.csv 或 明日推薦_*.xlsx，請先跑 backtest.py。")
        return
    tickers = sorted({p["tk"] for v in picks.values() for p in v} | {BENCH})
    start = min(picks) - timedelta(days=10)
    O, C = load_prices(tickers, start)
    days, pos = run(picks, O, C)

    last = pd.Timestamp(date.today())
    if START_FROM:
        periods = [(f"{START_FROM.month}/{START_FROM.day} 起", days)]
    else:
        periods = [("全部", days)]
        for lab, n in [("最近 1 年", 365), ("最近 3 個月", 91), ("最近 1 個月", 30)]:
            periods.append((lab, days[pd.to_datetime(days["推薦日"]) >= last - pd.Timedelta(days=n)]))
        real = days[days["來源"] == "實際推薦"]
        if not real.empty:
            periods.append(("實際推薦開始後", real))
    summ = pd.DataFrame([summarize(d, lab) for lab, d in periods])

    # 每月統計
    v = days.dropna(subset=["策略報酬%"]).copy()
    month = pd.DataFrame()
    if not v.empty:
        v["月份"] = pd.to_datetime(v["推薦日"]).dt.strftime("%Y-%m")
        month = v.groupby("月份").agg(交易天數=("推薦日", "size"), 投入=("投入(元)", "sum"),
                                     策略損益=("策略損益(元)", "sum"), 損益0050=("0050損益(元)", "sum")).reset_index()
        month["策略報酬%"] = (month["策略損益"] / month["投入"] * 100).round(2)
        month["0050報酬%"] = (month["損益0050"] / month["投入"] * 100).round(2)
        month["差距%"] = month["策略報酬%"] - month["0050報酬%"]
        month = month.rename(columns={"投入": "投入(元)", "策略損益": "策略損益(元)", "損益0050": "0050損益(元)"})
        month = month.sort_values("月份", ascending=False)

    # 個股統計（不同股票分開算）
    stock = pd.DataFrame()
    if not pos.empty:
        stock = pos.groupby(["代號", "名稱"]).agg(買進次數=("股數", "size"), 投入=("投入(元)", "sum"),
                                                 損益=("損益(元)", "sum")).reset_index()
        stock["報酬率%"] = (stock["損益"] / stock["投入"] * 100).round(2)
        stock = stock.rename(columns={"投入": "投入(元)", "損益": "損益(元)"}).sort_values("損益(元)", ascending=False)

    # 終端機摘要
    print()
    show = ["期間", "交易天數", "累計投入(元)", "策略總損益(元)", "策略報酬%", "0050總損益(元)", "0050報酬%", "差距%"]
    for _, r in summ.iterrows():
        if r.get("交易天數", 0):
            print(f"【{r['期間']}】{int(r['交易天數'])} 天｜策略 {r['策略報酬%']:+.2f}%（{int(r['策略總損益(元)']):+,} 元）"
                  f"｜0050 {r['0050報酬%']:+.2f}%（{int(r['0050總損益(元)']):+,} 元）｜差距 {r['差距%']:+.2f}%")
    recent = days.tail(5)
    print("-" * 64)
    print("推薦日明細（最近 5 天）：")
    for _, r in recent.iterrows():
        s = f"{r['策略報酬%']:+.2f}% vs 0050 {r['0050報酬%']:+.2f}%" if pd.notna(r.get("策略報酬%")) else ""
        print(f"   {r['推薦日']}  買進：{r.get('實際買進') or '-'}  {s}  [{r['狀態']}]")

    days_out = days.sort_values("推薦日", ascending=False)
    pos_out = pos.sort_values(["推薦日"], ascending=False) if not pos.empty else pos
    out = os.path.join(HERE, "模擬結果.xlsx")
    try:
        save_excel(out, [("總結", summ), ("出場原因統計", exit_stats(pos)), ("每日比較", days_out),
                         ("每月統計", month), ("個股統計", stock), ("個股明細", pos_out)])
        print()
        print("📁 已存成 Excel：模擬結果.xlsx（總結、出場原因統計、每日比較、每月統計、個股統計、個股明細）")
        try:
            od = onedrive_dir()
            if od:
                shutil.copy2(out, os.path.join(od, "模擬結果.xlsx"))
                print("📱 已同步到 OneDrive\\飆股推薦")
        except Exception as e:
            print(f"⚠️ 同步 OneDrive 失敗：{e}")
        if sys.platform.startswith("win"):
            try: os.startfile(out)
            except Exception: pass
    except PermissionError:
        print("⚠️ 存檔失敗：請先關掉開著的「模擬結果.xlsx」，再跑一次。")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        print("❌ 程式發生錯誤：")
        traceback.print_exc()
    input("\n👉 按 Enter 關閉視窗...")
