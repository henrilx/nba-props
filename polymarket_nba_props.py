# -*- coding: utf-8 -*-
"""
Polymarket NBA 球員盤口抓取：得分 / 籃板 / 助攻 / 三分 / 抄截 / 蓋帽
輸出：polymarket_nba_props.html（可篩選報表）、polymarket_nba_props.csv

用法
  python polymarket_nba_props.py              抓一次
  python polymarket_nba_props.py --watch 60   每 60 秒更新，網頁會自動重新載入
  python polymarket_nba_props.py --refresh 600  只抓一次，但網頁每 600 秒重新載入（雲端排程用）
  python polymarket_nba_props.py --hours 48   抓未來 48 小時內開賽的場次（預設 24）

只需要 Python 3.9 以上，不需要 API 金鑰（只讀公開資料）。
要標記出賽狀態（NBA 官方傷病報告是 PDF）才需另外安裝：pip install pypdf

計算方式（p = 每股價格，贏了拿回 1）
  大的價格 = Yes 最佳賣價；小的價格 = 1 - Yes 最佳買價（兩邊掛單互為鏡像）
  港賠（不含本金）   = 1 / p - 1
  手續費（每股）     = rate * (p * (1 - p)) ** exponent，rate 由 API 逐盤提供
  含手續費港賠       = 1 / (p + 手續費) - 1
  超額率 overround   = 大的價格 + 小的價格 - 1
  抽水率 margin      = 1 - 1 / (大的價格 + 小的價格)
  只開大分           = 小分沒報價或只有 0.01，算不出有意義的抽水率
  ≥                  = 贏「大」所需的最低整數，10.5 → 11

譯名順序：names_zh.csv（可自行修改）→ 維基百科台灣用詞（球員條目，其次選秀頁）→ 英文原名
"""
import argparse
import csv
import html
import io
import json
import math
import os
import re
import sys
import time
import unicodedata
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
TEAMS = {   # 英文隊名: (台灣譯名, 縮寫, 搜尋別名)
    "Hawks": ("老鷹", "ATL", "亞特蘭大"), "Celtics": ("塞爾提克", "BOS", "波士頓 塞爾蒂克 綠衫軍"),
    "Nets": ("籃網", "BKN", "布魯克林"), "Hornets": ("黃蜂", "CHA", "夏洛特"),
    "Bulls": ("公牛", "CHI", "芝加哥"), "Cavaliers": ("騎士", "CLE", "克里夫蘭 Cavs"),
    "Mavericks": ("獨行俠", "DAL", "達拉斯 小牛 Mavs"), "Nuggets": ("金塊", "DEN", "丹佛"),
    "Pistons": ("活塞", "DET", "底特律"), "Warriors": ("勇士", "GSW", "金州"),
    "Rockets": ("火箭", "HOU", "休士頓"), "Pacers": ("溜馬", "IND", "印第安納 步行者"),
    "Clippers": ("快艇", "LAC", "洛杉磯"), "Lakers": ("湖人", "LAL", "洛杉磯"),
    "Grizzlies": ("灰熊", "MEM", "曼菲斯"), "Heat": ("熱火", "MIA", "邁阿密"),
    "Bucks": ("公鹿", "MIL", "密爾瓦基"), "Timberwolves": ("灰狼", "MIN", "明尼蘇達 Wolves"),
    "Pelicans": ("鵜鶘", "NOP", "紐奧良"), "Knicks": ("尼克", "NYK", "紐約"),
    "Thunder": ("雷霆", "OKC", "奧克拉荷馬"), "Magic": ("魔術", "ORL", "奧蘭多"),
    "76ers": ("76人", "PHI", "費城 七六人 Sixers"), "Suns": ("太陽", "PHX", "鳳凰城"),
    "Trail Blazers": ("拓荒者", "POR", "波特蘭 Blazers"), "Kings": ("國王", "SAC", "沙加緬度"),
    "Spurs": ("馬刺", "SAS", "聖安東尼奧"), "Raptors": ("暴龍", "TOR", "多倫多 猛龍"),
    "Jazz": ("爵士", "UTA", "猶他"), "Wizards": ("巫師", "WAS", "華盛頓"),
}
INJURY = {"questionable": "出賽成疑", "doubtful": "可能缺陣", "out": "缺陣", "probable": "可能出賽"}
WIKI_LIMIT = 400       # 每次執行最多向維基百科查幾位新球員
WIKI_SECONDS = 200     # 每次執行最多花幾秒查譯名
WIKI_RETRY_DAYS = 7    # 維基百科沒有中文條目的球員，幾天後再查一次
# ----------------------------------

OVER_ONLY = "只開大分"
HERE = os.path.dirname(os.path.abspath(__file__))
GAMMA = os.environ.get("PM_GAMMA", "https://gamma-api.polymarket.com")
CLOB = os.environ.get("PM_CLOB", "https://clob.polymarket.com")
INJURY_URL = os.environ.get("PM_INJURY", "https://ak-static.cms.nba.com/referee/injury/Injury-Report_{}.pdf")
WIKI = os.environ.get("PM_WIKI", "https://{}.wikipedia.org/w/api.php")
TPE = timezone(timedelta(hours=8))
PAGE, BOOK_BATCH, MAX_PAGES = 100, 400, 300


def http_json(url, body=None, tries=4):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"User-Agent": "Mozilla/5.0 (compatible; nba-props-report/1.0; +https://github.com/henrilx/nba-props)", "Accept": "application/json"}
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


def name_key(s):
    """比對用：去重音、標點、大小寫與 Jr./III 等後綴。"""
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    s = re.sub(r"[.'’`]", "", s)
    words = re.sub(r"[^0-9a-z]+", " ", s).split()
    while len(words) > 2 and words[-1] in ("jr", "sr", "ii", "iii", "iv", "v"):
        words.pop()
    return " ".join(words)


def split_title(title):
    """'Magic vs. Hornets' → [(英文, 中文, 搜尋字串), …]"""
    out = []
    for part in re.split(r"\s+(?:vs\.?|@|at)\s+", title, flags=re.I):
        hit = next((t for t in TEAMS if (" " + name_key(part)).endswith(" " + name_key(t))), None)
        zh, abbr, alias = TEAMS[hit] if hit else (part, "", "")
        out.append((hit or part, zh, f"{hit or part} {abbr} {alias}".strip()))
    return out


def load_names():
    """names_zh.csv：英文,中文,別名"""
    names, path = {}, os.path.join(HERE, "names_zh.csv")
    if os.path.exists(path):
        with open(path, encoding="utf-8-sig", newline="") as f:
            for row in csv.DictReader(f):
                en, zh = (row.get("英文") or "").strip(), (row.get("中文") or "").strip()
                if en and zh:
                    names[name_key(en)] = (zh, (row.get("別名") or "").strip())
    return names


def load_cache(outdir):
    """已查過的維基譯名。雲端每次都是全新環境，所以從上一版網站讀回來。"""
    path = os.path.join(outdir, "names_cache.json")
    try:
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        repo = os.environ.get("GITHUB_REPOSITORY")
        if repo:
            owner, name = repo.split("/")
            return http_json(f"https://{owner.lower()}.github.io/{name}/names_cache.json", tries=2)
    except Exception as e:
        print(f"  沒有可用的譯名快取（{e}）")
    return {}


def wiki(lang, **q):
    q.update(format="json", formatversion=2, redirects=1)
    return http_json(f"{WIKI.format(lang)}?{urllib.parse.urlencode(q)}", tries=3)


def wiki_names(players):
    """英文維基找籃球員條目 → 中文條目 → 台灣用詞的顯示標題。查無中文條目回傳空字串。"""
    found, todo = {}, {p: p for p in players}       # 查詢標題 → 球員
    for suffix in ("", " (basketball)"):
        titles = [p + suffix for p in todo.values()]
        for i in range(0, len(titles), 50):
            q = wiki_query(titles[i:i + 50])
            for page in q.get("pages", []):
                src = {page["title"]}
                for k in ("redirects", "normalized"):
                    src |= {a["from"] for a in q.get(k, []) if a["to"] in src}
                if "basketball" not in (page.get("description") or "").lower():
                    continue
                links = page.get("langlinks") or []
                for t in src:
                    player = t[:-len(suffix)] if suffix and t.endswith(suffix) else t
                    if player in todo:
                        found[player] = links[0]["title"] if links else ""
        todo = {p: p for p in players if p not in found}
    out, end = {p: "" for p in players if not found.get(p)}, time.time() + WIKI_SECONDS
    for p, title in found.items():
        if not title:
            continue
        if time.time() > end:
            print("  維基百科查詢時間到，其餘球員下次再查", file=sys.stderr)
            break
        try:
            d = wiki("zh", action="parse", page=title, prop="displaytitle", variant="zh-tw")
            text = html.unescape(re.sub(r"<[^>]+>", "", d["parse"]["displaytitle"]))
            out[p] = re.sub(r"\s*[(（].*?[)）]\s*$", "", text).strip()
        except Exception as e:                      # 只跳過這一位，下次再查
            print(f"    {p}：查詢失敗（{e}）", file=sys.stderr)
        time.sleep(0.1)
    return out


def draft_names(players):
    """沒有中文條目的球員：用選秀頁的順位把英文名和中文名對起來。"""
    def picks(lang, title):
        d = wiki(lang, action="parse", page=title, prop="text", variant="zh-tw")
        out = {}
        for tr in re.findall(r"<tr.*?</tr>", d["parse"]["text"], flags=re.S):
            tr = re.sub(r"<(sup|style)\b.*?</\1>", "", tr, flags=re.S)
            cells = [html.unescape(re.sub(r"<[^>]+>", "", c)).strip()
                     for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, flags=re.S)]
            if len(cells) > 3 and cells[0] in ("1", "2") and cells[1].isdigit():
                name = re.sub(r"\s*[(（].*$", "", cells[2], flags=re.S)
                out.setdefault(int(cells[1]), name.strip(" *#^+~†‡§\n"))
        return out

    want, found = {name_key(p): p for p in players}, {}
    year = datetime.now(TPE).year
    for y in range(year, year - 10, -1):
        if len(found) == len(want):
            break
        try:
            en, zh = picks("en", f"{y} NBA draft"), {}
            for title in (f"{y}年NBA選秀", f"{y}年NBA选秀"):    # 頁名繁簡不一，內容一律取台灣用詞
                try:
                    zh = picks("zh", title)
                    break
                except KeyError:
                    pass
        except Exception as e:
            print(f"    {y} 年選秀頁讀取失敗（{e}）", file=sys.stderr)
            continue
        for n, name in en.items():
            p, z = want.get(name_key(name)), zh.get(n, "")
            if p and p not in found and re.search(r"[\u3400-\u9fff]", z):
                found[p] = z if "-" in p else z.replace("-", "·")
    return found


def wiki_query(titles):
    """langlinks 可能分批回傳，合併到同一份結果。"""
    pages, extra, cont = {}, {}, {}
    while True:
        d = wiki("en", action="query", prop="langlinks|description", lllang="zh", lllimit="max",
                 titles="|".join(titles), **cont)
        q = d.get("query") or {}
        for k in ("redirects", "normalized"):
            extra.setdefault(k, []).extend(a for a in q.get(k, []) if a not in extra.get(k, []))
        for p in q.get("pages", []):
            old = pages.setdefault(p["title"], p)
            for k in ("langlinks", "description"):
                if p.get(k) and not old.get(k):
                    old[k] = p[k]
        cont = d.get("continue")
        if not cont:
            return {"pages": list(pages.values()), **extra}


def translate(rows, outdir):
    names, cache = load_names(), load_cache(outdir)
    today = datetime.now(TPE).strftime("%Y-%m-%d")
    stale = (datetime.now(TPE) - timedelta(days=WIKI_RETRY_DAYS)).strftime("%Y-%m-%d")
    players = sorted({r["player"] for r in rows})
    need = [p for p in players if name_key(p) not in names
            and (p not in cache or (not cache[p]["zh"] and (cache[p]["date"] < stale or cache[p].get("v") != 3)))][:WIKI_LIMIT]
    if need:
        print(f"  向維基百科查 {len(need)} 位球員的譯名")
        try:
            got = wiki_names(need)
            got.update(draft_names([p for p, zh in got.items() if not zh]))
            for p, zh in got.items():
                cache[p] = {"zh": zh, "date": today, "v": 3}
                print(f"    {p} => {zh or '（查無中文條目）'}")
        except Exception as e:                      # 譯名查不到不影響盤口
            print(f"  警告：維基百科查詢失敗（{e}），先顯示英文名", file=sys.stderr)
    save(os.path.join(outdir, "names_cache.json"), json.dumps(cache, ensure_ascii=False, indent=0), "utf-8")
    for r in rows:
        zh, alias = names.get(name_key(r["player"])) or ((cache.get(r["player"]) or {}).get("zh", ""), "")
        r["player_zh"], r["player_alias"] = zh or r["player"], alias
        teams = split_title(r["game"])
        r["teams"] = [t[0] for t in teams]
        r["game_zh"] = " vs ".join(t[1] for t in teams)
    miss = sorted({r["player"] for r in rows if r["player_zh"] == r["player"]})
    if miss:
        print(f"  沒有譯名、顯示英文：{len(miss)} 位（{'、'.join(miss)}）")


def eastern(t):
    """UTC → 美東時間（Windows 沒有內建時區資料，所以自己算夏令時間）。"""
    def sunday(month, nth):
        d = datetime(t.year, month, 1, tzinfo=timezone.utc)
        return d + timedelta(days=(6 - d.weekday()) % 7 + 7 * (nth - 1))
    dst = sunday(3, 2) + timedelta(hours=7) <= t < sunday(11, 1) + timedelta(hours=6)
    return t.astimezone(timezone(timedelta(hours=-4 if dst else -5)))


def latest_injury_report(now):
    """官方報告每 15 分鐘一份，檔名含美東時間；從現在往回找最近的一份。"""
    t = eastern(now)
    t = t.replace(minute=t.minute // 15 * 15, second=0, microsecond=0)
    for _ in range(4 * 18):
        url = INJURY_URL.format(t.strftime("%Y-%m-%d_%I_%M%p"))
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                return t, resp.read()
        except urllib.error.HTTPError as e:         # 還沒發布的時段回 403/404
            if e.code not in (403, 404):
                raise
        t -= timedelta(minutes=15)
    raise RuntimeError("最近 18 小時都找不到報告")


def squash(s):
    s = unicodedata.normalize("NFKD", s)
    return re.sub(r"[^a-z0-9,]", "", "".join(c for c in s if not unicodedata.combining(c)).lower())


def injury_status(text, players_by_date):
    """報告格式為「姓, 名 狀態」。去掉空白後直接找，不依賴表格排版；依比賽日期分段，避免背靠背對錯場。"""
    parts = re.split(r"(\d{2}/\d{2}/\d{4})", text)
    days = {}
    for d, body in zip(parts[1::2], parts[2::2]):
        key = f"{d[6:]}-{d[:2]}-{d[3:5]}"
        days[key] = days.get(key, "") + squash(body)
    out = {}
    for day, player in players_by_date:
        words = name_key(player).split()
        if day in days and len(words) > 1:
            m = re.search(re.escape("".join(words[1:])) + r"(?:jr|sr|ii|iii|iv)?," + re.escape(words[0])
                          + r"(out|questionable|doubtful|probable|available)", days[day])
            if m:
                out[(day, player)] = m.group(1)
    return out, days


def add_injuries(rows, now):
    """回傳報告時間（台灣）與各日內容；讀不到回傳 None，網頁會提示沒有標記。"""
    for r in rows:
        r["injury"], r["injury_zh"] = "", ""
    try:
        from pypdf import PdfReader
        t, pdf = latest_injury_report(now)
        text = "\n".join(pg.extract_text() for pg in PdfReader(io.BytesIO(pdf)).pages)
        found, days = injury_status(text, {(r["slug"][-10:], r["player"]) for r in rows})
        if not days:
            raise RuntimeError("報告裡找不到比賽日期，格式可能改了")
    except ImportError:
        print("  未安裝 pypdf，略過傷病標記（pip install pypdf）", file=sys.stderr)
        return None
    except Exception as e:
        print(f"  警告：官方傷病報告讀取失敗（{e}），這次沒有出賽標記", file=sys.stderr)
        return None
    for r in rows:
        st = found.get((r["slug"][-10:], r["player"]), "")
        if st in INJURY:
            r["injury"], r["injury_zh"] = st, INJURY[st]
    print(f"  傷病報告 {t:%m-%d %H:%M} 美東，涵蓋 {'、'.join(sorted(days))}，對到 {len(found)} 位："
          + "、".join(f"{p}={s}" for (_, p), s in sorted(found.items())))
    return {"time": t.astimezone(TPE).strftime("%m-%d %H:%M"), "days": days}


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
        "stat": stat, "stat_zh": STATS[stat], "line": line, "need": math.floor(line) + 1,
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
    inv = lambda p: None if p is None else 1 / p - 1      # 港賠：不含本金
    r["odds_o"], r["odds_u"], r["odds_o_fee"], r["odds_u_fee"] = map(inv, (over, under, of, uf))
    r["stake_o"] = None if over is None or r["ask_size"] is None else over * r["ask_size"]
    r["stake_u"] = None if under is None or r["bid_size"] is None else under * r["bid_size"]
    for k in ("spread", "overround", "margin", "overround_fee", "margin_fee", "fair_o"):
        r[k] = None
    if over is None and under is None:
        r["quality"] = "無報價"
        return
    if over is not None and (under is None or round(r["odds_u"], 2) <= 0.01):
        r["quality"] = OVER_ONLY                    # 小分沒人開，或只有 0.01 的象徵性掛單
        return
    if over is None or under is None:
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
    """主線：同球員同項目中，大分價格最接近 0.5 的線。"""
    groups = {}
    for r in rows:
        r["main"] = False
        if r["odds_o"] is not None:
            groups.setdefault((r["slug"], r["player"], r["stat"]), []).append(r)
    for g in groups.values():
        min(g, key=lambda r: (abs(r["ask"] - 0.5), r["line"]))["main"] = True


GAME_HOURS = 36        # odds.html 的比賽清單涵蓋未來幾小時


def collect(hours, outdir):
    now, rows, games = datetime.now(timezone.utc), [], {}
    for stat, zh in STATS.items():
        ms = fetch_markets(stat)
        got = [x for x in (to_row(m, stat, now, hours) for m in ms) if x]
        for m in ms:
            ev, t = (as_list(m.get("events")) or [{}])[0], parse_time(m.get("gameStartTime"))
            if (ev.get("slug") or "").startswith("nba-") and t and now < t <= now + timedelta(hours=GAME_HOURS):
                pair = split_title(ev.get("title") or "")
                if len(pair) == 2:
                    games[ev["slug"]] = {"away": pair[0][0], "home": pair[1][0],
                                         "t": t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        print(f"  {zh}：{len(got)} 條線")
        rows += got
    failed = attach_books(rows)
    for r in rows:
        price_row(r)
    mark_main(rows)
    translate(rows, outdir)
    injury = add_injuries(rows, now)
    order = list(STATS)
    rows.sort(key=lambda r: (r["start"], r["slug"], r["player"], order.index(r["stat"]), r["line"]))
    return rows, failed, injury, sorted(games.values(), key=lambda g: (g["t"], g["away"]))


CSV_COLS = [
    ("開賽(台灣)", "start"), ("狀態", "live"), ("場次", "game_zh"), ("球員", "player_zh"), ("球員英文", "player"), ("出賽狀態", "injury_zh"),
    ("項目", "stat_zh"), ("≥", "need"), ("主線", "main"),
    ("大港賠", "odds_o"), ("小港賠", "odds_u"), ("抽水率%", "margin"), ("超額率%", "overround"),
    ("大港賠(含手續費)", "odds_o_fee"), ("小港賠(含手續費)", "odds_u_fee"),
    ("抽水率%(含手續費)", "margin_fee"), ("超額率%(含手續費)", "overround_fee"),
    ("去水機率%(大)", "fair_o"), ("Yes買價", "bid"), ("Yes賣價", "ask"), ("價差", "spread"),
    ("大可下(USD)", "stake_o"), ("小可下(USD)", "stake_u"), ("成交量", "volume"),
    ("報價品質", "quality"), ("event_slug", "slug"),
]
PCT = {"margin", "overround", "margin_fee", "overround_fee", "fair_o"}


def csv_cell(r, k):
    v = r[k]
    if k == "margin" and r["quality"] == OVER_ONLY:
        return OVER_ONLY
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


def write_outputs(rows, failed, outdir, refresh, injury=None, games=()):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([c for c, _ in CSV_COLS])
    w.writerows([[csv_cell(r, k) for _, k in CSV_COLS] for r in rows])
    save(os.path.join(outdir, "polymarket_nba_props.csv"), buf.getvalue(), "utf-8-sig")

    keep = ("start live game_zh teams slug player player_zh injury injury_zh stat_zh need main odds_o odds_u odds_o_fee odds_u_fee margin "
            "margin_fee fair_o spread stake_o stake_u volume quality").split()
    teams = {en: {"zh": zh, "q": f"{en} {abbr} {alias}"} for en, (zh, abbr, alias) in TEAMS.items()}
    teams.update({t[0]: {"zh": t[1], "q": t[2]} for r in rows for t in split_title(r["game"])})
    players = {r["player"]: {"zh": r["player_zh"], "q": f"{r['player']} {r['player_alias']}".strip()} for r in rows}
    data = {
        "rows": [{k: (round(r[k], 5) if isinstance(r[k], float) else r[k]) for k in keep} for r in rows],
        "updated": datetime.now(TPE).strftime("%Y-%m-%d %H:%M:%S"),
        "ts": int(time.time() * 1000), "refresh": refresh, "injury_time": injury and injury["time"], "over_only": OVER_ONLY, "failed": failed,
        "fee_unknown": sum(r["fee_unknown"] for r in rows),
        "max_spread": MAX_SPREAD, "min_stake": MIN_STAKE_USD, "stats": list(STATS.values()),
        "teams": teams, "players": players,
    }
    blob = json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")
    save(os.path.join(outdir, "polymarket_nba_props.html"), HTML.replace("__DATA__", blob), "utf-8")

    # odds.html（多家基準賠率）共用的譯名與傷病資料，只含公開資訊
    try:
        with open(os.path.join(outdir, "names_cache.json"), encoding="utf-8") as f:
            cached = {name_key(k): [v["zh"], ""] for k, v in json.load(f).items() if v.get("zh")}
    except (OSError, ValueError):
        cached = {}
    meta = {"teams": {en: [zh, f"{abbr} {alias}"] for en, (zh, abbr, alias) in TEAMS.items()},
            "names": {**cached, **{k: list(v) for k, v in load_names().items()}}, "injury": injury,
            "games": list(games)}
    save(os.path.join(outdir, "meta.json"), json.dumps(meta, ensure_ascii=False), "utf-8")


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
.en{display:block;color:var(--mute);font-size:12px;line-height:1.3}
.inj{display:inline-block;margin-left:6px;padding:0 6px;border:1px solid currentColor;border-radius:9px;font-size:11.5px;line-height:1.5;color:var(--warn)}
.inj.probable{color:var(--mute)}
.none{color:var(--mute);font-size:12.5px}
.hint{margin:0 0 10px;color:var(--warn)}
input[type=search]{width:210px}
.empty{padding:40px;text-align:center;color:var(--mute)}
details{margin-top:14px;color:var(--mute)}summary{cursor:pointer}
</style></head><body><main>
<h1>Polymarket NBA 球員盤口</h1>
<p class="sub" id="sub"></p><p class="alert" id="alert" hidden></p>
<div class="bar">
 <input type="search" id="team" list="teamL" placeholder="篩選球隊，例如 湖人" aria-label="篩選球隊" autocomplete="off"><datalist id="teamL"></datalist>
 <input type="search" id="player" list="playerL" placeholder="篩選球員，中英文皆可" aria-label="篩選球員" autocomplete="off"><datalist id="playerL"></datalist>
 <select id="game" aria-label="場次"></select><select id="stat" aria-label="項目"></select>
 <select id="when" aria-label="狀態"><option value="">賽前＋已開賽</option><option value="pre">只看賽前</option><option value="live">只看已開賽</option></select>
 <label><input type="checkbox" id="fee">賠率含手續費</label>
 <label><input type="checkbox" id="ok">只看有效報價</label>
 <label><input type="checkbox" id="main">只看主線</label>
 <a href="polymarket_nba_props.csv" download>下載 CSV</a> <a href="odds.html">多家基準賠率</a>
</div>
<p class="hint" id="hint" hidden></p>
<div class="wrap"><table><thead><tr><th>開賽（台灣）</th><th>場次</th><th>球員</th><th>項目</th><th class="n">≥</th>
<th class="n">大<br>港賠</th><th class="n">小<br>港賠</th><th class="n">抽水率</th><th class="n">抽水率<br>含手續費</th><th class="n">去水機率<br>（大）</th>
<th class="n">價差</th><th class="n">可下金額 USD<br>大 / 小</th><th class="n">成交量</th><th>報價品質</th></tr></thead><tbody id="tb"></tbody></table>
<div class="empty" id="empty" hidden>沒有符合條件的盤口</div></div>
<details><summary>計算方式與欄位說明</summary>
<p>「≥」是達標所需的最低整數，例如原始球頭 10.5 顯示為 11。港賠不含本金：大 = 1 ÷ Yes 賣價 − 1，小 = 1 ÷（1 − Yes 買價）− 1。抽水率 = 1 − 1 ÷（大的價格 + 小的價格）。Polymarket 是撮合交易所，沒有莊家，這裡的抽水率來自買賣價差；「含手續費」再加上吃單方手續費。</p>
<p id="rule"></p><p>底色列為主線：同球員同項目中，大分價格最接近 0.5 的線。</p>
<p>出賽標記取自 NBA 官方傷病報告（出賽成疑 Questionable、可能缺陣 Doubtful、缺陣 Out、可能出賽 Probable）。結算規則與一般莊家不同：球員未上場判 No（小贏），不是退款；延長賽計入。有標記的球員，大的賠率含缺陣風險，會因此偏高，不能直接跟會退款的盤口比。</p></details>
</main><script>
const D=__DATA__,$=i=>document.getElementById(i),ids=['team','player','game','stat','when','fee','ok','main'],KEY='pm-nba-props-2';
const add=(s,v,t)=>s.add(new Option(t,v));
add($('game'),'','全部場次');[...new Map(D.rows.map(r=>[r.slug,r])).values()].forEach(r=>add($('game'),r.slug,r.start.slice(5)+' '+r.game_zh));
add($('stat'),'','全部項目');D.stats.forEach(s=>add($('stat'),s,s));
const playing=new Set(D.rows.flatMap(r=>r.teams));
for(const [k,o] of [['teamL',D.teams],['playerL',D.players]])Object.entries(o).filter(([en])=>k!=='teamL'||playing.has(en)).sort((a,b)=>a[1].zh.localeCompare(b[1].zh,'zh-Hant')).forEach(([en,x])=>$(k).append(new Option(en,x.zh)));
// 模糊比對：先找「包含」，全部沒有才找最接近的（錯字、同音異譯、縮寫）
const nrm=t=>t.normalize('NFKD').replace(/[\u0300-\u036f]/g,'').toLowerCase().replace(/[^0-9a-z\u3400-\u9fff]/g,'');
function near(w,t){let a=new Array(t.length+1).fill(0);for(let i=1;i<=w.length;i++){const b=[i];for(let j=1;j<=t.length;j++)b[j]=Math.min(a[j]+1,b[j-1]+1,a[j-1]+(w[i-1]!==t[j-1]));a=b}return Math.min(...a)}
function match(text,dict){
 if(!nrm(text))return null;
 const keys=Object.keys(dict),hit=new Set(),guess=[],none=[];
 const F=keys.map(k=>{const s=[dict[k].zh,...dict[k].q.split(/\s+/)];const en=k.split(/[\s-]+/);return [...s.map(nrm),nrm(dict[k].zh),nrm(k),en.map(x=>nrm(x)[0]||'').join('')].filter(Boolean)});
 for(const part of text.split(/[,，、;；]/)){
  const ws=part.trim().split(/\s+/).map(nrm).filter(Boolean);if(!ws.length)continue;
  let got=keys.filter((k,i)=>ws.every(w=>F[i].some(f=>f.includes(w))));
  if(!got.length){
   const sc=keys.map((k,i)=>ws.reduce((n,w)=>{const cjk=/[\u3400-\u9fff]/.test(w),lim=w.length<3?+(cjk&&w.length===2&&dict===D.teams):cjk?Math.floor(w.length/2):Math.ceil(w.length/4);const d=Math.min(...F[i].filter(f=>f.length>=w.length-1).map(f=>near(w,f)));return d<=lim?n+d:Infinity},0)),best=Math.min(...sc);
   if(best<Infinity){got=keys.filter((k,i)=>sc[i]===best);guess.push(`「${part.trim()}」→ ${got.slice(0,5).map(k=>dict[k].zh).join('、')}${got.length>5?` 等 ${got.length} 個`:''}`)}else none.push(`「${part.trim()}」`)}
  got.forEach(k=>hit.add(k))}
 return {hit,guess,none}}
$('rule').textContent=`有效 = 價差 ≤ ${D.max_spread} 且兩邊最佳價位可下金額都 ≥ $${D.min_stake}。只開大分 = 小分沒報價或只有 0.01，沒有人真的在開小分，算不出有意義的抽水率。`;
const al=[];if(!D.injury_time)al.push('這次沒有讀到官方傷病報告，球員沒有標記不代表確定出賽');const age=Math.max(0,Math.round((Date.now()-D.ts)/6e4));if(D.refresh&&Date.now()-D.ts>D.refresh*3000)al.push(`資料已 ${age} 分鐘沒有更新，請勿當作即時報價`);if(D.failed)al.push(`${D.failed} 條線讀不到掛單簿，改用清單報價，沒有掛單量`);if(D.fee_unknown)al.push(`${D.fee_unknown} 條線缺手續費率，含手續費數字偏低`);
if(al.length){$('alert').hidden=false;$('alert').textContent=al.join('；')}
let S={};try{S=JSON.parse(sessionStorage.getItem(KEY))||{}}catch(e){}
ids.forEach(i=>{const e=$(i);if(i in S){if(e.type==='checkbox')e.checked=S[i];else{e.value=S[i];if(e.value!==S[i])e.value=''}}e.addEventListener('input',draw)});
const f=(v,d)=>v==null?'—':v.toFixed(d),p=v=>v==null?'—':(v*100).toFixed(2)+'%';
function td(tr,t,c){const e=tr.insertCell();e.textContent=t;if(c)e.className=c;return e}
function draw(){
 const v={};ids.forEach(i=>v[i]=$(i).type==='checkbox'?$(i).checked:$(i).value);
 try{sessionStorage.setItem(KEY,JSON.stringify(v))}catch(e){}
 const T=match(v.team,D.teams),P=match(v.player,D.players),idle=T?[...T.hit].filter(t=>!playing.has(t)).map(t=>D.teams[t].zh):[],g=[T,P].flatMap(x=>x?x.guess:[]),n=[T,P].flatMap(x=>x?x.none:[]);
 $('hint').textContent=[g.length?'沒有完全符合，顯示最接近的：'+g.join('；'):'',n.length?'找不到 '+n.join('、'):'',idle.length?idle.slice(0,5).join('、')+' 目前沒有盤口':''].filter(Boolean).join('　');$('hint').hidden=!$('hint').textContent;
 const R=D.rows.filter(r=>(!T||r.teams.some(t=>T.hit.has(t)))&&(!P||P.hit.has(r.player))&&(!v.game||r.slug===v.game)&&(!v.stat||r.stat_zh===v.stat)&&(!v.when||r.live===(v.when==='live'))&&(!v.ok||r.quality==='有效')&&(!v.main||r.main));
 const o=x=>x==null?'—':x.toFixed(3),b=document.createElement('tbody');b.id='tb';
 R.forEach(r=>{const t=b.insertRow();t.className=(r.main?'main ':'')+(r.quality==='有效'?'':'low');
  const s=td(t,r.start.slice(5));if(r.live){const x=document.createElement('span');x.className='live';x.textContent='已開賽';s.append(x)}
  td(t,r.game_zh);const y=td(t,r.player_zh);if(r.injury){const x=document.createElement('span');x.className='inj '+r.injury;x.textContent=r.injury_zh;x.title='官方傷病報告：'+r.injury[0].toUpperCase()+r.injury.slice(1)+'。未上場判小贏，賠率含缺陣風險';y.append(x)}if(r.player_zh!==r.player){const x=document.createElement('span');x.className='en';x.textContent=r.player;y.append(x)}td(t,r.stat_zh);td(t,r.need,'n');
  td(t,o(v.fee?r.odds_o_fee:r.odds_o),'n odds');td(t,o(v.fee?r.odds_u_fee:r.odds_u),'n odds');
  r.quality===D.over_only?td(t,D.over_only,'n none'):td(t,p(r.margin),'n');td(t,p(r.margin_fee),'n');td(t,r.fair_o==null?'—':(r.fair_o*100).toFixed(1)+'%','n');td(t,f(r.spread,3),'n');
  td(t,f(r.stake_o,0)+' / '+f(r.stake_u,0),'n');td(t,f(r.volume,0),'n');td(t,r.quality,r.quality==='有效'?'q ok':'q')});
 $('tb').replaceWith(b);$('empty').hidden=R.length>0;
 $('sub').textContent=`更新時間 ${D.updated}（台灣，${age} 分鐘前）${D.injury_time?'・傷病報告 '+D.injury_time:''}・顯示 ${R.length} / ${D.rows.length} 條線・有效報價 ${D.rows.filter(r=>r.quality==='有效').length} 條`+(D.refresh?`・頁面每 ${D.refresh<60?D.refresh+' 秒':Math.round(D.refresh/60)+' 分鐘'}重新載入`:'');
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
            rows, failed, injury, games = collect(a.hours, a.out)
            write_outputs(rows, failed, a.out, watch or max(0, a.refresh), injury, games)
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
