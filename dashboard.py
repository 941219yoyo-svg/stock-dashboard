# -*- coding: utf-8 -*-
"""
每日儀表板：把所有結果整理成一頁，電腦、手機都能看
1. 美股盤後匯整（昨晚美股、費半、輝達、台積電ADR、VIX、美債、匯率）＋ 今天台股開盤氣氛
2. 大盤籌碼（三大法人買賣超、融資融券、外資台指期淨部位、持股/推薦股的法人動向）
3. 串接前面的程式：明日推薦、持股追蹤、新聞重點、個股研究、模擬損益
輸出：儀表板.html（電腦點兩下開）＋ OneDrive\\飆股推薦\\儀表板.html、儀表板_最新.png（手機看圖最方便）
"""
import sys, os, re, io, json, glob, shutil, subprocess, html, time
import urllib.request, urllib.parse, ssl
from datetime import datetime, timedelta, timezone
import pandas as pd
import macro_tech as mt
import warnings
warnings.filterwarnings('ignore')
if sys.platform.startswith('win'):
    try: sys.stdout.reconfigure(encoding='utf-8')
    except: pass

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
TZ = timezone(timedelta(hours=8))
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36"}

US = [  # 代號, 中文名稱, 分組
    ("^GSPC", "標普500", "指數"), ("^IXIC", "那斯達克", "指數"), ("^DJI", "道瓊", "指數"),
    ("^SOX", "費城半導體", "指數"), ("^VIX", "恐慌指數VIX", "風險"), ("^TNX", "美國10年債殖利率", "風險"),
    ("NVDA", "輝達", "個股"), ("TSM", "台積電ADR", "個股"), ("AMD", "AMD", "個股"),
    ("AVGO", "博通", "個股"), ("MSFT", "微軟", "個股"), ("AAPL", "蘋果", "個股"),
    ("TWD=X", "美元/台幣", "風險"), ("^TWII", "台股加權指數", "台股"),
]


# 證交所憑證少了一個欄位，新版 Python 的「嚴格模式」會擋；只關掉嚴格模式，憑證照樣驗證
SSL_CTX = ssl.create_default_context()
SSL_CTX.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)


def http(url, data=None, timeout=20):
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode() if data else None, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout, context=SSL_CTX) as r:
        return r.read()


def num(x):
    try:
        return float(str(x).replace(",", "").strip())
    except Exception:
        return None


# ---------------- 1. 美股盤後 ----------------
def us_market():
    import yfinance as yf
    rows = []
    try:
        df = yf.download([t for t, _, _ in US], period="10d", progress=False, auto_adjust=False, threads=True)["Close"]
    except Exception as e:
        print(f"   ⚠️ 美股資料抓取失敗：{e}")
        return pd.DataFrame(), "美股資料暫時抓不到"
    for t, name, grp in US:
        if t not in df:
            continue
        s = df[t].dropna()
        if len(s) < 2:
            continue
        last, prev = float(s.iloc[-1]), float(s.iloc[-2])
        rows.append({"分組": grp, "名稱": name, "代號": t, "收盤": round(last, 2),
                     "漲跌%": round((last / prev - 1) * 100, 2), "日期": s.index[-1].strftime("%m/%d")})
    us = pd.DataFrame(rows)
    return us, us_verdict(us)


def us_verdict(us):
    if us.empty:
        return "美股資料暫時抓不到"
    g = dict(zip(us["名稱"], us["漲跌%"]))
    score = 0
    for k, w in (("費城半導體", 2), ("台積電ADR", 2), ("那斯達克", 1), ("輝達", 1)):
        v = g.get(k)
        if v is not None:
            score += w * (1 if v > 0.5 else -1 if v < -0.5 else 0)
    vix = g.get("恐慌指數VIX")
    parts = []
    for k in ("費城半導體", "台積電ADR", "輝達", "那斯達克"):
        if k in g:
            parts.append(f"{k}{g[k]:+.1f}%")
    mood = "偏多，開盤可能走高" if score >= 3 else "偏空，開盤可能走低" if score <= -3 else "多空不明，看開盤後走勢"
    now = datetime.now(TZ)
    day = "今天" if now.weekday() < 5 and now.hour < 14 else "下個交易日"
    txt = f"上個交易日美股：{'、'.join(parts)}，{day}台股{mood}。"
    if vix is not None and vix > 10:
        txt += f"VIX 大漲 {vix:.0f}%，市場在避險，別追高。"
    if g.get("美元/台幣") is not None and g["美元/台幣"] > 0.5:
        txt += "台幣走貶，外資可能續賣。"
    return txt


# ---------------- 2. 大盤籌碼 ----------------
def twse_json(path, day, extra=""):
    url = f"https://www.twse.com.tw/rwd/zh/{path}?response=json&{extra}&date={day:%Y%m%d}&dayDate={day:%Y%m%d}"
    j = json.loads(http(url).decode("utf-8"))
    return j if j.get("stat") == "OK" else None


def last_trading(path, extra=""):
    d = datetime.now(TZ)
    if d.hour < 15:            # 盤後資料大約 15:00~16:00 才出來
        d -= timedelta(days=1)
    for _ in range(8):
        if d.weekday() < 5:
            try:
                j = twse_json(path, d, extra)
                if j:
                    return d, j
            except Exception:
                pass
            time.sleep(0.5)
        d -= timedelta(days=1)
    return None, None


def institutional():
    d, j = last_trading("fund/BFI82U", "type=day")
    if not j:
        return None, pd.DataFrame()
    out = {}
    for r in j["data"]:
        name, net = r[0], num(r[3])
        if net is None:
            continue
        key = "外資" if "外資" in name else "投信" if "投信" in name else "自營商" if "自營" in name else "合計" if "合計" in name else name
        out[key] = out.get(key, 0) + net / 1e8
    df = pd.DataFrame([{"身份": k, "買賣超(億)": round(v, 1)} for k, v in out.items()])
    return d, df


def margin(day):
    try:
        j = twse_json("marginTrading/MI_MARGN", day, "selectType=MS")
    except Exception:
        j = None
    if not j:
        return {}
    rows = []
    for t in j.get("tables", []):
        rows += t.get("data", [])
    rows += j.get("creditList", []) + j.get("data", [])
    res = {}
    for r in rows:
        if not r:
            continue
        if "融資金額" in str(r[0]):
            res["融資餘額(億)"] = round(num(r[-1]) / 1e5, 1)
            res["融資增減(億)"] = round((num(r[-1]) - num(r[-2])) / 1e5, 1)
        elif str(r[0]).startswith("融券"):
            res["融券餘額(張)"] = int(num(r[-1]))
            res["融券增減(張)"] = int(num(r[-1]) - num(r[-2]))
    return res


def stock_inst(day, codes):
    try:
        j = twse_json("fund/T86", day, "selectType=ALLBUT0999")
    except Exception:
        j = None
    if not j:
        return pd.DataFrame()
    f = j["fields"]
    def col(*keys):
        for i, x in enumerate(f):
            if all(k in x for k in keys):
                return i
        return None
    ic, ifo, iit, iall = col("代號"), col("外陸資買賣超"), col("投信買賣超"), col("三大法人買賣超")
    rows = []
    for r in j["data"]:
        c = str(r[ic]).strip()
        if c in codes:
            rows.append({"代號": c, "名稱": codes[c],
                         "外資(張)": round(num(r[ifo]) / 1000) if ifo is not None else None,
                         "投信(張)": round(num(r[iit]) / 1000) if iit is not None else None,
                         "三大法人(張)": round(num(r[iall]) / 1000) if iall is not None else None})
    return pd.DataFrame(rows)


def taifex_foreign(day):
    """外資台指期未平倉淨口數（期交所），抓不到就略過"""
    for back in range(6):
        d = day - timedelta(days=back)
        if d.weekday() >= 5:
            continue
        try:
            raw = http("https://www.taifex.com.tw/cht/3/futContractsDateDown",
                       {"queryStartDate": f"{d:%Y/%m/%d}", "queryEndDate": f"{d:%Y/%m/%d}", "commodityId": "TXF"})
            text = raw.decode("big5", errors="ignore")
            df = pd.read_csv(io.StringIO(text))
            df.columns = [str(c).strip() for c in df.columns]
            who = [c for c in df.columns if "身份" in c or "身分" in c][0]
            net = [c for c in df.columns if "未平倉" in c and "淨額" in c and "口數" in c][0]
            r = df[df[who].astype(str).str.contains("外資")]
            if len(r):
                return int(num(r[net].iloc[0]))
        except Exception:
            pass
    return None


def chips(codes):
    d, inst = institutional()
    if d is None:
        return None, pd.DataFrame(), {}, None, pd.DataFrame(), "籌碼資料暫時抓不到（證交所可能還沒更新）"
    m = margin(d)
    fut = taifex_foreign(d)
    st = stock_inst(d, codes)
    g = dict(zip(inst["身份"], inst["買賣超(億)"])) if not inst.empty else {}
    parts = []
    if "外資" in g:
        parts.append(f"外資{'買' if g['外資'] >= 0 else '賣'}超 {abs(g['外資']):.0f} 億")
    if "投信" in g:
        parts.append(f"投信{'買' if g['投信'] >= 0 else '賣'}超 {abs(g['投信']):.0f} 億")
    if "融資增減(億)" in m:
        parts.append(f"融資{'增加' if m['融資增減(億)'] >= 0 else '減少'} {abs(m['融資增減(億)']):.0f} 億")
    if fut is not None:
        parts.append(f"外資台指期{'淨多' if fut >= 0 else '淨空'} {abs(fut):,} 口")
    txt = "，".join(parts) + "。"
    if g.get("外資", 0) < -100 and m.get("融資增減(億)", 0) > 0:
        txt += "外資大賣、散戶融資還在加，籌碼偏亂，小心續跌。"
    elif g.get("外資", 0) > 100 and m.get("融資增減(億)", 0) < 0:
        txt += "外資買、融資減，籌碼變乾淨，偏正面。"
    if fut is not None and fut < -30000:
        txt += "外資期貨空單偏多，代表他們在避險。"
    return d, inst, m, fut, st, txt


# ---------------- 3. 串接前面的程式 ----------------
def od_dir():
    try:
        import news as N
        return N.onedrive_dir()
    except Exception:
        return None


def read_txt(name):
    for d in (od_dir(), HERE):
        if d:
            p = os.path.join(d, name)
            if os.path.exists(p):
                with open(p, encoding="utf-8-sig", errors="ignore") as f:
                    return f.read().strip(), datetime.fromtimestamp(os.path.getmtime(p), TZ)
    return "", None


def watch_markets():
    lst = []
    hf = os.path.join(HERE, "持股.csv")
    if os.path.exists(hf):
        h = pd.read_csv(hf, dtype={"代號": str}, encoding="utf-8-sig")
        lst += [(r["代號"], r["名稱"], str(r.get("市場", "")), "持股") for _, r in h.iterrows()]
    _, rec = watchlist()
    if not rec.empty:
        lst += [(r["代號"], r["名稱"], str(r.get("市場", "")), "推薦") for _, r in rec.iterrows()]
    seen, out = set(), []
    for x in lst:
        if x[0] not in seen:
            seen.add(x[0]); out.append(x)
    return out


def watchlist():
    codes = {}
    hf = os.path.join(HERE, "持股.csv")
    if os.path.exists(hf):
        h = pd.read_csv(hf, dtype={"代號": str}, encoding="utf-8-sig")
        codes.update(dict(zip(h["代號"], h["名稱"])))
    files = sorted(glob.glob(os.path.join(HERE, "明日推薦_*.xlsx")))
    files = [f for f in files if "最新" not in f]
    rec = pd.DataFrame()
    if files:
        try:
            rec = pd.read_excel(files[-1], sheet_name="明日推薦", dtype={"代號": str})
            codes.update(dict(zip(rec["代號"], rec["名稱"])))
        except Exception:
            pass
    return codes, rec


def sim_summary():
    p = os.path.join(HERE, "模擬結果.xlsx")
    if not os.path.exists(p):
        return pd.DataFrame()
    try:
        return pd.read_excel(p, sheet_name="總結")
    except Exception:
        return pd.DataFrame()


# ---------------- 輸出 HTML ----------------
CSS = """
*{box-sizing:border-box}body{margin:0;background:#0f1115;color:#e6e6e6;font-family:"Microsoft JhengHei","PingFang TC","Noto Sans TC",sans-serif;font-size:15px}
.wrap{max-width:900px;margin:0 auto;padding:14px}
h1{font-size:22px;margin:4px 0 2px}.sub{color:#8b93a1;font-size:13px;margin-bottom:12px}
.card{background:#181b22;border:1px solid #262b35;border-radius:12px;padding:14px;margin-bottom:12px}
.card h2{font-size:17px;margin:0 0 8px;display:flex;justify-content:space-between;align-items:baseline}
.card h2 small{color:#8b93a1;font-weight:normal;font-size:12px}
.say{background:#11141a;border-left:3px solid #4c8dff;padding:8px 10px;border-radius:6px;line-height:1.6;margin-bottom:10px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(130px,1fr));gap:8px}
.tile{background:#11141a;border-radius:8px;padding:8px}.tile .n{color:#8b93a1;font-size:12px}.tile .v{font-size:18px;font-weight:bold}
.up{color:#ff5a5a}.dn{color:#2ecc71}.flat{color:#c9c9c9}
table{width:100%;border-collapse:collapse;font-size:14px}th,td{padding:6px 4px;border-bottom:1px solid #262b35;text-align:right}
th{color:#8b93a1;font-weight:normal}td:first-child,th:first-child{text-align:left}
pre{white-space:pre-wrap;word-break:break-word;margin:0;font-family:inherit;line-height:1.6;font-size:14px}
details summary{cursor:pointer;color:#8bb4ff;margin-top:6px}
.foot{color:#6b7280;font-size:12px;text-align:center;margin:10px 0 20px}
"""


def cls(v):
    return "up" if v is not None and v > 0 else "dn" if v is not None and v < 0 else "flat"


def tiles(items):
    return '<div class="grid">' + "".join(
        f'<div class="tile"><div class="n">{html.escape(n)}</div><div class="v {c}">{html.escape(v)}</div>'
        + (f'<div class="n {c}">{html.escape(s)}</div>' if s else "") + "</div>" for n, v, s, c in items) + "</div>"


def table(df):
    if df is None or df.empty:
        return ""
    h = "<table><tr>" + "".join(f"<th>{html.escape(str(c))}</th>" for c in df.columns) + "</tr>"
    for _, r in df.iterrows():
        h += "<tr>"
        for c in df.columns:
            v = r[c]
            if isinstance(v, (int, float)) and pd.notna(v):
                k = cls(v) if any(x in str(c) for x in ("%", "張", "億", "損益", "差距")) else ""
                h += f'<td class="{k}">{v:,.2f}'.rstrip("0").rstrip(".") + "</td>" if isinstance(v, float) else f'<td class="{k}">{v:,}</td>'
            else:
                h += f"<td>{html.escape('' if pd.isna(v) else str(v))}</td>"
        h += "</tr>"
    return h + "</table>"


def text_card(title, txt, when, keep=6):
    if not txt:
        return ""
    lines = [l for l in txt.splitlines()]
    head, rest = "\n".join(lines[:keep]), "\n".join(lines[keep:])
    stamp = when.strftime("%m/%d %H:%M") if when else ""
    body = f"<pre>{html.escape(head)}</pre>"
    if rest.strip():
        body += f"<details><summary>看全部</summary><pre>{html.escape(rest)}</pre></details>"
    return f'<div class="card"><h2>{title}<small>{stamp}</small></h2>{body}</div>'


def build_html(us, us_txt, cd, inst, m, fut, st, chip_txt, rec, sim, mac=None, techs=None):
    now = datetime.now(TZ)
    out = [f'<!DOCTYPE html><html lang="zh-Hant"><head><meta charset="utf-8">'
           f'<meta name="viewport" content="width=device-width,initial-scale=1"><title>每日股市儀表板</title>'
           f'<style>{CSS}</style></head><body><div class="wrap">'
           f'<h1>📊 每日股市儀表板</h1><div class="sub">更新時間 {now:%Y/%m/%d %H:%M}　｜　依公開資料整理，不是投資建議</div>']

    # 美股
    if not us.empty:
        items = [(r["名稱"], f'{r["收盤"]:,.2f}'.rstrip("0").rstrip("."), f'{r["漲跌%"]:+.2f}%', cls(r["漲跌%"]))
                 for _, r in us.iterrows()]
        out.append(f'<div class="card"><h2>🇺🇸 美股盤後匯整<small>{us["日期"].iloc[0]} 收盤</small></h2>'
                   f'<div class="say">{html.escape(us_txt)}</div>{tiles(items)}</div>')
    else:
        out.append(f'<div class="card"><h2>🇺🇸 美股盤後匯整</h2><div class="say">{html.escape(us_txt)}</div></div>')

    # 籌碼
    if cd is not None:
        items = [(r["身份"], f'{r["買賣超(億)"]:+.1f} 億', "", cls(r["買賣超(億)"])) for _, r in inst.iterrows()]
        if "融資增減(億)" in m:
            items.append(("融資餘額", f'{m["融資餘額(億)"]:,.0f} 億', f'{m["融資增減(億)"]:+.1f} 億', cls(m["融資增減(億)"])))
        if "融券增減(張)" in m:
            items.append(("融券餘額", f'{m["融券餘額(張)"]:,} 張', f'{m["融券增減(張)"]:+,} 張', cls(m["融券增減(張)"])))
        if fut is not None:
            items.append(("外資台指期淨部位", f"{fut:+,} 口", "", cls(fut)))
        st_html = f"<div style='margin-top:10px'><b>持股與推薦股的法人動向</b>{table(st)}</div>" if not st.empty else ""
        out.append(f'<div class="card"><h2>🏦 大盤籌碼<small>{cd:%m/%d} 盤後</small></h2>'
                   f'<div class="say">{html.escape(chip_txt)}</div>{tiles(items)}{st_html}</div>')
    else:
        out.append(f'<div class="card"><h2>🏦 大盤籌碼</h2><div class="say">{html.escape(chip_txt)}</div></div>')

    # 宏觀快判
    if mac is not None:
        mdf, score, bias, say = mac
        rows = "".join(
            f'<tr><td>{html.escape(r["指標"])}</td><td style="white-space:nowrap" class="{ {"多": "up", "空": "dn"}.get(r["狀態"], "flat") }"><b>{r["狀態"]}</b></td>'
            f'<td style="text-align:left">{html.escape(r["依據"])}</td></tr>' for _, r in mdf.iterrows())
        out.append(f'<div class="card"><h2>🌐 宏觀快判<small>淨分數 {score:+d}・{bias}</small></h2>'
                   f'<div class="say">{html.escape(say)}</div><table><tr><th>指標</th><th>狀態</th><th style="text-align:left">依據</th></tr>{rows}</table>'
                   f'<div class="sub" style="margin-top:6px">宏觀是風向，價格是扳機；這是方向框架，不是進出場訊號</div></div>')
    # 技術面
    if techs:
        body = "".join(f"<pre>{html.escape(mt.tech_text(t))}</pre><div style='height:10px'></div>" for t in techs)
        out.append(f'<div class="card"><h2>📐 技術面體檢<small>結構・MACD・斐波那契・量價・K棒</small></h2>{body}</div>')

    # 串接
    if os.environ.get("PUBLIC_SITE") != "1":          # 公開網頁不放持股成本
        t, w = read_txt("持股追蹤_最新.txt"); out.append(text_card("💼 持股追蹤", t, w, 8))
    t, w = read_txt("明日推薦_最新.txt"); out.append(text_card("⭐ 今日推薦", t, w, 10))
    t, w = read_txt("當沖計畫_最新.txt"); out.append(text_card("⚡ 當沖計畫（紙上模擬）", t, w, 12))
    t, w = read_txt("新聞影響_最新.txt"); out.append(text_card("📰 新聞重點", t, w, 8))
    t, w = read_txt("個股研究_最新.txt"); out.append(text_card("🔍 個股研究", t, w, 6))
    if not sim.empty:
        keep = [c for c in sim.columns if any(k in str(c) for k in ("期間", "天數", "投入", "損益", "報酬", "勝率", "獲利因子"))][:7]
        out.append(f'<div class="card"><h2>🧪 模擬損益（11/18 起）</h2>{table(sim[keep] if keep else sim)}</div>')
    foot = ("雲端每天自動更新（GitHub）" if os.environ.get("PUBLIC_SITE") == "1"
            else "電腦：D:\\stock\\儀表板.html　手機：OneDrive › 飆股推薦 › 儀表板_最新.png")
    out.append(f'<div class="foot">{foot}</div></div></body></html>')
    return "\n".join(x for x in out if x)


def edge_png(html_path, png_path, height):
    for exe in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
                r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"):
        if os.path.exists(exe):
            try:
                if os.path.exists(png_path):
                    os.remove(png_path)
                subprocess.run([exe, "--headless=new", "--disable-gpu", "--hide-scrollbars",
                                "--force-device-scale-factor=2", f"--window-size=520,{height}",
                                f"--screenshot={png_path}", "file:///" + html_path.replace("\\", "/")],
                               timeout=60, capture_output=True)
                return os.path.exists(png_path)
            except Exception as e:
                print(f"   ⚠️ 截圖失敗：{e}")
    return False


def desktop_dir():
    try:
        import winreg
        k = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders")
        p = os.path.expandvars(winreg.QueryValueEx(k, "Desktop")[0])
        if os.path.isdir(p):
            return p
    except Exception:
        pass
    p = os.path.join(os.path.expanduser("~"), "Desktop")
    return p if os.path.isdir(p) else None


def to_desktop(hp):
    """桌面放一份最新的儀表板，再放一個「更新股市儀表板」捷徑"""
    d = desktop_dir()
    if not d:
        return None
    dst = os.path.join(d, "股市儀表板.html")
    shutil.copy2(hp, dst)
    bat = os.path.join(d, "更新股市儀表板.bat")
    if not os.path.exists(bat):
        with open(bat, "w", encoding="ascii", newline="") as f:
            f.write("@echo off\r\necho Updating dashboard, please wait about 1 minute...\r\n"
                    f"cd /d {HERE}\r\necho.| py dashboard.py --open\r\n")
    return dst


def main():
    print("=" * 64)
    print("📊 每日儀表板：美股盤後、大盤籌碼、串接所有結果")
    print("=" * 64)
    codes, rec = watchlist()
    print("   抓美股...")
    us, us_txt = us_market()
    print("   抓證交所籌碼...")
    try:
        cd, inst, m, fut, st, chip_txt = chips(codes)
    except Exception as e:
        cd, inst, m, fut, st, chip_txt = None, pd.DataFrame(), {}, None, pd.DataFrame(), f"籌碼資料抓取失敗：{e}"
    print("   宏觀快判...")
    try:
        mac = mt.macro(http, fut)
    except Exception as e:
        print(f"   ⚠️ 宏觀快判失敗：{e}"); mac = None
    print("   技術面體檢...")
    techs = []
    for code, name, market, src in watch_markets():
        try:
            t = mt.tech(code, name, market)
            if t:
                t["名稱"] = f"【{src}】{name}"
                techs.append(t)
        except Exception as e:
            print(f"   ⚠️ {name} 技術面失敗：{e}")
    sim = sim_summary()
    page = build_html(us, us_txt, cd, inst, m, fut, st, chip_txt, rec, sim, mac, techs)
    if mac:
        print("🌐 " + mac[3])
    for t in techs:
        print("📐 " + mt.tech_text(t).splitlines()[0])
    print("\n🇺🇸 " + us_txt)
    print("🏦 " + chip_txt)
    hp = os.path.join(HERE, "儀表板.html")
    with open(hp, "w", encoding="utf-8") as f:
        f.write(page)
    print("\n📁 已存成：D:\\stock\\儀表板.html（電腦點兩下就能開）")
    pp = os.path.join(HERE, "儀表板_最新.png")
    height = 900 + page.count('class="tile"') * 25 + page.count("<tr>") * 32 + page.count("\n", page.find("<pre>")) * 14
    ok = edge_png(hp, pp, 8000)
    if ok:
        try:                       # 把下面多出來的空白背景裁掉
            try:
                from PIL import Image
            except ImportError:
                subprocess.run([sys.executable, "-m", "pip", "install", "-q", "pillow"], timeout=180)
                from PIL import Image
            im = Image.open(pp).convert("RGB")
            w, h = im.size
            px = im.load()
            bg = px[w - 3, h - 3]
            y = h - 1
            while y > 0 and all(px[x, y] == bg for x in range(0, w, 7)):
                y -= 1
            im.crop((0, 0, w, min(h, y + 40))).save(pp)
        except Exception:
            pass
    print("🖼️ 已輸出手機用圖片" if ok else "⚠️ 圖片輸出失敗（手機可改看 儀表板.html）")
    od = od_dir()
    if od:
        shutil.copy2(hp, os.path.join(od, "儀表板.html"))
        if ok:
            shutil.copy2(pp, os.path.join(od, "儀表板_最新.png"))
        with open(os.path.join(od, "宏觀與技術_最新.txt"), "w", encoding="utf-8-sig") as f:
            f.write((mac[3] + "\n\n" if mac else "") + "\n\n".join(mt.tech_text(t) for t in techs))
        print("📱 已同步到 OneDrive\\飆股推薦")
    try:
        dst = to_desktop(hp)
        if dst:
            print("🖥️ 桌面也放了一份：股市儀表板.html（點「更新股市儀表板」可立刻重抓）")
            if "--open" in sys.argv:
                os.startfile(dst)
    except Exception as e:
        print(f"⚠️ 放到桌面失敗：{e}")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        import traceback
        print("❌ 程式發生錯誤：")
        traceback.print_exc()
    if "--open" not in sys.argv:
        input("\n👉 按 Enter 關閉視窗...")
