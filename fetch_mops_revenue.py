import os
import time
import json
import datetime
import requests
import pandas as pd
from io import StringIO
from concurrent.futures import ThreadPoolExecutor, as_completed
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

requests.packages.urllib3.disable_warnings()

MAP_FILE = "sub_industry_map.csv"
CACHE_FILE = "mops_revenue_raw.csv"
OUTPUT_JSON = "dashboard_data.json"

# 1. 第一順位：公開資訊觀測站 (MOPS) 採用 IFRSs 後之月營業收入資訊彙總表
MOPS_BASES = [
    "https://mops.twse.com.tw/nas/t21",
    "https://mopsov.twse.com.tw/nas/t21",
]

# 2. 第二順位備援：證交所 (TWSE) 與 櫃買中心 (TPEx) 官方開放資料 OpenAPI（不擋境外機房 IP）
TWSE_OPENAPI_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"
TPEX_OPENAPI_URL = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"

# 3. 第三順位歷史月份備援：FinMind 公開月營收 API（必須帶 data_id 查詢個股 2024-01 至今完整歷史）
FINMIND_API_URL = "https://api.finmindtrade.com/api/v4/data"
FINMIND_TOKEN = os.environ.get("FINMIND_TOKEN", "").strip()

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "application/json, text/html, application/xhtml+xml, application/xml;q=0.9, */*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://mops.twse.com.tw/mops/web/t21sc04_ifrs",
    "Connection": "keep-alive",
}


def create_session():
    session = requests.Session()
    retries = Retry(
        total=2,
        backoff_factor=1.2,
        status_forcelist=[500, 502, 503, 504],
        allowed_methods=["GET"],
    )
    adapter = HTTPAdapter(max_retries=retries, pool_connections=20, pool_maxsize=20)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(HEADERS)
    return session


def get_target_months(start_year=2024):
    """計算從 start_year 年 1 月至最新已公告月份的完整 (西元年, 月份) 清單（台灣時間 UTC+8）"""
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    if now.day >= 11:
        latest_year = now.year if now.month > 1 else now.year - 1
        latest_month = now.month - 1 if now.month > 1 else 12
    else:
        dt = now.replace(day=1) - datetime.timedelta(days=32)
        latest_year, latest_month = dt.year, dt.month

    months = []
    for y in range(start_year, latest_year + 1):
        max_m = 12 if y < latest_year else latest_month
        for m in range(1, max_m + 1):
            months.append((y, m))
    return months, (latest_year, latest_month)


def parse_roc_ym(ym_str):
    """將民國年月字串（例如 '11511'、'115/11'、'115-11'）轉為 (西元年, 月份)"""
    s = str(ym_str).strip().replace("/", "").replace("-", "").replace(" ", "")
    if len(s) == 5 and s.isdigit():
        return int(s[:3]) + 1911, int(s[3:])
    if len(s) == 4 and s.isdigit():
        return int(s[:2]) + 1911, int(s[2:])
    if len(s) == 6 and s.isdigit() and s.startswith("20"):
        return int(s[:4]), int(s[4:])
    return None, None


def get_val_by_keywords(item_dict, keywords):
    """模糊比對 JSON 欄位名稱，相容 TWSE 與 TPEx 欄位命名變體"""
    for k, v in item_dict.items():
        k_clean = str(k).strip()
        for kw in keywords:
            if kw == k_clean or kw in k_clean:
                return v
    return None


def parse_mops_html_tables(html_text, year, month):
    """解析 MOPS 採用 IFRSs 後之月營業收入資訊 HTML 表格"""
    records = []
    try:
        tables = pd.read_html(StringIO(html_text))
    except Exception:
        return records

    for tbl in tables:
        if isinstance(tbl.columns, pd.MultiIndex):
            cols = [str(c[-1]).strip() for c in tbl.columns]
        else:
            cols = [str(c).strip() for c in tbl.columns]
        tbl.columns = cols

        code_col = next((c for c in cols if "公司代號" in c), None)
        rev_col = next((c for c in cols if c == "當月營收" or "當月營收" in c), None)
        prev_col = next((c for c in cols if c == "上月營收" or "上月營收" in c), None)
        yoy_col = next((c for c in cols if "去年當月營收" in c or "去年同月營收" in c), None)

        if not code_col or not rev_col:
            continue

        for _, row in tbl.iterrows():
            stock_id = str(row[code_col]).strip()
            if not (len(stock_id) == 4 and stock_id.isdigit()):
                continue

            cur_val = pd.to_numeric(str(row[rev_col]).replace(",", ""), errors="coerce")
            if pd.notna(cur_val):
                records.append({
                    "year": year,
                    "month": month,
                    "stock_id": stock_id,
                    "revenue_k": float(cur_val),
                })

            if prev_col:
                prev_val = pd.to_numeric(str(row[prev_col]).replace(",", ""), errors="coerce")
                if pd.notna(prev_val):
                    py = year if month > 1 else year - 1
                    pm = month - 1 if month > 1 else 12
                    records.append({
                        "year": py,
                        "month": pm,
                        "stock_id": stock_id,
                        "revenue_k": float(prev_val),
                        "_is_secondary": True,
                    })

            if yoy_col:
                yoy_val = pd.to_numeric(str(row[yoy_col]).replace(",", ""), errors="coerce")
                if pd.notna(yoy_val):
                    records.append({
                        "year": year - 1,
                        "month": month,
                        "stock_id": stock_id,
                        "revenue_k": float(yoy_val),
                        "_is_secondary": True,
                    })

    return records


def fetch_mops_month(session, year, month):
    """第一順位：直連公開資訊觀測站 (MOPS) 抓取單月上市(sii)與上櫃(otc)全體公司營收"""
    roc_year = year - 1911
    all_records = []

    for market in ["sii", "otc"]:
        for suffix in ["0", "1"]:
            fetched = False
            for base in MOPS_BASES:
                url = f"{base}/{market}/t21sc03_{roc_year}_{month}_{suffix}.html"
                try:
                    resp = session.get(url, timeout=15, verify=False)
                    if resp.status_code == 200 and len(resp.text) > 500:
                        resp.encoding = "big5"
                        recs = parse_mops_html_tables(resp.text, year, month)
                        if recs:
                            all_records.extend(recs)
                            fetched = True
                            break
                except Exception as e:
                    print(f"  [Warn] MOPS {url} -> {e}")
            if not fetched:
                print(f"  [Miss] MOPS {year}-{month:02d} ({market}_{suffix}) unreachable")
            time.sleep(0.4)

    return all_records


def fetch_official_openapi(session):
    """第二順位備援：台灣證交所 (TWSE) 與櫃買中心 (TPEx) 官方開放資料 OpenAPI"""
    primary_records = []
    secondary_records = []
    detected_ym = None

    for market_name, url in [("TWSE上市", TWSE_OPENAPI_URL), ("TPEx上櫃", TPEX_OPENAPI_URL)]:
        try:
            print(f"Fetching {market_name} Official OpenAPI: {url}")
            resp = session.get(url, timeout=30, verify=False)
            resp.raise_for_status()
            data = resp.json()
            print(f"  -> {market_name} OpenAPI returned {len(data)} rows.")

            matched_cnt = 0
            for item in data:
                raw_id = get_val_by_keywords(item, ["公司代號", "SecuritiesCompanyCode", "Code"])
                stock_id = str(raw_id).strip() if raw_id is not None else ""
                if not (len(stock_id) == 4 and stock_id.isdigit()):
                    continue

                ym_raw = get_val_by_keywords(item, ["資料年月", "YearMonth", "年月"])
                y, m = parse_roc_ym(ym_raw)
                if not y or not m:
                    continue

                if detected_ym is None or (y, m) > detected_ym:
                    detected_ym = (y, m)

                cur_raw = get_val_by_keywords(item, ["營業收入-當月營收", "當月營收", "MonthlyRevenue"])
                cur_rev = pd.to_numeric(str(cur_raw).replace(",", ""), errors="coerce")
                if pd.notna(cur_rev):
                    primary_records.append({"year": y, "month": m, "stock_id": stock_id, "revenue_k": float(cur_rev)})
                    matched_cnt += 1

                prev_raw = get_val_by_keywords(item, ["營業收入-上月營收", "上月營收"])
                prev_rev = pd.to_numeric(str(prev_raw).replace(",", ""), errors="coerce")
                if pd.notna(prev_rev):
                    py = y if m > 1 else y - 1
                    pm = m - 1 if m > 1 else 12
                    secondary_records.append({"year": py, "month": pm, "stock_id": stock_id, "revenue_k": float(prev_rev)})

                yoy_raw = get_val_by_keywords(item, ["營業收入-去年當月營收", "去年當月營收", "去年同月營收"])
                yoy_rev = pd.to_numeric(str(yoy_raw).replace(",", ""), errors="coerce")
                if pd.notna(yoy_rev):
                    secondary_records.append({"year": y - 1, "month": m, "stock_id": stock_id, "revenue_k": float(yoy_rev)})

            print(f"  -> {market_name} OpenAPI parsed {matched_cnt} valid company current-month records.")
        except Exception as e:
            print(f"[Warn] {market_name} OpenAPI failed: {e}")

    return primary_records, secondary_records, detected_ym


def fetch_finmind_single_stock(session, stock_id, start_date):
    """透過 FinMind API 查詢單檔股票從 start_date 至今的所有歷史月營收（1 次請求抓完整多年！）"""
    params = {
        "dataset": "TaiwanStockMonthRevenue",
        "data_id": stock_id,
        "start_date": start_date,
    }
    if FINMIND_TOKEN:
        params["token"] = FINMIND_TOKEN

    try:
        resp = session.get(FINMIND_API_URL, params=params, timeout=15)
        if resp.status_code == 429:
            return stock_id, [], True
        if resp.status_code == 200:
            js = resp.json()
            if js.get("status") == 402 or "limit" in str(js.get("msg", "")).lower():
                return stock_id, [], True
            recs = []
            for row in js.get("data", []):
                ry = row.get("revenue_year")
                rm = row.get("revenue_month")
                rev_yuan = row.get("revenue")
                if ry and rm and rev_yuan is not None:
                    recs.append({
                        "year": int(ry),
                        "month": int(rm),
                        "stock_id": str(stock_id),
                        "revenue_k": float(rev_yuan) / 1000.0,  # 元 -> 千元
                    })
            return stock_id, recs, False
    except Exception:
        pass
    return stock_id, [], False


def backfill_history_via_finmind(session, missing_stocks, start_date="2024-01-01"):
    """
    針對歷史月份尚缺資料的個股，並發呼叫 FinMind 抓取 2024-01-01 至今完整月營收。
    每檔股票僅需 1 次 API 請求即可取回全部 35~36 個月數據！
    """
    print(f"Backfilling {len(missing_stocks)} stocks from {start_date} via FinMind (Token present: {bool(FINMIND_TOKEN)})...")
    all_records = []
    rate_limited = False

    # 若有 FINMIND_TOKEN（3000次/小時）可用 8 執行緒並發；無 Token（600次/小時）用 3 執行緒溫和抓取
    workers = 8 if FINMIND_TOKEN else 3

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {
            executor.submit(fetch_finmind_single_stock, session, sid, start_date): sid
            for sid in missing_stocks
        }
        completed = 0
        for future in as_completed(futures):
            sid, recs, is_429 = future.result()
            completed += 1
            if is_429:
                if not rate_limited:
                    print(f"[Warn] FinMind rate limit hit at {completed}/{len(missing_stocks)} stocks. Saving fetched progress so far...")
                rate_limited = True
                # 取消尚未開始的任務
                for f in futures:
                    f.cancel()
                break
            if recs:
                all_records.extend(recs)
            if completed % 100 == 0 or completed == len(missing_stocks):
                print(f"  -> Progress: {completed}/{len(missing_stocks)} stocks queried ({len(all_records)} monthly rows collected)")

    return all_records


def update_revenue_data():
    months, (target_latest_y, target_latest_m) = get_target_months(start_year=2024)
    df_map = pd.read_csv(MAP_FILE, dtype={"股票代號": str})
    df_map["股票代號"] = df_map["股票代號"].str.strip()
    all_target_stocks = sorted(df_map["股票代號"].unique().tolist())
    target_stocks_set = set(all_target_stocks)

    session = create_session()
    primary_records = []
    secondary_records = []

    if os.path.exists(CACHE_FILE) and os.path.getsize(CACHE_FILE) > 100:
        try:
            df_cache = pd.read_csv(CACHE_FILE, dtype={"stock_id": str})
            df_cache["stock_id"] = df_cache["stock_id"].str.strip()
        except Exception:
            df_cache = pd.DataFrame(columns=["year", "month", "stock_id", "revenue_k"])
    else:
        df_cache = pd.DataFrame(columns=["year", "month", "stock_id", "revenue_k"])

    # 步驟 1：先測試連線 MOPS 最新月份，若被擋則自動切換至 TWSE/TPEx 官方 OpenAPI
    latest_y, latest_m = target_latest_y, target_latest_m
    print(f"=== Step 1: Testing MOPS Direct Access for {latest_y}-{latest_m:02d} ===")
    mops_test_recs = fetch_mops_month(session, latest_y, latest_m)
    mops_reachable = any(not r.get("_is_secondary", False) for r in mops_test_recs)

    if mops_reachable:
        print("MOPS direct access succeeded! Using MOPS as primary source.")
        for r in mops_test_recs:
            if r.pop("_is_secondary", False):
                secondary_records.append(r)
            else:
                primary_records.append(r)
    else:
        print("MOPS direct access blocked/unreachable from runner IP. Switching to TWSE & TPEx Official OpenAPI...")
        api_pri, api_sec, detected_ym = fetch_official_openapi(session)
        primary_records.extend(api_pri)
        secondary_records.extend(api_sec)
        if detected_ym:
            latest_y, latest_m = detected_ym
            months = [(y, m) for y in range(2024, latest_y + 1) for m in range(1, (12 if y < latest_y else latest_m) + 1)]

    print(f"Target Range: 2024-01 ~ {latest_y}-{latest_m:02d} ({len(months)} months total)")

    if primary_records:
        df_cache = pd.concat([df_cache, pd.DataFrame(primary_records)], ignore_index=True)
        df_cache = df_cache.drop_duplicates(subset=["year", "month", "stock_id"], keep="last")
        primary_records = []
    if secondary_records:
        df_cache = pd.concat([df_cache, pd.DataFrame(secondary_records)], ignore_index=True)
        df_cache = df_cache.drop_duplicates(subset=["year", "month", "stock_id"], keep="first")
        secondary_records = []

    # 步驟 2：檢查 2024-01 至今每一個月的成分股覆蓋率（需 >= 850 檔才算完整）
    if not df_cache.empty:
        target_cache = df_cache[df_cache["stock_id"].isin(target_stocks_set)]
        month_target_counts = target_cache.groupby(["year", "month"])["stock_id"].nunique().to_dict()
    else:
        month_target_counts = {}

    incomplete_months = [ym for ym in months if month_target_counts.get(ym, 0) < 850]
    recent_4_months = months[-4:]

    if len(incomplete_months) == 0:
        # 2024-01 至今所有月份皆已完整 -> 僅更新最近 4 個月加速執行！
        print(f"=== Step 2: Fast Incremental Mode (All {len(months)} months intact, refreshing ONLY past 4 months: {recent_4_months}) ===")
        if mops_reachable:
            for (y, m) in recent_4_months:
                if (y, m) == (latest_y, latest_m):
                    continue
                recs = fetch_mops_month(session, y, m)
                for r in recs:
                    if not r.pop("_is_secondary", False):
                        primary_records.append(r)
                time.sleep(0.8)
        else:
            # 境外環境下，最近 4 個月中若前 2 個月（例如 2026-08、2026-09）需要更新，僅查有變動的個股
            hist_records = backfill_history_via_finmind(session, all_target_stocks, start_date=f"{recent_4_months[0][0]}-{recent_4_months[0][1]:02d}-01")
            primary_records.extend(hist_records)
    else:
        print(f"=== Step 2: Backfill Mode ({len(incomplete_months)}/{len(months)} months incomplete) ===")
        if mops_reachable:
            to_fetch = sorted(list(set(incomplete_months + recent_4_months)))
            for idx, (y, m) in enumerate(to_fetch):
                if (y, m) == (latest_y, latest_m) and month_target_counts.get((y, m), 0) >= 850:
                    continue
                print(f"[{idx+1}/{len(to_fetch)}] Fetching MOPS {y}-{m:02d}...")
                recs = fetch_mops_month(session, y, m)
                for r in recs:
                    if r.pop("_is_secondary", False):
                        secondary_records.append(r)
                    else:
                        primary_records.append(r)
                time.sleep(0.8)
        else:
            # 找出在 2024-01 至今筆數不足的股票（例如目前只有 3 筆的股票），優先補齊！
            if not df_cache.empty:
                stk_month_cnt = df_cache[df_cache["stock_id"].isin(target_stocks_set)].groupby("stock_id").size().to_dict()
            else:
                stk_month_cnt = {}
            # 依目前資料筆數由少到多排序（筆數最少的優先補齊，支援斷點續傳）
            stocks_needing_history = sorted(
                [sid for sid in all_target_stocks if stk_month_cnt.get(sid, 0) < len(months) - 2],
                key=lambda s: stk_month_cnt.get(s, 0)
            )
            hist_records = backfill_history_via_finmind(session, stocks_needing_history, start_date="2024-01-01")
            # 歷史資料放入 secondary（不覆蓋官方 OpenAPI 最新幾個月的權威數據）
            secondary_records.extend(hist_records)

    if primary_records:
        df_cache = pd.concat([df_cache, pd.DataFrame(primary_records)], ignore_index=True)
        df_cache = df_cache.drop_duplicates(subset=["year", "month", "stock_id"], keep="last")
    if secondary_records:
        df_cache = pd.concat([df_cache, pd.DataFrame(secondary_records)], ignore_index=True)
        df_cache = df_cache.drop_duplicates(subset=["year", "month", "stock_id"], keep="first")

    valid_ym_set = set(months)
    if not df_cache.empty:
        df_cache = df_cache[df_cache.apply(lambda r: (int(r["year"]), int(r["month"])) in valid_ym_set, axis=1)].copy()
        df_cache = df_cache.sort_values(["year", "month", "stock_id"]).reset_index(drop=True)

    df_cache.to_csv(CACHE_FILE, index=False, encoding="utf-8-sig")
    month_span = df_cache[["year", "month"]].drop_duplicates().shape[0] if not df_cache.empty else 0
    print(f"Saved {CACHE_FILE} with {len(df_cache)} total records across {month_span} months.")

    build_dashboard_json(df_cache, months, (latest_y, latest_m), mops_reachable)


def build_dashboard_json(df_rev, months, latest_ym, mops_reachable=True):
    df_map = pd.read_csv(MAP_FILE, dtype={"股票代號": str})
    df_map["股票代號"] = df_map["股票代號"].str.strip()
    latest_y, latest_m = latest_ym

    prev_y = latest_y if latest_m > 1 else latest_y - 1
    prev_m = latest_m - 1 if latest_m > 1 else 12
    yoy_y, yoy_m = latest_y - 1, latest_m

    df_rev_clean = df_rev.copy()
    if not df_rev_clean.empty:
        df_rev_clean["stock_id"] = df_rev_clean["stock_id"].str.strip()
        df_rev_clean["rev_100m"] = df_rev_clean["revenue_k"] / 100000.0
        rev_lookup = df_rev_clean.set_index(["year", "month", "stock_id"])["rev_100m"].to_dict()
        merged = pd.merge(df_map, df_rev_clean, left_on="股票代號", right_on="stock_id", how="inner")
        agg = merged.groupby(["大類", "細產業分類", "year", "month"], as_index=False)["revenue_k"].sum()
        agg["revenue_100m"] = (agg["revenue_k"] / 100000.0).round(2)
    else:
        rev_lookup = {}
        agg = pd.DataFrame(columns=["大類", "細產業分類", "year", "month", "revenue_k", "revenue_100m"])

    years_list = sorted(list(set(y for y, _ in months)))
    categories_order = ["AI相關", "其他電子類", "非AI族群"]

    source_label = (
        "公開資訊觀測站 (MOPS 採用IFRSs後之月營業收入資訊)"
        if mops_reachable
        else "公開資訊觀測站 / 證交所與櫃買中心官方 OpenAPI"
    )

    output = {
        "updated_at": datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S CST"),
        "source": source_label,
        "latest_ym": f"{latest_y}-{latest_m:02d}",
        "prev_ym": f"{prev_y}-{prev_m:02d}",
        "yoy_ym": f"{yoy_y}-{yoy_m:02d}",
        "years": years_list,
        "categories": {},
    }

    for cat in categories_order:
        cat_map = df_map[df_map["大類"] == cat]
        sub_list = []
        sub_counts = cat_map.groupby("細產業分類")["股票代號"].nunique().sort_values(ascending=False)

        for sub_name, stock_cnt in sub_counts.items():
            sub_df = agg[(agg["大類"] == cat) & (agg["細產業分類"] == sub_name)]
            series_by_year = {}
            for y in years_list:
                y_df = sub_df[sub_df["year"] == y].set_index("month")["revenue_100m"].to_dict()
                series_by_year[str(y)] = [y_df.get(m, None) for m in range(1, 13)]

            cur_rev = series_by_year.get(str(latest_y), [None] * 12)[latest_m - 1]
            prev_rev = series_by_year.get(str(prev_y), [None] * 12)[prev_m - 1]
            yoy_rev = series_by_year.get(str(yoy_y), [None] * 12)[yoy_m - 1]

            mom = round(((cur_rev - prev_rev) / prev_rev) * 100, 2) if (cur_rev and prev_rev and prev_rev != 0) else None
            yoy = round(((cur_rev - yoy_rev) / yoy_rev) * 100, 2) if (cur_rev and yoy_rev and yoy_rev != 0) else None

            sub_stocks_df = cat_map[cat_map["細產業分類"] == sub_name][["股票代號", "股票名稱"]].drop_duplicates(subset=["股票代號"])
            stocks_info = []
            for _, srow in sub_stocks_df.iterrows():
                sid = str(srow["股票代號"]).strip()
                sname = str(srow["股票名稱"]).strip()
                s_cur = rev_lookup.get((latest_y, latest_m, sid), None)
                s_prev = rev_lookup.get((prev_y, prev_m, sid), None)
                s_yoy_base = rev_lookup.get((yoy_y, yoy_m, sid), None)

                s_mom = round(((s_cur - s_prev) / s_prev) * 100, 2) if (s_cur is not None and s_prev and s_prev != 0) else None
                s_yoy = round(((s_cur - s_yoy_base) / s_yoy_base) * 100, 2) if (s_cur is not None and s_yoy_base and s_yoy_base != 0) else None
                s_share = round((s_cur / cur_rev) * 100, 2) if (s_cur is not None and cur_rev and cur_rev > 0) else None

                stocks_info.append({
                    "股票代號": sid,
                    "股票名稱": sname,
                    "rev_100m": round(s_cur, 2) if s_cur is not None else None,
                    "share_pct": s_share,
                    "mom": s_mom,
                    "yoy": s_yoy,
                })

            stocks_info.sort(key=lambda x: x["rev_100m"] if x["rev_100m"] is not None else -1, reverse=True)

            sub_list.append({
                "name": sub_name,
                "stock_count": int(stock_cnt),
                "latest_rev_100m": cur_rev,
                "mom": mom,
                "yoy": yoy,
                "series": series_by_year,
                "stocks": stocks_info,
            })

        output["categories"][cat] = sub_list

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    print(f"Dashboard JSON built successfully: {OUTPUT_JSON}")


if __name__ == "__main__":
    update_revenue_data()
