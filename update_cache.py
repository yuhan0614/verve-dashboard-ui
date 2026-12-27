"""
Daily incremental cache update for GitHub Pages.
Fetches last DAYS_BACK days from SHOPLINE API, GA4, and Meta, merges into existing JSON files.
"""
import json, os, re, gzip, requests
from datetime import datetime, timedelta, timezone
from google.analytics.data_v1beta import BetaAnalyticsDataClient
from google.analytics.data_v1beta.types import RunReportRequest, DateRange, Metric, Dimension
from google.oauth2 import service_account

TZ          = timezone(timedelta(hours=8))
TODAY       = datetime.now(TZ)
DAYS_BACK   = 7   # fetch last 7 days to cover any late-arriving orders
SOFT_FAILURES = []   # 不中斷整支腳本、但要讓 workflow 報錯的失敗
RET_DAYS_BACK = 30  # 退貨單另外回掃 30 天，補抓後來被取消或調整金額的退貨單
CANCEL_SEED_DAYS = 120  # 首次執行時，往前掃多少天來標記「既有的取消單」

# ── SHOPLINE ─────────────────────────────────────────────────────────────────

SL_TOKEN  = os.environ["SHOPLINE_TOKEN"]
SL_BASE   = "https://open.shopline.io/v1"
SL_HEADS  = {"Authorization": f"Bearer {SL_TOKEN}", "User-Agent": "cache-updater"}

def sl_fetch(start, end, by_updated=False):
    """抓訂單。by_updated=True 改用 updated_at 篩（用來找「當天被變動」的訂單）。

    default_visible_channels=true 是官方的「篩選線上訂單」參數，等同後台的「網店」頁籤。
    """
    orders, previous_id = [], None
    key = "updated" if by_updated else "created"
    while True:
        params = {f"{key}_after": start, f"{key}_before": end, "per_page": 250,
                  "default_visible_channels": "true"}
        if previous_id:
            params["previous_id"] = previous_id
        resp = requests.get(f"{SL_BASE}/orders", headers=SL_HEADS, params=params, timeout=120)
        resp.raise_for_status()
        items = resp.json().get("items", [])
        if not items:
            break
        orders.extend(items)
        if len(items) < 250:
            break
        previous_id = items[-1]["id"]
    return orders

def sl_fetch_returns(date_str):
    """退貨單（/return_orders），非取消，按建立日期篩選（API 要求 UTC）

    不可加 payment_status_filter=refunded：退款要 2~3 週才會跑完，當下絕大多數
    退貨單還是 pending，加了會只抓到零星幾張。後台「退貨總額」也是按退貨單成立
    當下計算，不等退款完成，不加篩選才對得上。
    """
    # 台灣 YYYY-MM-DD 00:00 ~ 23:59:59 轉成 UTC
    tz_tw = timezone(timedelta(hours=8))
    day_start = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=tz_tw)
    day_end   = day_start + timedelta(days=1) - timedelta(seconds=1)
    utc_start = day_start.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    utc_end   = day_end.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    ret, previous_id = [], None
    while True:
        params = {"created_after": utc_start, "created_before": utc_end,
                  "per_page": 250}
        if previous_id:
            params["previous_id"] = previous_id
        resp = requests.get(f"{SL_BASE}/return_orders", headers=SL_HEADS, params=params, timeout=120)
        resp.raise_for_status()
        items = resp.json().get("items", [])
        if not items:
            break
        # 排除已取消的退貨單
        ret.extend([r for r in items if r.get("status") != "cancelled"])
        if len(items) < 250:
            break
        previous_id = items[-1]["id"]
    return ret

def sl_agg(orders, return_orders=None, cancel_amt=0, cancel_cnt=0):
    """比照 SHOPLINE 後台（Shoplytics 首頁）的定義：

    成交總額     = 當天「成立」的訂單總額（含已取消）
    成交訂單總量 = 當天「成立」的訂單筆數（含已取消）
    取消總額     = 當天「被取消」的訂單總額 —— 按變動發生日，不是下單日
    退貨總額     = 當天「成立」的退貨單合計（不等退款跑完）
    總營業額     = 成交總額 − 取消總額 − 退貨總額
    總訂單量     = 成立筆數 − 當天取消筆數
    平均訂單金額 = 總營業額 ÷ 總訂單量

    （官方公式另有「＋編輯總額」一項，API 取不到，影響極小，此處略去。）
    """
    gmv = 0
    created_count = 0
    for o in orders:
        gmv += (o.get("total") or {}).get("dollars", 0) or 0
        created_count += 1
    returns = 0
    if return_orders:
        for ro in return_orders:
            returns += (ro.get("total") or {}).get("dollars", 0) or 0
    cancelled = cancel_amt
    order_count = created_count - cancel_cnt
    revenue = gmv - cancelled - returns
    return {
        "gmv":      round(gmv),
        "revenue":  round(revenue),
        "cancelled":round(cancelled),
        "returns":  round(returns),
        "orders":   order_count,
        "sessions": 0,
        "cvr":      0,
        # 後台「平均訂單金額」＝ 總營業額 ÷ 總訂單量（扣過取消與退貨），不是成交總額
        "aov":      round(revenue / order_count) if order_count else 0,
    }

def fetch_product_gender_map():
    result = {}
    previous_id = None
    while True:
        params = {"per_page": 250}
        if previous_id:
            params["previous_id"] = previous_id
        resp = requests.get(f"{SL_BASE}/products", headers=SL_HEADS, params=params, timeout=120)
        resp.raise_for_status()
        data = resp.json()
        items = data.get("items") or []
        if not items:
            break
        for p in items:
            name = (p.get("title_translations") or {}).get("zh-hant") or ""
            if not name:
                continue
            tags = p.get("tags") or []
            has_male   = any("男裝" in t for t in tags)
            has_female = any("女裝" in t for t in tags)
            if has_male and not has_female:
                result[name] = "male"
            elif has_female and not has_male:
                result[name] = "female"
            else:
                result[name] = "other"
        if len(items) < 250:
            break
        previous_id = items[-1]["id"]
    print(f"[SL] product gender map: {len(result)} products")
    return result

def update_shopline():
    with open("sl_cache.json") as f:
        cache = json.load(f)
    product_gender = fetch_product_gender_map()
    try:
        with open("sl_items_cache.json") as f:
            items_cache = json.load(f)
    except FileNotFoundError:
        items_cache = {}
    try:
        with open("sl_discounts_cache.json") as f:
            disc_cache = json.load(f)
    except FileNotFoundError:
        disc_cache = {}

    # 取消要記在「變動發生當日」，但訂單沒有 cancelled_at 欄位，只能用 updated_at 當代理。
    # 一筆早就取消、後來又被碰到的訂單，updated_at 會變成後來那天，因此必須靠 seen 記住
    # 「這筆已經認列過了」。首次執行時 seen 是空的，會把所有舊的取消單誤算成今天發生，
    # 所以先做一次初始化：把目前已是取消狀態的舊訂單全部標記為已認列。
    try:
        with open("sl_cancelled_seen.json") as f:
            cancel_seen = set(json.load(f))
    except FileNotFoundError:
        print("[SL] 首次執行，初始化已取消訂單清單（掃描近 %d 天）…" % CANCEL_SEED_DAYS)
        cancel_seen = set()
        seed_start = (TODAY - timedelta(days=CANCEL_SEED_DAYS)).strftime("%Y-%m-%dT00:00:00+08:00")
        seed_end   = (TODAY - timedelta(days=DAYS_BACK + 1)).strftime("%Y-%m-%dT23:59:59+08:00")
        try:
            for o in sl_fetch(seed_start, seed_end, by_updated=True):
                if o.get("status") == "cancelled":
                    cancel_seen.add(o["id"])
            print(f"[SL] 初始化完成，標記 {len(cancel_seen)} 筆既有取消單")
        except Exception as e:
            print(f"[SL] 初始化失敗（取消金額首日可能偏高）: {e}")

    for i in range(DAYS_BACK, -1, -1):
        d = (TODAY - timedelta(days=i)).strftime("%Y-%m-%d")
        start = f"{d}T00:00:00+08:00"
        end   = f"{d}T23:59:59+08:00"
        try:
            orders = sl_fetch(start, end)
            return_orders = sl_fetch_returns(d)
            # 取消要記在「變動發生當日」：抓當天被更新、且狀態為已取消的訂單。
            # seen 記錄已認列過的取消單，避免同一筆在之後又被更新時重複計入。
            cancel_amt = cancel_cnt = 0
            for o in sl_fetch(start, end, by_updated=True):
                if o.get("status") != "cancelled" or o["id"] in cancel_seen:
                    continue
                cancel_seen.add(o["id"])
                cancel_amt += (o.get("total") or {}).get("dollars", 0) or 0
                cancel_cnt += 1
            cache[d] = sl_agg(orders, return_orders, cancel_amt, cancel_cnt)
            print(f"[SL-returns] {d}: {len(return_orders)} return orders, returns={cache[d]['returns']}")

            items_map, disc_map = {}, {}
            for o in orders:
                if o.get("status") == "cancelled":
                    continue
                gender_raw = (o.get("customer_info") or {}).get("gender", "") or ""
                gender = gender_raw if gender_raw in ("male", "female") else "other"
                for item in (o.get("subtotal_items") or []):
                    if item.get("item_type") not in ("Product", "AddonProduct"):
                        continue
                    tr = item.get("title_translations") or {}
                    name = tr.get("zh-hant") or tr.get("en") or "未知商品"
                    qty  = item.get("quantity", 0) or 0
                    rev  = (item.get("total") or {}).get("dollars", 0) or 0
                    if name not in items_map:
                        items_map[name] = {"name": name, "qty": 0, "revenue": 0,
                                           "category": product_gender.get(name, "other"),
                                           "gender": {"male":   {"qty": 0, "revenue": 0},
                                                      "female": {"qty": 0, "revenue": 0},
                                                      "other":  {"qty": 0, "revenue": 0}}}
                    items_map[name]["qty"]     += qty
                    items_map[name]["revenue"] += round(rev)
                    items_map[name]["gender"][gender]["qty"]     += qty
                    items_map[name]["gender"][gender]["revenue"] += round(rev)
                o_rev = (o.get("total") or {}).get("dollars", 0) or 0
                for promo in (o.get("promotion_items") or []):
                    code = promo.get("coupon_code") or ""
                    if not code:
                        continue
                    disc  = (promo.get("discounted_amount") or {}).get("dollars", 0) or 0
                    tr2   = (promo.get("promotion") or {}).get("title_translations") or {}
                    title = tr2.get("zh-hant") or tr2.get("en") or code
                    if code not in disc_map:
                        disc_map[code] = {"code": code, "title": title, "count": 0, "discount": 0, "revenue": 0}
                    disc_map[code]["count"]    += 1
                    disc_map[code]["discount"] += round(disc)
                    disc_map[code]["revenue"]  += round(o_rev)

            items_cache[d] = list(items_map.values())
            disc_cache[d]  = list(disc_map.values())
            print(f"[SL] {d}: {len(orders)} orders, gmv={cache[d]['gmv']}, products={len(items_map)}, coupons={len(disc_map)}")
        except Exception as e:
            print(f"[SL] {d} error: {e}")

    # 退貨單按成立日歸屬，但之後可能被取消或調整金額。退貨單 API 很輕，
    # 這裡單獨把近 RET_DAYS_BACK 天重掃一次，只更新 returns/revenue。
    for i in range(RET_DAYS_BACK, DAYS_BACK, -1):
        d = (TODAY - timedelta(days=i)).strftime("%Y-%m-%d")
        if d not in cache:
            continue
        try:
            ret = sum((ro.get("total") or {}).get("cents") or 0
                      for ro in sl_fetch_returns(d))
            if ret == cache[d].get("returns"):
                continue
            cache[d]["returns"] = ret
            cache[d]["revenue"] = cache[d]["gmv"] - cache[d]["cancelled"] - ret
            print(f"[SL-returns] {d}: 補 returns={ret}")
        except Exception as e:
            print(f"[SL-returns] {d} error: {e}")

    with open("sl_cancelled_seen.json", "w") as f:
        json.dump(sorted(cancel_seen), f)
    with open("sl_cache.json", "w") as f:
        json.dump(cache, f, ensure_ascii=False)
    with open("sl_items_cache.json", "w") as f:
        json.dump(items_cache, f, ensure_ascii=False)
    with open("sl_discounts_cache.json", "w") as f:
        json.dump(disc_cache, f, ensure_ascii=False)

# ── GA4 ──────────────────────────────────────────────────────────────────────

GA4_PROPERTY = "324221264"
GA4_METRICS  = [
    Metric(name="sessions"),
    Metric(name="addToCarts"),
    Metric(name="conversions"),
    Metric(name="transactions"),
    Metric(name="totalRevenue"),
    Metric(name="averageSessionDuration"),
    Metric(name="bounceRate"),
]

GA4_ITEM_METRICS = [
    Metric(name="itemsViewed"),
    Metric(name="itemsAddedToCart"),
    Metric(name="itemsPurchased"),
    Metric(name="itemRevenue"),
]

def ga4_client():
    from google.oauth2.credentials import Credentials
    creds = Credentials(
        token=None,
        refresh_token=os.environ["GA4_REFRESH_TOKEN"],
        client_id=os.environ["GA4_CLIENT_ID"],
        client_secret=os.environ["GA4_CLIENT_SECRET"],
        token_uri="https://oauth2.googleapis.com/token",
    )
    return BetaAnalyticsDataClient(credentials=creds)

def ga4_fetch(client, dimensions, metrics, start_date, end_date, limit=100000):
    resp = client.run_report(RunReportRequest(
        property=f"properties/{GA4_PROPERTY}",
        dimensions=[Dimension(name=n) for n in dimensions],
        metrics=metrics,
        date_ranges=[DateRange(start_date=start_date, end_date=end_date)],
        limit=limit,
    ))
    dim_names    = [d.name for d in resp.dimension_headers]
    metric_names = [m.name for m in resp.metric_headers]
    rows = []
    for row in resp.rows:
        d = {dim_names[i]: row.dimension_values[i].value for i in range(len(dim_names))}
        for i, m in enumerate(metric_names):
            d[m] = row.metric_values[i].value
        rows.append(d)
    return rows

def update_ga4():
    with gzip.open("ga4_cache.json.gz", "rt", encoding="utf-8") as f:
        cache = json.load(f)

    start_date = (TODAY - timedelta(days=DAYS_BACK)).strftime("%Y-%m-%d")
    end_date   = TODAY.strftime("%Y-%m-%d")

    client = ga4_client()

    # daily
    new_daily = ga4_fetch(client, ["date"], GA4_METRICS, start_date, end_date)
    daily_map = {r["date"]: r for r in cache.get("daily", [])}
    for r in new_daily:
        daily_map[r["date"]] = r
    cache["daily"] = sorted(daily_map.values(), key=lambda r: r["date"])
    print(f"[GA4] daily updated: {len(new_daily)} rows")

    # daily_channels
    new_ch = ga4_fetch(client, ["date", "sessionDefaultChannelGrouping"], GA4_METRICS, start_date, end_date)
    ch_map = {(r["date"], r["sessionDefaultChannelGrouping"]): r for r in cache.get("daily_channels", [])}
    for r in new_ch:
        ch_map[(r["date"], r["sessionDefaultChannelGrouping"])] = r
    cache["daily_channels"] = sorted(ch_map.values(), key=lambda r: (r["date"], r["sessionDefaultChannelGrouping"]))
    print(f"[GA4] daily_channels updated: {len(new_ch)} rows")

    # daily_source_medium
    new_sm = ga4_fetch(client, ["date", "sessionSourceMedium"], GA4_METRICS, start_date, end_date)
    sm_map = {(r["date"], r["sessionSourceMedium"]): r for r in cache.get("daily_source_medium", [])}
    for r in new_sm:
        sm_map[(r["date"], r["sessionSourceMedium"])] = r
    cache["daily_source_medium"] = sorted(sm_map.values(), key=lambda r: (r["date"], r["sessionSourceMedium"]))
    print(f"[GA4] daily_source_medium updated: {len(new_sm)} rows")

    # daily_campaigns（只留廣告平台的 utm_campaign，用來算各活動的 GA4 ROAS）
    CAMP_PREFIX = ("VERVE_", "SEM_", "sem", "Pmax", "pmax")
    new_camp = [r for r in ga4_fetch(client, ["date", "sessionCampaignName"], GA4_METRICS, start_date, end_date, limit=5000)
                if r["sessionCampaignName"].startswith(CAMP_PREFIX)]
    # Meta 廣告沒帶 UTM 時會把活動 ID 放進 utm_campaign，保留下來讓前端用 ID 對回活動。
    # 回看 30 天補齊；2026/12/09 以前不收，避免已交付的歷史數字變動
    id_start = max((TODAY - timedelta(days=30)).strftime("%Y-%m-%d"), "2026-12-09")
    new_camp += [r for r in ga4_fetch(client, ["date", "sessionCampaignName"], GA4_METRICS, id_start, end_date)
                 if re.fullmatch(r"\d{15,}", r["sessionCampaignName"])]
    # 2026/12/16 起 UTM 多帶 utm_id（Meta 活動 ID）：有 ID 就記在 ID 底下，沒有才用活動名稱，同名活動才分得開
    uid_start = max(id_start, "2026-12-16")
    uid_cut = uid_start.replace("-", "")
    by_id = {}
    for r in ga4_fetch(client, ["date", "sessionCampaignName", "sessionManualCampaignId"], GA4_METRICS[:5], uid_start, end_date):
        uid = r.pop("sessionManualCampaignId")
        if re.fullmatch(r"\d{15,}", uid):
            r["sessionCampaignName"] = uid
        name = r["sessionCampaignName"]
        if not (name.startswith(CAMP_PREFIX) or re.fullmatch(r"\d{15,}", name)):
            continue
        prev = by_id.setdefault((r["date"], name), {"date": r["date"], "sessionCampaignName": name})
        for m in GA4_METRICS[:5]:
            prev[m.name] = str(float(prev.get(m.name, 0)) + float(r[m.name]))
    new_camp = [r for r in new_camp if r["date"] < uid_cut] + list(by_id.values())
    camp_map = {(r["date"], r["sessionCampaignName"]): r for r in cache.get("daily_campaigns", []) if r["date"] < uid_cut}
    for r in new_camp:
        camp_map[(r["date"], r["sessionCampaignName"])] = r
    cache["daily_campaigns"] = sorted(camp_map.values(), key=lambda r: (r["date"], r["sessionCampaignName"]))
    print(f"[GA4] daily_campaigns updated: {len(new_camp)} rows")

    # daily_items
    new_items = ga4_fetch(client, ["date", "itemName"], GA4_ITEM_METRICS, start_date, end_date, limit=5000)
    item_map = {(r["date"], r["itemName"]): r for r in cache.get("daily_items", [])}
    for r in new_items:
        item_map[(r["date"], r["itemName"])] = r
    cache["daily_items"] = sorted(item_map.values(), key=lambda r: (r["date"], r["itemName"]))
    print(f"[GA4] daily_items updated: {len(new_items)} rows")

    # daily_search
    GA4_SEARCH_METRICS = [Metric(name="eventCount"), Metric(name="sessions")]
    new_search = ga4_fetch(client, ["date", "searchTerm"], GA4_SEARCH_METRICS, start_date, end_date, limit=5000)
    search_map = {(r["date"], r["searchTerm"]): r for r in cache.get("daily_search", [])}
    for r in new_search:
        search_map[(r["date"], r["searchTerm"])] = r
    cache["daily_search"] = sorted(search_map.values(), key=lambda r: (r["date"], r["searchTerm"]))
    print(f"[GA4] daily_search updated: {len(new_search)} rows")

    cache["updated"] = end_date
    with gzip.open("ga4_cache.json.gz", "wt", encoding="utf-8", compresslevel=6) as f:
        json.dump(cache, f, ensure_ascii=False)
    # write split files for fast frontend loading
    RECENT_DAYS = 200
    recent_cut = (TODAY - timedelta(days=RECENT_DAYS)).strftime("%Y%m%d")
    TEXT_FIELDS = {"date","sessionSourceMedium","sessionDefaultChannelGrouping","sessionCampaignName","itemName","searchTerm"}

    def slim(row):
        out = {}
        for k, v in row.items():
            if k in TEXT_FIELDS:
                out[k] = v
                continue
            try:
                n = float(v)
                out[k] = int(n) if n == int(n) else (round(n, 2) if abs(n) >= 1 else round(n, 4))
            except (TypeError, ValueError):
                out[k] = v
        return out

    for key in ["daily","daily_channels","daily_source_medium","daily_campaigns","daily_items","daily_search"]:
        fname = "ga4_" + key.replace("daily_","").replace("daily","daily") + ".json"
        rows = cache.get(key, [])
        with open(fname, "w") as f:
            json.dump(rows, f, ensure_ascii=False)
        recent = [slim(r) for r in rows if str(r.get("date","")) >= recent_cut]
        with open(fname.replace(".json", "_recent.json"), "w") as f:
            json.dump(recent, f, ensure_ascii=False, separators=(",", ":"))
        print(f"[GA4] {fname}: {len(rows)} 列 / recent {len(recent)} 列")
    with open("ga4_meta.json","w") as f:
        json.dump({"updated": cache["updated"]}, f)

# ── META ─────────────────────────────────────────────────────────────────────

META_TOKEN   = os.environ["META_ACCESS_TOKEN"]
META_ACCOUNT = "1417409513448597"
META_BASE    = "https://graph.facebook.com/v20.0"
META_FIELDS  = "spend,impressions,clicks,inline_link_clicks,actions,action_values,cpc,cost_per_inline_link_click,ctr,purchase_roas,cost_per_action_type,date_start,date_stop,campaign_id,campaign_name,adset_id,adset_name,ad_id,ad_name,reach,frequency"

def _av(lst, t):
    for x in (lst or []):
        if x.get("action_type") == t:
            return float(x.get("value", 0))
    return 0.0

def _parse_meta(row, level):
    spend   = float(row.get("spend", 0) or 0)
    actions = row.get("actions", [])
    avals   = row.get("action_values", [])
    roas_l  = row.get("purchase_roas", [])
    cpa_l   = row.get("cost_per_action_type", [])
    purchase = _av(actions, "purchase")
    cpa = _av(cpa_l, "purchase") or (spend / purchase if purchase else 0)
    r = {
        "date_start": row.get("date_start", ""),
        "spend": spend,
        "impressions": int(row.get("impressions", 0) or 0),
        "clicks": int(row.get("clicks", 0) or 0),
        "link_clicks": int(row.get("inline_link_clicks", 0) or 0),
        "purchase": purchase,
        "purchase_value": _av(avals, "purchase"),
        "add_to_cart": _av(actions, "add_to_cart"),
        "cpc": float(row.get("cpc", 0) or 0),
        "cplc": float(row.get("cost_per_inline_link_click", 0) or 0),
        "ctr": float(row.get("ctr", 0) or 0),
        "cpa": cpa,
        "roas": float(roas_l[0]["value"]) if roas_l else 0.0,
        "reach": int(row.get("reach", 0) or 0),
        "frequency": float(row.get("frequency", 0) or 0),
    }
    if "age"    in row: r["age"]    = row["age"]
    if "gender" in row: r["gender"] = row["gender"]
    for k, kind in (("image_asset", "image"), ("video_asset", "video")):
        if k in row:
            a = row[k] or {}
            r["asset_kind"] = kind
            r["asset_id"]   = str(a.get("id") or a.get("hash") or "")
            r["asset_name"] = a.get("name") or a.get("hash") or ""
            r["asset_url"]  = a.get("url") or ""
    if level in ("campaign", "adset", "ad"):
        r["campaign_id"]   = row.get("campaign_id", "")
        r["campaign_name"] = row.get("campaign_name", "")
    if level in ("adset", "ad"):
        r["adset_id"]   = row.get("adset_id", "")
        r["adset_name"] = row.get("adset_name", "")
    if level == "ad":
        r["ad_id"]   = row.get("ad_id", "")
        r["ad_name"] = row.get("ad_name", "")
    return r

def meta_fetch(since, until, level, time_increment=1, breakdowns=None):
    url = f"{META_BASE}/act_{META_ACCOUNT}/insights"
    params = {
        "access_token": META_TOKEN,
        "fields": META_FIELDS,
        "level": level,
        "time_range": f'{{"since":"{since}","until":"{until}"}}',
        "time_increment": time_increment,
        "limit": 500,
    }
    if breakdowns:
        params["breakdowns"] = breakdowns
    rows = []
    while url:
        r = requests.get(url, params=params, timeout=120)
        data = r.json()
        if "error" in data:
            raise Exception(data["error"]["message"])
        for row in data.get("data", []):
            rows.append(_parse_meta(row, level))
        url = data.get("paging", {}).get("next")
        params = {}
    return rows

def meta_fetch_ad_urls():
    result = {}
    url = f"{META_BASE}/act_{META_ACCOUNT}/ads"
    params = {
        "access_token": META_TOKEN,
        "fields": "name,creative{thumbnail_url,image_url}",
        "limit": 100,
    }
    pages = 0
    while url and pages < 100:
        r = requests.get(url, params=params, timeout=120)
        data = r.json()
        if "error" in data:
            raise Exception(data["error"]["message"])
        for ad in data.get("data", []):
            name = ad.get("name", "")
            creative = ad.get("creative") or {}
            if name and name not in result:
                result[name] = {
                    "thumb": creative.get("thumbnail_url") or "",
                    "image": creative.get("image_url") or "",
                }
        url = data.get("paging", {}).get("next")
        params = {}
        pages += 1
    return result

def update_meta():
    try:
        with open("meta_cache.json") as f:
            cache = json.load(f)
    except FileNotFoundError:
        cache = {"daily": [], "campaigns": [], "ads": [], "age": [], "gender": [], "ad_urls": {}}

    start = (TODAY - timedelta(days=DAYS_BACK)).strftime("%Y-%m-%d")
    end   = TODAY.strftime("%Y-%m-%d")

    def merge(existing, new_rows, key_fn):
        m = {key_fn(r): r for r in existing}
        for r in new_rows:
            m[key_fn(r)] = r
        return sorted(m.values(), key=key_fn)

    new_daily = meta_fetch(start, end, "account")
    cache["daily"] = merge(cache["daily"], new_daily, lambda r: r["date_start"])
    print(f"[Meta] daily: {len(new_daily)} rows")

    new_camp = meta_fetch(start, end, "campaign")
    cache["campaigns"] = merge(cache["campaigns"], new_camp, lambda r: (r["date_start"], r["campaign_id"]))
    print(f"[Meta] campaigns: {len(new_camp)} rows")

    new_ads = meta_fetch(start, end, "ad")
    cache["ads"] = merge(cache["ads"], new_ads, lambda r: (r["date_start"], r["ad_id"]))
    print(f"[Meta] ads: {len(new_ads)} rows")

    new_age = meta_fetch(start, end, "campaign", breakdowns="age")
    cache["age"] = merge(cache["age"], new_age, lambda r: (r["date_start"], r["campaign_id"], r.get("age","")))
    print(f"[Meta] age: {len(new_age)} rows")

    new_gen = meta_fetch(start, end, "campaign", breakdowns="gender")
    cache["gender"] = merge(cache["gender"], new_gen, lambda r: (r["date_start"], r["campaign_id"], r.get("gender","")))
    print(f"[Meta] gender: {len(new_gen)} rows")

    new_assets = []
    for bd in ("image_asset", "video_asset"):
        try:
            rows = meta_fetch(start, end, "ad", breakdowns=bd)
            new_assets.extend(rows)
            print(f"[Meta] {bd}: {len(rows)} rows")
        except Exception as e:
            SOFT_FAILURES.append(f"Meta {bd}：{e}")
            print(f"[Meta] {bd} SKIPPED — {e}")
    if new_assets:
        cache["assets"] = merge(
            cache.get("assets", []), new_assets,
            lambda r: (r["date_start"], r.get("ad_id",""), r.get("asset_kind",""), r.get("asset_id","")))
        print(f"[Meta] assets total: {len(cache['assets'])} rows")

    try:
        fresh_urls = meta_fetch_ad_urls()
        cache["ad_urls"] = {**cache.get("ad_urls", {}), **fresh_urls}
        print(f"[Meta] ad_urls: 本次 {len(fresh_urls)} 筆，累計 {len(cache['ad_urls'])} 筆")
    except Exception as e:
        SOFT_FAILURES.append(f"Meta ad_urls：{e}")
        print(f"[Meta] ad_urls SKIPPED — {e}")

    cache["updated"] = end
    with open("meta_cache.json", "w") as f:
        json.dump(cache, f, ensure_ascii=False)

# ─────────────────────────────────────────────────────────────────────────────

RENDER_GADS_API = "https://verve-dashboard-api.fly.dev/api/google-ads"

def update_gads():
    start = (TODAY - timedelta(days=DAYS_BACK)).strftime("%Y-%m-%d")
    end   = TODAY.strftime("%Y-%m-%d")
    r = requests.get(f"{RENDER_GADS_API}?since={start}&until={end}", timeout=180)
    data = r.json()
    if "error" in data:
        raise Exception(data["error"])

    try:
        with open("gads_cache.json") as f:
            cache = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        cache = {"data": [], "age": [], "gender": []}

    # 跟 Meta/GA4 一樣合併進既有快取，歷史才會累積（原本整包覆蓋只留得住近 30 天）
    def merge(existing, new_rows, key_fn):
        m = {key_fn(r): r for r in existing}
        for r in new_rows:
            m[key_fn(r)] = r
        return sorted(m.values(), key=key_fn)

    cache["data"]   = merge(cache.get("data", []),   data.get("data", []),
                            lambda r: (r.get("date",""), r.get("campaign_id","")))
    cache["age"]    = merge(cache.get("age", []),    data.get("age", []),
                            lambda r: (r.get("date",""), r.get("campaign_name",""), r.get("age","")))
    cache["gender"] = merge(cache.get("gender", []), data.get("gender", []),
                            lambda r: (r.get("date",""), r.get("campaign_name",""), r.get("gender","")))

    all_dates = [r.get("date","") for r in cache["data"] if r.get("date")]
    cache["cached_since"] = min(all_dates) if all_dates else start
    cache["cached_until"] = max(all_dates) if all_dates else end
    cache["updated"] = end
    with open("gads_cache.json", "w") as f:
        json.dump(cache, f, ensure_ascii=False)
    print(f"[GADS] 本次 {len(data.get('data',[]))} 列 → 累計 {len(cache['data'])} 列"
          f"（{cache['cached_since']} ~ {cache['cached_until']}）"
          f"，age {len(cache['age'])}、gender {len(cache['gender'])}")

def _freshness(path, kind):
    """回傳該來源最新一筆資料的日期，用來判斷是不是真的有更新到"""
    try:
        with open(path) as f:
            d = json.load(f)
    except Exception as e:
        return None, f"讀不到 {path}：{e}"
    if kind == "meta":
        ds = [r.get("date_start", "") for r in d.get("daily", [])]
    elif kind == "gads":
        ds = [r.get("date", "") for r in d.get("data", [])]
    elif kind == "ga4":
        ds = [str(r.get("date", "")) for r in d]
        ds = [f"{x[:4]}-{x[4:6]}-{x[6:]}" for x in ds if len(x) == 8]
    elif kind == "sl":
        ds = list(d.keys())
    else:
        ds = []
    return (max(ds) if ds else None), None


if __name__ == "__main__":
    failures = []

    print("=== Updating SHOPLINE ===")
    try:
        update_shopline()
    except Exception as e:
        failures.append(f"SHOPLINE：{e}")
        print(f"[SL] FAILED — {e}")

    for label, fn in (("GA4", update_ga4), ("Meta", update_meta), ("Google Ads", update_gads)):
        print(f"=== Updating {label} ===")
        try:
            fn()
        except Exception as e:
            failures.append(f"{label}：{e}")
            print(f"[{label}] FAILED — {e}")

    failures.extend(SOFT_FAILURES)

    # 即使沒丟出例外，也要確認資料真的有推進到近期（避免靜默失效）
    yesterday = (TODAY - timedelta(days=1)).strftime("%Y-%m-%d")
    checks = [("SHOPLINE", "sl_cache.json", "sl"), ("GA4", "ga4_daily.json", "ga4"),
              ("Meta", "meta_cache.json", "meta"), ("Google Ads", "gads_cache.json", "gads")]
    print("\n=== 資料新鮮度檢查（應 >= %s）===" % yesterday)
    for label, path, kind in checks:
        latest, err = _freshness(path, kind)
        if err:
            failures.append(f"{label}：{err}")
            print(f"  {label:<12} ❌ {err}")
        elif not latest:
            failures.append(f"{label}：沒有任何資料")
            print(f"  {label:<12} ❌ 沒有任何資料")
        elif latest < yesterday:
            failures.append(f"{label}：資料只到 {latest}，已過期")
            print(f"  {label:<12} ❌ 只到 {latest}（應 >= {yesterday}）")
        else:
            print(f"  {label:<12} ✅ 最新 {latest}")

    with open("cache_status.json", "w") as f:
        json.dump({"ok": not failures, "failures": failures,
                   "checked_at": TODAY.strftime("%Y-%m-%d %H:%M")}, f, ensure_ascii=False)

    if failures:
        print("\n=== 有問題，但已寫入的資料仍會提交 ===")
        for x in failures:
            print(f"  ⚠️  {x}")
    else:
        print("\n=== Done：全部來源正常 ===")
