# -*- coding: utf-8 -*-
"""
Polymarket NBA 球員盤口抓取：得分 / 籃板 / 助攻 / 三分 / 抄截 / 蓋帽
輸出：polymarket_nba_props.html（可篩選報表）、polymarket_nba_props.csv

用法
  python polymarket_nba_props.py              抓一次
  python polymarket_nba_props.py --watch 60   每 60 秒更新，網頁會自動重新載入
  python polymarket_nba_props.py --refresh 600  只抓一次，但網頁每 600 秒重新載入（雲端排程用）
  python polymarket_nba_props.py --hours 48   抓未來 48 小時內開賽的場次（預設 24）

只需要 Python 3.9 以上，不必安裝套件，也不需要 API 金鑰（只讀公開資料）。

計算方式（p = 每股價格，贏了拿回 1）
  大的價格 = Yes 最佳賣價；小的價格 = 1 - Yes 最佳買價（兩邊掛單互為鏡像）
  賠率（歐洲盤）     = 1 / p
  手續費（每股）     = rate * (p * (1 - p)) ** exponent，rate 由 API 逐盤提供
  含手續費賠率       = 1 / (p + 手續費)
  超額率 overround   = 1/大賠率 + 1/小賠率 - 1
  抽水率 margin      = 1 - 1 / (1/大賠率 + 1/小賠率)
"""
import argparse
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# ---------- 可調整的設定 ----------
MAX_SPREAD = 0.05      # 買賣價差超過此值 → 「價差大」
MIN_STAKE_USD = 10     # 最佳價位任一邊可下金額低於此值（美元）→ 「量少」
LIVE_HOURS = 4         # 開賽後幾小時內仍保留在報表
STATS = {"points": "得分", "rebounds": "籃板", "assists": "助攻",
         "threes": "三分", "steals": "抄截", "blocks": "蓋帽"}
# ----------------------------------

GAMMA = os.environ.get("PM_GAMMA", "https://gamma-api.polymarket.com")
CLOB = os.environ.get("PM_CLOB", "https://clob.polymarket.com")
TPE = timezone(timedelta(hours=8))
PAGE, BOOK_BATCH, MAX_PAGES = 100, 400, 300


def http_json(url, body=None, tries=4):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"User-Agent": "Mozilla/5.0 (nba-props-report)", "Accept": "application/json"}
    if data:
        headers["Content-Type"] = "application/json"
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code != 429 and e.code < 500:      # 403/422 等重試無用
                raise
            err = e
        except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
            err = e
        if i < tries - 1:
            time.sleep(1.5 * 2 ** i)
    raise err


def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def as_list(v):
    """outcomes / clobTokenIds 是「字串裡包 JSON」，positionIds 則已是陣列。"""
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except ValueError:
            return []
    return v if isinstance(v, list) else []


def parse_time(s):
    if not s:
        return None
    s = s.strip().replace(" ", "T").replace("Z", "+00:00")
    if s[-3] in "+-":                               # "+00" → "+00:00"
        s += ":00"
    try:
        t = datetime.fromisoformat(s)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def fetch_markets(stat):
    out, cursor = [], None
    for _ in range(MAX_PAGES):
        q = {"sports_market_types": stat, "closed": "false", "limit": PAGE}
        if cursor:
            q["after_cursor"] = cursor
        d = http_json(f"{GAMMA}/markets/keyset?{urllib.parse.urlencode(q)}")
        out += d.get("markets") or []
        cursor = d.get("next_cursor")
        if not cursor:
            return out
    print(f"  警告：{stat} 超過 {MAX_PAGES} 頁，後面的盤沒有抓完", file=sys.stderr)
    return out


def to_row(m, stat, now, hours):
    ev = (as_list(m.get("events")) or [{}])[0]
    if not (ev.get("slug") or m.get("slug") or "").startswith("nba-"):
        return None                                 # 同類型也會有其他籃球聯賽
    start, line = parse_time(m.get("gameStartTime")), num(m.get("line"))
    if start is None or line is None or m.get("acceptingOrders") is False:
        return None
    if not now - timedelta(hours=LIVE_HOURS) <= start <= now + timedelta(hours=hours):
        return None
    names = [str(x).lower() for x in as_list(m.get("outcomes"))]
    tokens = as_list(m.get("clobTokenIds")) or as_list(m.get("positionIds"))
    idx = next((names.index(n) for n in ("yes", "over") if n in names), None)
    if idx is None or len(tokens) != 2:
        return None
    fs = m.get("feeSchedule") or {}
    fee_on = bool(m.get("feesEnabled"))
    return {
        "game": ev.get("title") or ev.get("slug") or "",
        "slug": ev.get("slug") or "",
        "start": start.astimezone(TPE).strftime("%Y-%m-%d %H:%M"),
        "live": start <= now,
        "player": (m.get("question") or "").rsplit(":", 1)[0].strip(),
        "stat": stat, "stat_zh": STATS[stat], "line": line,
        "token": str(tokens[idx]),
        # 掛單簿抓不到時的備援；大小單邊缺報價時 API 不給欄位
        "bid": num(m.get("bestBid")), "ask": num(m.get("bestAsk")),
        "bid_size": None, "ask_size": None, "src": "gamma",
        "volume": num(m.get("volumeNum")) or 0.0,
        "fee_rate": (num(fs.get("rate")) or 0.0) if fee_on else 0.0,
        "fee_exp": num(fs.get("exponent")) or 1.0,
        "fee_unknown": fee_on and num(fs.get("rate")) is None,
    }


def attach_books(rows):
    """一次查多個掛單簿，換成即時最佳買賣價與掛單量。"""
    failed = 0
    for i in range(0, len(rows), BOOK_BATCH):
        part = rows[i:i + BOOK_BATCH]
        try:
            books = http_json(f"{CLOB}/books", [{"token_id": r["token"]} for r in part])
        except Exception as e:
            print(f"  警告：掛單簿讀取失敗（{e}），這批改用清單報價", file=sys.stderr)
            failed += len(part)
            continue
        by_id = {str(b.get("asset_id")): b for b in books}
        for r in part:
            b = by_id.get(r["token"])
            if b is None:
                failed += 1
                continue
            bids = [(float(x["price"]), float(x["size"])) for x in b.get("bids") or []]
            asks = [(float(x["price"]), float(x["size"])) for x in b.get("asks") or []]
            r["bid"], r["bid_size"] = max(bids) if bids else (None, None)
            r["ask"], r["ask_size"] = min(asks) if asks else (None, None)
            r["src"] = "book"
    return failed


def price_row(r):
    bid, ask = r["bid"], r["ask"]
    over = ask if ask and 0 < ask < 1 else None
    under = 1 - bid if bid and 0 < bid < 1 else None

    def with_fee(p):
        return None if p is None else p + r["fee_rate"] * (p * (1 - p)) ** r["fee_exp"]

    of, uf = with_fee(over), with_fee(under)
    inv = lambda p: None if p is None else 1 / p
    r["odds_o"], r["odds_u"], r["odds_o_fee"], r["odds_u_fee"] = map(inv, (over, under, of, uf))
    r["stake_o"] = None if over is None or r["ask_size"] is None else over * r["ask_size"]
    r["stake_u"] = None if under is None or r["bid_size"] is None else under * r["bid_size"]
    for k in ("spread", "overround", "margin", "overround_fee", "margin_fee", "fair_o"):
        r[k] = None
    if over is None and under is None:
        r["quality"] = "無報價"
        return
    if over is None or under is None:               # 只有一邊有價，算不出抽水
        r["quality"] = "單邊"
        return
    s, sf = over + under, of + uf
    r["spread"] = round(ask - bid, 6)
    r["overround"], r["margin"] = s - 1, 1 - 1 / s
    r["overround_fee"], r["margin_fee"] = sf - 1, 1 - 1 / sf
    r["fair_o"] = over / s
    if r["spread"] > MAX_SPREAD + 1e-9:
        r["quality"] = "價差大"
    elif r["stake_o"] is None or r["stake_u"] is None:
        r["quality"] = "量未知"
    elif min(r["stake_o"], r["stake_u"]) < MIN_STAKE_USD:
        r["quality"] = "量少"
    else:
        r["quality"] = "有效"


def mark_main(rows):
    """主線：同球員同項目中，雙邊有價且最接近五五波的線；優先從價差合格的挑。"""
    groups = {}
    for r in rows:
        r["main"] = False
        if r["fair_o"] is not None:
            groups.setdefault((r["slug"], r["player"], r["stat"]), []).append(r)
    for g in groups.values():
        good = [r for r in g if r["quality"] != "價差大"] or g
        min(good, key=lambda r: (abs(r["fair_o"] - 0.5), r["line"]))["main"] = True


def collect(hours):
    now, rows = datetime.now(timezone.utc), []
    for stat, zh in STATS.items():
        ms = fetch_markets(stat)
        got = [x for x in (to_row(m, stat, now, hours) for m in ms) if x]
        print(f"  {zh}：{len(got)} 條線")
        rows += got
    failed = attach_books(rows)
    for r in rows:
        price_row(r)
    mark_main(rows)
    order = list(STATS)
    rows.sort(key=lambda r: (r["start"], r["slug"], r["player"], order.index(r["stat"]), r["line"]))
    return rows, failed


CSV_COLS = [
    ("開賽(台灣)", "start"), ("狀態", "live"), ("場次", "game"), ("球員", "player"),
    ("項目", "stat_zh"), ("線", "line"), ("主線", "main"),
    ("大賠率", "odds_o"), ("小賠率", "odds_u"), ("抽水率%", "margin"), ("超額率%", "overround"),
    ("大賠率(含手續費)", "odds_o_fee"), ("小賠率(含手續費)", "odds_u_fee"),
    ("抽水率%(含手續費)", "margin_fee"), ("超額率%(含手續費)", "overround_fee"),
    ("去水機率%(大)", "fair_o"), ("Yes買價", "bid"), ("Yes賣價", "ask"), ("價差", "spread"),
    ("大可下(USD)", "stake_o"), ("小可下(USD)", "stake_u"), ("成交量", "volume"),
    ("報價品質", "quality"), ("event_slug", "slug"),
]
PCT = {"margin", "overround", "margin_fee", "overround_fee", "fair_o"}


def csv_cell(r, k):
    v = r[k]
    if v is None:
        return ""
    if k == "live":
        return "已開賽" if v else "賽前"
    if k == "main":
        return "Y" if v else ""
    if k in PCT:
        return f"{v * 100:.2f}"
    if k.startswith("odds"):
        return f"{v:.3f}"
    if k in ("stake_o", "stake_u", "volume"):
        return f"{v:.0f}"
    return f"{v:g}" if isinstance(v, float) else v


def save(path, text, encoding):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding=encoding, newline="") as f:
        f.write(text)
    try:
        os.replace(tmp, path)
    except PermissionError:
        os.remove(tmp)
        print(f"  {os.path.basename(path)} 正被其他程式開啟（例如 Excel），這次沒有更新", file=sys.stderr)


def write_outputs(rows, failed, outdir, refresh):
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([c for c, _ in CSV_COLS])
    w.writerows([[csv_cell(r, k) for _, k in CSV_COLS] for r in rows])
    save(os.path.join(outdir, "polymarket_nba_props.csv"), buf.getvalue(), "utf-8-sig")

    keep = ("start live game slug player stat_zh line main odds_o odds_u odds_o_fee odds_u_fee margin "
            "margin_fee fair_o spread stake_o stake_u volume quality").split()
    data = {
        "rows": [{k: (round(r[k], 5) if isinstance(r[k], float) else r[k]) for k in keep} for r in rows],
        "updated": datetime.now(TPE).strftime("%Y-%m-%d %H:%M:%S"),
        "ts": int(time.time() * 1000), "refresh": refresh, "failed": failed,
        "fee_unknown": sum(r["fee_unknown"] for r in rows),
        "max_spread": MAX_SPREAD, "min_stake": MIN_STAKE_USD, "stats": list(STATS.values()),
    }
    blob = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    save(os.path.join(outdir, "polymarket_nba_props.html"), HTML.replace("__DATA__", blob), "utf-8")


HTML = r"""<!DOCTYPE html>
<html lang="zh-Hant"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Polymarket NBA 球員盤口</title>
<style>
:root{--bg:#f6f7f8;--card:#fff;--ink:#1b2329;--mute:#66727c;--line:#dfe4e8;--acc:#0b6b5d;--warn:#9a5b00;--hl:#eaf4f2}
@media(prefers-color-scheme:dark){:root{--bg:#14191d;--card:#1c2328;--ink:#e6ebee;--mute:#97a4ad;--line:#303a41;--acc:#5cc7b4;--warn:#e0a550;--hl:#20312f}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:14px/1.5 "Noto Sans TC","Microsoft JhengHei","PingFang TC",system-ui,sans-serif}
main{max-width:1320px;margin:0 auto;padding:20px 16px 40px}
h1{font-size:20px;margin:0}
.sub{color:var(--mute);margin:2px 0 14px}
.alert{color:var(--warn);margin:0 0 12px;font-weight:600}
.bar{display:flex;flex-wrap:wrap;gap:8px 14px;align-items:center;margin-bottom:12px}
select,input[type=search]{font:inherit;color:inherit;background:var(--card);border:1px solid var(--line);border-radius:6px;padding:6px 8px;max-width:100%}
label{display:inline-flex;gap:6px;align-items:center;white-space:nowrap}
input[type=checkbox]{accent-color:var(--acc)}
.wrap{background:var(--card);border:1px solid var(--line);border-radius:8px;overflow:auto;max-height:calc(100vh - 210px);min-height:260px}
table{border-collapse:collapse;width:100%}
th,td{padding:7px 10px;border-bottom:1px solid var(--line);white-space:nowrap;text-align:left}
th{position:sticky;top:0;background:var(--card);color:var(--mute);font-weight:600;font-size:12.5px;box-shadow:0 1px 0 var(--line)}
.n{text-align:right;font-variant-numeric:tabular-nums}
.odds{font-weight:700}
tr.main td{background:var(--hl)}
tr.low td.odds{font-weight:400;color:var(--mute)}
.q{font-size:12.5px;color:var(--warn)}.q.ok{color:var(--acc);font-weight:600}
.live{color:var(--warn);font-size:12px;margin-left:6px}
a{color:var(--acc)}
.empty{padding:40px;text-align:center;color:var(--mute)}
details{margin-top:14px;color:var(--mute)}summary{cursor:pointer}
</style></head><body><main>
<h1>Polymarket NBA 球員盤口</h1>
<p class="sub" id="sub"></p><p class="alert" id="alert" hidden></p>
<div class="bar">
 <select id="game" aria-label="場次"></select><select id="stat" aria-label="項目"></select>
 <select id="when" aria-label="狀態"><option value="">賽前＋已開賽</option><option value="pre">只看賽前</option><option value="live">只看已開賽</option></select>
 <input type="search" id="name" placeholder="搜尋球員" aria-label="搜尋球員">
 <select id="fmt" aria-label="賠率格式"><option value="eu">歐洲盤</option><option value="hk">香港盤</option></select>
 <label><input type="checkbox" id="fee">賠率含手續費</label>
 <label><input type="checkbox" id="ok">只看有效報價</label>
 <label><input type="checkbox" id="main">只看主線</label>
 <a href="polymarket_nba_props.csv" download>下載 CSV</a>
</div>
<div class="wrap"><table><thead><tr><th>開賽（台灣）</th><th>場次</th><th>球員</th><th>項目</th><th class="n">線</th>
<th class="n">大</th><th class="n">小</th><th class="n">抽水率</th><th class="n">抽水率<br>含手續費</th><th class="n">去水機率<br>（大）</th>
<th class="n">價差</th><th class="n">可下金額 USD<br>大 / 小</th><th class="n">成交量</th><th>報價品質</th></tr></thead><tbody id="tb"></tbody></table>
<div class="empty" id="empty" hidden>沒有符合條件的盤口</div></div>
<details><summary>計算方式與欄位說明</summary>
<p>賠率取自掛單簿最佳價位：大 = 1 ÷ Yes 賣價，小 = 1 ÷（1 − Yes 買價）。抽水率 = 1 − 1 ÷（1/大 + 1/小）。Polymarket 是撮合交易所，沒有莊家，這裡的抽水率來自買賣價差；「含手續費」再加上吃單方手續費。</p>
<p id="rule"></p><p>底色列為主線：同球員同項目中最接近五五波的線。</p>
<p>結算規則與一般莊家不同：球員未上場判 No（小贏），不是退款；延長賽計入。出賽成疑的球員，大的賠率會因此偏高。</p></details>
</main><script>
const D=__DATA__,$=i=>document.getElementById(i),ids=['game','stat','when','name','fmt','fee','ok','main'],KEY='pm-nba-props';
const add=(s,v,t)=>s.add(new Option(t,v));
add($('game'),'','全部場次');[...new Map(D.rows.map(r=>[r.slug,r])).values()].forEach(r=>add($('game'),r.slug,r.start.slice(5)+' '+r.game));
add($('stat'),'','全部項目');D.stats.forEach(s=>add($('stat'),s,s));
$('rule').textContent=`有效 = 價差 ≤ ${D.max_spread} 且兩邊最佳價位可下金額都 ≥ $${D.min_stake}；單邊 = 只有一邊有價，算不出抽水率。`;
const al=[];const age=Math.max(0,Math.round((Date.now()-D.ts)/6e4));if(D.refresh&&Date.now()-D.ts>D.refresh*3000)al.push(`資料已 ${age} 分鐘沒有更新，請勿當作即時報價`);if(D.failed)al.push(`${D.failed} 條線讀不到掛單簿，改用清單報價，沒有掛單量`);if(D.fee_unknown)al.push(`${D.fee_unknown} 條線缺手續費率，含手續費數字偏低`);
if(al.length){$('alert').hidden=false;$('alert').textContent=al.join('；')}
let S={};try{S=JSON.parse(sessionStorage.getItem(KEY))||{}}catch(e){}
ids.forEach(i=>{const e=$(i);if(i in S){if(e.type==='checkbox')e.checked=S[i];else{e.value=S[i];if(e.value!==S[i])e.value=''}}e.addEventListener('input',draw)});
const f=(v,d)=>v==null?'—':v.toFixed(d),p=v=>v==null?'—':(v*100).toFixed(2)+'%';
function td(tr,t,c){const e=tr.insertCell();e.textContent=t;if(c)e.className=c;return e}
function draw(){
 const v={};ids.forEach(i=>v[i]=$(i).type==='checkbox'?$(i).checked:$(i).value);
 try{sessionStorage.setItem(KEY,JSON.stringify(v))}catch(e){}
 const q=v.name.trim().toLowerCase(),R=D.rows.filter(r=>(!v.game||r.slug===v.game)&&(!v.stat||r.stat_zh===v.stat)&&(!v.when||r.live===(v.when==='live'))&&(!q||r.player.toLowerCase().includes(q))&&(!v.ok||r.quality==='有效')&&(!v.main||r.main));
 const o=x=>x==null?'—':(v.fmt==='hk'?x-1:x).toFixed(3),b=document.createElement('tbody');b.id='tb';
 R.forEach(r=>{const t=b.insertRow();t.className=(r.main?'main ':'')+(r.quality==='有效'?'':'low');
  const s=td(t,r.start.slice(5));if(r.live){const x=document.createElement('span');x.className='live';x.textContent='已開賽';s.append(x)}
  td(t,r.game);td(t,r.player);td(t,r.stat_zh);td(t,f(r.line,1),'n');
  td(t,o(v.fee?r.odds_o_fee:r.odds_o),'n odds');td(t,o(v.fee?r.odds_u_fee:r.odds_u),'n odds');
  td(t,p(r.margin),'n');td(t,p(r.margin_fee),'n');td(t,r.fair_o==null?'—':(r.fair_o*100).toFixed(1)+'%','n');td(t,f(r.spread,3),'n');
  td(t,f(r.stake_o,0)+' / '+f(r.stake_u,0),'n');td(t,f(r.volume,0),'n');td(t,r.quality,r.quality==='有效'?'q ok':'q')});
 $('tb').replaceWith(b);$('empty').hidden=R.length>0;
 $('sub').textContent=`更新時間 ${D.updated}（台灣，${age} 分鐘前）・顯示 ${R.length} / ${D.rows.length} 條線・有效報價 ${D.rows.filter(r=>r.quality==='有效').length} 條`+(D.refresh?`・頁面每 ${D.refresh<60?D.refresh+' 秒':Math.round(D.refresh/60)+' 分鐘'}重新載入`:'');
}
draw();if(D.refresh)setTimeout(()=>location.reload(),D.refresh*1000);
</script></body></html>
"""


def main():
    ap = argparse.ArgumentParser(description="Polymarket NBA 球員盤口：賠率與抽水率")
    ap.add_argument("--hours", type=float, default=24, help="抓未來幾小時內開賽的場次（預設 24）")
    ap.add_argument("--watch", type=int, default=0, metavar="秒", help="每隔幾秒更新一次（最少 15）")
    ap.add_argument("--refresh", type=int, default=0, metavar="秒", help="網頁自動重新載入的間隔，不影響抓取")
    ap.add_argument("--out", default=".", help="輸出資料夾（預設目前資料夾）")
    a = ap.parse_args()
    watch = max(15, a.watch) if a.watch else 0
    os.makedirs(a.out, exist_ok=True)
    while True:
        print(datetime.now(TPE).strftime("[%H:%M:%S] 抓取中…"))
        try:
            rows, failed = collect(a.hours)
            write_outputs(rows, failed, a.out, watch or max(0, a.refresh))
            ok = sum(r["quality"] == "有效" for r in rows)
            print(f"  完成：{len(rows)} 條線，有效報價 {ok} 條 → {os.path.abspath(a.out)}")
        except Exception as e:
            print(f"  抓取失敗：{e}\n  若為 403 或連線逾時，多半是這個網路連不到 Polymarket。", file=sys.stderr)
            if not watch:
                sys.exit(1)
        if not watch:
            break
        time.sleep(watch)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):          # 避免 Windows 主控台中文亂碼
        sys.stdout.reconfigure(errors="replace")
        sys.stderr.reconfigure(errors="replace")
    try:
        main()
    except KeyboardInterrupt:
        print("已停止")
