import os
import io
import glob
import json
import requests
import pandas as pd
import numpy as np
from datetime import datetime

OUT_DIR = "historical_data"
os.makedirs(OUT_DIR, exist_ok=True)

SALES_REPO_API = "https://api.github.com/repos/mis2-ship-it/gsheet-automation/contents/historical_data"
SALES_REPO_RAW = "https://raw.githubusercontent.com/mis2-ship-it/gsheet-automation/main/historical_data"
GH_TOKEN = os.environ.get("GH_PAT") or os.environ.get("GITHUB_TOKEN", "")


def parse_mixed_dates(series: pd.Series) -> pd.Series:
    s = series.astype(str).str.strip().str.slice(0, 10)
    dt = pd.to_datetime(s, format="%d-%m-%Y", errors="coerce")
    mask_na = dt.isna()
    if mask_na.any():
        dt = dt.fillna(pd.to_datetime(s[mask_na], errors="coerce"))
    return dt


def build_product_cube():
    files = sorted(glob.glob(os.path.join(OUT_DIR, "item_level_*.csv")))
    if not files:
        print("⚠️ No item_level_*.csv files found locally in historical_data/.")
        return

    frames = []
    for fp in files:
        print(f"📦 Reading {os.path.basename(fp)}...")
        df = pd.read_csv(fp, low_memory=False)
        if df.empty:
            continue

        df.columns = [c.strip() for c in df.columns]
        if "status" in df.columns:
            st = df["status"].fillna("").astype(str).str.strip().str.upper()
            df = df[~st.isin(["CANCELLED", "VOID", "VOIDED"])].copy()

        dt = parse_mixed_dates(df["Business Date"])
        df["Month"] = dt.dt.strftime("%Y-%m").fillna("Unknown")
        df["Date_ISO"] = dt.dt.strftime("%Y-%m-%d").fillna(df["Business Date"].astype(str))

        for col in ["Qty", "Gross Amount", "Discount", "Net Amount"]:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0) if col in df.columns else 0.0
        df["Discount_Abs"] = df["Discount"].abs()

        dims = [
            "Month", "Ownership", "Region", "Store Name", "branchCode",
            "Source", "channel", "brandName", "Category Group", "Category Name",
            "Product Mix", "Item Group Name", "Item Name", "Variant",
            "Session", "Swiggy Code", "Zomato Code", "Discount Code"
        ]
        for c in dims:
            if c in df.columns:
                df[c] = df[c].fillna("Unspecified").astype(str).str.strip().replace("", "Unspecified")
            else:
                df[c] = "Unspecified"

        br = df["branchCode"]
        inv = df["invoiceNumber"].fillna("").astype(str).str.strip() if "invoiceNumber" in df.columns else ""
        df["Invoice_UID"] = df["Date_ISO"] + "|" + br + "|" + inv

        # Classify Alacart (invoice total Qty <= 1) vs Clubbed (invoice total Qty > 1)
        inv_qty = df.groupby("Invoice_UID")["Qty"].sum()
        alacart_set = set(inv_qty[inv_qty <= 1.0].index)
        df["Order Type"] = np.where(df["Invoice_UID"].isin(alacart_set), "Alacart", "Clubbed")

        df["_ala_uid"] = df["Invoice_UID"].where(df["Order Type"] == "Alacart", None)
        df["_clb_uid"] = df["Invoice_UID"].where(df["Order Type"] == "Clubbed", None)

        group_cols = dims + ["Order Type"]
        agg = df.groupby(group_cols, as_index=False).agg(
            **{
                "Gross Amount": ("Gross Amount", "sum"),
                "Discount": ("Discount_Abs", "sum"),
                "Net Amount": ("Net Amount", "sum"),
                "Qty": ("Qty", "sum"),
                "Orders": ("Invoice_UID", "nunique"),
                "Alacart Orders": ("_ala_uid", "nunique"),
                "Clubbed Orders": ("_clb_uid", "nunique"),
            }
        )
        frames.append(agg)

    full_prod = pd.concat(frames, ignore_index=True)
    group_cols = [
        "Month", "Ownership", "Region", "Store Name", "branchCode",
        "Source", "channel", "brandName", "Category Group", "Category Name",
        "Product Mix", "Item Group Name", "Item Name", "Variant",
        "Session", "Swiggy Code", "Zomato Code", "Discount Code", "Order Type"
    ]
    cube = full_prod.groupby(group_cols, as_index=False).sum()
    for c in ["Gross Amount", "Discount", "Net Amount"]:
        cube[c] = cube[c].round(2)

    out_path = os.path.join(OUT_DIR, "product_cube.parquet")
    cube.to_parquet(out_path, index=False, compression="snappy")
    print(f"✅ Saved {out_path} ({os.path.getsize(out_path)/1024:.1f} KB | {len(cube):,} rows)")


def build_sales_cube():
    headers = {"Authorization": f"Bearer {GH_TOKEN}"} if GH_TOKEN else {}
    local_sales = sorted(glob.glob(os.path.join(OUT_DIR, "historical_sales*.csv")))
    frames = []

    if local_sales:
        frames = [pd.read_csv(fp, low_memory=False) for fp in local_sales]
    else:
        file_names = []
        try:
            r = requests.get(SALES_REPO_API, headers=headers, timeout=15)
            if r.status_code == 200 and isinstance(r.json(), list):
                file_names = [x["name"] for x in r.json() if x["name"].startswith("historical_sales") and x["name"].endswith(".csv")]
        except Exception:
            pass
        if not file_names:
            file_names = ["historical_sales.csv", "historical_sales_2025.csv", "historical_sales_2026.csv"]

        for fn in sorted(set(file_names)):
            res = requests.get(f"{SALES_REPO_RAW}/{fn}", headers=headers, timeout=30)
            if res.status_code == 200 and len(res.content) > 50:
                print(f"💰 Fetched {fn} from gsheet-automation...")
                frames.append(pd.read_csv(io.BytesIO(res.content), low_memory=False))

    if not frames:
        print("⚠️ No historical_sales*.csv found.")
        return

    df = pd.concat(frames, ignore_index=True)
    df.columns = [c.strip() for c in df.columns]

    date_col = "Date" if "Date" in df.columns else ("Business Date" if "Business Date" in df.columns else None)
    dt = parse_mixed_dates(df[date_col]) if date_col else pd.Series(pd.NaT, index=df.index)
    df["Month"] = dt.dt.strftime("%Y-%m").fillna("Unknown")

    for col in ["Net Sales", "Discount", "Taxes", "Gross Sales", "Quantity", "Orders"]:
        df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0) if col in df.columns else 0.0
    df["Discount"] = df["Discount"].abs()

    dims = ["Month", "Week", "Brand Name", "Store Type", "Region", "Branch", "Source", "Session", "AOV Bucket", "Discount Bucket"]
    for c in dims:
        if c in df.columns:
            df[c] = df[c].fillna("Unspecified").astype(str).str.strip().replace("", "Unspecified")
        else:
            df[c] = "Unspecified"

    cube = df.groupby(dims, as_index=False).agg(
        **{
            "Gross Sales": ("Gross Sales", "sum"),
            "Discount": ("Discount", "sum"),
            "Net Sales": ("Net Sales", "sum"),
            "Taxes": ("Taxes", "sum"),
            "Orders": ("Orders", "sum"),
            "Quantity": ("Quantity", "sum"),
        }
    )
    for c in ["Gross Sales", "Discount", "Net Sales", "Taxes"]:
        cube[c] = cube[c].round(2)

    out_path = os.path.join(OUT_DIR, "sales_cube.parquet")
    cube.to_parquet(out_path, index=False, compression="snappy")
    print(f"✅ Saved {out_path} ({os.path.getsize(out_path)/1024:.1f} KB | {len(cube):,} rows)")


def main():
    build_product_cube()
    build_sales_cube()
    with open(os.path.join(OUT_DIR, "analytics_meta.json"), "w") as f:
        json.dump({"updatedAt": datetime.utcnow().isoformat() + "Z"}, f, indent=2)


if __name__ == "__main__":
    main()
