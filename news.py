# -*- coding: utf-8 -*-
"""
新聞影響分析
- 抓取台灣與國際財經新聞（Google News RSS，近 24 小時）
- 找出新聞提到的台股（直接點名的公司 + 國際題材對應的台灣供應鏈）
- 用關鍵字判斷每則新聞是利多還是利空，彙整成每檔股票「偏多 / 偏空」
- 結果存成 新聞影響.xlsx（並同步到 OneDrive 給手機看）

注意：這是「新聞傾向」，用關鍵字粗略判斷，不是股價預測。
"""
import sys, os, re, io, time, html, shutil
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
import xml.etree.ElementTree as ET
from urllib.parse import quote
import pandas as pd
import requests
import warnings
warnings.filterwarnings('ignore')
if sys.platform.startswith('win'):
    try: sys.stdout.reconfigure(encoding='utf-8')
    except: pass

HERE = os.path.dirname(os.path.abspath(__file__))
TZ = timezone(timedelta(hours=8))
HOURS = 24          # 只看最近幾小時的新聞

# ---------- 要抓的新聞（中文：台灣版；英文：國際版） ----------
QUERIES_ZH = ["台股", "台股 個股", "上市櫃 營收", "外資 買超", "外資 賣超", "法說會",
              "輝達", "AI伺服器", "半導體", "蘋果 供應鏈", "記憶體 報價", "Fed 降息",
              "美股 科技股", "油價", "關稅", "航運 運價", "電動車", "重電", "散熱", "低軌衛星"]
QUERIES_EN = ["stock market", "Nvidia", "semiconductor stocks", "TSMC", "Federal Reserve rates",
              "oil prices", "tariffs Taiwan", "Apple suppliers", "memory chip prices"]

# ---------- 國際 / 產業題材 → 相關台股（代號, 方向 +1 同向 / -1 反向） ----------
THEMES = {
    ("輝達", "NVIDIA", "Nvidia", "黃仁勳", "AI伺服器", "AI 伺服器", "AI server", "GB200", "GB300", "Blackwell", "Rubin"):
        [("2330", 1), ("2317", 1), ("2382", 1), ("3231", 1), ("6669", 1), ("2376", 1), ("2356", 1), ("3017", 1), ("2308", 1)],
    ("台積電", "TSMC", "晶圓代工"): [("2330", 1)],
    ("蘋果", "Apple", "iPhone"): [("2330", 1), ("2317", 1), ("3008", 1), ("4938", 1), ("2474", 1)],
    ("半導體", "晶片", "semiconductor", "chipmaker", "chip stocks"): [("2330", 1), ("2303", 1), ("2454", 1), ("3711", 1)],
    ("記憶體", "DRAM", "NAND", "HBM", "memory chip"): [("2408", 1), ("2344", 1), ("2337", 1), ("8299", 1)],
    ("油價", "原油", "oil price", "crude", "OPEC"): [("6505", 1), ("1301", 1), ("2610", -1), ("2618", -1)],
    ("航運", "運價", "貨櫃", "SCFI", "shipping"): [("2603", 1), ("2609", 1), ("2615", 1)],
    ("關稅", "tariff", "出口管制", "export control", "制裁", "sanction"): [("2330", 1), ("2317", 1), ("2454", 1)],
    ("電動車", "特斯拉", "Tesla", "EV "): [("2308", 1), ("3665", 1), ("1536", 1)],
    ("重電", "電網", "power grid", "變壓器"): [("1503", 1), ("1519", 1), ("1513", 1)],
    ("散熱", "液冷", "liquid cooling"): [("3017", 1), ("3324", 1)],
    ("低軌衛星", "衛星", "Starlink", "satellite"): [("2313", 1), ("3491", 1)],
    ("機器人", "humanoid", "robot"): [("2049", 1), ("1590", 1)],
    ("鋼價", "鋼鐵", "steel"): [("2002", 1)],
}

# ---------- 利多 / 利空 關鍵字 ----------
POS = ["大漲", "飆漲", "上漲", "漲停", "創新高", "新高", "利多", "看好", "上修", "調升", "調高", "成長", "增長",
       "優於預期", "超乎預期", "獲利創", "擴產", "接單", "大單", "訂單", "買超", "回升", "反彈", "突破", "強勁",
       "樂觀", "受惠", "加碼", "升評", "目標價上", "營收創", "降息", "翻紅", "收紅", "強攻", "攻上", "噴出",
       "surge", "soar", "jump", "rally", "gain", "beat", "record high", "upgrade", "raise", "strong", "boost", "rebound"]
NEG = ["大跌", "重挫", "暴跌", "下跌", "跌停", "崩", "利空", "看壞", "下修", "調降", "衰退", "減少", "低於預期",
       "不如預期", "虧損", "裁員", "賣超", "疲弱", "警告", "制裁", "禁令", "砍單", "降評", "下滑", "失守", "趨緩",
       "放緩", "升息", "停工", "罰款", "延後", "關稅", "慘綠", "熄火", "拖累", "承壓", "賣壓", "翻黑", "走弱", "殺聲", "跌破",
       "plunge", "slump", "drop", "falls", "tumble", "sink", "miss", "downgrade", "job cuts", "ban", "probe",
       "lawsuit", "weak", "slowdown", "tariff", "sanction", "warning", "loss"]

# 名字太常見、容易誤判的公司名稱，不直接比對
STOP_NAMES = {"中華", "統一", "大同", "台灣", "全國", "國際", "第一", "大成", "大眾", "聯合", "亞洲", "世界", "中興",
              "合作", "光明", "新興", "萬國", "日本", "美國", "中國", "台中", "台南", "高雄", "台北", "宏全", "信義",
              "南港", "東京", "大量", "全新", "正道", "上海", "精華", "新產", "興富發", "華南", "永大", "台新",
              "力士", "海力士", "三星", "富士", "日立", "東芝", "英特", "美光"}
PER_QUERY = 40      # 每個關鍵字只取前幾則（Google 依相關度排序），避免雜訊太多


def load_names():
    f = os.path.join(HERE, "股票清單.csv")
    if os.path.exists(f):
        df = pd.read_csv(f, dtype=str, encoding="utf-8-sig")
        return dict(zip(df["ticker"], df["名稱"]))
    sys.path.insert(0, HERE)
    from backtest import get_tw_stock_list
    return get_tw_stock_list()


def fetch(query, lang):
    if lang == "zh":
        url = (f"https://news.google.com/rss/search?q={quote(query + ' when:1d')}"
               f"&hl=zh-TW&gl=TW&ceid=TW:zh-Hant")
    else:
        url = f"https://news.google.com/rss/search?q={quote(query + ' when:1d')}&hl=en-US&gl=US&ceid=US:en"
    r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
    r.raise_for_status()
    txt = re.sub(rb"[\x00-\x08\x0b\x0c\x0e-\x1f]", b"", r.content)   # 去掉會讓 XML 解析失敗的控制字元
    return parse_rss(txt, lang)


def parse_rss(content, lang):
    root = ET.fromstring(content)
    items = []
    for it in root.iter("item"):
        title = html.unescape(it.findtext("title") or "").strip()
        src = it.findtext("source") or ""
        if src and title.endswith(" - " + src):
            title = title[: -len(" - " + src)]
        try:
            t = parsedate_to_datetime(it.findtext("pubDate")).astimezone(TZ)
        except Exception:
            t = None
        items.append({"時間": t, "來源": src, "標題": title, "連結": it.findtext("link") or "", "語言": lang})
    return items


def sentiment(title):
    low = title.lower()
    p = sum(1 for w in POS if w.lower() in low)
    n = sum(1 for w in NEG if w.lower() in low)
    # 「跌深反彈」「止跌」這類算正面
    if "止跌" in title or "跌深反彈" in title:
        p += 1
    return p - n


def build_matchers(names):
    direct = []
    for tk, nm in names.items():
        code = tk.split(".")[0]
        if code.startswith("00"):            # ETF 不列
            continue
        short = re.sub(r"[-*＊].*$", "", str(nm)).strip()
        if len(short) >= 2 and short not in STOP_NAMES:
            direct.append((short, code, str(nm)))
    direct.sort(key=lambda x: -len(x[0]))      # 長的名字先比，避免「聯發科」被「聯發」吃掉
    return direct


def match_stocks(title, direct, code2name):
    found = {}
    taken = title
    for short, code, nm in direct:
        if short in taken:
            found[code] = (1, "點名")
            taken = taken.replace(short, "□" * len(short))
    for m in re.finditer(r"[（(](\d{4})[)）]", title):   # 標題裡括號中的 4 碼代號，例如 (2330)
        if m.group(1) in code2name and m.group(1) not in found:
            found[m.group(1)] = (1, "點名")
    low = title.lower()
    for kws, lst in THEMES.items():
        if any(k.lower() in low for k in kws):
            for code, sign in lst:
                if code in code2name and code not in found:
                    found[code] = (sign, "題材：" + kws[0])
    return found


def _short(t, n=34):
    t = re.sub(r"\s+", " ", t).strip()
    return t if len(t) <= n else t[:n] + "…"


def write_summary(themes, stocks, code2name):
    """把新聞重點寫成幾句白話"""
    out, used = [], set()
    for name, t in sorted(themes.items(), key=lambda x: -x[1]["則數"])[:4]:
        if t["則數"] < 2:
            continue
        sg = 1 if t["分數"] > 0 else -1 if t["分數"] < 0 else 0
        pool = [x for x in t["新聞"] if (x[0] > 0) == (sg > 0) and x[0] != 0] if sg else t["新聞"]
        top = sorted(pool or t["新聞"], key=lambda x: -abs(x[0]))[0][1]
        same = [code2name.get(c, c) for c, sg in t["股票"].items() if sg > 0][:4]
        rev = [code2name.get(c, c) for c, sg in t["股票"].items() if sg < 0][:3]
        if t["分數"] > 0:
            line = f"{name}消息偏正面（{t['則數']} 則），{'、'.join(same)}可留意"
            if rev:
                line += f"；{'、'.join(rev)}反而不利"
        elif t["分數"] < 0:
            line = f"{name}消息偏負面（{t['則數']} 則），{'、'.join(same)}可能受壓"
            if rev:
                line += f"；{'、'.join(rev)}反而受惠"
        else:
            line = f"{name}好壞消息都有（{t['則數']} 則），方向不明"
        out.append(f"{line}。代表新聞：「{_short(top)}」")
        used.add(top)
    named = stocks[stocks["關聯方式"].str.contains("點名")] if not stocks.empty else stocks
    n = 0
    for _, r in named.iterrows():
        if r["新聞分數"] == 0 or r["最相關新聞"] in used or n >= 4:
            continue
        word = "利多" if r["新聞分數"] > 0 else "利空"
        out.append(f"{r['名稱']}（{r['代號']}）{word}：「{_short(r['最相關新聞'])}」")
        used.add(r["最相關新聞"]); n += 1
    return out or ["今天沒有明顯和台股相關的新聞。"]


def onedrive_dir():
    od = os.environ.get("OneDrive") or os.environ.get("OneDriveConsumer")
    if not od or not os.path.isdir(od):
        return None
    d = os.path.join(od, "飆股推薦")
    os.makedirs(d, exist_ok=True)
    return d


def save_excel(path, sheets):
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    red, green = Font(color="C00000", bold=True), Font(color="008000", bold=True)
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
                width = max([len(str(col))] + [len(str(v)) for v in df[col].head(200)]) * 1.4 + 2
                ws.column_dimensions[get_column_letter(i)].width = min(max(width, 8), 70)
                if col in ("判斷", "傾向"):
                    for (cell,) in ws.iter_rows(min_row=2, min_col=i, max_col=i):
                        v = str(cell.value or "")
                        cell.font = red if "多" in v else green if "空" in v else Font()


def main():
    print("=" * 64)
    print("📰 新聞影響分析：近 24 小時台灣 + 國際財經新聞")
    print("=" * 64)
    names = load_names()
    code2name = {tk.split(".")[0]: nm for tk, nm in names.items()}
    direct = build_matchers(names)

    news, seen = [], set()
    for q, lang in [(q, "zh") for q in QUERIES_ZH] + [(q, "en") for q in QUERIES_EN]:
        try:
            for it in fetch(q, lang)[:PER_QUERY]:
                key = re.sub(r"\s+", "", it["標題"])[:40]
                if key in seen:
                    continue
                if it["時間"] and it["時間"] < datetime.now(TZ) - timedelta(hours=HOURS):
                    continue
                seen.add(key)
                news.append(it)
        except Exception as e:
            print(f"⚠️ 抓取「{q}」失敗：{e}")
        time.sleep(0.5)
    print(f"📥 共抓到 {len(news)} 則新聞")

    rows, impact, themes = [], {}, {}
    for it in news:
        s = sentiment(it["標題"])
        hits = match_stocks(it["標題"], direct, code2name)
        for why in {w for _, w in hits.values() if w.startswith("題材：")}:
            t = themes.setdefault(why[3:], {"分數": 0, "則數": 0, "新聞": [], "股票": {}})
            t["分數"] += s; t["則數"] += 1; t["新聞"].append((s, it["標題"]))
            for code, (sign, w) in hits.items():
                if w == why:
                    t["股票"][code] = sign
        tone = "利多" if s > 0 else "利空" if s < 0 else "中性"
        rel = []
        for code, (sign, why) in hits.items():
            eff = s * sign
            rel.append(f"{code}{code2name.get(code, '')}" + ("(反向)" if sign < 0 else ""))
            d = impact.setdefault(code, {"多": 0, "空": 0, "中": 0, "分數": 0, "新聞": [], "原因": set()})
            d["分數"] += eff
            d["多" if eff > 0 else "空" if eff < 0 else "中"] += 1
            d["原因"].add(why)
            d["新聞"].append((eff, it["標題"], it["連結"]))
        if hits:
            rows.append({"時間": it["時間"].strftime("%m/%d %H:%M") if it["時間"] else "", "來源": it["來源"],
                         "標題": it["標題"], "傾向": tone, "相關股票": "、".join(rel), "連結": it["連結"]})

    stock_rows = []
    for code, d in impact.items():
        total = d["多"] + d["空"] + d["中"]
        verdict = "偏多（可能漲）" if d["分數"] > 0 else "偏空（可能跌）" if d["分數"] < 0 else "中性"
        sgn = 1 if d["分數"] > 0 else -1 if d["分數"] < 0 else 0
        match = [x for x in d["新聞"] if (x[0] > 0 and sgn > 0) or (x[0] < 0 and sgn < 0)] or d["新聞"]
        top = sorted(match, key=lambda x: -abs(x[0]))[0]
        stock_rows.append({"代號": code, "名稱": code2name.get(code, ""), "判斷": verdict,
                           "新聞分數": d["分數"], "相關新聞數": total, "利多則數": d["多"], "利空則數": d["空"],
                           "關聯方式": "、".join(sorted(d["原因"])), "最相關新聞": top[1], "連結": top[2]})
    stocks = pd.DataFrame(stock_rows)
    if not stocks.empty:
        stocks["_a"] = stocks["新聞分數"].abs()
        stocks = stocks.sort_values(["_a", "相關新聞數"], ascending=False).drop(columns="_a").reset_index(drop=True)
    newsdf = pd.DataFrame(rows)
    summary = write_summary(themes, stocks, code2name)
    note = pd.DataFrame([
        ("更新時間", datetime.now(TZ).strftime("%Y-%m-%d %H:%M")),
        ("新聞範圍", f"最近 {HOURS} 小時，Google 新聞（台灣中文 + 美國英文）"),
        ("怎麼判斷", "標題裡出現利多字（大漲、創新高、上修、接單…）加分，利空字（重挫、下修、砍單、關稅…）減分"),
        ("怎麼對應股票", "①標題直接點名的上市櫃公司 ②國際題材對應的台灣供應鏈（例如輝達→台積電、鴻海、廣達）"),
        ("反向", "部分題材對某些股票是反向影響，例如油價上漲對航空股是利空，表格會標示(反向)"),
        ("重要提醒", "這只是用關鍵字粗略判斷新聞的傾向，不是股價預測；新聞常常已經反映在股價上，請自行判斷。"),
    ], columns=["項目", "說明"])

    print()
    print("📝 今日新聞重點：")
    for i, x in enumerate(summary, 1):
        print(f"   {i}. {x}")
    print()
    if stocks.empty:
        print("（沒有找到和台股相關的新聞）")
    else:
        print("📊 新聞影響最大的股票：")
        for _, r in stocks.head(15).iterrows():
            print(f"   {r['代號']:<5} {r['名稱']:<8} {r['判斷']:<10} 分數 {r['新聞分數']:+d}  "
                  f"（{r['相關新聞數']} 則）  {r['最相關新聞'][:40]}")

    out = os.path.join(HERE, "新聞影響.xlsx")
    try:
        save_excel(out, [("重點摘要", pd.DataFrame({"今日新聞重點": summary})),
                         ("個股影響", stocks), ("新聞列表", newsdf), ("說明", note)])
        print(f"\n📁 已存成 Excel：新聞影響.xlsx")
        od = onedrive_dir()
        if od:
            shutil.copy2(out, os.path.join(od, "新聞影響_最新.xlsx"))
            lines = [f"今日新聞重點（{datetime.now(TZ).strftime('%m/%d %H:%M')}）", ""]
            lines += [f"{i}. {x}" for i, x in enumerate(summary, 1)]
            lines += ["", "偏多：" + "、".join(stocks[stocks["新聞分數"] > 0].head(8)["名稱"]),
                      "偏空：" + "、".join(stocks[stocks["新聞分數"] < 0].head(8)["名稱"])]
            lines += ["", "※ 用關鍵字判斷新聞傾向，不是股價預測。"]
            with open(os.path.join(od, "新聞影響_最新.txt"), "w", encoding="utf-8-sig") as f:
                f.write("\n".join(lines))
            print("📱 已同步到 OneDrive\\飆股推薦")
    except PermissionError:
        print("⚠️ 存檔失敗：請先關掉開著的「新聞影響.xlsx」")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        print("❌ 程式發生錯誤：")
        traceback.print_exc()
    input("\n👉 按 Enter 關閉視窗...")
