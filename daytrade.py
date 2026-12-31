# -*- coding: utf-8 -*-
"""
當沖計畫（紙上模擬版）
每天開盤前，用前一個交易日收盤資料：
1. 算市場溫度（0-100）→ 今天偏多/偏空/震盪、主攻哪邊、最多幾筆、13:20 前全部平倉
2. 掃上市櫃：排除處置股、ETF、成交金額太低、不能當沖的股票
3. 做多、做空各挑分數最高 6 檔：觸發價、追價上限、停損、停利一、停利二、理由、警告、產業
4. 隔天自動用當天的開高低收「對答案」，累積紙上模擬績效（不用真的下單）
⚠️ 只做紙上模擬。零股不能當沖，真的要做需要整張與當沖資格。
"""
import sys, os, io, re, json, ssl, time, glob, shutil, pickle
import urllib.request
from datetime import datetime, timedelta, timezone
import numpy as np
import pandas as pd
import warnings
warnings.filterwarnings("ignore")
if sys.platform.startswith("win"):
    try: sys.stdout.reconfigure(encoding="utf-8")
    except: pass

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "daytrade_data")
os.makedirs(DATA, exist_ok=True)
LEDGER = os.path.join(HERE, "當沖模擬紀錄.csv")
TZ = timezone(timedelta(hours=8))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}
SSL_CTX = ssl.create_default_context()
SSL_CTX.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)

# ================= 設定 =================
HIST_DAYS = 30            # 抓幾個交易日的歷史
MIN_TURNOVER = 1e8        # 成交金額至少 1 億（當沖要夠熱）
TOP_N = 6
BUDGET = 20000            # 你的預算，用來標示「買得起整張」
COST = 0.001425 * 2 + 0.0015   # 手續費來回（未折扣）+ 當沖減半證交稅
# =======================================


def http_json(url, timeout=30, tries=3):
    last = None
    for k in range(tries):                 # 櫃買中心偶爾連不上，重試幾次
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            last = e
            time.sleep(4 * (k + 1))
    raise last


def num(x):
    try:
        s = re.sub(r"<[^>]+>", "", str(x)).replace(",", "").strip()
        return float(s) if s not in ("", "--", "---", "X") else np.nan
    except Exception:
        return np.nan


def is_stock(code):
    return bool(re.fullmatch(r"[1-9]\d{3}", str(code).strip()))


# ---------------- 每日資料（含快取） ----------------
def fetch_day(d):
    """抓某一天上市＋上櫃的行情、法人、當沖、融資；休市回傳 None"""
    p = os.path.join(DATA, f"{d:%Y%m%d}.pkl")
    if os.path.exists(p):
        with open(p, "rb") as f:
            return pickle.load(f)
    D, S = f"{d:%Y%m%d}", f"{d:%Y/%m/%d}"
    q = http_json(f"https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?response=json&type=ALLBUT0999&date={D}")
    if q.get("stat") != "OK":
        return None
    complete = True
    rows = []
    for t in q.get("tables", []):
        f = t.get("fields") or []
        if "證券代號" in f and "最高價" in f:
            ix = {k: f.index(k) for k in ("證券代號", "證券名稱", "成交股數", "成交金額", "開盤價", "最高價", "最低價", "收盤價")}
            for r in t["data"]:
                rows.append({"代號": r[ix["證券代號"]].strip(), "名稱": r[ix["證券名稱"]].strip(), "市場": "上市",
                             "開": num(r[ix["開盤價"]]), "高": num(r[ix["最高價"]]), "低": num(r[ix["最低價"]]),
                             "收": num(r[ix["收盤價"]]), "量": num(r[ix["成交股數"]]), "額": num(r[ix["成交金額"]])})
    time.sleep(2)
    try:
        tq = http_json(f"https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date={S}&response=json")
        t = tq["tables"][0]; f = t["fields"]
        ix = {k: f.index(k) for k in ("代號", "名稱", "收盤", "開盤", "最高", "最低", "成交股數", "成交金額(元)")}
        for r in t["data"]:
            rows.append({"代號": r[ix["代號"]].strip(), "名稱": r[ix["名稱"]].strip(), "市場": "上櫃",
                         "開": num(r[ix["開盤"]]), "高": num(r[ix["最高"]]), "低": num(r[ix["最低"]]),
                         "收": num(r[ix["收盤"]]), "量": num(r[ix["成交股數"]]), "額": num(r[ix["成交金額(元)"]])})
    except Exception as e:
        complete = False
        print(f"   ⚠️ 上櫃行情 {D} 抓不到：{e}")
    df = pd.DataFrame(rows)
    df = df[df["代號"].map(is_stock)].drop_duplicates("代號").set_index("代號")
    time.sleep(2)
    # 法人（股數）
    fi = {}
    try:
        j = http_json(f"https://www.twse.com.tw/rwd/zh/fund/T86?response=json&selectType=ALLBUT0999&date={D}")
        f = j["fields"]
        c0 = [i for i, x in enumerate(f) if "代號" in x][0]
        cf = [i for i, x in enumerate(f) if "外陸資買賣超" in x][0]
        ct = [i for i, x in enumerate(f) if "投信買賣超" in x][0]
        for r in j["data"]:
            fi[r[c0].strip()] = (num(r[cf]), num(r[ct]))
    except Exception as e:
        print(f"   ⚠️ 上市法人 {D}：{e}")
    time.sleep(2)
    try:
        j = http_json(f"https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={S}&response=json")
        for r in j["tables"][0]["data"]:
            fi[r[0].strip()] = (num(r[10]), num(r[13]))     # 外資及陸資合計、投信
    except Exception as e:
        complete = False
        print(f"   ⚠️ 上櫃法人 {D}：{e}")
    df["外資"] = [fi.get(c, (np.nan, np.nan))[0] for c in df.index]
    df["投信"] = [fi.get(c, (np.nan, np.nan))[1] for c in df.index]
    time.sleep(2)
    # 當沖（上市才有逐檔資料）
    dt = {}
    try:
        j = http_json(f"https://www.twse.com.tw/rwd/zh/dayTrading/TWTB4U?response=json&date={D}&selectType=All")
        for t in j["tables"]:
            f = t.get("fields") or []
            if "證券代號" in f and "當日沖銷交易成交股數" in f:
                for r in t["data"]:
                    dt[r[0].strip()] = (num(r[f.index("當日沖銷交易成交股數")]), str(r[f.index("暫停現股賣出後現款買進當沖註記")]).strip())
    except Exception as e:
        print(f"   ⚠️ 當沖資料 {D}：{e}")
    df["可當沖"] = [(c in dt) if m == "上市" else True for c, m in zip(df.index, df["市場"])]
    df["暫停先賣"] = [dt.get(c, (0, ""))[1] not in ("", "nan") for c in df.index]
    df["當沖股數"] = [dt.get(c, (np.nan, ""))[0] for c in df.index]
    time.sleep(2)
    # 融資
    mg = {}
    try:
        j = http_json(f"https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?response=json&selectType=ALL&date={D}")
        for t in j["tables"]:
            f = t.get("fields") or []
            if f[:2] == ["代號", "名稱"]:
                for r in t["data"]:
                    mg[r[0].strip()] = (num(r[6]), np.nan)        # 融資今日餘額(張)
    except Exception as e:
        print(f"   ⚠️ 上市融資 {D}：{e}")
    try:
        j = http_json(f"https://www.tpex.org.tw/www/zh-tw/margin/balance?date={S}&response=json")
        for r in j["tables"][0]["data"]:
            mg[r[0].strip()] = (num(r[6]), num(r[8]))               # 資餘額、資使用率%
    except Exception as e:
        print(f"   ⚠️ 上櫃融資 {D}：{e}")
    df["融資餘額"] = [mg.get(c, (np.nan, np.nan))[0] for c in df.index]
    df["資使用率"] = [mg.get(c, (np.nan, np.nan))[1] for c in df.index]
    if complete:                           # 有缺資料就不存，下次再補抓
        with open(p, "wb") as f:
            pickle.dump(df, f)
    return df


def load_history():
    now = datetime.now(TZ)
    d = now.date() if now.hour >= 15 else now.date() - timedelta(days=1)
    days, tries = {}, 0
    while len(days) < HIST_DAYS and tries < HIST_DAYS * 2:
        tries += 1
        if d.weekday() < 5:
            try:
                x = fetch_day(datetime(d.year, d.month, d.day))
                if x is not None and len(x) > 500:
                    days[d] = x
                    print(f"   {d:%m/%d} ✓（累積 {len(days)} 天）", end="\r")
            except Exception as e:
                print(f"\n   ⚠️ {d} 抓取失敗：{e}")
                time.sleep(5)
        d -= timedelta(days=1)
    print()
    for f in glob.glob(os.path.join(DATA, "*.pkl")):            # 只留最近 60 天
        if os.path.getmtime(f) < time.time() - 90 * 86400:
            os.remove(f)
    return dict(sorted(days.items()))


def panel(days, col):
    return pd.DataFrame({d: x[col] for d, x in days.items()}).T.sort_index()


# ---------------- 市場溫度 ----------------
def temperature(days):
    last = list(days.values())[-1]
    prev = list(days.values())[-2]
    ch = (last["收"] - prev["收"].reindex(last.index))
    up, dn = int((ch > 0).sum()), int((ch < 0).sum())
    ratio = up / max(up + dn, 1)
    try:
        import yfinance as yf
        tw = yf.download("^TWII", period="6mo", progress=False, auto_adjust=False)["Close"].squeeze().dropna()
        px, ma20, ma60 = float(tw.iloc[-1]), float(tw.tail(20).mean()), float(tw.tail(60).mean())
    except Exception:
        px = ma20 = ma60 = np.nan
    t = (25 if px > ma20 else 0) + (25 if px > ma60 else 0) + 50 * ratio
    t = int(round(t))
    if t < 35:
        mode, main, maxn = "偏空", "做空為主攻，多單降級只觀察", 4
    elif t > 65:
        mode, main, maxn = "偏多", "做多為主攻，空單降級只觀察", 4
    else:
        mode, main, maxn = "震盪", "多空都可以做", 3
    info = {"溫度": t, "偏向": mode, "主攻": main, "最多筆數": maxn, "上漲家數": up, "下跌家數": dn,
            "加權指數": px, "月線": ma20, "季線": ma60}
    return info


# ---------------- 選股 ----------------
def tick(p):
    return 0.01 if p < 10 else 0.05 if p < 50 else 0.1 if p < 100 else 0.5 if p < 500 else 1 if p < 1000 else 5


def rnd(p, up=True):
    t = tick(p)
    return round((np.ceil(p / t) if up else np.floor(p / t)) * t, 2)


def punished():
    out = set()
    try:
        for r in http_json("https://www.twse.com.tw/rwd/zh/announcement/punish?response=json").get("data", []):
            out.add(str(r[2]).strip())
    except Exception as e:
        print(f"   ⚠️ 上市處置股清單：{e}")
    try:
        for r in http_json("https://www.tpex.org.tw/www/zh-tw/bulletin/disposal?response=json")["tables"][0]["data"]:
            out.add(str(r[2]).strip())
    except Exception as e:
        print(f"   ⚠️ 上櫃處置股清單：{e}")
    return out


def industries():
    p = os.path.join(DATA, "產業.csv")
    if os.path.exists(p) and os.path.getmtime(p) > time.time() - 7 * 86400:
        return pd.read_csv(p, dtype=str, encoding="utf-8-sig").set_index("代號")["產業"].to_dict()
    out = {}
    for m in (2, 4):
        try:
            req = urllib.request.Request(f"https://isin.twse.com.tw/isin/C_public.jsp?strMode={m}", headers=UA)
            html = urllib.request.urlopen(req, timeout=40, context=SSL_CTX).read().decode("big5", errors="ignore")
            t = pd.read_html(io.StringIO(html))[0]
            for _, r in t.iterrows():
                cn = str(r.iloc[0]).split()
                if len(cn) == 2 and is_stock(cn[0]):
                    out[cn[0]] = str(r.iloc[4])
        except Exception as e:
            print(f"   ⚠️ 產業別：{e}")
    if out:
        pd.DataFrame({"代號": list(out), "產業": list(out.values())}).to_csv(p, index=False, encoding="utf-8-sig")
    return out


def rsi(c, n=14):
    d = c.diff()
    g = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    l = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + g / l)


def pct_rank(s):
    return s.rank(pct=True).fillna(0)


def build_candidates(days):
    O, H, L, C, V, A = (panel(days, k) for k in ("開", "高", "低", "收", "量", "額"))
    last = list(days.values())[-1]
    d0 = C.index[-1]
    c, h, l, v = C.iloc[-1], H.iloc[-1], L.iloc[-1], V.iloc[-1]
    ma5, ma20 = C.tail(5).mean(), C.tail(20).mean()
    hi20, lo20 = H.tail(20).max(), L.tail(20).min()
    prev_c = C.shift(1)
    tr = np.maximum(H - L, np.maximum((H - prev_c).abs(), (L - prev_c).abs()))
    atr = tr.tail(14).mean()
    vr = v / V.iloc[-6:-1].mean()
    pos = (c - l) / (h - l).replace(0, np.nan)
    r = rsi(C).iloc[-1]
    df = pd.DataFrame({"名稱": last["名稱"], "市場": last["市場"], "收盤": c, "高": h, "低": l, "MA5": ma5, "MA20": ma20,
                       "20日高": hi20, "20日低": lo20, "ATR": atr, "量比": vr, "收盤位置": pos, "RSI": r,
                       "成交金額": A.iloc[-1], "外資": last["外資"], "投信": last["投信"], "量": v,
                       "可當沖": last["可當沖"], "暫停先賣": last["暫停先賣"],
                       "當沖占比": last["當沖股數"] / v, "融資餘額": last["融資餘額"], "資使用率": last["資使用率"],
                       "均量張": V.tail(20).mean() / 1000})
    df["法人占比"] = (df["外資"].fillna(0) + df["投信"].fillna(0)) / df["量"]
    df["ATR%"] = df["ATR"] / df["收盤"] * 100
    bad = punished()
    df = df[(df["成交金額"] >= MIN_TURNOVER) & df["可當沖"] & ~df.index.isin(bad) & df["ATR"].notna()]
    return df, d0


def warn(r, side):
    w = []
    if side == "多" and r["RSI"] > 80: w.append(f"RSI {r['RSI']:.0f} 過熱")
    if side == "空" and r["RSI"] < 20: w.append(f"RSI {r['RSI']:.0f} 超賣，容易反彈")
    if r["當沖占比"] > 0.5: w.append(f"當沖占比 {r['當沖占比']:.0%} 過高，容易被洗")
    if pd.notna(r["資使用率"]) and r["資使用率"] > 30: w.append(f"融資使用率 {r['資使用率']:.0f}% 偏重")
    elif pd.notna(r["融資餘額"]) and r["均量張"] > 0 and r["融資餘額"] / r["均量張"] > 3: w.append("融資餘額偏重")
    if side == "空" and r["暫停先賣"]: w.append("暫停先賣後買，不能先空")
    if r["ATR%"] > 8: w.append("波動很大，部位縮到 1/3")
    elif r["ATR%"] > 5: w.append("波動大，部位減半")
    if r["收盤"] * 1000 > BUDGET: w.append(f"一張 {r['收盤'] * 1000:,.0f} 元，超過預算")
    return "；".join(w) or "無"


def plan(df, side):
    if side == "多":
        g = df[(df["收盤"] > df["MA5"]) & (df["收盤"] > df["MA20"])].copy()
        g["s"] = (pct_rank(g["收盤"] / g["20日高"]) * 2 + pct_rank(g["法人占比"]) * 2
                  + ((g["外資"] > 0) & (g["投信"] > 0)) * 1.0 + pct_rank(g["量比"]) + pct_rank(g["收盤位置"]))
    else:
        g = df[(df["收盤"] < df["MA5"]) & (df["收盤"] < df["MA20"]) & ~df["暫停先賣"]].copy()
        g["s"] = (pct_rank(g["20日低"] / g["收盤"]) * 2 + pct_rank(-g["法人占比"]) * 2
                  + ((g["外資"] < 0) & (g["投信"] < 0)) * 1.0 + pct_rank(g["量比"]) + pct_rank(1 - g["收盤位置"]))
    g = g.sort_values("s", ascending=False).head(TOP_N)
    ind = industries()
    rows = []
    for code, r in g.iterrows():
        a = r["ATR"]
        if side == "多":
            trig = rnd(r["高"] + tick(r["高"]), True)
            cap = rnd(trig + 0.3 * a, True)
            stop = rnd(trig - 0.5 * a, False)
            t1, t2 = rnd(trig + 0.75 * a, True), rnd(trig + 1.5 * a, True)
            why = (f"站上5日線與月線，距20日高 {r['收盤'] / r['20日高'] * 100:.1f}%；"
                   f"外資{r['外資'] / 1000:+,.0f}張、投信{r['投信'] / 1000:+,.0f}張（占量 {r['法人占比']:.1%}）；"
                   f"量比 {r['量比']:.1f}；收在當日 {r['收盤位置'] * 100:.0f}% 高檔")
        else:
            trig = rnd(r["低"] - tick(r["低"]), False)
            cap = rnd(trig - 0.3 * a, False)
            stop = rnd(trig + 0.5 * a, True)
            t1, t2 = rnd(trig - 0.75 * a, False), rnd(trig - 1.5 * a, False)
            why = (f"跌破5日線與月線，距20日低 {r['20日低'] / r['收盤'] * 100:.1f}%；"
                   f"外資{r['外資'] / 1000:+,.0f}張、投信{r['投信'] / 1000:+,.0f}張（占量 {r['法人占比']:.1%}）；"
                   f"量比 {r['量比']:.1f}；收在當日 {r['收盤位置'] * 100:.0f}% 低檔")
        rows.append({"方向": "做多" if side == "多" else "做空", "代號": code, "名稱": r["名稱"], "市場": r["市場"],
                     "昨收": r["收盤"], "觸發價": trig, ("追價上限" if side == "多" else "追空下限"): cap,
                     "停損": stop, "停利一": t1, "停利二": t2, "ATR%": round(r["ATR%"], 1),
                     "入選理由": why, "注意事項": warn(r, side), "公司在做什麼": ind.get(code, "")})
    return pd.DataFrame(rows)


# ---------------- 紙上模擬對答案 ----------------
def evaluate(ledger, days):
    if ledger.empty:
        return ledger
    for k in ("結果", "交易日", "資料日", "方向", "主攻"):
        ledger[k] = ledger[k].astype(object)
    keys = sorted(days)
    for i, r in ledger[ledger["結果"].isna() | (ledger["結果"] == "")].iterrows():
        base = pd.Timestamp(r["資料日"]).date()        # 用哪一天的收盤做計畫
        nxt = [k for k in keys if k > base]
        if not nxt:
            continue
        d = nxt[0]                                       # 計畫之後第一個真正開盤日（自動跳過假日）
        ledger.at[i, "交易日"] = f"{d}"
        x = days[d]
        code = str(r["代號"])
        if code not in x.index:
            ledger.at[i, "結果"] = "無資料"; continue
        o, h, l, c = (x.at[code, k] for k in ("開", "高", "低", "收"))
        trig, cap, stop, t1, t2 = (float(r[k]) for k in ("觸發價", "追價", "停損", "停利一", "停利二"))
        if r["方向"] == "做多":
            if h < trig:
                ledger.at[i, "結果"] = "沒觸發"; continue
            entry = max(trig, o)
            if entry > cap:
                ledger.at[i, "結果"] = "開太高沒追"; continue
            if l <= stop:
                ex, res = stop, "停損"
            elif h >= t2:
                ex, res = (t1 + t2) / 2, "停利二"
            elif h >= t1:
                ex, res = (t1 + c) / 2, "停利一＋收盤平倉"
            else:
                ex, res = c, "收盤平倉"
            ret = ex / entry - 1 - COST
        else:
            if l > trig:
                ledger.at[i, "結果"] = "沒觸發"; continue
            entry = min(trig, o)
            if entry < cap:
                ledger.at[i, "結果"] = "開太低沒追"; continue
            if h >= stop:
                ex, res = stop, "停損"
            elif l <= t2:
                ex, res = (t1 + t2) / 2, "停利二"
            elif l <= t1:
                ex, res = (t1 + c) / 2, "停利一＋收盤平倉"
            else:
                ex, res = c, "收盤平倉"
            ret = entry / ex - 1 - COST
        ledger.at[i, "進場"] = round(entry, 2)
        ledger.at[i, "出場"] = round(ex, 2)
        ledger.at[i, "結果"] = res
        ledger.at[i, "報酬%"] = round(ret * 100, 2)
        ledger.at[i, "一張損益"] = round(ret * entry * 1000)
    return ledger


def stats(ledger):
    t = ledger[pd.to_numeric(ledger.get("報酬%"), errors="coerce").notna()] if not ledger.empty else ledger
    if t.empty:
        return pd.DataFrame([{"項目": "還沒有成交紀錄", "數值": "第一份計畫要等明天收盤後才能對答案"}])
    r = t["報酬%"].astype(float)
    win, loss = r[r > 0], r[r <= 0]
    pf = win.sum() / abs(loss.sum()) if loss.sum() != 0 else np.nan
    rows = [("模擬天數", t["交易日"].nunique()), ("觸發筆數", len(t)), ("勝率", f"{(r > 0).mean():.0%}"),
            ("平均每筆報酬%（已扣成本）", f"{r.mean():+.2f}%"), ("獲利因子", f"{pf:.2f}" if pf == pf else "—"),
            ("累計一張損益（元）", f"{t['一張損益'].astype(float).sum():+,.0f}")]
    for side in ("做多", "做空"):
        s = t[t["方向"] == side]["報酬%"].astype(float)
        if len(s):
            rows.append((f"{side}：筆數／勝率／平均", f"{len(s)}／{(s > 0).mean():.0%}／{s.mean():+.2f}%"))
    return pd.DataFrame(rows, columns=["項目", "數值"])


def next_trading_day(d):
    d = d + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def onedrive_dir():
    try:
        sys.path.insert(0, HERE)
        import news as N
        return N.onedrive_dir()
    except Exception:
        return None


def main():
    print("=" * 64)
    print("⚡ 當沖計畫（紙上模擬）")
    print("=" * 64)
    print("   抓最近 30 個交易日資料（第一次約 5～8 分鐘，之後只抓新的一天）...")
    days = load_history()
    if len(days) < 21:
        print("❌ 歷史資料不足，請稍後再跑"); return
    temp = temperature(days)
    df, d0 = build_candidates(days)
    longs, shorts = plan(df, "多"), plan(df, "空")
    trade_day = next_trading_day(d0)      # 假日表沒有內建，遇到連假對答案時會自動用下一個開盤日
    order = (f"市場溫度 {temp['溫度']}（{temp['偏向']}）：{temp['主攻']}；今天最多做 {temp['最多筆數']} 筆，"
             f"13:20 前全部平倉。上漲 {temp['上漲家數']} 家／下跌 {temp['下跌家數']} 家，"
             f"加權指數{'站上' if temp['加權指數'] > temp['月線'] else '跌破'}月線、"
             f"{'站上' if temp['加權指數'] > temp['季線'] else '跌破'}季線。"
             "風控：單筆碰停損就砍；當天連虧 2 筆就停手；不加碼攤平。")
    # 紙上模擬紀錄
    cols = ["資料日", "交易日", "方向", "代號", "名稱", "觸發價", "追價", "停損", "停利一", "停利二", "主攻", "進場", "出場", "結果", "報酬%", "一張損益"]
    led = pd.read_csv(LEDGER, dtype={"代號": str}, encoding="utf-8-sig") if os.path.exists(LEDGER) else pd.DataFrame(columns=cols)
    led = evaluate(led, days)
    if not (led["資料日"].astype(str) == f"{d0}").any():
        add = []
        for p_, side in ((longs, "做多"), (shorts, "做空")):
            for _, r in p_.iterrows():
                add.append({"資料日": f"{d0}", "交易日": f"{trade_day}", "方向": side, "代號": r["代號"], "名稱": r["名稱"], "觸發價": r["觸發價"],
                            "追價": r.get("追價上限", r.get("追空下限")), "停損": r["停損"], "停利一": r["停利一"],
                            "停利二": r["停利二"], "主攻": "是" if (side == "做多") == (temp["偏向"] == "偏多") or temp["偏向"] == "震盪" else "降級觀察"})
        led = pd.concat([led, pd.DataFrame(add)], ignore_index=True)
    led.to_csv(LEDGER, index=False, encoding="utf-8-sig")
    st = stats(led)
    # 輸出
    print("\n🎯 " + order)
    for name, p_ in (("📈 做多", longs), ("📉 做空", shorts)):
        print(f"\n{name}")
        for _, r in p_.iterrows():
            cap = r.get("追價上限", r.get("追空下限"))
            print(f"   {r['代號']} {r['名稱']}｜觸發 {r['觸發價']:g}／追到 {cap:g}／停損 {r['停損']:g}／停利 {r['停利一']:g}、{r['停利二']:g}｜{r['注意事項']}")
    print("\n🧪 紙上模擬績效")
    for _, r in st.iterrows():
        print(f"   {r['項目']}：{r['數值']}")
    note = pd.DataFrame([
        ("用途", "只做紙上模擬：每天出計畫，隔天收盤後自動用開高低收對答案"),
        ("市場溫度", "加權指數站上月線 +25、站上季線 +25、上漲家數比例 × 50，合計 0～100"),
        ("排除", f"處置股、ETF、成交金額 < {MIN_TURNOVER / 1e8:.0f} 億、上市不在當沖名單、做空排除暫停先賣"),
        ("做多分數", "接近20日高 ×2、法人買超占量 ×2、外資投信同買 +1、量比、收盤在當日高檔"),
        ("價位", "觸發＝昨高（空：昨低）多一檔；追價上限＝觸發 ± 0.3 ATR；停損 0.5 ATR；停利一 0.75 ATR、停利二 1.5 ATR"),
        ("對答案假設", "同一天碰到停損和停利時一律算停損（保守）；開盤就超過追價上限算沒進場；沒碰停利就收盤平倉"),
        ("成本", f"手續費來回（未折扣）＋當沖證交稅 0.15%，每筆約 {COST * 100:.2f}%"),
        ("現實限制", "零股不能當沖，要整張；做空要有當沖資格；開盤 5 分鐘滑價和沒成交的情況模擬不出來，實際會比模擬差"),
    ], columns=["項目", "說明"])
    out = os.path.join(HERE, "當沖計畫.xlsx")
    try:
        with pd.ExcelWriter(out) as w:
            pd.DataFrame({"作戰指令": [order], "計畫交易日": [f"{trade_day}"]}).to_excel(w, sheet_name="作戰指令", index=False)
            longs.to_excel(w, sheet_name="做多6檔", index=False)
            shorts.to_excel(w, sheet_name="做空6檔", index=False)
            st.to_excel(w, sheet_name="模擬績效", index=False)
            led.to_excel(w, sheet_name="模擬明細", index=False)
            note.to_excel(w, sheet_name="說明", index=False)
        print("\n📁 已存成：當沖計畫.xlsx")
    except PermissionError:
        print("⚠️ 存檔失敗：請先關掉開著的「當沖計畫.xlsx」")
    txt = [f"⚡ 當沖計畫（紙上模擬）— {trade_day} 用", "", "🎯 " + order, ""]
    for name, p_ in (("📈 做多", longs), ("📉 做空", shorts)):
        txt.append(name)
        for _, r in p_.iterrows():
            cap = r.get("追價上限", r.get("追空下限"))
            txt.append(f"{r['代號']} {r['名稱']}（{r['公司在做什麼']}）\n  觸發 {r['觸發價']:g}／{'追價上限' if '多' in name else '追空下限'} {cap:g}／停損 {r['停損']:g}／停利 {r['停利一']:g}、{r['停利二']:g}\n  理由：{r['入選理由']}\n  注意：{r['注意事項']}")
        txt.append("")
    txt.append("🧪 紙上模擬績效")
    txt += [f"  {r['項目']}：{r['數值']}" for _, r in st.iterrows()]
    txt.append("\n※ 紙上模擬，不是投資建議。零股不能當沖。")
    with open(os.path.join(HERE, "當沖計畫_最新.txt"), "w", encoding="utf-8-sig") as f:
        f.write("\n".join(txt))
    od = onedrive_dir()
    if od:
        shutil.copy2(os.path.join(HERE, "當沖計畫_最新.txt"), os.path.join(od, "當沖計畫_最新.txt"))
        try:
            shutil.copy2(out, os.path.join(od, "當沖計畫_最新.xlsx"))
        except Exception:
            pass
        print("📱 已同步到 OneDrive\\飆股推薦")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        print("❌ 程式發生錯誤：")
        traceback.print_exc()
    if "--auto" not in sys.argv:
        input("\n👉 按 Enter 關閉視窗...")
