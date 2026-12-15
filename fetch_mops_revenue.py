import os
import time
import json
import datetime
import requests
import pandas as pd
from io import StringIO
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

requests.packages.urllib3.disable_warnings()

MAP_FILE = "sub_industry_map.csv"
CACHE_FILE = "mops_revenue_raw.csv"
OUTPUT_JSON = "dashboard_data.json"

# 公開資訊觀測站 (MOPS) 採用 IFRSs 後之月營業收入資訊彙總表靜態路徑
# 支援主站 mops.twse.com.tw 與備援站 mopsov.twse.com.tw
MOPS_BASES = [
    "https://mops.twse.com.tw/nas/t21",
    "https://mopsov.twse.com.tw/nas/t21",
]

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://mops.twse.com.tw/mops/web/t21sc04_ifrs",
    "Connection": "keep-alive",
}


def create_session():
    session = requests.Session()
    retries = Retry(
        total=3,
        backoff_factor=2.0,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
    )
    adapter = HTTPAdapter(max_retries=retries)
    session.mount("https://", adapter)
    session.mount("http://", adapter)
    session.headers.update(HEADERS)
    return session


def get_target_months(num_years=3):
    """計算過去 num_years 個年度至最新已公告月份的 (西元年, 月份) 清單（台灣時間 UTC+8）"""
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    # 每月 10 日前上月營收尚未完全公告；11 日起抓取上月營收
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


def parse_mops_html_tables(html_text, year, month):
    """解析 MOPS 採用 IFRSs 後之月營業收入資訊 HTML 表格"""
    records = []
    try:
        tables = pd.read_html(StringIO(html_text))
    except Exception:
        return records

    for tbl in tables:
        # 處理多層表頭 (MultiIndex)
        if isinstance(tbl.columns, pd.MultiIndex):
            cols = [str(c[-1]).strip() for c in tbl.columns]
        else:
            cols = [str(c).strip() for c in tbl.columns]
        tbl.columns = cols

        # 尋找包含「公司代號」與「當月營收」的產業分表
        code_col = next((c for c in cols if "公司代號" in c), None)
        rev_col = next((c for c in cols if c == "當月營收" or "當月營收" in c), None)
        prev_col = next((c for c in cols if c == "上月營收" or "上月營收" in c), None)
        yoy_col = next((c for c in cols if "去年當月營收" in c or "去年同月營收" in c), None)

        if not code_col or not rev_col:
            continue

        for _, row in tbl.iterrows():
            stock_id = str(row[code_col]).strip()
            # 僅保留四碼上市櫃股票代號，排除「合計」、「總計」與表頭重複列
            if not (len(stock_id) == 4 and stock_id.isdigit()):
                continue

            cur_val = pd.to_numeric(str(row[rev_col]).replace(",", ""), errors="coerce")
            if pd.notna(cur_val):
                records.append({
                    "year": year,
                    "month": month,
                    "stock_id": stock_id,
                    "revenue_k": float(cur_val),  # 單位：新台幣千元
                })

            # 順帶擷取該表中附帶的「上月營收」與「去年當月營收」作為交叉驗證補缺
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
    """
    抓取指定西元年、月份的公開資訊觀測站 (MOPS) 上市(sii)與上櫃(otc)全體公司營收
    _0.html = 國內上市/上櫃公司
    _1.html = 第一上市/上櫃 (KY 股)
    """
    roc_year = year - 1911
    all_records = []

    for market in ["sii", "otc"]:
        for suffix in ["0", "1"]:
            fetched = False
            for base in MOPS_BASES:
                url = f"{base}/{market}/t21sc03_{roc_year}_{month}_{suffix}.html"
                try:
                    resp = session.get(url, timeout=25, verify=False)
                    if resp.status_code == 200 and len(resp.text) > 500:
                        resp.encoding = "big5"
                        recs = parse_mops_html_tables(resp.text, year, month)
                        if recs:
                            all_records.extend(recs)
                            fetched = True
                            break
                except Exception as e:
                    print(f"  [Warn] {url} -> {e}")
            if not fetched:
                print(f"  [Miss] Could not fetch MOPS {year}-{month:02d} ({market}_{suffix})")
            time.sleep(1.0)

    return all_records


def update_revenue_data():
    months, (latest_y, latest_m) = get_target_months(num_years=3)
    print(f"=== MOPS Direct Scraper ===")
    print(f"Target Range: {months[0]} ~ {months[-1]} (Latest: {latest_y}-{latest_m:02d})")

    if os.path.exists(CACHE_FILE):
        df_cache = pd.read_csv(CACHE_FILE, dtype={"stock_id": str})
    else:
        df_cache = pd.DataFrame(columns=["year", "month", "stock_id", "revenue_k"])

    # 檢查哪些月份尚未抓取，或股票數低於 1,500 檔（全市場上市+上櫃約 1,800 檔，確保國內+KY 完整）
    month_counts = df_cache.groupby(["year", "month"])["stock_id"].nunique().to_dict() if not df_cache.empty else {}
    to_fetch = [
        ym for ym in months
        if month_counts.get(ym, 0) < 1500 or ym == (latest_y, latest_m)
    ]

    print(f"Months to fetch from MOPS: {len(to_fetch)} -> {to_fetch}")
    session = create_session()

    primary_records = []
    secondary_records = []

    for idx, (y, m) in enumerate(to_fetch):
        print(f"[{idx+1}/{len(to_fetch)}] Fetching MOPS IFRSs revenue for {y}-{m:02d} (民國 {y-1911} 年 {m} 月)...")
        recs = fetch_mops_month(session, y, m)
        p_cnt = 0
        for r in recs:
            if r.pop("_is_secondary", False):
                secondary_records.append(r)
            else:
                primary_records.append(r)
                p_cnt += 1
        print(f"  -> Extracted {p_cnt} primary company records for {y}-{m:02d}.")
        time.sleep(1.5)

    # 合併資料：優先採用「當月主表」數據，其次採用「附帶上月/去年同月」補缺
    if primary_records or secondary_records:
        df_pri = pd.DataFrame(primary_records) if primary_records else pd.DataFrame(columns=["year", "month", "stock_id", "revenue_k"])
        df_sec = pd.DataFrame(secondary_records) if secondary_records else pd.DataFrame(columns=["year", "month", "stock_id", "revenue_k"])

        # 先將主表新抓到的資料覆蓋進 cache
        if not df_pri.empty:
            df_cache = pd.concat([df_cache, df_pri], ignore_index=True)
            df_cache = df_cache.drop_duplicates(subset=["year", "month", "stock_id"], keep="last")

        # 若仍有缺漏月份，用 secondary 補齊（keep='first' 不覆蓋主表）
        if not df_sec.empty:
            df_cache = pd.concat([df_cache, df_sec], ignore_index=True)
            df_cache = df_cache.drop_duplicates(subset=["year", "month", "stock_id"], keep="first")

    valid_years = set(y for y, _ in months)
    df_cache = df_cache[df_cache["year"].isin(valid_years)].copy()
    df_cache = df_cache.sort_values(["year", "month", "stock_id"]).reset_index(drop=True)
    df_cache.to_csv(CACHE_FILE, index=False, encoding="utf-8-sig")
    print(f"Saved {CACHE_FILE} with {len(df_cache)} total records across {df_cache[['year','month']].drop_duplicates().shape[0]} months.")

    build_dashboard_json(df_cache, months, (latest_y, latest_m))


def build_dashboard_json(df_rev, months, latest_ym):
    df_map = pd.read_csv(MAP_FILE, dtype={"股票代號": str})
    df_map["股票代號"] = df_map["股票代號"].str.strip()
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
        "source": "公開資訊觀測站 (MOPS 採用IFRSs後之月營業收入資訊)",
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
