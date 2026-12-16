#!/usr/bin/env python3
# fetch_revenue.py v1.1 — 電商平台月營收＋每月股價（momo 8454、PChome 8044）
#
# 用法：
#   python3 fetch_revenue.py backfill   # 一次回補全部歷史營收與股價（FinMind，每家各 1 次請求）
#   python3 fetch_revenue.py            # 每日排程：營收只在上個月還沒有時才抓；股價每天更新本月與上月
#   python3 fetch_revenue.py --force    # 不管有沒有，都重抓近 13 個月並和官方比對
#
# 資料來源：
#   主要：FinMind TaiwanStockMonthRevenue（需 ~/.momo_notify.env 的 FINMIND_TOKEN）
#   備援：證交所 OpenAPI（上市，momo）、櫃買中心 OpenAPI（上櫃，PChome），只有最新一個月
# 輸出：snapshots/ecom_revenue.csv（營收，單位：元）
#       snapshots/ecom_price.csv（每月股價：月底收盤、月高、月低、成交量；未還原權息）
#       兩檔都由 run_monitor.sh 下一次推送時一起上傳
# 告警：每月 11 日後上個月仍缺資料、或兩個來源金額不一致時，寄信給 ADMIN_EMAIL（同一件事一個月只寄一次）

import csv
import json
import os
import smtplib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from email.mime.text import MIMEText
from email.utils import formataddr
from zoneinfo import ZoneInfo

TW = ZoneInfo("Asia/Taipei")
BASE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(BASE, "snapshots", "ecom_revenue.csv")
PRICE_OUT = os.path.join(BASE, "snapshots", "ecom_price.csv")
PRICE_FIELDS = ["stock_id", "ym", "close", "last_date", "high", "low", "volume_lots", "updated"]
ENV_PATH = os.path.expanduser("~/.momo_notify.env")
STATE_PATH = os.path.expanduser("~/.momo_revenue_state.json")

# 公司代號：(顯示名稱, 市場)；TWSE＝上市、TPEx＝上櫃
COMPANIES = {
    "8454": ("momo 富邦媒", "TWSE"),
    "8044": ("PChome 網家", "TPEx"),
}
FIELDS = ["stock_id", "name", "ym", "revenue", "source", "updated"]

FINMIND_URL = "https://api.finmindtrade.com/api/v4/data"
OFFICIAL_URL = {
    "TWSE": "https://openapi.twse.com.tw/v1/opendata/t187ap05_L",
    "TPEx": "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O",
}
ALERT_DAY = 11          # 每月這天（含）之後上個月還沒資料才告警
MISMATCH_TOL = 1000     # 兩來源差距超過 1,000 元視為不一致（官方單位為千元）

MODE_BACKFILL = len(sys.argv) > 1 and sys.argv[1] == "backfill"
FORCE = "--force" in sys.argv


# ---------------- 設定、狀態 ----------------
def load_env():
    env = {}
    try:
        with open(ENV_PATH, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip("'\"")
    except FileNotFoundError:
        pass
    return env


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"alerted": {}}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, STATE_PATH)


def send_alert(env, state, key, subject, body):
    """同一個 key 只寄一次；沒有寄信設定就只印出來。"""
    print(f"  ⚠️ {subject}\n     {body}")
    if state["alerted"].get(key):
        print("     （這件事已經通知過，不再寄信）")
        return
    user, pw, to = env.get("GMAIL_USER"), env.get("GMAIL_APP_PASSWORD"), env.get("ADMIN_EMAIL")
    if not (user and pw and to):
        print("     （沒有寄信設定，只記錄在 log）")
        return
    msg = MIMEText(body.replace("\n", "<br>"), "html", "utf-8")
    msg["Subject"] = f"[電商營收] {subject}"
    msg["From"] = formataddr(("momo 追蹤通知", user))
    msg["To"] = to
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(user, pw)
            s.send_message(msg)
        print(f"     ✉️ 已寄出：{to}")
        state["alerted"][key] = datetime.now(TW).strftime("%Y-%m-%d %H:%M")
    except Exception as e:
        print(f"     ❌ 寄信失敗：{e}")


# ---------------- CSV ----------------
def read_rows():
    rows = {}
    try:
        with open(OUT, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                rows[(r["stock_id"], r["ym"])] = r
    except FileNotFoundError:
        pass
    return rows


def write_rows(rows):
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for k in sorted(rows, key=lambda k: (k[1], k[0])):
            w.writerow({c: rows[k].get(c, "") for c in FIELDS})
    os.replace(tmp, OUT)


# ---------------- HTTP ----------------
class StopFinMind(Exception):
    """額度用完或 IP 被暫時封鎖：本次不要再呼叫 FinMind。"""


def http_json(url, params=None, headers=None, tries=2):
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers=dict({"User-Agent": "momo-sales-monitor"}, **(headers or {})))
    last = None
    for i in range(tries):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode("utf-8-sig"))
        except urllib.error.HTTPError as e:
            if e.code in (402, 403):
                raise StopFinMind(f"HTTP {e.code}")
            if 400 <= e.code < 500:        # 參數錯誤之類，重試也沒用
                raise RuntimeError(f"HTTP {e.code}：{e.read()[:200]!r}")
            last = e
        except Exception as e:
            last = e
        if i < tries - 1:
            time.sleep(10)
    raise RuntimeError(f"連線失敗：{last}")


def fetch_finmind(token, sid, start):
    d = http_json(FINMIND_URL,
                  {"dataset": "TaiwanStockMonthRevenue", "data_id": sid, "start_date": start},
                  {"Authorization": f"Bearer {token}"})
    if d.get("status") not in (200, None):
        raise RuntimeError(f"FinMind 回傳：{d.get('msg')}")
    out = {}
    for r in d.get("data", []):
        ym = f"{int(r['revenue_year']):04d}-{int(r['revenue_month']):02d}"
        out[ym] = int(round(float(r["revenue"])))
    return out


def fetch_official(market):
    """回傳 {公司代號: (ym, 營收元)}，只有最新公告的那個月。"""
    data = http_json(OFFICIAL_URL[market])
    out = {}
    for r in data:
        sid = str(r.get("公司代號", "")).strip()
        if sid not in COMPANIES:
            continue
        roc = str(r.get("資料年月", "")).strip()          # 例：11511 = 民國 115 年 11 月
        rev = str(r.get("營業收入-當月營收", "")).replace(",", "").strip()
        if len(roc) < 4 or not rev:
            continue
        y, m = int(roc[:-2]) + 1911, int(roc[-2:])
        out[sid] = (f"{y:04d}-{m:02d}", int(round(float(rev) * 1000)))   # 千元 → 元
    return out


# ---------------- 主流程 ----------------
def prev_month(now):
    y, m = now.year, now.month - 1
    if m == 0:
        y, m = y - 1, 12
    return f"{y:04d}-{m:02d}"


def months_back(now, n):
    y, m = now.year, now.month - n
    while m <= 0:
        y, m = y - 1, m + 12
    return f"{y:04d}-{m:02d}-01"


def update_revenue(now, env, state, token):
    stamp = now.strftime("%Y-%m-%d %H:%M")
    target = prev_month(now)
    rows = read_rows()
    print(f"===== 電商月營收 {stamp}（目標月份 {target}）=====")

    missing = [sid for sid in COMPANIES if (sid, target) not in rows]
    if not MODE_BACKFILL and not FORCE and not missing:
        print(f"  {target} 資料都已經有了，不需要抓。")
        return

    # 1) FinMind
    start = "1999-01-01" if MODE_BACKFILL else months_back(now, 13)
    fm_ok = set()
    if not token:
        print("  ⚠️ ~/.momo_notify.env 沒有 FINMIND_TOKEN，改用官方來源")
    else:
        for sid, (name, _) in COMPANIES.items():
            try:
                got = fetch_finmind(token, sid, start)
            except StopFinMind as e:
                print(f"  ⚠️ FinMind 暫停使用（{e}），本次改用官方來源")
                break
            except Exception as e:
                print(f"  ⚠️ FinMind {sid} {name} 失敗：{e}")
                continue
            changed = 0
            for ym, rev in got.items():
                old = rows.get((sid, ym))
                if old and int(old["revenue"]) == rev:
                    continue
                if old:
                    print(f"  ✏️ {sid} {ym} 營收更正：{int(old['revenue']):,} → {rev:,}")
                rows[(sid, ym)] = {"stock_id": sid, "name": name, "ym": ym,
                                   "revenue": rev, "source": "finmind", "updated": stamp}
                changed += 1
            fm_ok.add(sid)
            first = min(got) if got else "-"
            last = max(got) if got else "-"
            print(f"  FinMind {sid} {name}：{len(got)} 個月（{first} ～ {last}），新增或更正 {changed} 筆")
            time.sleep(1)

    # 2) 官方 OpenAPI：補 FinMind 沒有的最新月份，並互相比對（回補模式不用）
    if not MODE_BACKFILL:
        for market in sorted({mk for _, mk in COMPANIES.values()}):
            try:
                off = fetch_official(market)
            except Exception as e:
                print(f"  ⚠️ 官方 {market} 失敗：{e}")
                continue
            for sid, (ym, rev) in off.items():
                name = COMPANIES[sid][0]
                old = rows.get((sid, ym))
                if not old:
                    rows[(sid, ym)] = {"stock_id": sid, "name": name, "ym": ym,
                                       "revenue": rev, "source": "official", "updated": stamp}
                    print(f"  官方 {sid} {name}：補上 {ym} {rev:,} 元")
                elif abs(int(old["revenue"]) - rev) > MISMATCH_TOL:
                    send_alert(env, state, f"mismatch:{sid}:{ym}",
                               f"{name} {ym} 兩個來源金額不一致",
                               f"資料檔（{old['source']}）：{int(old['revenue']):,} 元\n"
                               f"官方 OpenAPI：{rev:,} 元\n"
                               f"請到公開資訊觀測站確認；資料檔暫不更動。")
                else:
                    print(f"  官方 {sid} {name} {ym}：與資料檔一致 ✓")

    write_rows(rows)

    # 3) 缺資料告警
    still = [sid for sid in COMPANIES if (sid, target) not in rows]
    if still and MODE_BACKFILL:
        print(f"  回補完成；{target} 尚缺：{'、'.join(COMPANIES[s][0] for s in still)}（之後每日排程會補）")
    elif still and now.day >= ALERT_DAY:
        names = "、".join(COMPANIES[s][0] for s in still)
        send_alert(env, state, f"missing:{target}",
                   f"{target} 月營收仍未取得",
                   f"缺少：{names}\n依規定上市櫃公司應於每月 10 日前公告。\n"
                   f"可能原因：FinMind 尚未更新、額度用完，或官方 OpenAPI 連不上。\n"
                   f"系統會每天繼續嘗試；可在 VM 執行 python3 fetch_revenue.py --force 手動重抓。")
    elif still:
        print(f"  {target} 還沒公告：{'、'.join(COMPANIES[s][0] for s in still)}（{ALERT_DAY} 日前不告警）")
    else:
        print(f"  ✅ {target} 資料齊全")

    print(f"  共 {len(rows)} 筆 → {os.path.relpath(OUT, BASE)}")


# ---------------- 股價 ----------------
def read_price():
    rows = {}
    try:
        with open(PRICE_OUT, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                rows[(r["stock_id"], r["ym"])] = r
    except FileNotFoundError:
        pass
    return rows


def write_price(rows):
    tmp = PRICE_OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=PRICE_FIELDS)
        w.writeheader()
        for k in sorted(rows, key=lambda k: (k[1], k[0])):
            w.writerow({c: rows[k].get(c, "") for c in PRICE_FIELDS})
    os.replace(tmp, PRICE_OUT)


def fetch_price_months(token, sid, start):
    """FinMind 日股價 → 每月彙總 {ym: {...}}。"""
    d = http_json(FINMIND_URL,
                  {"dataset": "TaiwanStockPrice", "data_id": sid, "start_date": start},
                  {"Authorization": f"Bearer {token}"})
    if d.get("status") not in (200, None):
        raise RuntimeError(f"FinMind 回傳：{d.get('msg')}")
    months = {}
    for r in sorted(d.get("data", []), key=lambda r: r["date"]):
        close = float(r.get("close") or 0)
        if close <= 0:                      # 停牌或無成交的日子
            continue
        ym = r["date"][:7]
        m = months.setdefault(ym, {"high": 0.0, "low": 1e12, "vol": 0})
        m["close"], m["last_date"] = close, r["date"]
        m["high"] = max(m["high"], float(r.get("max") or close))
        m["low"] = min(m["low"], float(r.get("min") or close))
        m["vol"] += int(float(r.get("Trading_Volume") or 0))
    return months


def update_price(now, token):
    stamp = now.strftime("%Y-%m-%d %H:%M")
    print(f"===== 每月股價 {stamp} =====")
    if not token:
        print("  ⚠️ 沒有 FINMIND_TOKEN，略過股價")
        return
    rows = read_price()
    # 回補從頭抓；平常重抓上個月與本月（上個月可能在月初才補齊最後幾天）
    start = "1999-01-01" if MODE_BACKFILL else months_back(now, 1)
    for sid, (name, _) in COMPANIES.items():
        try:
            months = fetch_price_months(token, sid, start)
        except StopFinMind as e:
            print(f"  ⚠️ FinMind 暫停使用（{e}），股價明天再試")
            break
        except Exception as e:
            print(f"  ⚠️ 股價 {sid} {name} 失敗：{e}")
            continue
        for ym, m in months.items():
            rows[(sid, ym)] = {"stock_id": sid, "ym": ym, "close": f"{m['close']:g}",
                               "last_date": m["last_date"], "high": f"{m['high']:g}",
                               "low": f"{m['low']:g}", "volume_lots": round(m["vol"] / 1000),
                               "updated": stamp}
        if months:
            last = max(months)
            print(f"  {sid} {name}：{len(months)} 個月（{min(months)} ～ {last}），"
                  f"最新收盤 {months[last]['close']:g} 元（{months[last]['last_date']}）")
        else:
            print(f"  {sid} {name}：沒有新的股價資料")
        time.sleep(1)
    write_price(rows)
    print(f"  共 {len(rows)} 筆 → {os.path.relpath(PRICE_OUT, BASE)}")


def main():
    now = datetime.now(TW)
    env = load_env()
    state = load_state()
    token = env.get("FINMIND_TOKEN", "")
    try:
        update_revenue(now, env, state, token)
    finally:
        save_state(state)
    update_price(now, token)


if __name__ == "__main__":
    main()
