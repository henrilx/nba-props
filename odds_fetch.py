# -*- coding: utf-8 -*-
"""
共用基準賠率：盤手在 odds.html 勾選比賽和玩法後，由 .github/workflows/fetch-odds.yml 執行。
向 The Odds API 抓一次，合併到現有資料，加密後存到 odds-data 分支，所有人看同一份。
共用的熱門隊伍／球員名單也存在同一個檔案；更新名單不會呼叫 The Odds API，不花點數。
沒有排程；沒有收到網頁送來的 ODDS_REQUEST 時只會重新加密，不花點數。

每次抓到的各家原始賠率另外存成歷史檔（odds-history 分支，每個比賽日一個加密檔，只增不改），供事後查核。

GitHub Secrets：ODDS_API_KEY（金鑰）、ODDS_PASSWORD（共用密碼）、
                ODDS_TRIGGER_TOKEN（只有 Actions 權限的 GitHub 權杖，讓網頁能啟動抓取）
GitHub Variables（選填）：ODDS_DAILY_LIMIT（每天最多花幾點，不設定就沒有每日上限）
執行紀錄是公開的，所以這支程式不會印出賠率、金鑰、密碼或權杖。
"""
import base64
import gzip
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

import polymarket_nba_props as P

API = os.environ.get("ODDS_API", "https://api.the-odds-api.com/v4/sports/basketball_nba")
ITER = 600_000            # PBKDF2 次數，要和 odds.html 一致
MIN_PASSWORD = 16
HOURS = 40                # 只抓未來幾小時內開賽的比賽
KEEP_HOURS = 5            # 開賽後幾小時從共用資料移除
ENC = sys.argv[1]
HIST = sys.argv[2] if len(sys.argv) > 2 else None      # 歷史檔資料夾


class Stop(Exception):
    """要讓使用者看到的問題。"""


def say(text):
    print(text)
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text + "\n\n")


def cipher(password, salt):
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
    return AESGCM(PBKDF2HMAC(hashes.SHA256(), 32, salt, ITER).derive(password.encode("utf-8")))


def encrypt(obj, password):
    salt, iv = os.urandom(16), os.urandom(12)
    raw = gzip.compress(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return salt + iv + cipher(password, salt).encrypt(iv, raw, None)


def decrypt(blob, password):
    from cryptography.exceptions import InvalidTag
    try:
        return json.loads(gzip.decompress(cipher(password, blob[:16]).decrypt(blob[16:28], blob[28:], None)))
    except InvalidTag:
        return None


def market_list():
    """玩法清單以 odds.html 為準，避免兩邊不同步。回傳 [(API 玩法, 中文, 有無多球頭)]"""
    with open(os.path.join(P.HERE, "odds.html"), encoding="utf-8") as f:
        text = f.read()
    text = text[text.index("const MK=["):text.index("const ALL=")]
    return [(k, zh, bool(a)) for k, zh, a in re.findall(r"\['(\w+)','([^']+)'(,1)?\]", text)]


def read_request(text):
    """網頁送來的 {"rid": 編號, "g": [[客隊, 主隊, 開賽時間], …], "m": [玩法, …]}"""
    try:
        q = json.loads(text)
        rid, games, markets = str(q["rid"])[:40], [tuple(map(str, g)) for g in q["g"]], [str(m) for m in q["m"]]
        assert all(len(g) == 3 for g in games)
        games = [(a, h, when(t)) for a, h, t in games]
    except (ValueError, KeyError, TypeError, AssertionError):
        raise Stop("網頁送來的內容格式不對，請重新整理網頁再試")
    known = {k for k, _, _ in market_list()} | {k + "_alternate" for k, _, a in market_list() if a}
    if not games or not markets or set(markets) - known:
        raise Stop("沒有選到比賽或玩法，或玩法不存在")
    return rid, games, list(dict.fromkeys(markets))


def fav_request(text):
    """網頁送來的 {"rid": 編號, "fav": 加密後的名單變更}；不是這種要求時回傳 None"""
    try:
        q = json.loads(text)
        return (str(q.get("rid", ""))[:40], str(q["fav"])) if isinstance(q, dict) and "fav" in q else None
    except ValueError:
        return None


def unseal(blob, password):
    """網頁用共用密碼加密後送來的設定。執行紀錄是公開的，所以內容不能用明文傳。"""
    try:
        raw = base64.b64decode(blob, validate=True)
        q = decrypt(raw, password) if len(raw) > 44 else None
    except (ValueError, OSError, EOFError):
        raise Stop("網頁送來的內容格式不對，請重新整理網頁再試")
    if q is None:
        raise Stop("共用密碼已更換，請重新登入後再試")
    return q


def open_hist(folder, name, password, empty):
    """打開歷史檔，回傳 (路徑, 內容)。換過共用密碼時舊檔打不開，保留舊檔，另開一個新檔。"""
    n = 1
    while True:
        path = os.path.join(folder, name + (f"-{n}" if n > 1 else "") + ".enc")
        if not os.path.exists(path):
            return path, empty
        with open(path, "rb") as f:
            old = decrypt(f.read(), password)
        if old is not None:
            return path, old
        n += 1


def margin_request(text):
    """網頁送來的 {"rid": 編號, "mg": 加密後的抽水設定}；不是這種要求時回傳 None"""
    try:
        q = json.loads(text)
        return (str(q.get("rid", ""))[:40], str(q["mg"])) if isinstance(q, dict) and "mg" in q else None
    except ValueError:
        return None


def update_margin(box, blob, folder, password):
    """改所有人共用的抽水率和抽水模式，並把這次調整加進歷史檔（只增不改）。"""
    q = unseal(blob, password)
    m, vm = (q.get("m"), q.get("vm")) if isinstance(q, dict) else (None, None)
    if isinstance(m, bool) or not isinstance(m, (int, float)) or not 0 <= m <= 40 or vm not in ("prop", "avg"):
        raise Stop("抽水率要在 0 到 40 之間，沒有更新")
    if not folder:
        raise Stop("沒有歷史檔資料夾")
    mg = {"m": round(m, 2), "vm": vm, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    path, log = open_hist(folder, "settings", password, {"v": 1, "log": []})
    log["log"].append(mg)
    with open(path, "wb") as f:
        f.write(encrypt(log, password))
    box["mg"] = mg
    return f"抽水率已改為 {mg['m']:g}%・{'比例' if vm == 'prop' else '平均'}，其他人約 1 分鐘內更新"


def update_fav(box, blob, password):
    """合併網頁送來的熱門名單變更：{"t": {隊伍: 是否熱門}, "p": {球員: 是否熱門}}，用共用密碼加密。"""
    try:
        q = unseal(blob, password)
        change = {k: {str(n): bool(on) for n, on in dict(q[k]).items()} for k in "tp"}
    except (ValueError, KeyError, TypeError, OSError, EOFError):
        raise Stop("網頁送來的內容格式不對，請重新整理網頁再試")
    ok = {"t": lambda n: n in P.TEAMS, "p": lambda n: re.fullmatch(r"[0-9a-z ]{2,60}", n)}
    new = {}
    for k in "tp":
        names = dict.fromkeys(box["fav"].get(k, []))
        for n, on in change[k].items():
            if not ok[k](n):
                raise Stop("熱門名單裡有無法辨識的隊伍或球員，沒有更新")
            names.pop(n, None)
            if on:
                names[n] = None
        new[k] = list(names)
    if len(new["p"]) > 500:
        raise Stop("熱門球員最多 500 位，沒有更新")
    box["fav"] = {**new, "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    return f"熱門名單已同步給所有人（{len(new['t'])} 隊、{len(new['p'])} 位球員）"


def result_request(text):
    """網頁送來的 {"rid": 編號, "res": 比賽日（台灣）}；不是這種要求時回傳 None"""
    try:
        q = json.loads(text)
        if not isinstance(q, dict) or "res" not in q:
            return None
        return str(q.get("rid", ""))[:40], str(q["res"])
    except ValueError:
        return None


def fetch_results(day, folder, password):
    """測試評估用：抓 Polymarket 已結算的球員盤口當賽果，加密存成 日期.result.enc，不花 The Odds API 點數。
    每筆是 [客隊, 主隊, 球員, 項目, 至少幾, 1 大／0 小]。Polymarket 對沒出賽的球員一律判小。"""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise Stop("日期格式不對，請重新整理網頁再試")
    try:
        start = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=P.TPE)
    except ValueError:
        raise Stop("日期格式不對，請重新整理網頁再試")
    if start > datetime.now(timezone.utc):
        raise Stop("這天的比賽還沒開始，沒有賽果")
    end, out, iso = start + timedelta(days=1), {}, lambda t: t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for stat in P.STATS:
        cursor = None
        for _ in range(60):
            q = {"sports_market_types": stat, "closed": "true", "limit": P.PAGE, "end_date_min": iso(start - timedelta(hours=1)),
                 "end_date_max": iso(end + timedelta(hours=1))}
            if cursor:
                q["after_cursor"] = cursor
            try:
                d = P.http_json(f"{P.GAMMA}/markets/keyset?{urllib.parse.urlencode(q)}")
            except (OSError, ValueError):
                raise Stop("連不到 Polymarket，請稍後再試")
            for m in d.get("markets") or []:
                ev = (P.as_list(m.get("events")) or [{}])[0]
                t, line = P.parse_time(m.get("gameStartTime")), P.num(m.get("line"))
                teams = P.split_title(ev.get("title") or "")
                names = [str(x).lower() for x in P.as_list(m.get("outcomes"))]
                prices = [P.num(x) for x in P.as_list(m.get("outcomePrices"))]
                if (not (ev.get("slug") or m.get("slug") or "").startswith("nba-") or t is None or not start <= t < end
                        or line is None or len(teams) != 2 or len(prices) != 2 or m.get("closed") is not True):
                    continue
                i = next((names.index(n) for n in ("yes", "over") if n in names), None)
                if i is None or sorted(prices, key=lambda x: x or 0) != [0, 1]:       # 退回或還沒有結論的不算
                    continue
                pl = (m.get("question") or "").rsplit(":", 1)[0].strip()
                out[teams[0][0], teams[1][0], pl, stat, int(line // 1) + 1] = int(prices[i])
            cursor = d.get("next_cursor")
            if not cursor:
                break
        else:
            raise Stop("Polymarket 的資料太多，沒有抓完，請稍後再試")
    if not out:
        raise Stop("Polymarket 還沒有這天的賽果，請等比賽結束後再試")
    with open(os.path.join(folder, day + ".result.enc"), "wb") as f:
        f.write(encrypt({"v": 1, "src": "Polymarket", "at": iso(datetime.now(timezone.utc)), "r": [[*k, v] for k, v in out.items()]}, password))
    return f"已更新 {len({k[:2] for k in out})} 場的賽果，不扣點"


def when(t):
    return datetime.fromisoformat(t.replace("Z", "+00:00")).astimezone(timezone.utc)


def teams_of(away, home):
    return {t[0] for t in P.split_title(f"{away} vs. {home}")}


def api(path, key):
    req = urllib.request.Request(API + path, headers={"x-api-key": key, "Accept": "application/json",
                                                      "User-Agent": "nba-props-report/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            head = [r.headers.get("x-requests-" + k) for k in ("remaining", "last")]
            return (json.loads(r.read()), *(None if x is None else int(float(x)) for x in head))
    except urllib.error.HTTPError as e:
        try:
            code = json.loads(e.read()).get("error_code", "")
        except ValueError:
            code = ""
        why = {"INVALID_KEY": "金鑰不正確，請更新 ODDS_API_KEY", "MISSING_KEY": "金鑰不正確，請更新 ODDS_API_KEY",
               "OUT_OF_USAGE_CREDITS": "本月額度已用完", "INVALID_MARKET": "有玩法不被 API 接受"}
        raise Stop(why.get(code, f"The Odds API 回應錯誤（{e.code} {code}）"))
    except (urllib.error.URLError, TimeoutError, OSError):
        raise Stop("連不到 The Odds API")


def quotes(d, zh):
    q = []
    for b in d.get("bookmakers") or []:
        for m in b.get("markets") or []:
            st = m["key"].replace("player_", "", 1)
            alt = st.endswith("_alternate")
            st = st[:-10] if alt else st
            if st not in zh:
                continue
            for o in m.get("outcomes") or []:
                side = {"Over": "O", "Under": "U", "Yes": "O", "No": "U"}.get(o.get("name"))
                who = o.get("description") if side else " ".join(x for x in (o.get("description"), o.get("name")) if x)
                if who and (side or "basket" in st):
                    q.append([b["title"], int(alt), who, st, side or "O", o.get("point"), o["price"]])
    return q


def not_open(d, markets, zh):
    """這場還沒有莊家開的玩法（不扣點）。主盤和多球頭都沒開只寫玩法名稱。"""
    got = {m["key"].removeprefix("player_") for b in d.get("bookmakers") or [] for m in b.get("markets") or [] if m.get("outcomes")}
    miss, out = [m for m in markets if m not in got], []
    if len(miss) == len(markets):
        return "莊家還沒開"
    for k in dict.fromkeys(m.removesuffix("_alternate") for m in miss):
        both = k in miss and (k + "_alternate" in miss or k + "_alternate" not in markets)
        out.append(zh[k] + ("" if both else "（多球頭）" if k not in miss else "（主盤）"))
    return "、".join(out) + "還沒開" if out else ""


def fetch(box, key, want, markets, limit):
    """抓取並合併到 box。回傳要顯示給盤手的結果文字。"""
    zh = {k: n for k, n, _ in market_list()}
    now, today = datetime.now(timezone.utc), datetime.now(P.TPE).strftime("%Y-%m-%d")
    if box["usage"].get("day") != today:
        box["usage"] = {"day": today, "used": 0}
    events, left, _ = api("/events", key)
    box["left"] = left
    games = []
    for e in sorted(events, key=lambda e: e["commence_time"]):
        start, names = when(e["commence_time"]), teams_of(e["away_team"], e["home_team"])
        if now < start <= now + timedelta(hours=HOURS) and any(
                teams_of(a, h) == names and abs(t - start) < timedelta(hours=12) for a, h, t in want):
            games.append(e)
    if not games:
        raise Stop("找不到選取的比賽，可能已經開賽，沒有扣點")
    rest = None if limit is None else max(0, limit - box["usage"]["used"])
    can = [x for x in (rest, left) if x is not None]
    room = max(0, min(can)) // len(markets) if can else len(games)
    skipped, games = games[room:], games[:room]
    if not games:
        raise Stop(f"點數不夠：一場最多要 {len(markets)} 點，" + (f"今天還能用 {rest} 點，" if rest is not None else "") + f"本月剩 {left} 點，沒有抓取")
    done, cost, errors = [], 0, []
    at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")      # 同一次抓取用同一個時間，歷史版本才好對照
    for e in games:
        name = " vs ".join(t[1] for t in P.split_title(f"{e['away_team']} vs. {e['home_team']}"))
        try:
            d, left, last = api(f"/events/{e['id']}/odds?regions=us&oddsFormat=decimal&markets="
                                + ",".join("player_" + m for m in markets), key)
        except Stop as err:
            errors.append(f"{name}：{err}")
            if "額度" in str(err) or "金鑰" in str(err):
                break
            continue
        new, old, taken = quotes(d, zh), box["data"].get(e["id"], {}), set(markets)
        paid = last if last is not None else len({(x[3], x[1]) for x in new})
        cost += paid
        box["left"] = left if left is not None else box["left"]
        keep = [x for x in old.get("q", []) if x[3] + ("_alternate" if x[1] else "") not in taken]
        if keep or new:
            box["data"][e["id"]] = {
                "g": {"id": e["id"], "home": e["home_team"], "away": e["away_team"], "t": e["commence_time"]},
                "at": at, "t": {**old.get("t", {}), **{m: at for m in markets}}, "q": keep + new}
        miss = not_open(d, markets, zh)
        done.append(f"{name}：用 {paid} 點" + (f"，{miss}" if miss else ""))
    box["usage"]["used"] += cost
    if not done:
        raise Stop("；".join(errors))
    text = f"已抓 {len(done)} 場，共用了 {cost} 點" + (f"；另有 {len(skipped)} 場因點數不夠沒有抓" if skipped else "")
    return "\n".join([text, *done, *errors])           # 第一行是總結，之後一場一行


def archive(box, folder, password):
    """把 box 裡還沒存過的抓取結果加進歷史檔。檔名是比賽日（台灣），同一場的每次抓取各存一筆，不會改動舊的。"""
    days = {}
    for gid, d in box["data"].items():
        days.setdefault(when(d["g"]["t"]).astimezone(P.TPE).strftime("%Y-%m-%d"), {})[gid] = d
    for day, games in days.items():
        path, old = open_hist(folder, day, password, {"v": 1, "games": {}})
        changed = False
        for gid, d in games.items():
            rec, by_time = old["games"].setdefault(gid, {"g": d["g"], "s": []}), {}
            times = d.get("t") or {}
            for m, t in times.items():
                by_time.setdefault(t, {"m": [], "q": []})["m"].append(m)
            for x in d["q"]:
                m = x[3] + ("_alternate" if x[1] else "")
                t = times.get(m, d["at"])
                s = by_time.setdefault(t, {"m": [], "q": []})
                if m not in s["m"]:
                    s["m"].append(m)
                s["q"].append(x)
            have = {s["at"] for s in rec["s"]}
            for t in sorted(set(by_time) - have):
                rec["s"].append({"at": t, **by_time[t]})
                changed = True
        if changed:
            with open(path, "wb") as f:
                f.write(encrypt(old, password))


def main():
    key, password = os.environ.get("ODDS_API_KEY", "").strip(), os.environ.get("ODDS_PASSWORD", "").strip()
    missing = [n for n in ("ODDS_API_KEY", "ODDS_PASSWORD") if not os.environ.get(n, "").strip()]
    if missing:
        raise Stop("尚未設定 GitHub Secrets：" + "、".join(missing))
    if len(password) < MIN_PASSWORD:
        raise Stop(f"ODDS_PASSWORD 至少要 {MIN_PASSWORD} 個字")
    try:
        limit = int(os.environ.get("ODDS_DAILY_LIMIT") or 0) or None        # None = 沒有每日上限
    except ValueError:
        raise Stop("ODDS_DAILY_LIMIT 要填整數")
    old = None
    if os.path.exists(ENC):
        with open(ENC, "rb") as f:
            old = decrypt(f.read(), password)
        if old is None:
            say("⚠️ 共用密碼已更換，舊資料無法沿用，請重新抓取")
    old = old or {}
    box = {k: old.get(k, d) for k, d in (("data", {}), ("usage", {}), ("left", None), ("result", None), ("fav", {}), ("mg", None))}
    text, problem = os.environ.get("ODDS_REQUEST", "").strip(), None
    if text:
        rid, q, res, mg = "", None, None, None
        try:
            q, res, mg = fav_request(text), result_request(text), margin_request(text)
            if mg:
                rid = mg[0]
                msg = update_margin(box, mg[1], HIST, password)
            elif res:
                rid = res[0]
                if not HIST:
                    raise Stop("沒有歷史檔資料夾")
                msg = fetch_results(res[1], HIST, password)
            elif q:
                rid = q[0]              # 先記下編號，失敗時網頁才等得到結果
                msg = update_fav(box, q[1], password)
            else:
                rid, want, markets = read_request(text)
                msg = fetch(box, key, want, markets, limit)
        except Stop as e:
            problem, msg = e, str(e)
        box["result"] = {"rid": rid, "ok": problem is None, "text": msg}
        if not problem:
            say("✅ 抽水率已更新，沒有扣點" if mg else f"✅ {msg}" if res else "✅ 熱門名單已更新，沒有扣點" if q else f"✅ {msg.splitlines()[0]}，本月剩 {box['left']} 點")
    else:
        say("沒有收到抓取要求，只更新設定，沒有扣點")
    if HIST:
        try:
            archive(box, HIST, password)
        except Exception as e:                  # 存檔失敗不能擋住抓取結果，但一定要讓人看到
            say(f"⚠️ 歷史存檔失敗（{type(e).__name__}）")
            problem = problem or Stop("歷史存檔失敗，請通知主管")
            if box["result"]:
                box["result"] = {**box["result"], "ok": False, "text": box["result"]["text"] + "；⚠️ 歷史存檔失敗，請通知主管"}
    cut = (datetime.now(timezone.utc) - timedelta(hours=KEEP_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    box["data"] = {k: v for k, v in box["data"].items() if v["g"]["t"] > cut}
    box.update(v=2, at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"), limit=limit,
               token=os.environ.get("ODDS_TRIGGER_TOKEN", "").strip() or None)
    with open(ENC, "wb") as f:
        f.write(encrypt(box, password))
    if problem:
        raise problem


if __name__ == "__main__":
    try:
        main()
    except Stop as e:
        say(f"❌ 基準賠率：{e}")
        sys.exit(1)
