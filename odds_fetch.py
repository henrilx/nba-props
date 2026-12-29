# -*- coding: utf-8 -*-
"""
共用基準賠率：手動觸發時向 The Odds API 抓一次，加密後放上網站給盤手看。
由 .github/workflows/update.yml 執行；沒有手動觸發抓取時只會沿用上次的加密檔，不花點數。

需要三個 GitHub Secrets：ODDS_API_KEY（金鑰）、ODDS_PASSWORD（共用密碼）、ODDS_MARGIN（抽水率，例如 8）
執行紀錄是公開的，所以這支程式不會印出賠率、抽水率、金鑰或密碼。
"""
import gzip
import json
import math
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

import polymarket_nba_props as P

API = os.environ.get("ODDS_API", "https://api.the-odds-api.com/v4/sports/basketball_nba")
ITER = 600_000            # PBKDF2 次數，要和 odds.html 一致
MIN_PASSWORD = 16
HOURS = 24                # 只抓未來幾小時內開賽的比賽
KEEP_HOURS = 5            # 開賽後幾小時從共用資料移除
STATE_DIR, OUT = sys.argv[1], sys.argv[2]
ENC, STATE = os.path.join(STATE_DIR, "odds.enc"), os.path.join(STATE_DIR, "state.json")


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


def pick_markets(mode, custom):
    ms = market_list()
    if "自訂" not in mode:
        full = "僅主盤" not in mode
        return [x for k, _, _ in ms[:6] for x in ([k, k + "_alternate"] if full else [k])]
    by, out = {zh.replace(" ", "").lower(): (k, a) for k, zh, a in ms}, []
    for part in re.split(r"[、,，;；\n]+", custom.replace("＋", "+")):
        name = part.replace(" ", "").lower()
        if not name:
            continue
        full = name.endswith("全抓")
        name = re.sub(r"[:：]?(全抓|僅主盤)$", "", name)
        if name not in by:
            raise Stop(f"看不懂玩法「{part.strip()}」。可用：{'、'.join(zh for _, zh, _ in ms)}")
        k, alt = by[name]
        out += [k, k + "_alternate"] if full and alt else [k]
    if not out:
        raise Stop("選了自訂玩法，但沒有填要抓哪些")
    return list(dict.fromkeys(out))


def pick_teams(text):
    """回傳英文隊名集合；沒填回傳 None（全部）。"""
    want = [w for w in re.split(r"[、,，;；\s]+", text.strip()) if w]
    if not want:
        return None
    out = set()
    for w in want:
        hit = {en for en, (zh, abbr, alias) in P.TEAMS.items()
               if w.lower() in [x.lower() for x in (en, zh, abbr, *alias.split())]}
        if not hit:
            raise Stop(f"找不到球隊「{w}」")
        out |= hit
    return out


def api(path, key):
    req = urllib.request.Request(API + path, headers={"x-api-key": key, "Accept": "application/json",
                                                      "User-Agent": "nba-props-report/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            left = r.headers.get("x-requests-remaining")
            return json.loads(r.read()), None if left is None else int(float(left))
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


def fetch(data, key):
    markets = pick_markets(os.environ.get("ODDS_MODE", ""), os.environ.get("ODDS_MARKETS", ""))
    teams = pick_teams(os.environ.get("ODDS_TEAMS", ""))
    try:
        limit = int(os.environ.get("ODDS_LIMIT") or 60)
    except ValueError:
        raise Stop("點數上限要填整數")
    zh = {k: n for k, n, _ in market_list()}
    now = datetime.now(timezone.utc)
    events, left = api("/events", key)
    games = []
    for e in sorted(events, key=lambda e: e["commence_time"]):
        start = datetime.fromisoformat(e["commence_time"].replace("Z", "+00:00"))
        names = {t[0] for t in P.split_title(f"{e['away_team']} vs. {e['home_team']}")}
        if now < start <= now + timedelta(hours=HOURS) and (teams is None or names & teams):
            games.append(e)
    if not games:
        raise Stop(f"未來 {HOURS} 小時沒有符合條件的比賽，沒有扣點")
    room = min(limit, left if left is not None else limit) // len(markets)
    skipped, games = games[room:], games[:room]
    if not games:
        raise Stop(f"一場最多要 {len(markets)} 點，超過這次上限或剩餘額度，沒有抓取")
    done, start_left = [], left
    for e in games:
        name = " vs ".join(t[1] for t in P.split_title(f"{e['away_team']} vs. {e['home_team']}"))
        try:
            d, l = api(f"/events/{e['id']}/odds?regions=us&oddsFormat=decimal&markets="
                       + ",".join("player_" + m for m in markets), key)
        except Stop as err:
            say(f"⚠️ {name}：{err}")
            if "額度" in str(err) or "金鑰" in str(err):
                break
            continue
        left = l if l is not None else left
        at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        new, old, taken = quotes(d, zh), data.get(e["id"], {}), set(markets)
        keep = [x for x in old.get("q", []) if x[3] + ("_alternate" if x[1] else "") not in taken]
        if keep or new:
            data[e["id"]] = {"g": {"id": e["id"], "home": e["home_team"], "away": e["away_team"], "t": e["commence_time"]},
                             "at": at, "t": {**old.get("t", {}), **{m: at for m in markets}}, "q": keep + new}
        done.append(name + ("" if new else "（莊家還沒開）"))
    used = "" if left is None or start_left is None else f"，用了 {start_left - left} 點，本月剩 {left} 點"
    say(f"✅ 基準賠率已抓 {len(done)} 場{used}\n\n" + "\n".join("- " + n for n in done))
    if skipped:
        say(f"⚠️ 另有 {len(skipped)} 場因點數上限沒有抓，需要的話請調高「最多花幾點」")
    return bool(done)


def main():
    os.makedirs(STATE_DIR, exist_ok=True)
    os.makedirs(OUT, exist_ok=True)
    key, password = os.environ.get("ODDS_API_KEY", "").strip(), os.environ.get("ODDS_PASSWORD", "").strip()
    want = os.environ.get("ODDS_FETCH") == "true"
    missing = [n for n in ("ODDS_API_KEY", "ODDS_PASSWORD", "ODDS_MARGIN") if not os.environ.get(n, "").strip()]
    if missing:
        if want:
            raise Stop("尚未設定 GitHub Secrets：" + "、".join(missing))
        return print("共用基準賠率尚未設定，略過")
    if len(password) < MIN_PASSWORD:
        raise Stop(f"ODDS_PASSWORD 至少要 {MIN_PASSWORD} 個字")
    try:
        margin = float(os.environ["ODDS_MARGIN"].strip().rstrip("%"))
    except ValueError:
        margin = math.nan
    if not 0 <= margin <= 40:
        raise Stop("ODDS_MARGIN 要填 0 到 40 的數字，例如 8")

    old = None
    if os.path.exists(ENC):
        with open(ENC, "rb") as f:
            old = decrypt(f.read(), password)
        if old is None:
            say("⚠️ 共用密碼已更換，舊資料無法沿用，請重新抓取一次")
            os.remove(ENC)
    state = {}
    if os.path.exists(STATE):
        with open(STATE, encoding="utf-8") as f:
            state = json.load(f)
    data, run = dict((old or {}).get("data", {})), os.environ.get("GITHUB_RUN_ID", "")
    fetched, problem = False, None
    if want and (not run or state.get("run") != run):       # 重跑同一次執行時不重複扣點
        try:
            fetched = fetch(data, key)
        except Stop as e:
            problem = e
        if fetched:
            state["run"] = run
    cut = (datetime.now(timezone.utc) - timedelta(hours=KEEP_HOURS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    data = {k: v for k, v in data.items() if v["g"]["t"] > cut}
    if fetched or (old and (old["margin"] != margin or old["data"].keys() != data.keys())):
        at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(ENC, "wb") as f:
            f.write(encrypt({"v": 1, "at": at, "margin": margin, "data": data}, password))
        with open(STATE, "w", encoding="utf-8") as f:
            json.dump(state, f)
        if os.environ.get("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                f.write("changed=true\n")
        print("已更新共用基準賠率的加密檔")
    if os.path.exists(ENC):
        with open(ENC, "rb") as f, open(os.path.join(OUT, "odds.enc"), "wb") as g:
            g.write(f.read())
    if problem:
        raise problem


if __name__ == "__main__":
    try:
        main()
    except Stop as e:
        say(f"❌ 基準賠率：{e}")
        sys.exit(1)
