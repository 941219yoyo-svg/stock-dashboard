# -*- coding: utf-8 -*-
"""
個股研究（數據版）：對「持股」與「今天推薦的股票」做基本面體檢
1. 近幾年財務：營收成長、淨利、自由現金流、利潤率、負債、ROE → 體質變強還是走弱
2. 估值：本益比、股價淨值比與同業比較，加上簡化版 DCF（折現現金流）
3. 護城河（數據代理）：毛利率、ROE 的水準與穩定度，跟同業比
4. 多空論點：每一點都附數字
5. 短期（1 年內）與長期（5 年以上）傾向 + 催化劑與風險（新聞）
存成 個股研究.xlsx，並同步到 OneDrive。
⚠️ 這是用公開財報數字依規則整理，不是投資建議。
"""
import sys, os, re, glob, time, shutil
from datetime import datetime, timedelta, timezone
import numpy as np
import pandas as pd
import warnings
warnings.filterwarnings('ignore')
if sys.platform.startswith('win'):
    try: sys.stdout.reconfigure(encoding='utf-8')
    except: pass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import news as N
import yfinance as yf

TZ = timezone(timedelta(hours=8))

# 同業對照（沒有列的會用新聞題材找同族群）
PEERS = {
    "2376": ["2357", "2377", "2382", "3231", "2356", "6669", "2317"],   # 技嘉：品牌板卡 + 伺服器組裝
    "2357": ["2376", "2377", "2353", "2382"],
    "2382": ["3231", "2356", "6669", "2317", "2376"],
    "2330": ["2303", "5347", "6770"],
}
DISCOUNT = 0.10      # DCF 折現率
TERMINAL_G = 0.02    # 永續成長率
GROWTH_CAP = 0.15    # DCF 前 5 年成長率上限（避免把短期爆發當長期）


def row(df, *names):
    if df is None or df.empty:
        return None
    for n in names:
        if n in df.index:
            s = pd.to_numeric(df.loc[n], errors="coerce")
            s.index = pd.to_datetime(s.index)
            return s.sort_index()
    return None


def ticker_of(code, market=""):
    return code + (".TWO" if market == "上櫃" else ".TW")


def fetch(code, market=""):
    tk = ticker_of(code, market)
    t = yf.Ticker(tk)
    out = {"tk": tk}
    for attr in ("income_stmt", "cashflow", "balance_sheet"):
        try:
            out[attr] = getattr(t, attr)
        except Exception:
            out[attr] = pd.DataFrame()
    try:
        out["info"] = t.info or {}
    except Exception:
        out["info"] = {}
    if out["income_stmt"] is None or out["income_stmt"].empty:     # 上市抓不到就試上櫃
        if not market:
            return fetch(code, "上櫃")
    return out


def financial_table(d):
    inc, cf, bs = d["income_stmt"], d["cashflow"], d["balance_sheet"]
    rev = row(inc, "Total Revenue", "Operating Revenue")
    if rev is None:
        return pd.DataFrame()
    gp = row(inc, "Gross Profit")
    op = row(inc, "Operating Income", "Total Operating Income As Reported")
    ni = row(inc, "Net Income Common Stockholders", "Net Income")
    ocf = row(cf, "Operating Cash Flow")
    capex = row(cf, "Capital Expenditure")
    fcf = row(cf, "Free Cash Flow")
    if fcf is None and ocf is not None and capex is not None:
        fcf = ocf + capex
    liab = row(bs, "Total Liabilities Net Minority Interest", "Total Liab")
    assets = row(bs, "Total Assets")
    eq = row(bs, "Stockholders Equity", "Common Stock Equity")
    t = pd.DataFrame({"營收(億)": rev / 1e8})
    t["營收成長%"] = rev.pct_change() * 100
    if gp is not None: t["毛利率%"] = gp / rev * 100
    if op is not None: t["營業利益率%"] = op / rev * 100
    if ni is not None:
        t["淨利(億)"] = ni / 1e8
        t["淨利率%"] = ni / rev * 100
    if fcf is not None: t["自由現金流(億)"] = fcf.reindex(t.index) / 1e8
    if liab is not None and assets is not None: t["負債比%"] = (liab / assets * 100).reindex(t.index)
    if ni is not None and eq is not None:
        e = eq.reindex(t.index)
        t["ROE%"] = ni / ((e + e.shift(1)) / 2).fillna(e) * 100
    t.index = [str(i.year) for i in t.index]
    return t.dropna(how="all").round(2)


def health(t):
    """體質變強還是走弱：比較最近一年和前兩年"""
    pts = []
    def trend(col, good_up=True, label=None):
        if col not in t or t[col].dropna().shape[0] < 2:
            return 0
        s = t[col].dropna()
        last, base = s.iloc[-1], s.iloc[:-1].tail(2).mean()
        diff = last - base
        if abs(diff) < (abs(base) * 0.05 + 0.5):
            return 0
        up = diff > 0
        pts.append(f"{(label or col).replace("%", "")}從 {base:.1f} 變成 {last:.1f}")
        return 1 if up == good_up else -1
    score = trend("營收成長%", True, "營收成長率") + trend("毛利率%", True) + trend("淨利率%", True) \
        + trend("ROE%", True) + trend("負債比%", False)
    verdict = "正在變強" if score >= 2 else "開始走弱" if score <= -2 else "大致持平"
    return verdict, "；".join(pts)


def dcf(t, shares):
    if "自由現金流(億)" not in t or not shares:
        return None, "缺少現金流或股數資料"
    f = t["自由現金流(億)"].dropna().tail(3)
    if len(f) == 0 or f.mean() <= 0:
        return None, "近年自由現金流平均為負，DCF 不適用（擴產期常見）"
    base = f.mean() * 1e8
    rev = t["營收(億)"].dropna()
    cagr = (rev.iloc[-1] / rev.iloc[0]) ** (1 / max(len(rev) - 1, 1)) - 1 if len(rev) >= 2 and rev.iloc[0] > 0 else 0.05
    g = float(np.clip(cagr, 0, GROWTH_CAP))
    pv, cf = 0, base
    for y in range(1, 6):
        cf *= 1 + g
        pv += cf / (1 + DISCOUNT) ** y
    tv = cf * (1 + TERMINAL_G) / (DISCOUNT - TERMINAL_G) / (1 + DISCOUNT) ** 5
    return (pv + tv) / shares, f"自由現金流基期 {base / 1e8:.0f} 億，前 5 年每年成長 {g:.0%}，折現率 {DISCOUNT:.0%}，永續成長 {TERMINAL_G:.0%}"


def peer_codes(code):
    if code in PEERS:
        return PEERS[code]
    for kws, lst in N.THEMES.items():
        codes = [c for c, _ in lst]
        if code in codes:
            return [c for c in codes if c != code][:6]
    return []


def analyze(code, name, market, price_hint=None):
    d = fetch(code, market)
    info = d["info"]
    t = financial_table(d)
    px = info.get("currentPrice") or info.get("regularMarketPrice") or info.get("previousClose") or price_hint
    shares = info.get("sharesOutstanding")
    pe = info.get("trailingPE")
    if not pe and px and "淨利(億)" in t and shares:
        eps = t["淨利(億)"].dropna().iloc[-1] * 1e8 / shares
        pe = px / eps if eps > 0 else None
    pb = info.get("priceToBook")
    fpe = info.get("forwardPE")
    # 同業
    peer_rows = []
    for pc in peer_codes(code):
        try:
            pi = yf.Ticker(ticker_of(pc)).info or {}
            peer_rows.append({"代號": pc, "名稱": pi.get("shortName", ""), "本益比": pi.get("trailingPE"),
                              "股價淨值比": pi.get("priceToBook"), "毛利率%": (pi.get("grossMargins") or np.nan) * 100,
                              "ROE%": (pi.get("returnOnEquity") or np.nan) * 100})
        except Exception:
            pass
        time.sleep(0.3)
    peers = pd.DataFrame(peer_rows)
    peer_pe = float(peers["本益比"].dropna().median()) if not peers.empty and peers["本益比"].notna().any() else None
    peer_gm = float(peers["毛利率%"].dropna().median()) if not peers.empty and peers["毛利率%"].notna().any() else None
    peer_roe = float(peers["ROE%"].dropna().median()) if not peers.empty and peers["ROE%"].notna().any() else None
    value, dcf_note = dcf(t, shares)
    verdict, why = health(t) if not t.empty else ("資料不足", "")

    # ---- 多空論點（每一點都有數字）----
    bull, bear = [], []
    g = t["營收成長%"].dropna() if "營收成長%" in t else pd.Series(dtype=float)
    if len(g):
        (bull if g.iloc[-1] > 10 else bear if g.iloc[-1] < 0 else []).append(f"最近一年營收成長 {g.iloc[-1]:.1f}%")
    if "ROE%" in t and t["ROE%"].notna().any():
        r = t["ROE%"].dropna().iloc[-1]
        (bull if r >= 15 else bear if r < 8 else []).append(f"ROE {r:.1f}%" + ("（高於 15%）" if r >= 15 else "（偏低）" if r < 8 else ""))
    if "毛利率%" in t and t["毛利率%"].notna().any():
        gm = t["毛利率%"].dropna().iloc[-1]
        if peer_gm and gm < peer_gm * 0.8:
            bear.append(f"毛利率 {gm:.1f}%，低於同業中位數 {peer_gm:.1f}%")
        elif peer_gm and gm > peer_gm * 1.2:
            bull.append(f"毛利率 {gm:.1f}%，高於同業中位數 {peer_gm:.1f}%")
        elif gm < 15:
            bear.append(f"毛利率只有 {gm:.1f}%，獲利空間薄")
    if "自由現金流(億)" in t and t["自由現金流(億)"].notna().sum() >= 2:
        f = t["自由現金流(億)"].dropna().tail(2)
        if (f < 0).all():
            bear.append(f"自由現金流連續兩年為負（{f.iloc[-1]:.1f} 億）")
        elif (f > 0).all():
            bull.append(f"自由現金流連續兩年為正（{f.iloc[-1]:.1f} 億）")
    if "負債比%" in t and t["負債比%"].notna().sum() >= 2:
        dbt = t["負債比%"].dropna()
        if dbt.iloc[-1] > 65:
            bear.append(f"負債比 {dbt.iloc[-1]:.0f}% 偏高")
        elif dbt.iloc[-1] - dbt.iloc[-2] > 8:
            bear.append(f"負債比一年內從 {dbt.iloc[-2]:.0f}% 升到 {dbt.iloc[-1]:.0f}%")
    if pe and peer_pe:
        if pe < peer_pe * 0.8:
            bull.append(f"本益比 {pe:.1f} 倍，低於同業中位數 {peer_pe:.1f} 倍")
        elif pe > peer_pe * 1.25:
            bear.append(f"本益比 {pe:.1f} 倍，高於同業中位數 {peer_pe:.1f} 倍")
    if value and px:
        gap = value / px - 1
        if gap > 0.25:
            bull.append(f"DCF 估計每股約 {value:.0f} 元，比現價高 {gap:.0%}")
        elif gap < -0.25:
            bear.append(f"DCF 估計每股約 {value:.0f} 元，比現價低 {-gap:.0%}")

    # 新聞：催化劑與風險
    items = []
    try:
        for it in N.fetch(name, "zh")[:30]:
            if it["時間"] and it["時間"] < datetime.now(TZ) - timedelta(days=3):
                continue
            if name in it["標題"]:
                s = N.sentiment(it["標題"])
                if s:
                    items.append((s, it["標題"]))
    except Exception:
        pass
    cats = [N._short(x[1], 40) for x in sorted(items, key=lambda x: -x[0]) if x[0] > 0][:3]
    risks = [N._short(x[1], 40) for x in sorted(items, key=lambda x: x[0]) if x[0] < 0][:3]

    # 價格趨勢（短期用）
    try:
        h = yf.Ticker(d["tk"]).history(period="1y")["Close"]
        ma200 = h.tail(200).mean()
        ret6m = h.iloc[-1] / h.iloc[-126] - 1 if len(h) > 126 else np.nan
        px = px or float(h.iloc[-1])
        if h.iloc[-1] < ma200:
            bear.append(f"股價在 200 日均線（{ma200:.0f}）之下，長期趨勢偏弱")
        else:
            bull.append(f"股價在 200 日均線（{ma200:.0f}）之上")
    except Exception:
        ret6m = np.nan

    # ---- 護城河（數據代理）1–10 分 ----
    moat = 5.0
    if "毛利率%" in t and t["毛利率%"].notna().sum() >= 2:
        gms = t["毛利率%"].dropna()
        moat += np.clip((gms.mean() - (peer_gm or 15)) / 5, -2, 2)        # 毛利率比同業高 → 有定價能力
        moat += 1 if gms.std() < 2 else -1 if gms.std() > 5 else 0          # 毛利率穩定 → 不容易被殺價
    if "ROE%" in t and t["ROE%"].notna().any():
        roes = t["ROE%"].dropna()
        moat += np.clip((roes.mean() - 12) / 6, -2, 2)
    moat = int(round(np.clip(moat, 1, 10)))

    # ---- 短期 / 長期傾向 ----
    s_short = (1 if pe and peer_pe and pe < peer_pe else -1 if pe and peer_pe and pe > peer_pe * 1.25 else 0) \
        + (1 if ret6m == ret6m and ret6m > 0 else -1 if ret6m == ret6m and ret6m < -0.15 else 0) \
        + (1 if len(cats) > len(risks) else -1 if len(risks) > len(cats) else 0) \
        + (1 if any("200 日均線" in b for b in bull) else -1) \
        + (1 if value and px and value / px > 1.25 else -1 if value and px and value / px < 0.75 else 0) \
        + (1 if pe and pe < 15 and not peer_pe else -1 if pe and pe > 25 and not peer_pe else 0)
    s_long = (1 if verdict == "正在變強" else -1 if verdict == "開始走弱" else 0) \
        + (1 if moat >= 7 else -1 if moat <= 3 else 0) \
        + (1 if any("自由現金流連續兩年為正" in b for b in bull) else -1 if any("自由現金流連續" in b for b in bear) else 0) \
        + (1 if any("ROE" in b for b in bull) else -1 if any("ROE" in b for b in bear) else 0)
    def word(s):
        return "偏正面" if s >= 2 else "偏負面" if s <= -2 else "中性"
    total = s_short + s_long
    concl = "數據面支持買入／加碼" if total >= 4 else "數據面支持避免／減碼" if total <= -3 else "數據面支持持有觀望"

    summary = {
        "代號": code, "名稱": name, "現價": round(px, 2) if px else "",
        "財務體質": verdict, "體質變化": why,
        "本益比": round(pe, 1) if pe else "", "同業本益比中位數": round(peer_pe, 1) if peer_pe else "",
        "預估本益比": round(fpe, 1) if fpe else "", "股價淨值比": round(pb, 2) if pb else "",
        "DCF每股價值(粗估)": round(value, 1) if value else "", "DCF說明": dcf_note,
        "護城河分數(1-10,數據代理)": moat,
        "短期(1年內)傾向": word(s_short), "長期(5年以上)傾向": word(s_long),
        "結論": concl, "催化劑(新聞)": "；".join(cats) or "近 3 天無明顯利多新聞",
        "風險(新聞)": "；".join(risks) or "近 3 天無明顯利空新聞",
    }
    text = (f"{name}（{code}）：{concl}。財務體質{verdict}"
            + (f"（{why}）" if why else "") + "。"
            + (f"本益比 {pe:.1f} 倍，同業約 {peer_pe:.1f} 倍。" if pe and peer_pe else "")
            + f"短期{word(s_short)}、長期{word(s_long)}，護城河 {moat}/10。"
            + (f"\n   多方：{'；'.join(bull[:3])}" if bull else "")
            + (f"\n   空方：{'；'.join(bear[:3])}" if bear else ""))
    debate = [{"代號": code, "名稱": name, "立場": "多方（看漲）", "論點": b} for b in bull] + \
             [{"代號": code, "名稱": name, "立場": "空方（看跌）", "論點": b} for b in bear]
    fin = t.reset_index().rename(columns={"index": "年度"})
    fin.insert(0, "名稱", name); fin.insert(0, "代號", code)
    if not peers.empty:
        peers.insert(0, "比較對象", f"{name} 的同業")
    return summary, text, debate, fin, peers


def targets():
    out = []
    hf = os.path.join(HERE, "持股.csv")
    if os.path.exists(hf):
        h = pd.read_csv(hf, dtype={"代號": str}, encoding="utf-8-sig")
        out += [(r["代號"], r["名稱"], str(r.get("市場", "")), "持股") for _, r in h.iterrows()]
    files = sorted(glob.glob(os.path.join(HERE, "明日推薦_*.xlsx")))
    if files:
        try:
            r = pd.read_excel(files[-1], sheet_name="明日推薦", dtype={"代號": str})
            out += [(x["代號"], x["名稱"], x["市場"], "今日推薦") for _, x in r.iterrows()]
        except Exception:
            pass
    seen, uniq = set(), []
    for x in out:
        if x[0] not in seen:
            seen.add(x[0]); uniq.append(x)
    return uniq


def main():
    print("=" * 64)
    print("🔍 個股研究：財務體質、估值、護城河、多空論點")
    print("=" * 64)
    sums, texts, debates, fins, peers = [], [], [], [], []
    for code, name, market, src in targets():
        print(f"   分析 {code} {name}（{src}）...")
        try:
            s, tx, db, fn, pr = analyze(code, name, market)
            s = {"來源": src, **s}
            sums.append(s); texts.append(f"【{src}】{tx}"); debates += db; fins.append(fn); peers.append(pr)
        except Exception as e:
            print(f"   ⚠️ {name} 分析失敗：{e}")
    print()
    for x in texts:
        print("📌 " + x)
    note = pd.DataFrame([
        ("資料來源", "Yahoo Finance 公開財報（年度），台股通常有 4 年；同業本益比取自同一來源"),
        ("財務體質", "比較最近一年和前兩年的營收成長、毛利率、淨利率、ROE、負債比"),
        ("DCF", f"用近 3 年平均自由現金流、前 5 年成長率（上限 {GROWTH_CAP:.0%}）、折現率 {DISCOUNT:.0%} 粗估，參數一變結果差很多，只當參考"),
        ("護城河分數", "沒辦法用數字真正衡量品牌、轉換成本，這裡用『毛利率比同業高、毛利率穩定、ROE 高』當代理指標"),
        ("短期傾向", "看本益比 vs 同業、近 6 個月股價、200 日均線、近 3 天新聞"),
        ("長期傾向", "看財務體質變化、護城河、自由現金流、ROE"),
        ("提醒", "規則整理出的數據面傾向，不是投資建議，也不保證未來表現"),
    ], columns=["項目", "說明"])
    out = os.path.join(HERE, "個股研究.xlsx")
    try:
        N.save_excel(out, [("重點", pd.DataFrame({"個股研究重點": texts})), ("總覽", pd.DataFrame(sums)),
                           ("多空論點", pd.DataFrame(debates)),
                           ("財務數據", pd.concat(fins, ignore_index=True) if fins else pd.DataFrame()),
                           ("同業比較", pd.concat(peers, ignore_index=True) if peers else pd.DataFrame()),
                           ("說明", note)])
        print("\n📁 已存成 Excel：個股研究.xlsx")
        od = N.onedrive_dir()
        if od:
            shutil.copy2(out, os.path.join(od, "個股研究_最新.xlsx"))
            with open(os.path.join(od, "個股研究_最新.txt"), "w", encoding="utf-8-sig") as f:
                f.write(f"個股研究（{datetime.now(TZ).strftime('%m/%d %H:%M')}）\n\n" + "\n\n".join(texts)
                        + "\n\n※ 依公開財報數字整理的數據面傾向，不是投資建議。")
            print("📱 已同步到 OneDrive\\飆股推薦")
    except PermissionError:
        print("⚠️ 存檔失敗：請先關掉開著的「個股研究.xlsx」")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        print("❌ 程式發生錯誤：")
        traceback.print_exc()
    input("\n👉 按 Enter 關閉視窗...")
