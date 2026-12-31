# -*- coding: utf-8 -*-
"""
持股追蹤：每天追蹤自己手上的股票（設定在「持股.csv」）
- 帳面損益、技術位置（均線、支撐壓力、RSI）、警示
- 近 24 小時相關新聞（含題材新聞）與好壞傾向
- 每天記一筆到「持股紀錄.csv」，看得到走勢
- 存成 持股追蹤.xlsx，並同步到 OneDrive 給手機看
"""
import sys, os, re, time, pickle, shutil
from datetime import datetime, timedelta, timezone, date
import numpy as np
import pandas as pd
import warnings
warnings.filterwarnings('ignore')
if sys.platform.startswith('win'):
    try: sys.stdout.reconfigure(encoding='utf-8')
    except: pass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import news as N   # 共用新聞抓取與好壞判斷

TZ = timezone(timedelta(hours=8))
HOLD_FILE = os.path.join(HERE, "持股.csv")
LOG_FILE = os.path.join(HERE, "持股紀錄.csv")


def load_holdings():
    if not os.path.exists(HOLD_FILE):
        pd.DataFrame([{"代號": "2376", "市場": "上市", "名稱": "技嘉", "成本價": 343, "股數": 100, "警示價": 260,
                       "減碼股數": 50, "計畫開始日": "2026-12-07", "底線": 200, "最多等待天數": 10}]) \
            .to_csv(HOLD_FILE, index=False, encoding="utf-8-sig")
    return pd.read_csv(HOLD_FILE, dtype={"代號": str}, encoding="utf-8-sig")


def load_prices(tickers):
    C = None
    try:
        with open(os.path.join(HERE, "price_cache.pkl"), "rb") as f:
            C = pickle.load(f)["data"]["Close"]
    except Exception:
        pass
    import yfinance as yf
    need = [t for t in tickers if C is None or t not in C.columns or C[t].dropna().empty]
    for lst, period in ((need, "1y"), (tickers, "5d")):      # 5d：抓最新價，盤中跑就是盤中價（約延遲 20 分鐘）
        if not lst:
            continue
        try:
            d = yf.download(lst, period=period, auto_adjust=True, progress=False)["Close"]
            if isinstance(d, pd.Series):
                d = d.to_frame(lst[0])
            d.index = pd.to_datetime(d.index)
            if d.index.tz is not None:
                d.index = d.index.tz_localize(None)
            d.index = d.index.normalize()
            C = d if C is None else d.combine_first(C)
        except Exception as e:
            print(f"⚠️ 抓最新股價失敗（改用快取）：{e}")
    return C.sort_index()


def company_news(name, code):
    """抓這檔公司的新聞 + 它所屬題材的新聞"""
    items, seen = [], set()
    queries = [(name, "zh"), (f"{name} {code}", "zh")]
    themes = [kws for kws, lst in N.THEMES.items() if any(c == code for c, _ in lst)]
    for kws in themes:
        queries.append((kws[0], "zh"))
    for q, lang in queries:
        try:
            for it in N.fetch(q, lang)[:30]:
                key = re.sub(r"\s+", "", it["標題"])[:40]
                if key in seen or (it["時間"] and it["時間"] < datetime.now(TZ) - timedelta(hours=24)):
                    continue
                seen.add(key)
                direct = name in it["標題"] or code in it["標題"]
                theme_hit = next((k[0] for k in themes if any(w.lower() in it["標題"].lower() for w in k)), None)
                if not direct and not theme_hit:
                    continue
                s = N.sentiment(it["標題"])
                items.append({"時間": it["時間"].strftime("%m/%d %H:%M") if it["時間"] else "", "來源": it["來源"],
                              "標題": it["標題"], "關聯": "直接提到" if direct else f"題材：{theme_hit}",
                              "傾向": "利多" if s > 0 else "利空" if s < 0 else "中性", "_s": s, "連結": it["連結"]})
        except Exception as e:
            print(f"⚠️ 抓「{q}」新聞失敗：{e}")
        time.sleep(0.5)
    return items


def exit_timing(c, h):
    """減碼時機：計畫賣一部分時，等反彈賣；但跌破前低或等太久就不再等。底線是剩下持股的最後防線"""
    sell = h.get("減碼股數")
    floor = float(h["底線"]) if pd.notna(h.get("底線")) else None
    if pd.isna(sell) or not sell:
        if floor and c.iloc[-1] < floor:
            return "🛑 跌破底線，照計畫出場", f"跌破底線 {floor:g}"
        return "", ""
    start = pd.Timestamp(str(h.get("計畫開始日", c.index[-1].date())))
    wait = int(h["最多等待天數"]) if pd.notna(h.get("最多等待天數")) else 10
    px = float(c.iloc[-1])
    since = c[c.index >= start]
    low = float(since.min()) if len(since) else px
    prior_low = float(c[c.index < start].tail(20).min()) if (c.index < start).any() else low
    break_px = round(min(low, prior_low) * 0.97, 2)          # 再破前低 3% 就不等
    ma10 = float(c.tail(10).mean())
    target = round(max(ma10, low * 1.08), 2)                   # 反彈到 10 日線或從低點反彈 8%
    d = c.diff()
    r14 = float((100 - 100 / (1 + d.clip(lower=0).rolling(14).mean() / (-d.clip(upper=0)).rolling(14).mean())).iloc[-1])
    waited = max(len(since) - 1, 0)
    if floor and px < floor:
        return (f"🛑 跌破底線 {floor:g}：剩下的持股也照計畫全部出場", f"跌破底線 {floor:g}")
    if px < break_px:
        return (f"⚠️ 跌破前低（{break_px:g}），不要再等反彈，建議直接賣出 {int(sell)} 股", "跌破前低")
    if px >= target or r14 >= 50:
        why = f"反彈到 {px:g}（目標 {target:g}）" if px >= target else f"RSI 回升到 {r14:.0f}"
        return (f"✅ 適合減碼：{why}，可以賣出 {int(sell)} 股", "適合減碼")
    if waited >= wait:
        return (f"⏰ 已等 {waited} 個交易日沒有像樣的反彈，照計畫賣出 {int(sell)} 股", "等待期滿")
    return (f"⏳ 等反彈中（第 {waited}/{wait} 天）：漲到 {target:g} 左右就賣 {int(sell)} 股；"
            f"若跌破 {break_px:g} 或等滿 {wait} 天就直接賣", "")


def rsi(c, n=14):
    d = c.diff()
    up, dn = d.clip(lower=0).rolling(n).mean(), (-d.clip(upper=0)).rolling(n).mean()
    return 100 - 100 / (1 + up / dn)


def main():
    print("=" * 64)
    print("💼 持股追蹤")
    print("=" * 64)
    H = load_holdings()
    tickers = [r["代號"] + (".TWO" if str(r.get("市場", "")) == "上櫃" else ".TW") for _, r in H.iterrows()]
    C = load_prices(tickers)
    today = date.today()
    rows, news_rows, notes = [], [], []
    log = pd.read_csv(LOG_FILE, dtype={"代號": str}, encoding="utf-8-sig") if os.path.exists(LOG_FILE) else pd.DataFrame()

    for (_, h), tk in zip(H.iterrows(), tickers):
        name, code = str(h["名稱"]), str(h["代號"])
        cost, sh = float(h["成本價"]), int(h["股數"])
        warn = float(h["警示價"]) if pd.notna(h.get("警示價")) else None
        c = C[tk].dropna() if tk in C.columns else pd.Series(dtype=float)
        if len(c) < 2:
            print(f"⚠️ 抓不到 {name} 的股價")
            continue
        px, prev = float(c.iloc[-1]), float(c.iloc[-2])
        ma20, ma60, ma120 = (float(c.tail(n).mean()) for n in (20, 60, 120))
        hi252 = float(c.tail(252).max())
        r14 = float(rsi(c).iloc[-1])
        pnl = (px - cost) * sh
        items = company_news(name, code)
        score = sum(i["_s"] for i in items)
        pos = sum(1 for i in items if i["_s"] > 0); neg = sum(1 for i in items if i["_s"] < 0)

        trend = ("多頭排列（20>60>120 日線）" if ma20 > ma60 > ma120 else
                 "空頭排列（20<60<120 日線）" if ma20 < ma60 < ma120 else "均線糾結，方向不明")
        alerts = []
        if warn and px < warn:
            alerts.append(f"已跌破你設的警示價 {warn:g}")
        elif warn and px < warn * 1.05:
            alerts.append(f"離警示價 {warn:g} 不到 5%")
        prev_ma60 = float(c.iloc[-61:-1].mean())
        if px < ma60 and prev >= prev_ma60:
            alerts.append("今天跌破 60 日線")
        elif px > ma60 and prev <= prev_ma60:
            alerts.append("今天站回 60 日線")
        if r14 > 70:
            alerts.append("RSI 偏高（短線過熱）")
        elif r14 < 30:
            alerts.append("RSI 偏低（短線超賣）")

        timing, timing_flag = exit_timing(c, h)
        if timing_flag:
            alerts.insert(0, timing_flag)
        rows.append({
            "日期": str(c.index[-1].date()), "代號": code, "名稱": name, "收盤價": round(px, 2),
            "今日漲跌%": round((px / prev - 1) * 100, 2), "成本價": cost, "股數": sh,
            "帳面損益(元)": round(pnl), "報酬率%": round((px / cost - 1) * 100, 2),
            "回到成本還要漲%": round((cost / px - 1) * 100, 2) if px < cost else 0,
            "趨勢": trend, "MA20": round(ma20, 2), "MA60": round(ma60, 2), "MA120": round(ma120, 2),
            "RSI(14)": round(r14, 1), "支撐(20日最低收盤)": round(float(c.tail(20).min()), 2),
            "壓力(60日最高收盤)": round(float(c.tail(60).max()), 2), "距一年高點%": round((px / hi252 - 1) * 100, 1),
            "警示價": warn if warn else "", "警示": "、".join(alerts) if alerts else "無",
            "今日相關新聞": len(items), "利多則數": pos, "利空則數": neg,
            "新聞傾向": "偏多" if score > 0 else "偏空" if score < 0 else "中性",
            "減碼時機": timing,
        })
        for i in sorted(items, key=lambda x: (x["關聯"] != "直接提到", -abs(x["_s"]))):
            news_rows.append({"名稱": name, **{k: v for k, v in i.items() if k != "_s"}})

        # 白話說明
        top = next((i for i in sorted(items, key=lambda x: -abs(x["_s"])) if i["_s"] != 0), None)
        now = datetime.now(TZ)
        intraday = c.index[-1].date() == now.date() and now.weekday() < 5 and (9, 0) <= (now.hour, now.minute) < (13, 30)
        line = (f"{name}{'盤中價（約延遲 20 分鐘）' if intraday else '收盤'} {px:g}（{(px / prev - 1) * 100:+.2f}%），成本 {cost:g}，"
                f"帳面{'賺' if pnl >= 0 else '虧'} {abs(pnl):,.0f} 元（{(px / cost - 1) * 100:+.1f}%）。"
                f"{trend}，RSI {r14:.0f}。")
        if items:
            line += f"相關新聞 {len(items)} 則，利多 {pos}、利空 {neg}"
            line += f"，例如「{N._short(top['標題'])}」。" if top else "。"
        if timing:
            line = timing + "\n" + line
        notes.append(line)

        # 每日紀錄（同一天重跑會覆蓋）
        rec = {"日期": str(today), "代號": code, "名稱": name, "收盤價": round(px, 2), "帳面損益(元)": round(pnl),
               "報酬率%": round((px / cost - 1) * 100, 2), "新聞傾向": rows[-1]["新聞傾向"], "警示": rows[-1]["警示"],
               "減碼時機": timing}
        if not log.empty:
            log = log[~((log["日期"].astype(str) == str(today)) & (log["代號"].astype(str) == code))]
        log = pd.concat([log, pd.DataFrame([rec])], ignore_index=True)

    log = log.sort_values(["日期", "代號"]) if not log.empty else log
    log.to_csv(LOG_FILE, index=False, encoding="utf-8-sig")

    print()
    for x in notes:
        print("📌 " + x)

    out = os.path.join(HERE, "持股追蹤.xlsx")
    try:
        N.save_excel(out, [("今日說明", pd.DataFrame({"今日持股狀況": notes})), ("今日狀況", pd.DataFrame(rows)),
                           ("每日紀錄", log.sort_values("日期", ascending=False) if not log.empty else log),
                           ("相關新聞", pd.DataFrame(news_rows))])
        print("\n📁 已存成 Excel：持股追蹤.xlsx")
        od = N.onedrive_dir()
        if od:
            shutil.copy2(out, os.path.join(od, "持股追蹤_最新.xlsx"))
            with open(os.path.join(od, "持股追蹤_最新.txt"), "w", encoding="utf-8-sig") as f:
                f.write(f"持股追蹤（{datetime.now(TZ).strftime('%m/%d %H:%M')}）\n\n" + "\n\n".join(notes)
                        + "\n\n※ 新聞傾向用關鍵字判斷，不是股價預測。")
            print("📱 已同步到 OneDrive\\飆股推薦")
    except PermissionError:
        print("⚠️ 存檔失敗：請先關掉開著的「持股追蹤.xlsx」")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        print("❌ 程式發生錯誤：")
        traceback.print_exc()
    input("\n👉 按 Enter 關閉視窗...")
