import os
import time
import json
import datetime
import requests
import pandas as pd
from io import StringIO

# 關閉 SSL 警告 (MOPS 偶爾憑證鏈較舊)
requests.packages.urllib3.disable_warnings()

MAP_FILE = "sub_industry_map.csv"
CACHE_FILE = "mops_revenue_raw.csv"
OUTPUT_JSON = "dashboard_data.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-TW,zh;q=0.9,en-US;q=0.8,en;q=0.7",
}

def get_target_months(num_years=3):
    """計算過去 num_years 個完整年度至最新已公告月份的 (西元年, 月份) 清單"""
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    # 每月 10 號前，上個月營收可能尚未完全公告；11 號起必定已公告上月營收
    if now.day >= 11:
        latest_year = now.year if now.month > 1 else now.year - 1
        latest_month = now.month - 1 if now.month > 1 else 12
    else:
        # 10 號以前抓取前兩個月
        dt = now.replace(day=1) - datetime.timedelta(days=32)
        latest_year, latest_month = dt.year, dt.month

    start_year = latest_year - (num_years - 1)
    months = []
    for y in range(start_year, latest_year + 1):
        max_m = 12 if y < latest_year else latest_month
        for m in range(1, max_m + 1):
            months.append((y, m))
    return months, (latest_year, latest_month)

def fetch_mops_single_month(year, month, market="sii"):
    """
    從公開資訊觀測站 (MOPS) 靜態彙總報表抓取「採用IFRSs後之月營業收入資訊」
    market: 'sii' (上市), 'otc' (上櫃)
    """
    roc_year = year - 1911
    # MOPS 靜態月營收彙總表路徑 (涵蓋國內與 KY 國外第一上市櫃公司)
    urls = [
        f"https://mops.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month}_0.html",
        f"https://mops.twse.com.tw/nas/t21/{market}/t21sc03_{roc_year}_{month}_1.html",
    ]
    records = []
    for url in urls:
        try:
            resp = requests.get(url, headers=HEADERS, timeout=20, verify=False)
            if resp.status_code != 200:
                continue
            resp.encoding = "big5"
            tables = pd.read_html(StringIO(resp.text))
            for tbl in tables:
                # 尋找包含「公司代號」與「當月營收」的表格
                cols = [str(c[-1]) if isinstance(c, tuple) else str(c) for c in tbl.columns]
                tbl.columns = cols
                if "公司代號" in cols and "當月營收" in cols:
                    sub = tbl[["公司代號", "當月營收"]].copy()
                    sub["公司代號"] = sub["公司代號"].astype(str).str.strip()
                    # 過濾掉合計列與非四碼股票代號
                    sub = sub[sub["公司代號"].str.match(r"^\d{4}$")]
                    sub["當月營收"] = pd.to_numeric(sub["當月營收"], errors="coerce")
                    sub = sub.dropna(subset=["當月營收"])
                    for _, row in sub.iterrows():
                        records.append({
                            "year": year,
                            "month": month,
                            "stock_id": row["公司代號"],
                            "revenue_k": float(row["當月營收"])  # 單位：新台幣千元
                        })
        except Exception as e:
            print(f"[Warn] Failed fetching {url}: {e}")
        time.sleep(1.2)
    return records

def update_revenue_data():
    months, (latest_y, latest_m) = get_target_months(num_years=3)
    print(f"Target range: {months[0]} ~ {months[-1]}")

    if os.path.exists(CACHE_FILE):
        df_cache = pd.read_csv(CACHE_FILE, dtype={"stock_id": str})
    else:
        df_cache = pd.DataFrame(columns=["year", "month", "stock_id", "revenue_k"])

    existing_ym = set(zip(df_cache["year"], df_cache["month"])) if not df_cache.empty else set()
    # 永遠重抓最新一個月以防公司更正，其餘歷史月份使用增量快取
    to_fetch = [ym for ym in months if ym not in existing_ym or ym == (latest_y, latest_m)]

    new_records = []
    for (y, m) in to_fetch:
        print(f"Fetching MOPS revenue for {y}-{m:02d}...")
        new_records.extend(fetch_mops_single_month(y, m, "sii"))
        new_records.extend(fetch_mops_single_month(y, m, "otc"))
        time.sleep(2.0)

    if new_records:
        df_new = pd.DataFrame(new_records)
        # 移除將更新的月份舊資料再合併
        fetch_set = set(to_fetch)
        df_cache = df_cache[~df_cache.apply(lambda r: (r["year"], r["month"]) in fetch_set, axis=1)]
        df_cache = pd.concat([df_cache, df_new], ignore_index=True)
        df_cache = df_cache.drop_duplicates(subset=["year", "month", "stock_id"], keep="last")
        # 僅保留近三年資料
        valid_years = set(y for y, _ in months)
        df_cache = df_cache[df_cache["year"].isin(valid_years)]
        df_cache.to_csv(CACHE_FILE, index=False, encoding="utf-8-sig")
        print(f"Updated cache saved: {len(df_cache)} rows.")

    build_dashboard_json(df_cache, months, (latest_y, latest_m))

def build_dashboard_json(df_rev, months, latest_ym):
    df_map = pd.read_csv(MAP_FILE, dtype={"股票代號": str})
    latest_y, latest_m = latest_ym

    # 計算上月與去年同月
    prev_y = latest_y if latest_m > 1 else latest_y - 1
    prev_m = latest_m - 1 if latest_m > 1 else 12
    yoy_y, yoy_m = latest_y - 1, latest_m

    # 合併分類與營收
    merged = pd.merge(
        df_map,
        df_rev,
        left_on="股票代號",
        right_on="stock_id",
        how="inner"
    )

    # 依「大類 + 細產業分類 + year + month」加總營收（單位轉為：新台幣億元）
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
        "categories": {}
    }

    for cat in categories_order:
        cat_map = df_map[df_map["大類"] == cat]
        sub_list = []
        # 依成分股數量排序細產業
        sub_counts = cat_map.groupby("細產業分類")["股票代號"].nunique().sort_values(ascending=False)

        for sub_name, stock_cnt in sub_counts.items():
            sub_df = agg[(agg["大類"] == cat) & (agg["細產業分類"] == sub_name)]
            series_by_year = {}
            for y in years_list:
                y_df = sub_df[sub_df["year"] == y].set_index("month")["revenue_100m"].to_dict()
                series_by_year[str(y)] = [y_df.get(m, None) for m in range(1, 13)]

            cur_rev = series_by_year.get(str(latest_y), [None]*12)[latest_m - 1]
            prev_rev = series_by_year.get(str(prev_y), [None]*12)[prev_m - 1]
            yoy_rev = series_by_year.get(str(yoy_y), [None]*12)[yoy_m - 1]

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
                "stocks": stocks_info
            })

        output["categories"][cat] = sub_list

    with open(OUTPUT_JSON, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)
    print(f"Dashboard JSON built successfully: {OUTPUT_JSON}")

if __name__ == "__main__":
    update_revenue_data()
