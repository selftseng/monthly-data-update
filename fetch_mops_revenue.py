import os
import time
import json
import datetime
import requests
import pandas as pd
from io import StringIO

requests.packages.urllib3.disable_warnings()

MAP_FILE = "sub_industry_map.csv"
CACHE_FILE = "mops_revenue_raw.csv"
OUTPUT_JSON = "dashboard_data.json"

# 證交所 (TWSE) 與 櫃買中心 (TPEx) 官方開放資料 OpenAPI（專供程式串接，不擋境外雲端 IP）
TWSE_OPENAPI_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"
TPEX_OPENAPI_URL = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"

# 備援公開資料源 (FinMind 公開月營收 API，無需 Token 即可查詢單月全市場或個股歷史營收)
FINMIND_API_URL = "https://api.finmindtrade.com/api/v4/data"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Accept": "application/json, text/html, */*",
    "Accept-Language": "zh-TW,zh;q=0.9,en;q=0.8",
}


def get_target_months(num_years=3):
    """計算過去 num_years 個年度至最新已公告月份的 (西元年, 月份) 清單"""
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    if now.day >= 11:
        latest_year = now.year if now.month > 1 else now.year - 1
        latest_month = now.month - 1 if now.month > 1 else 12
    else:
        dt = now.replace(day=1) - datetime.timedelta(days=32)
        latest_year, latest_month = dt.year, dt.month

    start_year = latest_year - (num_years - 1)
    months = []
    for y in range(start_year, latest_year + 1):
        max_m = 12 if y < latest_year else latest_month
        for m in range(1, max_m + 1):
            months.append((y, m))
    return months, (latest_year, latest_month)


def parse_roc_ym(ym_str):
    """將民國年月字串（例如 '11511' 或 '115/11'）轉為 (西元年, 月份)"""
    s = str(ym_str).strip().replace("/", "").replace("-", "")
    if len(s) == 5 and s.isdigit():
        return int(s[:3]) + 1911, int(s[3:])
    if len(s) == 4 and s.isdigit():
        return int(s[:2]) + 1911, int(s[2:])
    return None, None


def fetch_official_openapi():
    """
    透過台灣證交所 (TWSE) 與櫃買中心 (TPEx) 官方 OpenAPI 抓取最新公告月營收。
    官方 OpenAPI 回傳欄位同時包含「當月營收」、「上月營收」、「去年當月營收」，
    一次即可取得最新月份與對應的 MoM、YoY 基準期數據！
    """
    records = []
    detected_ym = None

    for market_name, url in [("TWSE上市", TWSE_OPENAPI_URL), ("TPEx上櫃", TPEX_OPENAPI_URL)]:
        try:
            print(f"Fetching {market_name} Official OpenAPI: {url}")
            resp = requests.get(url, headers=HEADERS, timeout=30, verify=False)
            resp.raise_for_status()
            data = resp.json()
            print(f"  -> {market_name} returned {len(data)} rows.")

            for item in data:
                stock_id = str(item.get("公司代號", "")).strip()
                if not (len(stock_id) == 4 and stock_id.isdigit()):
                    continue

                ym_raw = item.get("資料年月", "")
                y, m = parse_roc_ym(ym_raw)
                if not y or not m:
                    continue

                if detected_ym is None or (y, m) > detected_ym:
                    detected_ym = (y, m)

                # 1. 當月營收 (單位：千元)
                cur_rev = pd.to_numeric(item.get("營業收入-當月營收"), errors="coerce")
                if pd.notna(cur_rev):
                    records.append({"year": y, "month": m, "stock_id": stock_id, "revenue_k": float(cur_rev)})

                # 2. 同步擷取上月營收 (自動補齊前一個月基準)
                prev_rev = pd.to_numeric(item.get("營業收入-上月營收"), errors="coerce")
                if pd.notna(prev_rev):
                    py = y if m > 1 else y - 1
                    pm = m - 1 if m > 1 else 12
                    records.append({"year": py, "month": pm, "stock_id": stock_id, "revenue_k": float(prev_rev)})

                # 3. 同步擷取去年當月營收 (自動補齊去年同月 YoY 基準)
                yoy_rev = pd.to_numeric(item.get("營業收入-去年當月營收"), errors="coerce")
                if pd.notna(yoy_rev):
                    records.append({"year": y - 1, "month": m, "stock_id": stock_id, "revenue_k": float(yoy_rev)})

        except Exception as e:
            print(f"[Warn] {market_name} OpenAPI failed: {e}")

    return records, detected_ym


def fetch_mops_html_fallback(year, month, market="sii"):
    """歷史月份備援：嘗試抓取 MOPS 靜態彙總表"""
    roc_year = year - 1911
    urls = [
        f"https://mops.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month}_0.html",
        f"https://mops.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month}_1.html",
    ]
    records = []
    for url in urls:
        try:
            resp = requests.get(url, headers=HEADERS, timeout=15, verify=False)
            if resp.status_code != 200:
                continue
            resp.encoding = "big5"
            tables = pd.read_html(StringIO(resp.text))
            for tbl in tables:
                cols = [str(c[-1]) if isinstance(c, tuple) else str(c) for c in tbl.columns]
                tbl.columns = cols
                if "公司代號" in cols and "當月營收" in cols:
                    sub = tbl[["公司代號", "當月營收"]].copy()
                    sub["公司代號"] = sub["公司代號"].astype(str).str.strip()
                    sub = sub[sub["公司代號"].str.match(r"^\d{4}$")]
                    sub["當月營收"] = pd.to_numeric(sub["當月營收"], errors="coerce")
                    sub = sub.dropna(subset=["當月營收"])
                    for _, row in sub.iterrows():
                        records.append({
                            "year": year,
                            "month": month,
                            "stock_id": row["公司代號"],
                            "revenue_k": float(row["當月營收"]),
                        })
        except Exception:
            pass
        time.sleep(0.8)
    return records


def fetch_finmind_history_fallback(target_stocks, start_date):
    """
    若 GitHub Actions 境外 IP 無法連線 MOPS 歷史靜態表，
    自動改由 FinMind 開放資料 API 批次補齊近三年歷史月營收（單位換算為千元）。
    """
    print("Attempting FinMind open dataset fallback for historical months...")
    records = []
    # 每次查詢一檔或分批查詢（FinMind 免費額度每小時 600 次，優先補齊核心權值與高佔比股或全表）
    # 為避免超過單次執行時間，若全表補齊則逐檔快速查詢
    session = requests.Session()
    for idx, stock_id in enumerate(target_stocks):
        try:
            params = {
                "dataset": "TaiwanStockMonthRevenue",
                "data_id": stock_id,
                "start_date": start_date,
            }
            resp = session.get(FINMIND_API_URL, params=params, timeout=12)
            if resp.status_code == 200:
                js = resp.json()
                for row in js.get("data", []):
                    rev_yuan = row.get("revenue")
                    ry = row.get("revenue_year")
                    rm = row.get("revenue_month")
                    if rev_yuan is not None and ry and rm:
                        records.append({
                            "year": int(ry),
                            "month": int(rm),
                            "stock_id": str(stock_id),
                            "revenue_k": float(rev_yuan) / 1000.0,  # FinMind 單位為「元」，轉為「千元」
                        })
            elif resp.status_code == 429:
                print("[Warn] FinMind rate limit reached, stopping historical backfill for this run.")
                break
        except Exception:
            pass
        if (idx + 1) % 100 == 0:
            print(f"  -> Backfilled {idx + 1}/{len(target_stocks)} stocks...")
        time.sleep(0.15)
    return records


def update_revenue_data():
    months, (target_latest_y, target_latest_m) = get_target_months(num_years=3)
    df_map = pd.read_csv(MAP_FILE, dtype={"股票代號": str})
    target_stocks = sorted(df_map["股票代號"].unique().tolist())

    if os.path.exists(CACHE_FILE):
        df_cache = pd.read_csv(CACHE_FILE, dtype={"stock_id": str})
    else:
        df_cache = pd.DataFrame(columns=["year", "month", "stock_id", "revenue_k"])

    # 步驟 1：優先呼叫證交所 & 櫃買中心官方 OpenAPI（保證不擋境外 IP）
    openapi_records, detected_ym = fetch_official_openapi()
    if detected_ym:
        latest_y, latest_m = detected_ym
        # 重新對齊近三年範圍
        start_y = latest_y - 2
        months = [(y, m) for y in range(start_y, latest_y + 1) for m in range(1, (12 if y < latest_y else latest_m) + 1)]
    else:
        latest_y, latest_m = target_latest_y, target_latest_m

    print(f"Active Target Range: {months[0]} ~ {months[-1]} (Latest: {latest_y}-{latest_m:02d})")

    if openapi_records:
        df_api = pd.DataFrame(openapi_records)
        df_cache = pd.concat([df_cache, df_api], ignore_index=True)
        df_cache = df_cache.drop_duplicates(subset=["year", "month", "stock_id"], keep="last")

    # 步驟 2：檢查歷史月份是否仍有缺漏，若有缺漏則嘗試補齊
    existing_ym = set(zip(df_cache["year"], df_cache["month"])) if not df_cache.empty else set()
    missing_months = [ym for ym in months if ym not in existing_ym]

    if missing_months:
        print(f"Missing {len(missing_months)} historical months: {missing_months[:5]}...")
        mops_records = []
        # 先測試最早一個缺漏月份是否能連通 MOPS
        test_y, test_m = missing_months[0]
        test_res = fetch_mops_html_fallback(test_y, test_m, "sii")
        if test_res:
            print("MOPS static archive is reachable! Fetching remaining historical months...")
            mops_records.extend(test_res)
            mops_records.extend(fetch_mops_html_fallback(test_y, test_m, "otc"))
            for (y, m) in missing_months[1:]:
                print(f"  Fetching MOPS {y}-{m:02d}...")
                mops_records.extend(fetch_mops_html_fallback(y, m, "sii"))
                mops_records.extend(fetch_mops_html_fallback(y, m, "otc"))
        else:
            print("MOPS static archive blocked from runner IP. Switching to FinMind open API backfill...")
            start_date = f"{months[0][0]}-01-01"
            mops_records.extend(fetch_finmind_history_fallback(target_stocks, start_date))

        if mops_records:
            df_hist = pd.DataFrame(mops_records)
            # 確保官方 OpenAPI 的最新數據優先保留 (keep='first')
            df_cache = pd.concat([df_cache, df_hist], ignore_index=True)
            df_cache = df_cache.drop_duplicates(subset=["year", "month", "stock_id"], keep="first")

    # 僅保留目標三年資料並寫入快取 CSV
    valid_years = set(y for y, _ in months)
    df_cache = df_cache[df_cache["year"].isin(valid_years)].copy()
    df_cache = df_cache.sort_values(["year", "month", "stock_id"]).reset_index(drop=True)
    df_cache.to_csv(CACHE_FILE, index=False, encoding="utf-8-sig")
    print(f"Saved {CACHE_FILE} with {len(df_cache)} total records.")

    build_dashboard_json(df_cache, months, (latest_y, latest_m))


def build_dashboard_json(df_rev, months, latest_ym):
    df_map = pd.read_csv(MAP_FILE, dtype={"股票代號": str})
    latest_y, latest_m = latest_ym

    prev_y = latest_y if latest_m > 1 else latest_y - 1
    prev_m = latest_m - 1 if latest_m > 1 else 12
    yoy_y, yoy_m = latest_y - 1, latest_m

    merged = pd.merge(
        df_map,
        df_rev,
        left_on="股票代號",
        right_on="stock_id",
        how="inner",
    )

    agg = (
        merged.groupby(["大類", "細產業分類", "year", "month"], as_index=False)["revenue_k"]
        .sum()
    )
    agg["revenue_100m"] = (agg["revenue_k"] / 100000.0).round(2)  # 千元 -> 億元

    years_list = sorted(list(set(y for y, _ in months)))
    categories_order = ["AI相關", "其他電子類", "非AI族群"]

    output = {
        "updated_at": datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S CST"),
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

            stocks_info = cat_map[cat_map["細產業分類"] == sub_name][["股票代號", "股票名稱"]].to_dict(orient="records")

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
