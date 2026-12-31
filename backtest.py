# -*- coding: utf-8 -*-
"""
飆股回測 + 明日推薦
1. 下載全台股自 2020 年起的股價（還原權息）
2. 用跟 stock.py 一樣的 7 項指標與權重，重算過去每一天的 AI 分數與排名
3. 測試多種買法（買前幾名、持有幾天、停損幾 %、是否避開過熱股、是否要求成交量）
   前 2/3 期間用來挑規則（訓練期），後 1/3 期間用來驗證（測試期）
4. 把訓練期最好的規則套用到最新一天，產生「明日推薦」Excel
"""
import io, sys, os, time, pickle, itertools, shutil
from datetime import datetime
import numpy as np
import pandas as pd
import requests, urllib3
import yfinance as yf
import warnings
warnings.filterwarnings('ignore')
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
if sys.platform.startswith('win'):
    try: sys.stdout.reconfigure(encoding='utf-8')
    except: pass

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "price_cache.pkl")

# ================= 設定區 =================
START        = "2020-01-01"   # 回測起始日（疫情那年開始）
FEE          = 0.00585    # 來回手續費 + 證交稅
TRAIN_RATIO  = 2 / 3      # 前 2/3 當訓練期
MIN_TRADES   = 60         # 訓練期至少要有幾筆交易，規則才算數
GRID_TOPN    = [1, 3, 5, 10]
GRID_HOLD    = [3, 5, 10]
GRID_STOP    = [None, 0.05, 0.08]
GRID_FILTER  = ["無", "未衝出布林上緣", "10日漲幅<30%"]
GRID_LIQ     = ["不限", "日均成交額≥2000萬"]
MIN_TURNOVER = 2e7
BUDGET       = 20000      # 每天可用預算（元），用零股計算可買股數
MODEL        = "動能品質"   # 選股模型："動能品質"（新版，預設）或 "原始"（原本的波動型飆股模型）
GRID_P_TOPN  = [3, 5, 10]           # 動能品質模型：測試買前幾名
GRID_P_HOLD  = [10, 20, 40, 60]     # 動能品質模型：測試持有幾天
TOPN_OVERRIDE = 3         # 想固定買幾檔就填數字（例如 3），None = 用回測最佳規則
RISK_PCT     = 0.02       # 每筆交易最多願意虧總資金的幾 %（風險控管建議股數用）
MAX_CHASE    = 0.03       # 隔天開盤比今天收盤高超過 3% 就不追
BUY_FEE      = 0.001425   # 買進手續費
MIN_FEE      = 1          # 零股最低手續費（依券商不同，常見 1 元）
# --- 停損 / 停利 設計（第二階段：在選好的買法上測試出場規則）---
GRID_X_HOLD  = [5, 10, 15, 20]               # 最多持有幾天
GRID_X_STOP  = [None, 0.08, 0.10, 0.15, 0.20, "波動"]   # 停損；"波動" = 依個股波動率調整
GRID_X_TP    = [None, 0.10, 0.15, 0.20, 0.30]   # 固定停利
GRID_X_TRAIL = [None, 0.10, 0.15]               # 移動停利：從最高收盤回落幾 % 出場
VOL_K        = 2.5                              # 波動停損 = 2.5 × 日波動，限制在 5%～25%
EXIT_MODE    = "風險調整"  # "風險調整"：所有組合中挑「報酬/風險」最好的；"有停損"：只在有設停損的組合裡挑；"最高報酬"：只看平均報酬
# ==========================================

FEATURES = ['F_Hist_Vol', 'F_BB_Width', 'F_P_to_MA60', 'F_Trend_Strength',
            'F_P_to_MA20', 'F_P_to_BBUpper', 'F_ROC_10']
WEIGHTS = [29.08, 19.33, 10.39, 7.67, 7.26, 5.09, 4.25]


def get_tw_stock_list():
    print("📋 [1/4] 抓取全台股清單 (上市+上櫃)...")
    stock_dict = {}
    headers = {'User-Agent': 'Mozilla/5.0'}
    for m in [2, 4]:
        url = f"https://isin.twse.com.tw/isin/C_public.jsp?strMode={m}"
        res = requests.get(url, headers=headers, verify=False, timeout=30)
        df = pd.read_html(io.StringIO(res.text))[0].iloc[1:]
        for _, row in df.iterrows():
            try:
                code_name = str(row.iloc[0]).split()
                if len(code_name) == 2:
                    code, name = code_name
                    cat = str(row.iloc[4])
                    if len(code) == 4 or code.startswith('00'):
                        if cat not in ['權證', '牛熊證', '認購(售)權證']:
                            suffix = ".TW" if m == 2 else ".TWO"
                            stock_dict[f"{code}{suffix}"] = name
            except Exception:
                continue
    print(f"   共 {len(stock_dict)} 檔")
    return stock_dict


def download_prices(tickers):
    """下載 Open / Close / Volume（還原權息），同一天跑第二次直接用快取"""
    today = datetime.now().strftime("%Y-%m-%d")
    if os.path.exists(CACHE):
        try:
            with open(CACHE, "rb") as f:
                c = pickle.load(f)
            if c.get("day") == today and c.get("start") == START and c.get("saved_hour", 0) >= 14:
                print("⬇️  [2/4] 今天已下載過，直接使用快取。")
                return c["data"]
        except Exception:
            pass

    print(f"⬇️  [2/4] 下載 {START} 至今的股價（約需 10～25 分鐘）...")
    parts = {"Open": [], "Close": [], "Volume": []}
    B = 100
    for i in range(0, len(tickers), B):
        batch = tickers[i:i + B]
        print(f"   下載進度: {min(i + B, len(tickers))}/{len(tickers)}...", end="\r")
        for attempt in range(3):
            try:
                d = yf.download(batch, start=START, interval="1d",
                                auto_adjust=True, progress=False, threads=True)
                for k in parts:
                    x = d[k]
                    if isinstance(x, pd.Series):
                        x = x.to_frame(batch[0])
                    parts[k].append(x)
                break
            except Exception:
                time.sleep(5)
        time.sleep(1)
    print()
    data = {}
    for k, v in parts.items():
        df = pd.concat(v, axis=1) if v else pd.DataFrame()
        df = df.loc[:, ~df.columns.duplicated()]
        df.index = pd.to_datetime(df.index)
        if df.index.tz is not None:
            df.index = df.index.tz_localize(None)
        data[k] = df.sort_index().astype(float)
    try:
        with open(CACHE, "wb") as f:
            pickle.dump({"day": today, "start": START, "saved_hour": datetime.now().hour, "data": data}, f)
    except Exception:
        pass
    return data


def drop_sparse_tail(data):
    """Yahoo 有時最後一天只有少數股票有資料（例如半夜下載），把這種不完整的最後幾天去掉"""
    C = data["Close"]
    cnt = C.notna().sum(axis=1)
    full = cnt.rolling(20, min_periods=1).max()
    bad = cnt < full * 0.5
    while len(C) and bad.iloc[-1]:
        C, bad = C.iloc[:-1], bad.iloc[:-1]
    keep = C.index
    return {k: v.loc[v.index.isin(keep)] for k, v in data.items()}


def compute_scores(data):
    print("🧮 [3/4] 重算過去每一天的 7 項指標與 AI 分數...")
    raw_close = data["Close"]
    cols = raw_close.columns
    C = raw_close.ffill(limit=5)
    V = data["Volume"].reindex(columns=cols)
    ma5, ma20, ma60 = C.rolling(5).mean(), C.rolling(20).mean(), C.rolling(60).mean()
    std20 = C.rolling(20).std()
    bbu, bbl = ma20 + 2 * std20, ma20 - 2 * std20
    F = {
        'F_Hist_Vol': C.pct_change().rolling(20).std() * np.sqrt(252) * 100,
        'F_BB_Width': (bbu - bbl) / ma20 * 100,
        'F_P_to_MA60': (C / ma60 - 1) * 100,
        'F_Trend_Strength': (ma5 / ma60 - 1) * 100,
        'F_P_to_MA20': (C / ma20 - 1) * 100,
        'F_P_to_BBUpper': (C / bbu - 1) * 100,
        'F_ROC_10': (C / C.shift(10) - 1) * 100,
    }
    valid = raw_close.notna()
    for f in FEATURES:
        valid &= F[f].notna() & np.isfinite(F[f])
    score = pd.DataFrame(0.0, index=C.index, columns=cols)
    for f, w in zip(FEATURES, WEIGHTS):
        score += F[f].where(valid).rank(axis=1, pct=True) * w
    score = (score / sum(WEIGHTS) * 100).where(valid)
    base = valid & (C >= ma5)                       # stock.py 的濾網：站上 5 日線
    turnover = (C * V).rolling(20).mean()
    filt = {
        "無": base,
        "未衝出布林上緣": base & (F['F_P_to_BBUpper'] <= 0),
        "10日漲幅<30%": base & (F['F_ROC_10'] < 30),
    }
    liq = {"不限": pd.DataFrame(True, index=C.index, columns=cols),
           "日均成交額≥2000萬": turnover >= MIN_TURNOVER}
    return C, score, F, filt, liq


MQ_FEATURES = ["近52週高點%", "中期動能%", "距60日線%", "量能比", "60日波動%", "5日漲幅%"]


def compute_momentum_quality(data):
    """動能品質模型（價格資料版）
    概念：找「中期趨勢向上、接近一年新高、量能溫和放大、波動不過大、短線沒有過熱」的股票，
    避免只挑波動最大的股票（那種股票平均報酬看起來高，但虧損常常很深）。
    每一項都換算成全市場百分位排名後平均（不調權重，避免過度配合過去資料）。"""
    print("🧠 計算動能品質模型...")
    C0 = data["Close"]
    C = C0.ffill(limit=5)
    V = data["Volume"].reindex(columns=C.columns)
    ret = C.pct_change()
    ma20, ma60, ma120 = C.rolling(20).mean(), C.rolling(60).mean(), C.rolling(120).mean()
    hi252 = C.rolling(252, min_periods=200).max()
    turnover = (C * V).rolling(20).mean()
    raw = {
        "近52週高點%": (C / hi252) * 100,                       # 越接近一年高點越好
        "中期動能%": (C.shift(20) / C.shift(126) - 1) * 100,     # 6 個月漲幅（跳過最近 1 個月）
        "距60日線%": (C / ma60 - 1) * 100,                       # 中期趨勢
        "量能比": V.rolling(20).mean() / V.rolling(120).mean(),  # 近 1 個月量能 vs 近半年
        "60日波動%": ret.rolling(60).std() * np.sqrt(252) * 100,  # 越低越好
        "5日漲幅%": (C / C.shift(5) - 1) * 100,                   # 越低越好（避免追短線過熱）
    }
    valid = C0.notna() & turnover.notna()
    for v in raw.values():
        valid &= v.notna() & np.isfinite(v)
    is_stock = pd.Series([not str(c).startswith("00") for c in C.columns], index=C.columns)  # 排除 ETF / 債券 ETF
    eligible = (valid & (turnover >= MIN_TURNOVER) & (C >= ma20)
                & (ma20 > ma60) & (ma60 > ma120))              # 均線多頭排列、站上月線、成交額足夠
    eligible = eligible & is_stock
    def rk(x, higher=True):
        r = x.where(valid).rank(axis=1, pct=True)
        return r if higher else 1 - r
    score = (rk(raw["近52週高點%"]) + rk(raw["中期動能%"]) + rk(raw["距60日線%"]) + rk(raw["量能比"])
             + rk(raw["60日波動%"], False) + 0.5 * rk(raw["5日漲幅%"], False)) / 5.5 * 100
    return score.where(eligible), raw, eligible


def portfolio_returns(C, score, mask, n, h, start):
    """每天買進當天前 n 名、各抱 h 天（每天投入 1/h 的資金，分批進出），回傳每日報酬"""
    Cf = C.ffill(limit=5)
    r1 = np.nan_to_num(np.clip(Cf.pct_change().shift(-1).values, -0.5, 0.5))
    S = score.where(mask).values
    T, N = S.shape
    W = np.zeros((T, N))
    for t in range(start, T - 1):
        row = S[t]
        ok = np.where(np.isfinite(row))[0]
        if len(ok) == 0:
            continue
        idx = ok[np.argsort(-row[ok])[:n]]
        W[t + 1:min(T, t + 1 + h), idx] += 1.0 / (n * h)
    daily = (W * r1).sum(axis=1) - FEE / h * (W.sum(axis=1) > 0)
    return pd.Series(daily, index=C.index)


def perf(x):
    x = x.dropna()
    if len(x) < 20 or x.std() == 0:
        return np.nan, np.nan, np.nan
    eq = (1 + x).cumprod()
    yrs = len(x) / 245
    return ((eq.iloc[-1] ** (1 / yrs) - 1) * 100, (eq / eq.cummax() - 1).min() * 100,
            x.mean() / x.std() * np.sqrt(245))


def portfolio_grid(C, score, mask, start, split_t):
    print("📊 測試不同的買進檔數與持有天數（分批持有、算年化報酬與最大回落）...")
    bm = C["0050.TW"].ffill().pct_change().shift(-1).fillna(0) if "0050.TW" in C.columns else None
    rows = []
    def add(name, n, h, x):
        a, b = perf(x.iloc[start + 60:split_t]), perf(x.iloc[split_t:len(x) - 1])
        rows.append({"模型": name, "買前N名": n, "持有天數": h,
                     "訓練期年化%": round(a[0], 1), "訓練期最大回落%": round(a[1], 1), "訓練期夏普": round(a[2], 2),
                     "測試期年化%": round(b[0], 1), "測試期最大回落%": round(b[1], 1), "測試期夏普": round(b[2], 2)})
    if bm is not None:
        add("0050（對照）", "-", "-", bm)
    for n, h in itertools.product(GRID_P_TOPN, GRID_P_HOLD):
        add(MODEL, n, h, portfolio_returns(C, score, mask, n, h, start))
    return pd.DataFrame(rows)


def top_picks(score, mask, n):
    """每天依分數取前 n 名，回傳 {日期索引: [欄位索引...]}"""
    s = score.where(mask).values
    out = {}
    for t in range(s.shape[0]):
        row = s[t]
        ok = np.where(~np.isnan(row))[0]
        if len(ok) == 0:
            continue
        idx = ok[np.argsort(-row[ok])[:n]]
        out[t] = idx
    return out


def run_backtest(C, O, score, filt, liq):
    print("🔬 [4/4] 回測各種買法...")
    Cv, Ov = C.values, O.reindex(columns=C.columns).values
    T = len(C)
    maxH, maxN = max(GRID_HOLD), max(GRID_TOPN)
    start = 60
    last_signal = T - 2                              # 最後一天沒有隔天開盤，不能回測
    split_t = start + int((last_signal - start) * TRAIN_RATIO)
    split_date = C.index[split_t]

    rows = []
    for fname, lname in itertools.product(GRID_FILTER, GRID_LIQ):
        picks = top_picks(score, filt[fname] & liq[lname], maxN)
        # 先算好每筆進場後第 1~maxH 天的報酬路徑
        trades = []   # (t, rank, path)
        for t, idx in picks.items():
            if t < start or t > last_signal:
                continue
            for rank, j in enumerate(idx, 1):
                entry = Ov[t + 1, j]
                if not np.isfinite(entry) or entry <= 0:
                    continue
                end = min(t + 1 + maxH, T)
                path = Cv[t + 1:end, j] / entry - 1
                path = path[np.isfinite(path)]
                if len(path) == 0:
                    continue
                trades.append((t, rank, path))
        for n, h, sl in itertools.product(GRID_TOPN, GRID_HOLD, GRID_STOP):
            tr, te = [], []
            for t, rank, path in trades:
                if rank > n:
                    continue
                p = path[:h]
                if len(p) < h and t + h < T - 1:     # 中途資料缺漏太多就略過
                    continue
                r = p[-1]
                if sl is not None:
                    hit = np.where(p <= -sl)[0]
                    if len(hit):
                        r = p[hit[0]]
                r -= FEE
                (tr if t < split_t else te).append(r)
            tr, te = np.array(tr), np.array(te)
            rows.append({
                "買前N名": n, "持有天數": h,
                "停損": "不設" if sl is None else f"{sl:.0%}",
                "濾網": fname, "流動性": lname,
                "訓練期筆數": len(tr),
                "訓練期平均報酬%": round(tr.mean() * 100, 2) if len(tr) else np.nan,
                "訓練期勝率%": round((tr > 0).mean() * 100, 1) if len(tr) else np.nan,
                "測試期筆數": len(te),
                "測試期平均報酬%": round(te.mean() * 100, 2) if len(te) else np.nan,
                "測試期勝率%": round((te > 0).mean() * 100, 1) if len(te) else np.nan,
                "_sl": sl,
            })
    res = pd.DataFrame(rows)

    # 對照組：測試期間隨便買一檔（全市場平均），持有同樣天數
    bench = {}
    for h in GRID_HOLD:
        r = []
        for t in range(split_t, last_signal + 1 - h + 1):
            if t + h >= T:
                break
            e = Ov[t + 1]
            x = Cv[t + h] / e - 1
            x = x[np.isfinite(x) & (np.abs(x) < 1)]
            if len(x):
                r.append(x.mean() - FEE)
        bench[h] = round(np.mean(r) * 100, 2) if r else np.nan
    return res, bench, split_date


def vol_stop(daily_vol):
    return float(np.clip(VOL_K * daily_vol, 0.05, 0.25)) if np.isfinite(daily_vol) else 0.10


def exit_backtest(C, O, score, mask, n, F, split_t, holds=None):
    """在固定的買法（每天前 n 名）上，測試各種停損 / 停利 / 移動停利 / 持有天數組合"""
    print("🛡️  測試停損、停利與移動停利...")
    Cv, Ov = C.values, O.reindex(columns=C.columns).values
    holds = holds or GRID_X_HOLD
    T, maxH = len(C), max(holds)
    dvol = (F["F_Hist_Vol"] / 100 / np.sqrt(252)).values
    picks = top_picks(score, mask, n)
    paths, vols, ts = [], [], []
    for t, idx in picks.items():
        if t < 60 or t > T - 2:
            continue
        for j in idx:
            e = Ov[t + 1, j]
            if not np.isfinite(e) or e <= 0:
                continue
            seg = Cv[t + 1:t + 1 + maxH, j] / e - 1
            r = np.full(maxH, np.nan)
            r[:len(seg)] = seg
            paths.append(r); vols.append(dvol[t, j]); ts.append(t)
    R = pd.DataFrame(paths).ffill(axis=1).values
    V = np.array([vol_stop(v) for v in vols])
    ts = np.array(ts)
    rows = []
    for h, sl, tp, tr in itertools.product(holds, GRID_X_STOP, GRID_X_TP, GRID_X_TRAIL):
        sub = R[:, :h]
        valid = (ts + h <= T - 1) & np.isfinite(sub[:, 0])
        hit = np.zeros(sub.shape, dtype=bool)
        with np.errstate(invalid="ignore"):
            if sl == "波動":
                hit |= sub <= -V[:, None]
            elif sl is not None:
                hit |= sub <= -sl
            if tp is not None:
                hit |= sub >= tp
            if tr is not None:
                peak = np.fmax.accumulate(1 + sub, axis=1)
                hit |= (1 + sub) / peak - 1 <= -tr
        first = np.where(hit.any(axis=1), hit.argmax(axis=1), h - 1)
        ret = sub[np.arange(len(sub)), first] - FEE
        tr_r = ret[valid & (ts < split_t) & np.isfinite(ret)]
        te_r = ret[valid & (ts >= split_t) & np.isfinite(ret)]
        held = (first + 1)[valid]
        rows.append({
            "持有天數": h,
            "停損": "不設" if sl is None else ("波動" if sl == "波動" else f"{sl:.0%}"),
            "停利": "不設" if tp is None else f"{tp:.0%}",
            "移動停利": "不設" if tr is None else f"回落{tr:.0%}",
            "訓練期筆數": len(tr_r),
            "訓練期平均報酬%": round(tr_r.mean() * 100, 2) if len(tr_r) else np.nan,
            "訓練期勝率%": round((tr_r > 0).mean() * 100, 1) if len(tr_r) else np.nan,
            "測試期筆數": len(te_r),
            "測試期平均報酬%": round(te_r.mean() * 100, 2) if len(te_r) else np.nan,
            "測試期勝率%": round((te_r > 0).mean() * 100, 1) if len(te_r) else np.nan,
            "訓練期報酬風險比": round(tr_r.mean() / tr_r.std(), 3) if len(tr_r) > 1 else np.nan,
            "訓練期最差5%": round(np.percentile(tr_r, 5) * 100, 2) if len(tr_r) else np.nan,
            "測試期最差5%": round(np.percentile(te_r, 5) * 100, 2) if len(te_r) else np.nan,
            "訓練期獲利因子": round(tr_r[tr_r > 0].sum() / max(-tr_r[tr_r < 0].sum(), 1e-9), 2) if len(tr_r) else np.nan,
            "測試期獲利因子": round(te_r[te_r > 0].sum() / max(-te_r[te_r < 0].sum(), 1e-9), 2) if len(te_r) else np.nan,
            "平均實際持有天數": round(held.mean(), 1) if len(held) else np.nan,
            "_sl": sl, "_tp": tp, "_tr": tr,
        })
    res = pd.DataFrame(rows)
    key = "訓練期平均報酬%" if EXIT_MODE == "最高報酬" else "訓練期報酬風險比"
    res = res.sort_values(key, ascending=False).reset_index(drop=True)
    return res


def onedrive_dir():
    """手機同步用：OneDrive\\飆股推薦（沒有 OneDrive 就回傳 None）"""
    od = os.environ.get("OneDrive") or os.environ.get("OneDriveConsumer")
    if not od or not os.path.isdir(od):
        return None
    d = os.path.join(od, "飆股推薦")
    os.makedirs(d, exist_ok=True)
    return d


REC_LOG = os.path.join(HERE, "推薦紀錄.csv")
REC_COLS = ["推薦日", "排名", "代號", "市場", "名稱", "收盤價", "建議股數(零股)",
            "停損%", "停利%", "移動停利%", "持有天數"]


def archive_recommendations(keep_date):
    """把舊的 明日推薦_YYYYMMDD.xlsx 內容存進「推薦紀錄.csv」（模擬收益要用），然後刪掉舊的 Excel，只留最新一天"""
    import glob, re
    log = pd.read_csv(REC_LOG, dtype={"代號": str}, encoding="utf-8-sig") if os.path.exists(REC_LOG) else pd.DataFrame(columns=REC_COLS)
    done = set(log["推薦日"].astype(str))
    removed = 0
    for f in glob.glob(os.path.join(HERE, "明日推薦_*.xlsx")):
        m = re.search(r"明日推薦_(\d{8})\.xlsx$", os.path.basename(f))
        if not m:
            continue
        d = datetime.strptime(m.group(1), "%Y%m%d").date()
        if d >= keep_date:
            continue
        try:
            if str(d) not in done:
                df = pd.read_excel(f, sheet_name="明日推薦", dtype={"代號": str})
                if not df.empty and "排名" in df.columns:
                    df["推薦日"] = str(d)
                    if "持有天數" not in df.columns:
                        mm = df.get("預計賣出", pd.Series([""])).astype(str).str.extract(r"(\d+)")[0]
                        df["持有天數"] = pd.to_numeric(mm, errors="coerce").fillna(10).astype(int)
                    if "停損%" not in df.columns and "建議停損價(約)" in df.columns:
                        sp = pd.to_numeric(df["建議停損價(約)"], errors="coerce")
                        df["停損%"] = ((1 - sp / df["收盤價"]) * 100).round(1)
                    log = pd.concat([log, df.reindex(columns=REC_COLS)], ignore_index=True)
                    done.add(str(d))
            os.remove(f)
            removed += 1
        except PermissionError:
            print(f"⚠️ {os.path.basename(f)} 正在被開啟，下次再刪")
        except Exception as e:
            print(f"⚠️ 整理 {os.path.basename(f)} 失敗：{e}")
    log.to_csv(REC_LOG, index=False, encoding="utf-8-sig")
    if removed:
        print(f"🧹 已刪除 {removed} 個舊的明日推薦 Excel（內容已存進 推薦紀錄.csv）")
    return log


def log_today(recs, d):
    log = pd.read_csv(REC_LOG, dtype={"代號": str}, encoding="utf-8-sig") if os.path.exists(REC_LOG) else pd.DataFrame(columns=REC_COLS)
    log = log[log["推薦日"].astype(str) != str(d)]
    today = pd.DataFrame(recs)
    if not today.empty:
        today["推薦日"] = str(d)
        for c in ["停損%", "停利%", "移動停利%"]:
            today[c] = pd.to_numeric(today[c], errors="coerce")
        log = pd.concat([log, today.reindex(columns=REC_COLS)], ignore_index=True)
    log.sort_values(["推薦日", "排名"]).to_csv(REC_LOG, index=False, encoding="utf-8-sig")


def save_excel(path, sheets):
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    red, green = Font(color="C00000"), Font(color="008000")
    head = PatternFill("solid", fgColor="DDEBF7")
    with pd.ExcelWriter(path, engine="openpyxl") as w:
        for name, df in sheets:
            df.to_excel(w, sheet_name=name, index=False)
            ws = w.sheets[name]
            ws.freeze_panes = "A2"
            for c in ws[1]:
                c.font = Font(bold=True); c.fill = head
                c.alignment = Alignment(horizontal="center")
            for i, col in enumerate(df.columns, 1):
                width = max([len(str(col))] + [len(str(v)) for v in df[col].head(300)]) * 1.6 + 2
                ws.column_dimensions[get_column_letter(i)].width = min(max(width, 8), 70)
                if "報酬" in str(col):
                    for (cell,) in ws.iter_rows(min_row=2, min_col=i, max_col=i):
                        v = cell.value
                        if isinstance(v, (int, float)) and v == v:
                            cell.font = red if v > 0 else green if v < 0 else Font()


def main():
    print("=" * 64)
    print(f"🔮 飆股回測 + 明日推薦（模型：{MODEL}）")
    print("=" * 64)
    names = get_tw_stock_list()
    try:   # 給 news.py 用的股票名稱清單
        pd.DataFrame({"ticker": list(names), "名稱": list(names.values())}).to_csv(
            os.path.join(HERE, "股票清單.csv"), index=False, encoding="utf-8-sig")
    except Exception:
        pass
    tickers = sorted(names)
    data = drop_sparse_tail(download_prices(tickers))
    C, score_old, F, filt, liq = compute_scores(data)
    T = len(C)
    split_t = 60 + int((T - 2 - 60) * TRAIN_RATIO)
    split_date = C.index[split_t]
    bench_txt = None

    if MODEL == "動能品質":
        score, mq_raw, sel_mask = compute_momentum_quality(data)
        start = 260
        grid = portfolio_grid(C, score, sel_mask, start, split_t)
        cand = grid[grid["模型"] == MODEL]
        if TOPN_OVERRIDE and (cand["買前N名"] == TOPN_OVERRIDE).any():
            cand = cand[cand["買前N名"] == TOPN_OVERRIDE]
        bestp = cand.sort_values("訓練期夏普", ascending=False).iloc[0]
        n, h_entry = int(bestp["買前N名"]), int(bestp["持有天數"])
        # 同樣的檔數與天數，原本的波動型模型表現如何（對照）
        old_x = portfolio_returns(C, score_old, filt["無"] & liq["日均成交額≥2000萬"], n, h_entry, start)
        oa, ob = perf(old_x.iloc[start + 60:split_t]), perf(old_x.iloc[split_t:T - 1])
        grid = pd.concat([grid, pd.DataFrame([{
            "模型": "原始(波動型)", "買前N名": n, "持有天數": h_entry,
            "訓練期年化%": round(oa[0], 1), "訓練期最大回落%": round(oa[1], 1), "訓練期夏普": round(oa[2], 2),
            "測試期年化%": round(ob[0], 1), "測試期最大回落%": round(ob[1], 1), "測試期夏普": round(ob[2], 2)}])])
        model_desc = f"動能品質模型｜每天買前 {n} 名｜成交額≥2000萬、均線多頭排列"
        disp_feats, feat_names, holds = mq_raw, MQ_FEATURES, [h_entry]
        rank_df = grid.sort_values("訓練期夏普", ascending=False).reset_index(drop=True)
        g0 = grid[grid["模型"] == "0050（對照）"]
        go = grid[grid["模型"] == "原始(波動型)"]
        cmp_lines = [
            ("新模型（訓練期 / 測試期）", f"年化 {bestp['訓練期年化%']}% / {bestp['測試期年化%']}%｜最大回落 {bestp['訓練期最大回落%']}% / {bestp['測試期最大回落%']}%｜夏普 {bestp['訓練期夏普']} / {bestp['測試期夏普']}"),
            ("原始模型（同檔數天數）", f"年化 {go.iloc[0]['訓練期年化%']}% / {go.iloc[0]['測試期年化%']}%｜最大回落 {go.iloc[0]['訓練期最大回落%']}% / {go.iloc[0]['測試期最大回落%']}%｜夏普 {go.iloc[0]['訓練期夏普']} / {go.iloc[0]['測試期夏普']}"),
        ]
        if not g0.empty:
            cmp_lines.append(("0050 抱著不動", f"年化 {g0.iloc[0]['訓練期年化%']}% / {g0.iloc[0]['測試期年化%']}%｜最大回落 {g0.iloc[0]['訓練期最大回落%']}% / {g0.iloc[0]['測試期最大回落%']}%｜夏普 {g0.iloc[0]['訓練期夏普']} / {g0.iloc[0]['測試期夏普']}"))
    else:
        score = score_old
        res, bench, split_date = run_backtest(C, data["Open"], score, filt, liq)
        split_t = C.index.get_loc(split_date)
        ok = res[res["訓練期筆數"] >= MIN_TRADES].sort_values("訓練期平均報酬%", ascending=False)
        if ok.empty:
            print("❌ 資料不足，無法回測。")
            return
        best = ok.iloc[0]
        if TOPN_OVERRIDE:
            alt = ok[ok["買前N名"] == TOPN_OVERRIDE]
            if not alt.empty:
                best = alt.iloc[0]
        n = int(best["買前N名"])
        sel_mask = filt[best["濾網"]] & liq[best["流動性"]]
        model_desc = f"原始波動型模型｜每天買前 {n} 名｜濾網：{best['濾網']}｜{best['流動性']}"
        disp_feats, feat_names, holds = F, FEATURES, None
        rank_df = ok.drop(columns=["_sl"]).head(30).reset_index(drop=True)
        bench_txt = bench.get(10, np.nan)
        cmp_lines = []

    # ===== 第二階段：停損 / 停利設計 =====
    xres = exit_backtest(C, data["Open"], score, sel_mask, n, F, split_t, holds)
    xok = xres[xres["訓練期筆數"] >= MIN_TRADES]
    if EXIT_MODE == "有停損":
        xok = xok[xok["停損"] != "不設"].reset_index(drop=True)
    xb = xok.iloc[0]
    sl_opts = xok[xok["停損"] != "不設"]
    xsl = sl_opts.iloc[0] if not sl_opts.empty else None
    tp_opts = xok[xok["停利"] != "不設"]
    xtp = tp_opts.iloc[0] if not tp_opts.empty else None
    ref_tp = None if xtp is None else float(str(xtp["停利"]).rstrip("%")) / 100
    ref_sl_raw = None if xsl is None else xsl["_sl"]
    top_ret = xres[xres["訓練期筆數"] >= MIN_TRADES].sort_values("訓練期平均報酬%", ascending=False).iloc[0]
    h, sl, tp, tr = int(xb["持有天數"]), xb["_sl"], xb["_tp"], xb["_tr"]
    sl = None if (sl is None or (isinstance(sl, float) and np.isnan(sl))) else sl
    tp = None if (tp is None or (isinstance(tp, float) and np.isnan(tp))) else tp
    tr = None if (tr is None or (isinstance(tr, float) and np.isnan(tr))) else tr
    nb = xres[(xres["停損"] == "不設") & (xres["停利"] == "不設") & (xres["移動停利"] == "不設")]
    base = nb[nb["持有天數"] == 10].iloc[0] if (nb["持有天數"] == 10).any() else nb.iloc[0]
    exit_txt = (f"最多持有 {h} 天｜停損 {xb['停損']}｜停利 {xb['停利']}｜移動停利 {xb['移動停利']}")
    dvol_last = F["F_Hist_Vol"].iloc[-1] / 100 / np.sqrt(252)

    def slp_ok(v):
        return isinstance(v, (int, float)) and v == v

    def sl_pct(daily_vol):
        if sl is None:
            return None
        return vol_stop(daily_vol) if sl == "波動" else float(sl)

    # ===== 套用到最新一天 =====
    last = C.index[-1]
    mask = sel_mask.iloc[-1]
    s = score.iloc[-1].where(mask).dropna().sort_values(ascending=False).head(n)
    recs = []
    per = BUDGET / max(len(s), 1)
    for rank, (tk, sc) in enumerate(s.items(), 1):
        px = C[tk].iloc[-1]
        shares = int(per // (px * (1 + BUY_FEE)))
        while shares > 0 and px * shares + max(MIN_FEE, round(px * shares * BUY_FEE)) > per:
            shares -= 1
        cost = round(px * shares) + (max(MIN_FEE, round(px * shares * BUY_FEE)) if shares else 0)
        slp = sl_pct(dvol_last[tk])
        recs.append({
            "排名": rank,
            "代號": tk.replace(".TWO", "").replace(".TW", ""),
            "市場": "上櫃" if tk.endswith(".TWO") else "上市",
            "名稱": names.get(tk, ""),
            "收盤價": round(px, 2),
            "AI分數": round(sc, 2),
            "建議股數(零股)": shares,
            "預估花費(含手續費)": cost,
            "停損%": round(slp * 100, 1) if slp else "不設",
            "停損價(約)": round(px * (1 - slp), 2) if slp else "不設",
            "停利%": round(tp * 100, 1) if tp else "不設",
            "停利價(約)": round(px * (1 + tp), 2) if tp else "不設",
            "移動停利%": round(tr * 100, 1) if tr else "不設",
            "參考停損%(想設停損時)": (round((vol_stop(dvol_last[tk]) if ref_sl_raw == "波動" else float(ref_sl_raw)) * 100, 1)
                                   if (not slp and ref_sl_raw is not None) else ""),
            "參考停損價(想設停損時)": (round(px * (1 - (vol_stop(dvol_last[tk]) if ref_sl_raw == "波動" else float(ref_sl_raw))), 2)
                                   if (not slp and ref_sl_raw is not None) else ""),
            "參考停利%(想設停利時)": round(ref_tp * 100, 1) if (not tp and ref_tp) else "",
            "參考停利價(想設停利時)": round(px * (1 + ref_tp), 2) if (not tp and ref_tp) else "",
            "持有天數": h,
            "預計賣出": f"最晚買進後第 {h} 個交易日收盤",
            **{f: round(float(disp_feats[f][tk].iloc[-1]), 2) for f in feat_names},
        })
    # ===== 交易計畫：進場條件、目標 / 失效價、風險報酬比、技術位置、風險控管股數 =====
    Cf = C.ffill(limit=5)
    risk_budget = BUDGET * RISK_PCT
    for r in recs:
        tk = r["代號"] + (".TWO" if r["市場"] == "上櫃" else ".TW")
        px = float(r["收盤價"])
        stop = r["停損價(約)"] if slp_ok(r["停損%"]) else r.get("參考停損價(想設停損時)")
        target = r["停利價(約)"] if slp_ok(r["停利%"]) else r.get("參考停利價(想設停利時)")
        stop = float(stop) if slp_ok(stop) else None
        target = float(target) if slp_ok(target) else None
        c = Cf[tk].dropna()
        d = c.diff()
        rsi = 100 - 100 / (1 + d.clip(lower=0).rolling(14).mean() / (-d.clip(upper=0)).rolling(14).mean())
        risk = (px - stop) if stop else None
        reward = (target - px) if target else None
        r.update({
            "進場條件": f"隔天開盤 ≤ {round(px * (1 + MAX_CHASE), 2)}（不追高超過 {MAX_CHASE:.0%}）",
            "參考進場區間": f"{round(px * 0.98, 2)} ~ {round(px * (1 + MAX_CHASE), 2)}",
            "目標價": round(target, 2) if target else "",
            "失效價": round(stop, 2) if stop else "",
            "失效條件": (f"收盤跌破 {round(stop, 2)}" if stop else "") + f"，或持有滿 {h} 個交易日",
            "風險報酬比": round(reward / risk, 2) if (risk and reward and risk > 0) else "",
            "損益兩平勝率%": round(risk / (risk + reward) * 100, 1) if (risk and reward) else "",
            "回測勝率%(測試期)": xb["測試期勝率%"],
            "每股風險(元)": round(risk, 2) if risk else "",
            "依風險上限建議股數": int(risk_budget // risk) if risk and risk > 0 else "",
            "若觸及失效價虧損(元)": round(risk * r["建議股數(零股)"]) if risk else "",
            "支撐(20日最低收盤)": round(float(c.tail(20).min()), 2),
            "壓力(60日最高收盤)": round(float(c.tail(60).max()), 2),
            "MA20": round(float(c.tail(20).mean()), 2),
            "MA60": round(float(c.tail(60).mean()), 2),
            "RSI(14)": round(float(rsi.iloc[-1]), 1) if np.isfinite(rsi.iloc[-1]) else "",
        })
    rec_df = pd.DataFrame(recs)
    front = ["排名", "代號", "市場", "名稱", "收盤價", "AI分數", "建議股數(零股)", "預估花費(含手續費)",
             "進場條件", "參考進場區間", "目標價", "失效價", "失效條件", "風險報酬比", "損益兩平勝率%", "回測勝率%(測試期)",
             "每股風險(元)", "若觸及失效價虧損(元)", "依風險上限建議股數"]
    rec_df = rec_df[[c for c in front if c in rec_df.columns] + [c for c in rec_df.columns if c not in front]]

    # ===== 壓力測試：這筆預算在不同漲跌情境下的結果 =====
    stress_rows = []
    for r in recs:
        sh, px = r["建議股數(零股)"], float(r["收盤價"])
        row = {"代號": r["代號"], "名稱": r["名稱"], "股數": sh, "投入(元)": round(px * sh)}
        for pct in (-20, -10, 10, 20):
            row[f"{pct:+d}%損益(元)"] = round(px * sh * pct / 100)
        row["觸及失效價損益(元)"] = -r["若觸及失效價虧損(元)"] if slp_ok(r["若觸及失效價虧損(元)"]) else ""
        row["達到目標價損益(元)"] = round((float(r["目標價"]) - px) * sh) if slp_ok(r["目標價"]) else ""
        stress_rows.append(row)
    stress = pd.DataFrame(stress_rows)
    if not stress.empty:
        tot = {"代號": "合計", "名稱": "", "股數": "", "投入(元)": int(stress["投入(元)"].sum())}
        for col in stress.columns[4:]:
            tot[col] = int(pd.to_numeric(stress[col], errors="coerce").fillna(0).sum())
        stress = pd.concat([stress, pd.DataFrame([tot])], ignore_index=True)
        cash = BUDGET - tot["投入(元)"]
        stress = pd.concat([stress, pd.DataFrame([{"代號": "未投入現金", "投入(元)": int(cash)}])], ignore_index=True)

    # ===== 把同一套規則套到過去每一天，存成「歷史推薦」給 sim.py 做每日 2 萬模擬 =====
    try:
        hp = top_picks(score, sel_mask, n)
        hv = (F["F_Hist_Vol"] / 100 / np.sqrt(252)).values
        hrows = []
        for t, idx in hp.items():
            if t < 60:
                continue
            for rank, j in enumerate(idx, 1):
                tk = C.columns[j]
                slp = sl_pct(hv[t, j])
                hrows.append({"推薦日": C.index[t].date(), "排名": rank, "ticker": tk,
                              "代號": tk.replace(".TWO", "").replace(".TW", ""),
                              "名稱": names.get(tk, ""),
                              "停損%": round(slp * 100, 1) if slp else None,
                              "停利%": round(tp * 100, 1) if tp else None,
                              "移動停利%": round(tr * 100, 1) if tr else None,
                              "持有天數": h})
        pd.DataFrame(hrows).to_csv(os.path.join(HERE, "歷史推薦.csv"), index=False, encoding="utf-8-sig")
    except Exception as e:
        print(f"⚠️ 歷史推薦存檔失敗：{e}")

    print()
    print("=" * 64)
    print(f"🏆 回測最佳規則（以 {split_date.date()} 前的資料挑選）")
    print(f"   選股：{model_desc}")
    print(f"   出場：{exit_txt}")
    print(f"   訓練期：{int(xb['訓練期筆數'])} 筆，平均每筆 {xb['訓練期平均報酬%']:+.2f}%，勝率 {xb['訓練期勝率%']:.1f}%")
    print(f"   測試期：{int(xb['測試期筆數'])} 筆，平均每筆 {xb['測試期平均報酬%']:+.2f}%，勝率 {xb['測試期勝率%']:.1f}%")
    print(f"   最差的 5% 交易：訓練期 {xb['訓練期最差5%']:+.1f}%，測試期 {xb['測試期最差5%']:+.1f}%（平均實際持有 {xb['平均實際持有天數']} 天）")
    print(f"   對照：不設停損停利、抱 {base['持有天數']} 天 → 測試期平均 {base['測試期平均報酬%']:+.2f}%，最差 5% {base['測試期最差5%']:+.1f}%")
    for k, v in cmp_lines:
        print(f"   {k}：{v}")
    print(f"   對照：只看報酬最高的出場法（{top_ret['持有天數']}天/停損{top_ret['停損']}/停利{top_ret['停利']}/移動{top_ret['移動停利']}）"
          f"→ 測試期平均 {top_ret['測試期平均報酬%']:+.2f}%，最差 5% {top_ret['測試期最差5%']:+.1f}%")
    print("-" * 64)
    print(f"📅 資料日期：{last.date()}　→　明日（下個交易日）開盤可考慮買進：")
    for r in recs:
        print(f"   {r['排名']:>2}. {r['代號']:<6} {r['名稱']:<8} 收盤 {r['收盤價']:>8}  分數 {r['AI分數']:>6}")
        t1 = (f"{r['停損價(約)']}（-{r['停損%']}%）" if slp_ok(r['停損%'])
              else (f"不設（參考 {r['參考停損價(想設停損時)']}）" if r.get('參考停損價(想設停損時)') != "" else "不設"))
        t2 = (f"{r['停利價(約)']}（+{r['停利%']}%）" if slp_ok(r['停利%'])
              else (f"不設（參考 {r['參考停利價(想設停利時)']}）" if r.get('參考停利價(想設停利時)') != "" else "不設"))
        t3 = f"從最高點回落 {r['移動停利%']}%" if slp_ok(r['移動停利%']) else "不設"
        print(f"       🛑 停損 {t1}  🎯 停利 {t2}  📉 移動停利 {t3}  ⏱️ 最多 {h} 天")
        if r['建議股數(零股)'] > 0:
            print(f"       💰 分配 {per:,.0f} 元 → 買 {r['建議股數(零股)']} 股（零股），約 {r['預估花費(含手續費)']:,} 元")
        else:
            print(f"       💰 預算不夠買 1 股（每股約 {r['收盤價']} 元）")
    if not recs:
        print("   （今天沒有符合條件的股票）")
    print("=" * 64)

    info = pd.DataFrame([
        ("資料日期", str(last.date())),
        ("選股模型", model_desc),
        *cmp_lines,
        ("出場規則（最佳）", exit_txt),
        ("停損說明", "收盤價跌破停損價，當天收盤賣出；「波動」= 依個股近 20 日波動調整停損幅度，介於 5%～25%"),
        ("停利說明", "收盤價漲到停利價，當天收盤賣出"),
        ("移動停利說明", "持有期間記錄最高收盤價，從最高點回落超過設定 % 就賣出"),
        ("訓練期", f"{C.index[60].date()} ~ {split_date.date()}"),
        ("測試期", f"{split_date.date()} ~ {last.date()}"),
        ("訓練期平均報酬%", xb["訓練期平均報酬%"]), ("訓練期勝率%", xb["訓練期勝率%"]),
        ("測試期平均報酬%", xb["測試期平均報酬%"]), ("測試期勝率%", xb["測試期勝率%"]),
        ("測試期最差5%交易%", xb["測試期最差5%"]),
        ("平均實際持有天數", xb["平均實際持有天數"]),
        ("想加停損的話", "" if (sl is not None or xsl is None) else
            f"回測最佳是不設停損。若想設停損保護，最好的是：{xsl['持有天數']}天/停損{xsl['停損']}/停利{xsl['停利']}/移動{xsl['移動停利']}，"
            f"測試期平均 {xsl['測試期平均報酬%']:+.2f}%、最差5% {xsl['測試期最差5%']:+.1f}%。明日推薦表有列出參考停損價。"),
        ("想加固定停利的話", "回測顯示加固定停利會讓平均報酬下降（飆股的獲利多半來自少數大漲，太早停利會錯過）。"
                            + (f"若還是想設，有停損的組合中最好的是：{xtp['持有天數']}天/停損{xtp['停損']}/停利{xtp['停利']}/移動{xtp['移動停利']}，"
                               f"測試期平均 {xtp['測試期平均報酬%']:+.2f}%、最差5% {xtp['測試期最差5%']:+.1f}%。明日推薦表有列出參考停利價。"
                               if xtp is not None else "")),
        ("風險控管", f"每筆最多虧總資金 {RISK_PCT:.0%}（{BUDGET * RISK_PCT:,.0f} 元）；「依風險上限建議股數」= {BUDGET * RISK_PCT:,.0f} ÷ 每股風險"),
        ("風險報酬比說明", "＝(目標價−收盤價)÷(收盤價−失效價)；損益兩平勝率＝風險÷(風險＋報酬)。回測勝率要高過損益兩平勝率，長期才會賺"),
        ("測試期獲利因子", xb.get("測試期獲利因子", "")),
        ("挑選方式", {"有停損": "在有設停損的組合中，挑訓練期「平均報酬 ÷ 波動」最好的",
                      "最高報酬": "挑訓練期平均報酬最高的"}.get(EXIT_MODE, "在所有組合中，挑訓練期「平均報酬 ÷ 波動」最好的（兼顧報酬與虧損控制）")),
        (f"對照：不設停損停利抱{base['持有天數']}天 測試期平均報酬%", base["測試期平均報酬%"]),
        (f"對照：不設停損停利抱{base['持有天數']}天 測試期最差5%", base["測試期最差5%"]),
        (f"對照：只看報酬最高（{top_ret['持有天數']}天/停損{top_ret['停損']}/停利{top_ret['停利']}/移動{top_ret['移動停利']}）測試期平均報酬%", top_ret["測試期平均報酬%"]),
        ("對照：只看報酬最高 測試期最差5%", top_ret["測試期最差5%"]),
        *([("對照：隨便買抱10天 測試期平均報酬%", bench_txt)] if bench_txt is not None else []),
        ("預算", f"{BUDGET:,} 元，平均分給 {n} 檔，用零股計算股數"),
        ("注意", "只用目前仍上市櫃的股票回測（下市股不在內），過去表現不代表未來，請自行判斷。"),
    ], columns=["項目", "內容"])
    rank_df.insert(0, "名次", range(1, len(rank_df) + 1))
    xrank = xres[xres["訓練期筆數"] >= MIN_TRADES].drop(columns=["_sl", "_tp", "_tr"]).head(60).reset_index(drop=True)
    xrank.insert(0, "名次", range(1, len(xrank) + 1))

    try:
        log_today(recs, last.date())
        archive_recommendations(last.date())
    except Exception as e:
        print(f"⚠️ 推薦紀錄整理失敗：{e}")
    out = os.path.join(HERE, f"明日推薦_{last.strftime('%Y%m%d')}.xlsx")
    try:
        save_excel(out, [("明日推薦", rec_df), ("壓力測試", stress), ("回測摘要", info), ("停損停利排行", xrank), ("模型與買法比較", rank_df)])
        print(f"📁 已存成 Excel：{os.path.basename(out)}")
        try:
            od = onedrive_dir()
            if od:
                shutil.copy2(out, os.path.join(od, "明日推薦_最新.xlsx"))
                lines = [f"明日推薦（資料日期 {last.date()}，下個交易日開盤買進）", f"選股：{model_desc}",
                         f"出場：{exit_txt}", ""]
                for r in recs:
                    lines.append(f"{r['排名']}. {r['代號']} {r['名稱']}　收盤 {r['收盤價']}")
                    lines.append(f"   買 {r['建議股數(零股)']} 股（零股）約 {r['預估花費(含手續費)']:,} 元")
                    sl_t = r['停損價(約)'] if slp_ok(r['停損%']) else f"不設（參考 {r.get('參考停損價(想設停損時)', '')}）"
                    tp_t = r['停利價(約)'] if slp_ok(r['停利%']) else f"不設（參考 {r.get('參考停利價(想設停利時)', '')}）"
                    lines.append(f"   停損 {sl_t}｜停利 {tp_t}｜最多持有 {h} 天")
                    lines.append(f"   {r.get('進場條件', '')}｜風險報酬比 {r.get('風險報酬比', '')}｜觸及失效價約虧 {r.get('若觸及失效價虧損(元)', '')} 元")
                lines += ["", "※ 依歷史資料推算，不保證獲利，請自行判斷。"]
                with open(os.path.join(od, "明日推薦_最新.txt"), "w", encoding="utf-8-sig") as f:
                    f.write("\n".join(lines))
                print("📱 已同步到 OneDrive\\飆股推薦（手機 OneDrive App 可看）")
        except Exception as e:
            print(f"⚠️ 同步 OneDrive 失敗：{e}")
        if sys.platform.startswith("win"):
            try: os.startfile(out)          # 跑完自動打開推薦 Excel
            except Exception: pass
    except PermissionError:
        print("⚠️ 存檔失敗：請先關掉開著的同名 Excel 檔再跑一次。")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        print("❌ 程式發生錯誤：")
        traceback.print_exc()
    input("\n👉 按 Enter 關閉視窗...")
