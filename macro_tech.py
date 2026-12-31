# -*- coding: utf-8 -*-
"""
宏觀快判 + 技術面體檢（給 dashboard.py 用，也可以單獨跑）
宏觀：照「交易員宏觀資產地圖」的快判面板，自動判斷 流動性 / 利率 / 美元 / 美債 / 信用利差，
      再加上台股自己的 外資期貨、台幣匯率 → 淨分數 → 偏多 / 中性 / 偏空
技術：照「裸K / 量價 / SMC 結構 / 斐波那契 / MACD 背離」教材，對持股和推薦股做體檢
⚠️ 宏觀是風向、價格是扳機；這些都是參考，不是進出場訊號
"""
import io
import numpy as np
import pandas as pd

FRED = "https://fred.stlouisfed.org/graph/fredgraph.csv?id="


# ======================== 宏觀快判 ========================
def fred(http, sid):
    last = None
    for _ in range(2):                      # FRED 偶爾很慢，重試一次
        try:
            raw = http(FRED + sid + "&cosd=" + (pd.Timestamp.today() - pd.Timedelta(days=400)).strftime("%Y-%m-%d"), timeout=45)
            break
        except Exception as e:
            last = e
    else:
        raise last
    df = pd.read_csv(io.BytesIO(raw))
    df.columns = ["date", "v"]
    df["v"] = pd.to_numeric(df["v"], errors="coerce")
    df["date"] = pd.to_datetime(df["date"])
    return df.dropna().set_index("date")["v"]


def yf_close(tickers, period="1y"):
    import yfinance as yf
    df = yf.download(tickers, period=period, progress=False, auto_adjust=False, threads=True)["Close"]
    if isinstance(df, pd.Series):
        df = df.to_frame(tickers[0])
    return df


def macro(http, fut=None):
    """回傳 (表格 DataFrame, 分數, 偏向, 一句話)"""
    rows = []

    def add(item, state, why, note):
        rows.append({"指標": item, "狀態": state, "依據": why, "解讀": note})

    # 1. 流動性：M2 + RRP + TGA（FRED，免金鑰）
    try:
        m2 = fred(http, "M2SL")
        m2_chg = (m2.iloc[-1] / m2.iloc[-4] - 1) * 100            # 近 3 個月
        rrp = fred(http, "RRPONTSYD")
        tga = fred(http, "WTREGEN")
        rrp_chg = rrp.iloc[-1] - rrp[rrp.index <= rrp.index[-1] - pd.Timedelta(days=28)].iloc[-1]
        tga_chg = tga.iloc[-1] - tga[tga.index <= tga.index[-1] - pd.Timedelta(days=28)].iloc[-1]
        pts = (1 if m2_chg > 0.5 else -1 if m2_chg < 0 else 0) + (1 if rrp_chg + tga_chg < 0 else -1 if rrp_chg + tga_chg > 50 else 0)
        st = "多" if pts >= 1 else "空" if pts <= -1 else "中性"
        add("流動性 (M2/RRP/TGA)", st,
            f"M2 近3月 {m2_chg:+.1f}%；RRP+TGA 近4週 {rrp_chg + tga_chg:+,.0f} 億美元",
            "最重要，錢變多股市比較好漲（RRP、TGA 下降代表錢流回市場）")
    except Exception as e:
        add("流動性 (M2/RRP/TGA)", "中性", f"資料抓不到（{type(e).__name__}）", "最重要")

    try:
        px = yf_close(["^IRX", "^TNX", "DX-Y.NYB", "HYG", "IEF", "TWD=X", "^TWII"])
    except Exception:
        px = pd.DataFrame()

    def ser(t):
        return px[t].dropna() if t in px else pd.Series(dtype=float)

    # 2. 利率 / Fed：用 3 個月國庫券殖利率看市場預期
    s = ser("^IRX")
    if len(s) > 60:
        d = s.iloc[-1] - s.iloc[-61]
        add("利率 / Fed", "多" if d < -0.15 else "空" if d > 0.15 else "中性",
            f"3個月國庫券殖利率 {s.iloc[-1]:.2f}%，近3月 {d:+.2f}",
            "往下＝市場預期降息；但要分辨是救市降息還是景氣好")
    # 3. 美元 DXY
    s = ser("DX-Y.NYB")
    if len(s) > 60:
        ma, d = s.tail(60).mean(), (s.iloc[-1] / s.iloc[-21] - 1) * 100
        st = "多" if s.iloc[-1] < ma and d < 0 else "空" if s.iloc[-1] > ma and d > 0 else "中性"
        add("美元 DXY", st, f"DXY {s.iloc[-1]:.1f}，60日線 {ma:.1f}，近1月 {d:+.1f}%", "美元弱，資金比較會流到台股")
    # 4. 美債 10Y
    s = ser("^TNX")
    if len(s) > 20:
        d = s.iloc[-1] - s.iloc[-21]
        add("美債 10Y 殖利率", "多" if d < -0.15 else "空" if d > 0.15 else "中性",
            f"10年債 {s.iloc[-1]:.2f}%，近1月 {d:+.2f}", "殖利率回落對高本益比的科技股有利")
    # 5. 信用利差（用 高收益債 / 公債 比值代替）
    h, i = ser("HYG"), ser("IEF")
    if len(h) > 50 and len(i) > 50:
        r = (h / i).dropna()
        gap = (r.iloc[-1] / r.tail(50).mean() - 1) * 100
        add("信用利差（HYG/IEF）", "多" if gap > 0.5 else "空" if gap < -1 else "中性",
            f"比值在50日均值 {gap:+.1f}%", "比值往下＝信用利差擴大、市場怕風險")
    # 6. 台股：外資台指期
    if fut is not None:
        add("外資台指期部位", "多" if fut > 0 else "空" if fut < -30000 else "中性",
            f"淨 {fut:+,} 口", "外資大量空單通常代表在避險")
    # 7. 台幣
    s = ser("TWD=X")
    if len(s) > 20:
        d = (s.iloc[-1] / s.iloc[-21] - 1) * 100
        add("台幣匯率", "多" if d < -1 else "空" if d > 1 else "中性",
            f"美元/台幣 {s.iloc[-1]:.2f}，近1月 {d:+.1f}%", "台幣升值＝外資匯入；貶值＝外資匯出")

    df = pd.DataFrame(rows)
    score = int((df["狀態"] == "多").sum() - (df["狀態"] == "空").sum()) if not df.empty else 0
    bias = "偏多" if score >= 2 else "偏空" if score <= -2 else "中性"
    g = dict(zip(df["指標"].str.split(" ").str[0], df["狀態"])) if not df.empty else {}
    # 對照「宏觀情境 → 股市」
    if g.get("流動性") == "空" and g.get("美元") == "空" and g.get("美債") == "空":
        scene = "像「縮表／緊縮」：估值高的股票通常先跌"
    elif g.get("利率") == "多" and g.get("信用利差（HYG/IEF）") == "空":
        scene = "像「降息初期＋景氣疑慮」：降息不等於馬上漲，股市可能先跌"
    elif g.get("利率") == "多" and g.get("流動性") == "多":
        scene = "像「降息中期」：資金回流，對股市偏有利"
    elif g.get("利率") == "空" and g.get("美元") == "空":
        scene = "像「高利率、美元強」：類股輪動，挑有獲利的公司"
    else:
        scene = "沒有明確對應的情境，以價格走勢為主"
    tw = ser("^TWII")
    trig = ""
    if len(tw) > 60:
        ma60 = tw.tail(60).mean()
        above = tw.iloc[-1] > ma60
        trig = f"加權指數 {'站上' if above else '跌破'} 60 日線（{ma60:,.0f}）"
        if bias == "偏多" and not above:
            trig += "：宏觀偏多但價格破線，還是以價格為準，先別急著加碼"
        elif bias == "偏空" and above:
            trig += "：宏觀偏空但價格還撐著，持股可以續抱但不追高"
        elif bias == "偏空":
            trig += "：宏觀和價格都偏空，先防守"
        elif bias == "偏多":
            trig += "：宏觀和價格同向偏多"
    pos = {"偏多": "可以正常照推薦操作", "中性": "照推薦操作但金額保守", "偏空": "先防守，減少逆勢抄底"}[bias]
    say = f"宏觀淨分數 {score:+d}（{bias}）→ {pos}。{scene}。" + (trig + "。" if trig else "")
    return df, score, bias, say


# ======================== 技術面體檢 ========================
def swings(s, w=5):
    """找轉折高低點：前後 w 根都比它低（高點）/ 高（低點）"""
    hi, lo = [], []
    v = s.values
    for i in range(w, len(v) - w):
        seg = v[i - w:i + w + 1]
        if v[i] == seg.max():
            hi.append(i)
        if v[i] == seg.min():
            lo.append(i)
    return hi, lo


def tech(code, name, market=""):
    import yfinance as yf
    tk = code + (".TWO" if market == "上櫃" else ".TW")
    h = yf.Ticker(tk).history(period="1y", auto_adjust=False)
    if h.empty and market != "上櫃":
        h = yf.Ticker(code + ".TWO").history(period="1y", auto_adjust=False)
    h = h.dropna(subset=["Close"])
    if len(h) < 80:
        return None
    o, hi_, lo_, c, v = h["Open"], h["High"], h["Low"], h["Close"], h["Volume"]
    px = float(c.iloc[-1])
    out = {"代號": code, "名稱": name, "收盤": round(px, 2)}

    # --- MACD (12,26,9) ---
    dif = c.ewm(span=12, adjust=False).mean() - c.ewm(span=26, adjust=False).mean()
    dea = dif.ewm(span=9, adjust=False).mean()
    hist = dif - dea
    cross = ""
    for k in range(1, 4):
        if hist.iloc[-k] > 0 >= hist.iloc[-k - 1]:
            cross = f"{k-1 and f'{k-1}天前' or '今天'}黃金交叉"; break
        if hist.iloc[-k] < 0 <= hist.iloc[-k - 1]:
            cross = f"{k-1 and f'{k-1}天前' or '今天'}死亡交叉"; break
    trend = ("紅柱" if hist.iloc[-1] > 0 else "綠柱") + ("放大" if abs(hist.iloc[-1]) > abs(hist.iloc[-2]) else "縮小")
    out["MACD"] = (cross + "，" if cross else "") + trend + ("（零軸上）" if dif.iloc[-1] > 0 else "（零軸下）")

    # --- 背離（最近 80 天的轉折點）---
    tail = 80
    hs, ls = swings(hi_.tail(tail)), swings(lo_.tail(tail))
    hidx = [i for i in hs[0]]
    lidx = [i for i in ls[1]]
    base = len(c) - tail
    div = "無"
    if len(lidx) >= 2:
        a, b = lidx[-2] + base, lidx[-1] + base
        if lo_.iloc[b] < lo_.iloc[a] and dif.iloc[b] > dif.iloc[a] and len(c) - b <= 15:
            div = "底背離（股價創低但動能沒創低，可能止跌）"
    if div == "無" and len(hidx) >= 2:
        a, b = hidx[-2] + base, hidx[-1] + base
        if hi_.iloc[b] > hi_.iloc[a] and dif.iloc[b] < dif.iloc[a] and len(c) - b <= 15:
            div = "頂背離（股價創高但動能沒跟上，小心回檔）"
    out["背離"] = div

    # --- 市場結構 HH/HL/LH/LL + BOS/CHoCH ---
    struct = "整理"
    if len(hidx) >= 2 and len(lidx) >= 2:
        h1, h2 = hi_.iloc[hidx[-2] + base], hi_.iloc[hidx[-1] + base]
        l1, l2 = lo_.iloc[lidx[-2] + base], lo_.iloc[lidx[-1] + base]
        if h2 > h1 and l2 > l1:
            struct = "多頭結構（高點、低點都墊高）"
            if px < l2:
                struct += "，但已跌破前低 → 結構轉弱（CHoCH）"
        elif h2 < h1 and l2 < l1:
            struct = "空頭結構（高點、低點都下降）"
            if px > h2:
                struct += f"，但已突破前高 {h2:g} → 可能轉多（CHoCH）"
            else:
                struct += f"，要站回前高 {h2:g} 才算轉強"
        else:
            lo_b, hi_b = min(l1, l2), max(h1, h2)
            if px < lo_b:
                struct = f"整理後跌破區間下緣 {lo_b:g}（區間 {lo_b:g}～{hi_b:g}），偏弱"
            elif px > hi_b:
                struct = f"整理後突破區間上緣 {hi_b:g}，轉強"
            else:
                struct = f"整理（區間 {lo_b:g}～{hi_b:g}）"
    out["結構"] = struct

    # --- 斐波那契（近 120 天最大波段）---
    seg_h, seg_l = hi_.tail(120), lo_.tail(120)
    top, bot = float(seg_h.max()), float(seg_l.min())
    t_i, b_i = seg_h.values.argmax(), seg_l.values.argmin()
    rng = top - bot
    if rng > 0:
        if b_i < t_i:   # 先低後高：上漲後回檔，看支撐
            lv = {r: top - r * rng for r in (0.382, 0.5, 0.618, 0.786)}
            r_now = (top - px) / rng
            zone = ("還在強勢區（回檔不到 0.382）" if r_now < 0.382 else "健康回調區（0.382～0.618）" if r_now <= 0.618
                    else "深度洗盤區（0.618～0.786）" if r_now <= 0.786 else "跌破 0.786，這段漲勢可能失效")
            out["斐波那契"] = (f"從 {bot:.1f} 漲到 {top:.1f} 後回檔 {r_now:.2f}，{zone}；"
                           f"支撐 0.5={lv[0.5]:.1f}、0.618={lv[0.618]:.1f}、0.786={lv[0.786]:.1f}")
        else:           # 先高後低：下跌後反彈，看壓力
            lv = {r: bot + r * rng for r in (0.382, 0.5, 0.618)}
            r_now = (px - bot) / rng
            out["斐波那契"] = (f"從 {top:.1f} 跌到 {bot:.1f}，目前反彈 {r_now:.2f}；"
                           f"壓力 0.382={lv[0.382]:.1f}、0.5={lv[0.5]:.1f}、0.618={lv[0.618]:.1f}")

    # --- 量價 ---
    vr = float(v.iloc[-1] / v.tail(21).iloc[:-1].mean()) if v.tail(21).iloc[:-1].mean() > 0 else 1
    up = c.iloc[-1] >= c.iloc[-2]
    if up and vr >= 1.3:
        vp = f"價漲量增（量 {vr:.1f} 倍）：買盤積極"
    elif up:
        vp = f"價漲量縮（量 {vr:.1f} 倍）：上漲力道普通"
    elif vr >= 1.3:
        vp = f"價跌量增（量 {vr:.1f} 倍）：有人在倒貨，要小心"
    else:
        vp = f"價跌量縮（量 {vr:.1f} 倍）：賣壓不大，比較像休息"
    out["量價"] = vp

    # --- 裸K（最後一根）---
    op, hh, ll, cc = float(o.iloc[-1]), float(hi_.iloc[-1]), float(lo_.iloc[-1]), px
    body, full = abs(cc - op), max(hh - ll, 1e-9)
    upw, dnw = hh - max(cc, op), min(cc, op) - ll
    if body / full >= 0.7:
        k = "長紅K，多方力道強" if cc > op else "長黑K，空方力道強"
    elif upw >= 2 * body and upw / full > 0.5:
        k = "長上影線：上面有賣壓，追高失敗"
    elif dnw >= 2 * body and dnw / full > 0.5:
        k = "長下影線：下面有買盤承接"
    elif body / full < 0.15:
        k = "十字線：多空猶豫，等方向"
    else:
        k = "一般K棒"
    out["K棒"] = k

    # --- 布林通道（20 日、2 倍標準差）---
    bb = bollinger(c, v)
    out["布林"] = bb["文字"]
    out["布林動作"] = bb["動作"]

    # --- 綜合 ---
    sc = (1 if ("多頭結構" in struct and "轉弱" not in struct) or "轉強" in struct else -1 if ("空頭結構" in struct and "轉多" not in struct) or "偏弱" in struct else 0) \
        + (1 if "紅柱" in out["MACD"] else -1) + (1 if "底背離" in div else -1 if "頂背離" in div else 0) \
        + (1 if "價漲量增" in vp else -1 if "價跌量增" in vp else 0) + bb["分數"]
    out["技術面"] = "偏多" if sc >= 2 else "偏空" if sc <= -2 else "中性"
    return out


def bollinger(c, v, n=20, k=2.0):
    """
    布林買賣原則（順勢為主，盤整才做來回）：
    買1 回檔買：中軌向上，股價回到中軌附近（%B 0.35～0.6），或跌破下軌後隔天收回 → 停損放下軌
    買2 突破買：通道先收縮（寬度在近半年最窄 20%），之後帶量（≥1.5 倍）收上上軌 → 停損放中軌
    買3 盤整來回：中軌走平、通道窄時，碰下軌附近才買，碰上軌就賣
    賣1 上軌回落：前一天收在上軌外，今天收回上軌內 → 先賣一部分獲利
    賣2 跌破中軌：收盤跌破中軌且中軌不再上升 → 波段結束，減碼或出場
    賣3 沿下軌走：中軌向下且連 3 天貼著下軌 → 不抄底，持股出場
    """
    ma = c.rolling(n).mean()
    sd = c.rolling(n).std()
    up, lo = ma + k * sd, ma - k * sd
    pb = (c - lo) / (up - lo)
    width = (up - lo) / ma
    px, m, u, l = float(c.iloc[-1]), float(ma.iloc[-1]), float(up.iloc[-1]), float(lo.iloc[-1])
    slope = (ma.iloc[-1] / ma.iloc[-6] - 1) * 100            # 中軌 5 天斜率 %
    mdir = "向上" if slope > 0.5 else "向下" if slope < -0.5 else "走平"
    w_hist = width.tail(120).dropna()
    squeeze_recent = bool((width.iloc[-6:-1] <= w_hist.quantile(0.2)).any()) if len(w_hist) > 40 else False
    narrow = len(w_hist) > 40 and width.iloc[-1] <= w_hist.quantile(0.3)
    vr = float(v.iloc[-1] / v.tail(21).iloc[:-1].mean()) if v.tail(21).iloc[:-1].mean() > 0 else 1
    p, p1 = float(pb.iloc[-1]), float(pb.iloc[-2])
    sig, act, score = "沒有明確訊號", "續抱或觀望", 0
    # 賣出訊號優先檢查（先顧風險）
    if mdir == "向下" and (pb.tail(3) < 0.1).all():
        sig, act, score = "賣3：中軌向下、連 3 天貼著下軌走", "空頭沿下軌，不要抄底；有持股先出場", -2
    elif px < m and p1 >= 0.5 and mdir != "向上":
        sig, act, score = "賣2：收盤跌破中軌，中軌不再上升", f"波段轉弱，減碼或出場（中軌 {m:.1f}）", -1
    elif p1 > 1 and p <= 1:
        sig, act, score = "賣1：昨天衝出上軌、今天收回通道內", "漲多回落，先賣一部分獲利", -1
    elif squeeze_recent and px > u and vr >= 1.5:
        sig, act, score = f"買2：通道收縮後帶量（{vr:.1f} 倍）突破上軌", f"突破買點，停損放中軌 {m:.1f}", 2
    elif mdir == "向上" and p1 < 0 <= p:
        sig, act, score = "買1：跌破下軌後收回、中軌仍向上", f"回檔買點，停損放今天下軌 {l:.1f} 下方", 1
    elif mdir == "向上" and 0.35 <= p <= 0.6:
        sig, act, score = "買1：多頭回檔到中軌附近", f"可分批買，停損放下軌 {l:.1f}", 1
    elif mdir == "走平" and narrow and p <= 0.1:
        sig, act, score = "買3：盤整區碰下軌", f"盤整來回，碰上軌 {u:.1f} 就賣，跌破下軌停損", 1
    elif mdir == "走平" and narrow and p >= 0.9:
        sig, act, score = "賣（盤整）：盤整區碰上軌", "盤整來回，靠近上軌先賣", -1
    elif p > 1:
        sig, act = "股價在上軌外（強勢）", "不追高；有持股可續抱，等收回上軌內再賣一部分"
    elif mdir == "向下" and p < 0.5:
        sig, act = "中軌向下、在中軌之下", "趨勢偏弱，不急著買"
    txt = (f"上軌 {u:.1f}／中軌 {m:.1f}（{mdir}）／下軌 {l:.1f}，位置 %B={p:.2f}"
           + ("，通道剛收縮過" if squeeze_recent else "") + f"；{sig} → {act}")
    return {"文字": txt, "動作": act, "分數": score}


def tech_text(t):
    if not t:
        return ""
    return (f"{t['名稱']}（{t['代號']}）收盤 {t['收盤']:g}｜技術面{t['技術面']}\n"
            f"  結構：{t['結構']}\n  MACD：{t['MACD']}；背離：{t['背離']}\n"
            + (f"  斐波那契：{t['斐波那契']}\n" if t.get("斐波那契") else "")
            + (f"  布林：{t['布林']}\n" if t.get("布林") else "")
            + f"  量價：{t['量價']}\n  K棒：{t['K棒']}")
