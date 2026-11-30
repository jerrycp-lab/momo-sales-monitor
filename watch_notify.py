#!/usr/bin/env python3
"""
watch_notify.py v1 — momo 特賣追蹤通知

用法：
  python3 watch_notify.py check          # 比對目前檔與下一檔（預抓）＋處理到期（由 run_monitor.sh 每次呼叫）
  python3 watch_notify.py digest         # 分類每日彙整：寄出「昨天」符合分類的限時搶購商品（每天早上排程一次）
  加上 --dry                              # 只印出信件內容，不寄信、不回寫試算表

規則：
  - 品號／關鍵字：第一次出現在限時搶購 → 寄「上特賣通知」（同一使用者同一檔合併一封），狀態改為「已通知」
  - 到期 → 寄「追蹤結束通知」，狀態改為「已結束」（品號、關鍵字、分類都會）
  - 大分類／中分類：每天早上寄前一天的彙整，不寄上特賣通知
  - 不提供售出量

設定讀取 ~/.momo_notify.env：GMAIL_USER、GMAIL_APP_PASSWORD、ADMIN_EMAIL、WATCH_API_URL、WATCH_API_TOKEN
寄送紀錄存在 ~/.momo_watch_state.json（不進 repo，避免重複寄信）
"""
import csv
import html
import json
import os
import smtplib
import sys
import urllib.request
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from email.utils import formataddr
from zoneinfo import ZoneInfo

TW = ZoneInfo("Asia/Taipei")
BASE = os.path.dirname(os.path.abspath(__file__))
SNAP = os.path.join(BASE, "snapshots")
ENV_PATH = os.path.expanduser("~/.momo_notify.env")
STATE_PATH = os.path.expanduser("~/.momo_watch_state.json")
HISTORY_DAYS = 90
SLOTS = ["0000", "0700", "1100", "1400", "1800", "2200"]
SLOT_START = {"0000": 0, "0700": 7, "1100": 11, "1400": 14, "1800": 18, "2200": 22}
ITEM_TYPES = ("品號", "關鍵字")
CAT_TYPES = ("大分類", "中分類")
DRY = "--dry" in sys.argv


# ---------------- 設定與狀態 ----------------
def load_env():
    env = {}
    with open(ENV_PATH, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip("'\"")
    for k in ("GMAIL_USER", "GMAIL_APP_PASSWORD", "WATCH_API_URL", "WATCH_API_TOKEN"):
        if not env.get(k):
            raise SystemExit(f"❌ ~/.momo_notify.env 缺少 {k}")
    return env


def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {"sent": {}}


def save_state(state):
    if DRY:
        return
    # 只保留 200 天內的紀錄
    cutoff = (datetime.now(TW) - timedelta(days=200)).strftime("%Y-%m-%d")
    state["sent"] = {k: v for k, v in state["sent"].items() if v >= cutoff}
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False)
    os.replace(tmp, STATE_PATH)


# ---------------- 後台 API ----------------
def api(env, body):
    body = dict(body, api_token=env["WATCH_API_TOKEN"])
    req = urllib.request.Request(
        env["WATCH_API_URL"], data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "text/plain;charset=utf-8"}, method="POST")
    with urllib.request.urlopen(req, timeout=60) as r:
        res = json.loads(r.read().decode("utf-8"))
    if not res.get("ok"):
        raise RuntimeError(res.get("msg", "後台回傳錯誤"))
    return res


def mark(env, marks):
    if DRY or not marks:
        return
    try:
        api(env, {"action": "vm_mark", "marks": marks})
    except Exception as e:
        print(f"  ⚠️ 回寫試算表失敗（本機紀錄已保存，不會重複寄信）：{e}")


# ---------------- 寄信 ----------------
def send_mail(env, to, subject, body_html):
    if DRY:
        print(f"\n===== [DRY] 寄給 {to}：{subject} =====")
        print(body_html.replace("<br>", "\n").replace("</tr>", "\n").replace("</p>", "\n")[:3000])
        return True
    msg = MIMEText(body_html, "html", "utf-8")
    msg["Subject"] = subject
    msg["From"] = formataddr(("momo 追蹤通知", env["GMAIL_USER"]))
    msg["To"] = to
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(env["GMAIL_USER"], env["GMAIL_APP_PASSWORD"])
            s.send_message(msg)
        print(f"  ✉️ 已寄出：{to}｜{subject}")
        return True
    except Exception as e:
        print(f"  ❌ 寄信失敗：{to}｜{subject}｜{e}")
        return False


# ---------------- 資料讀取 ----------------
def read_csv(path):
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


def load_categories():
    cats = {}
    for r in read_csv(os.path.join(SNAP, "momo_categories.csv")):
        cats[r["icode"]] = (r.get("cat_l1", ""), r.get("cat_l2", ""))
    return cats


def load_history(days=HISTORY_DAYS):
    cutoff = (datetime.now(TW) - timedelta(days=days)).strftime("%Y/%m/%d")
    return [r for r in read_csv(os.path.join(SNAP, "all_results.csv")) if r.get("date", "") >= cutoff]


def slot_label(date_str, slot):
    """('20261130','1800') → '2026/11/30 18:00'"""
    return f"{date_str[:4]}/{date_str[4:6]}/{date_str[6:]} {slot[:2]}:{slot[2:]}"


def current_and_next(now):
    date_str = now.strftime("%Y%m%d")
    cur = [s for s in SLOTS if SLOT_START[s] <= now.hour][-1]
    i = SLOTS.index(cur)
    if i + 1 < len(SLOTS):
        nxt = (date_str, SLOTS[i + 1])
    else:
        nxt = ((now + timedelta(days=1)).strftime("%Y%m%d"), SLOTS[0])
    return [(date_str, cur), nxt]


def slot_products(date_str, slot):
    rows = read_csv(os.path.join(SNAP, f"momo_{date_str}_{slot}_open.csv"))
    for r in rows:
        r["_slot"] = slot_label(date_str, slot)
    return rows


# ---------------- 比對 ----------------
def matches(item, p):
    if item["type"] == "品號":
        return p.get("icode") == item["content"]
    if item["type"] == "關鍵字":
        text = (p.get("brand", "") + " " + p.get("name", "")).lower()
        words = [w for w in item["content"].lower().split() if w]
        return bool(words) and all(w in text for w in words)
    return False


def cat_matches(item, icode, cats):
    c = cats.get(icode)
    if not c:
        return False
    if item["type"] == "大分類":
        return c[0] == item["content"]
    l1, _, l2 = item["content"].partition("／")
    return c[0] == l1 and c[1] == l2


# ---------------- 信件內容 ----------------
TD = 'style="padding:6px 10px;border-bottom:1px solid #eee;font-size:14px;vertical-align:top"'
TH = 'style="padding:6px 10px;border-bottom:2px solid #ddd;font-size:13px;color:#666;text-align:left"'
e = lambda s: html.escape(str(s or ""))


def momo_url(icode):
    return f"https://www.momoshop.com.tw/goods/GoodsDetail.jsp?i_code={icode}"


def money(v):
    return f"${int(v):,}" if str(v or "").isdigit() else e(v)


def price_txt(p):
    price = f"${int(p['price']):,}" if str(p.get("price", "")).isdigit() else e(p.get("price"))
    old = p.get("old_price")
    if str(old or "").isdigit():
        price += f' <span style="color:#999;text-decoration:line-through;font-size:12px">${int(old):,}</span>'
    return price


def product_card(p):
    name = e(f"{p.get('brand', '')} {p.get('name', '')}".strip())
    qty = f"{int(p['qty']):,} 組" if str(p.get("qty", "")).isdigit() else "—"
    return (
        '<table style="border-collapse:collapse;margin:8px 0 4px;border:1px solid #eee;border-radius:8px;width:100%;max-width:560px">'
        f'<tr><td colspan="2" style="padding:10px;font-size:16px;font-weight:bold;background:#fdf2f8">{name}</td></tr>'
        f'<tr><td {TD} width="90">開賣時間</td><td {TD}><b>{e(p["_slot"])}</b></td></tr>'
        f'<tr><td {TD}>價格</td><td {TD}><b style="color:#e84393">{price_txt(p)}</b></td></tr>'
        f'<tr><td {TD}>折扣</td><td {TD}>{e(p.get("discount")) or "—"}</td></tr>'
        f'<tr><td {TD}>組數</td><td {TD}>{qty}</td></tr>'
        f'<tr><td {TD}>品號</td><td {TD}>{e(p["icode"])}　<a href="{momo_url(p["icode"])}">前往商品頁 →</a></td></tr>'
        '</table>')


def history_html(p, history, cats):
    icode = p["icode"]
    out = []
    mine = [r for r in history if r.get("icode") == icode]
    out.append(f'<p style="margin:14px 0 4px;font-weight:bold">這個品項過去 {HISTORY_DAYS} 天上架紀錄（{len(mine)} 次）</p>')
    if mine:
        rows = "".join(
            f'<tr><td {TD}>{e(r["date"])} {e(r["slot"])}</td><td {TD}>{money(r["price"])}</td>'
            f'<td {TD}>{e(r["discount"])}</td><td {TD}>{e(r.get("qty_open"))}</td></tr>'
            for r in sorted(mine, key=lambda r: (r["date"], r["slot"]), reverse=True)[:10])
        out.append(f'<table style="border-collapse:collapse"><tr><th {TH}>檔期</th><th {TH}>價格</th>'
                   f'<th {TH}>折扣</th><th {TH}>組數</th></tr>{rows}</table>')
    else:
        out.append('<p style="color:#888;font-size:13px;margin:0">過去沒有上架紀錄，第一次出現。</p>')

    c = cats.get(icode)
    if not c or not c[1]:
        out.append('<p style="color:#888;font-size:13px">（新商品的分類要開檔後才抓得到，這次沒有中分類紀錄）</p>')
        return "".join(out)
    same = [r for r in history if cats.get(r.get("icode"), ("", ""))[1] == c[1]
            and cats.get(r.get("icode"))[0] == c[0]]
    n_items = len({r["icode"] for r in same})
    out.append(f'<p style="margin:14px 0 4px;font-weight:bold">同中分類「{e(c[0])}／{e(c[1])}」過去 {HISTORY_DAYS} 天：'
               f'上架 {len(same)} 次、{n_items} 個品項（最近 10 筆）</p>')
    if same:
        rows = "".join(
            f'<tr><td {TD}>{e(r["date"])} {e(r["slot"])}</td>'
            f'<td {TD}><a href="{momo_url(r["icode"])}">{e(r["brand"])} {e(r["name"])}</a></td>'
            f'<td {TD}>{money(r["price"])}</td><td {TD}>{e(r["discount"])}</td></tr>'
            for r in sorted(same, key=lambda r: (r["date"], r["slot"]), reverse=True)[:10])
        out.append(f'<table style="border-collapse:collapse"><tr><th {TH}>檔期</th><th {TH}>商品</th>'
                   f'<th {TH}>價格</th><th {TH}>折扣</th></tr>{rows}</table>')
    return "".join(out)


def period(item):
    return f'{item["start"][:10]} ～ {item["end"][:10]}（{item["days"]} 天）'


FOOT = '<p style="color:#999;font-size:12px;margin-top:24px">此信由 momo 特賣追蹤系統自動寄出，請勿直接回覆。</p>'


# ---------------- check：上特賣通知＋到期 ----------------
def run_check(env):
    now = datetime.now(TW)
    state = load_state()
    items = api(env, {"action": "vm_list"})["items"]
    print(f"🔔 watch check {now:%Y-%m-%d %H:%M}｜追蹤中 {len(items)} 項")

    # 1) 到期
    end_marks = []
    for it in items:
        key = f'end|{it["id"]}'
        if it["end"] > now.strftime("%Y-%m-%d %H:%M") or key in state["sent"]:
            continue
        hit = "曾在追蹤期間上特賣並已通知。" if it["status"] == "已通知" else "追蹤期間沒有出現在限時搶購。"
        if it["type"] in CAT_TYPES:
            hit = "每日彙整已停止寄送。"
        body = (f'<p>{e(it["name"])} 你好：</p>'
                f'<p>你追蹤的「<b>{e(it["type"])}：{e(it["content"])}</b>」已到期。</p>'
                f'<p>追蹤期間：{period(it)}<br>{hit}</p>'
                '<p>如需繼續追蹤，請到追蹤網頁重新加入。</p>' + FOOT)
        subj = f'【momo追蹤】追蹤結束：{it["content"]}'
        ok = send_mail(env, it["email"], subj, body)
        if ok:
            state["sent"][key] = now.strftime("%Y-%m-%d")
            end_marks.append({"id": it["id"], "kind": "ended", "to": it["email"], "subject": subj})
    save_state(state)
    mark(env, end_marks)

    # 2) 上特賣：目前檔＋下一檔（預抓）
    ended = {m["id"] for m in end_marks}
    watch = [it for it in items if it["type"] in ITEM_TYPES and it["status"] == "追蹤中"
             and it["id"] not in ended and f'hit|{it["id"]}' not in state["sent"]]
    if not watch:
        print("  沒有需要比對的品號／關鍵字")
        return
    products = []
    for d, s in current_and_next(now):
        products += slot_products(d, s)
    if not products:
        print("  找不到目前檔與下一檔的商品資料")
        return

    # 同一使用者、同一檔合併成一封
    groups = {}
    for it in watch:
        hits = [p for p in products if matches(it, p)]
        if not hits:
            continue
        slot = min(p["_slot"] for p in hits)   # 最早的那一檔
        hits = [p for p in hits if p["_slot"] == slot]
        groups.setdefault((it["email"], slot), []).append((it, hits))

    if not groups:
        print("  本次沒有符合的商品")
        return
    history, cats = load_history(), load_categories()
    hit_marks = []
    for (email, slot), pairs in groups.items():
        parts = [f'<p>{e(pairs[0][0]["name"])} 你好：</p>'
                 f'<p>你追蹤的項目出現在 <b>{e(slot)}</b> 的 momo 限時搶購：</p>']
        for it, hits in pairs:
            parts.append(f'<h3 style="margin:22px 0 4px;color:#e84393">{e(it["type"])}：{e(it["content"])}</h3>'
                         f'<p style="color:#666;font-size:13px;margin:0">追蹤期間：{period(it)}</p>')
            for p in hits[:5]:
                parts.append(product_card(p))
                parts.append(history_html(p, history, cats))
            if len(hits) > 5:
                parts.append(f'<p style="color:#888;font-size:13px">另有 {len(hits) - 5} 項符合，未列出。</p>')
        parts.append('<p style="color:#666;font-size:13px;margin-top:20px">這些項目之後再上特賣不會再通知，到期時會寄一封結束通知。</p>' + FOOT)
        first = pairs[0][1][0]
        title = f'{first.get("brand", "")} {first.get("name", "")}'.strip()
        more = f' 等 {sum(len(h) for _, h in pairs)} 項' if len(pairs) > 1 or len(pairs[0][1]) > 1 else ""
        subj = f'【momo追蹤】{slot[-5:]} 開賣：{title[:30]}{more}'
        if send_mail(env, email, subj, "".join(parts)):
            for it, _ in pairs:
                state["sent"][f'hit|{it["id"]}'] = now.strftime("%Y-%m-%d")
                hit_marks.append({"id": it["id"], "kind": "notified", "slot": slot})
            hit_marks.append({"id": "", "kind": "上特賣通知", "to": email, "subject": subj})
    save_state(state)
    mark(env, hit_marks)


# ---------------- digest：分類每日彙整 ----------------
def run_digest(env):
    now = datetime.now(TW)
    y = now - timedelta(days=1)
    ystr, ylabel = y.strftime("%Y%m%d"), y.strftime("%Y/%m/%d")
    state = load_state()
    items = api(env, {"action": "vm_list"})["items"]
    cat_items = [it for it in items if it["type"] in CAT_TYPES and it["start"][:10] <= y.strftime("%Y-%m-%d")
                 and f'digest|{it["id"]}|{ystr}' not in state["sent"]]
    print(f"📰 watch digest {ylabel}｜分類追蹤 {len(cat_items)} 項")
    if not cat_items:
        return
    products = []
    for s in SLOTS:
        products += slot_products(ystr, s)
    cats = load_categories()

    by_user = {}
    for it in cat_items:
        by_user.setdefault(it["email"], []).append(it)
    marks = []
    for email, its in by_user.items():
        parts, total = [], 0
        for it in its:
            hits = [p for p in products if cat_matches(it, p["icode"], cats)]
            total += len(hits)
            parts.append(f'<h3 style="margin:22px 0 4px;color:#7c3aed">{e(it["type"])}：{e(it["content"])}（{len(hits)} 項）</h3>'
                         f'<p style="color:#666;font-size:13px;margin:0">追蹤期間：{period(it)}</p>')
            if not hits:
                parts.append('<p style="color:#888;font-size:13px">昨天沒有這個分類的商品。</p>')
                continue
            rows = "".join(
                f'<tr><td {TD}>{e(p["_slot"][-5:])}</td>'
                f'<td {TD}><a href="{momo_url(p["icode"])}">{e(p.get("brand"))} {e(p.get("name"))}</a></td>'
                f'<td {TD}>{price_txt(p)}</td><td {TD}>{e(p.get("discount"))}</td>'
                f'<td {TD}>{e(p.get("qty"))}</td></tr>'
                for p in sorted(hits, key=lambda p: p["_slot"]))
            parts.append(f'<table style="border-collapse:collapse;width:100%;max-width:640px"><tr><th {TH}>開賣</th>'
                         f'<th {TH}>商品</th><th {TH}>價格</th><th {TH}>折扣</th><th {TH}>組數</th></tr>{rows}</table>')
        if total == 0:
            print(f"  {email}：昨天沒有符合的商品，不寄信")
            for it in its:
                state["sent"][f'digest|{it["id"]}|{ystr}'] = now.strftime("%Y-%m-%d")
            continue
        body = (f'<p>{e(its[0]["name"])} 你好：</p><p>{ylabel} momo 限時搶購中，你追蹤的分類共有 <b>{total}</b> 項商品：</p>'
                + "".join(parts) + FOOT)
        subj = f'【momo追蹤】{ylabel} 分類彙整：{total} 項'
        if send_mail(env, email, subj, body):
            for it in its:
                state["sent"][f'digest|{it["id"]}|{ystr}'] = now.strftime("%Y-%m-%d")
            marks.append({"id": "", "kind": "分類彙整", "to": email, "subject": subj})
    save_state(state)
    mark(env, marks)


if __name__ == "__main__":
    mode = next((a for a in sys.argv[1:] if not a.startswith("--")), "check")
    env = load_env()
    try:
        if mode == "digest":
            run_digest(env)
        else:
            run_check(env)
    except Exception as ex:
        print(f"❌ watch_notify 失敗：{ex}")
        sys.exit(1)
