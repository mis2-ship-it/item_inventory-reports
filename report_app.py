import os
import io
import re
import json
import datetime
import requests
import pandas as pd
import numpy as np
import streamlit as st

st.set_page_config(
    page_title="Frozen Bottle | Sales & Product Analytics Studio",
    page_icon="📊",
    layout="wide",
)

LOCAL_DATA_DIR = "historical_data"
RAW_BASE_URL = "https://raw.githubusercontent.com/mis2-ship-it/item_inventory-reports/main/historical_data"


# =========================================================
# SHARED HELPERS & COLUMN ALIAS RESOLUTION
# =========================================================
def to_excel_bytes(df: pd.DataFrame, sheet_name: str = "Report") -> bytes:
    buf = io.BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name=sheet_name[:31])
    return buf.getvalue()


def get_auth_headers(github_token: str) -> dict:
    secret_tok = ""
    try:
        secret_tok = str(st.secrets.get("GH_PAT", "") or "")
    except Exception:
        secret_tok = ""
    tok = (
        (github_token or "").strip()
        or secret_tok.strip()
        or os.environ.get("GH_PAT", "").strip()
        or os.environ.get("GITHUB_TOKEN", "").strip()
    )
    return {"Authorization": f"Bearer {tok}"} if tok else {}


def read_parquet_source(filename: str, github_token: str = "") -> pd.DataFrame:
    local_path = os.path.join(LOCAL_DATA_DIR, filename)
    if os.path.exists(local_path):
        return pd.read_parquet(local_path)
    r = requests.get(
        f"{RAW_BASE_URL}/{filename}",
        headers=get_auth_headers(github_token),
        timeout=30,
    )
    if r.status_code != 200:
        return pd.DataFrame()
    return pd.read_parquet(io.BytesIO(r.content))


def _norm_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(name).lower().strip())


def resolve_column(df: pd.DataFrame, candidates: list) -> str | None:
    if df is None or df.empty:
        return None
    norm_map = {_norm_key(c): c for c in df.columns}
    for cand in candidates:
        if cand in df.columns:
            return cand
        nk = _norm_key(cand)
        if nk in norm_map:
            return norm_map[nk]
    return None


def _clean_num_series(df: pd.DataFrame, candidates: list, default_val: float = 0.0) -> pd.Series:
    col = resolve_column(df, candidates)
    if col is None:
        return pd.Series(np.full(len(df), default_val, dtype="float32"), index=df.index)
    s = df[col]
    if s.dtype.kind in ("f", "i", "u"):
        return s.fillna(default_val).astype("float32")
    cleaned = (
        s.astype(str)
        .str.replace(r"[₹$€,\s]", "", regex=True)
        .replace({"": np.nan, "nan": np.nan, "None": np.nan, "null": np.nan})
    )
    return pd.to_numeric(cleaned, errors="coerce").fillna(default_val).astype("float32")


def _clean_dim_series(df: pd.DataFrame, candidates: list, fallback_label: str = "Unspecified") -> pd.Series:
    col = resolve_column(df, candidates)
    if col is None:
        return pd.Series([fallback_label] * len(df), index=df.index, dtype="string")
    s = df[col].astype("string").fillna(fallback_label).str.strip()
    s = s.replace({"": fallback_label, "nan": fallback_label, "None": fallback_label, "null": fallback_label})
    return s.fillna(fallback_label)


def _attach_date_fields(df: pd.DataFrame) -> pd.DataFrame:
    date_col = resolve_column(
        df,
        ["Date", "Order Date", "Txn Date", "Transaction Date", "Bill Date", "Business Date", "date", "order_date"],
    )
    if date_col is not None:
        parsed = pd.to_datetime(df[date_col], errors="coerce")
        if parsed.notna().any():
            df["_Date"] = parsed
            df["_Day"] = parsed.dt.day.fillna(0).astype("int16")
            derived_ym = parsed.dt.strftime("%Y-%m")
            if "_Month" not in df.columns or (df["_Month"] == "Unspecified").all():
                df["_Month"] = derived_ym.fillna("Unspecified").astype("string")
            return df

    df["_Date"] = pd.NaT
    df["_Day"] = np.int16(0)
    return df


@st.cache_data(ttl=600, show_spinner=False)
def fetch_meta(github_token: str = "") -> str:
    local_meta = os.path.join(LOCAL_DATA_DIR, "analytics_meta.json")
    if os.path.exists(local_meta):
        try:
            with open(local_meta, "r", encoding="utf-8") as f:
                return str(json.load(f).get("updatedAt", "") or "")
        except Exception:
            pass
    try:
        r = requests.get(
            f"{RAW_BASE_URL}/analytics_meta.json",
            headers=get_auth_headers(github_token),
            timeout=10,
        )
        if r.status_code == 200:
            return str(r.json().get("updatedAt", "") or "")
    except Exception:
        pass
    return ""


@st.cache_data(ttl=600, show_spinner="Reading Sales Master Cube...")
def load_sales_cube(github_token: str = "") -> pd.DataFrame:
    df = read_parquet_source("sales_cube.parquet", github_token)
    if df is None or df.empty:
        return pd.DataFrame()

    df = df.reset_index(drop=True)
    df.columns = [str(c).strip() for c in df.columns]

    out = pd.DataFrame(index=df.index)
    out["_Month"] = _clean_dim_series(df, ["Month", "YearMonth", "month", "year_month"], "Unspecified")
    out["_Week"] = _clean_dim_series(df, ["Week", "week"], "Unspecified")
    out["_Brand"] = _clean_dim_series(df, ["Brand Name", "Brand", "brandName", "brand_name", "brand"], "Frozen Bottle")
    out["_StoreType"] = _clean_dim_series(df, ["Store Type", "Ownership", "storeType", "store_type", "ownership"], "Unspecified")
    out["_Region"] = _clean_dim_series(df, ["Region", "Zone", "Area", "region", "zone"], "Unspecified")
    out["_City"] = _clean_dim_series(df, ["City", "Branch", "Location", "Town", "city", "branch"], "Unspecified")
    out["_Store"] = _clean_dim_series(df, ["Store Name", "Store", "Outlet", "Outlet Name", "Branch", "storeName", "store_name"], "Unspecified")
    out["_Source"] = _clean_dim_series(df, ["Source", "Channel", "Order Source", "source", "channel"], "Unspecified")
    out["_Session"] = _clean_dim_series(df, ["Session", "Daypart", "Meal Slot", "session"], "Unspecified")

    out["_GrossSales"] = _clean_num_series(df, ["Gross Sales", "Gross Amount", "Gross", "gross_sales", "grossAmount"], 0.0)
    out["_Discount"] = _clean_num_series(df, ["Discount", "Total Discount", "Discount Amount", "discount"], 0.0)
    out["_NetSales"] = _clean_num_series(df, ["Net Sales", "Net Amount", "Net", "net_sales", "netAmount"], 0.0)
    out["_Taxes"] = _clean_num_series(df, ["Taxes", "Tax", "GST", "taxes", "tax"], 0.0)
    out["_Orders"] = _clean_num_series(df, ["Orders", "Total Orders", "Order Count", "Invoices", "orders", "order_count"], 0.0)
    out["_Quantity"] = _clean_num_series(df, ["Quantity", "Qty", "Item Qty", "Units", "quantity", "qty"], 0.0)

    # Carry through any additional raw columns for custom grouping/inspection
    for raw_col in df.columns:
        if raw_col not in out.columns:
            out[raw_col] = df[raw_col]

    out = _attach_date_fields(out)

    for c in ["_Month", "_Week", "_Brand", "_StoreType", "_Region", "_City", "_Store", "_Source", "_Session"]:
        out[c] = out[c].astype("category")

    return out


@st.cache_data(ttl=600, show_spinner="Reading Product Master Cube...")
def load_product_cube(github_token: str = "") -> pd.DataFrame:
    df = read_parquet_source("product_cube.parquet", github_token)
    if df is None or df.empty:
        return pd.DataFrame()

    df = df.reset_index(drop=True)
    df.columns = [str(c).strip() for c in df.columns]

    out = pd.DataFrame(index=df.index)
    out["_Month"] = _clean_dim_series(df, ["Month", "YearMonth", "month", "year_month"], "Unspecified")
    out["_Brand"] = _clean_dim_series(df, ["brandName", "Brand Name", "Brand", "brand_name", "brand"], "Frozen Bottle")
    out["_Ownership"] = _clean_dim_series(df, ["Ownership", "Store Type", "ownership", "store_type"], "Unspecified")
    out["_Region"] = _clean_dim_series(df, ["Region", "Zone", "region", "zone"], "Unspecified")
    out["_City"] = _clean_dim_series(df, ["City", "branchCode", "Branch", "city", "branch_code"], "Unspecified")
    out["_Store"] = _clean_dim_series(df, ["Store Name", "Store", "Outlet", "Branch", "storeName", "store_name"], "Unspecified")
    out["_Source"] = _clean_dim_series(df, ["Source", "channel", "Channel", "source"], "Unspecified")
    out["_CategoryGroup"] = _clean_dim_series(df, ["Category Group", "categoryGroup", "category_group"], "Unspecified")
    out["_Category"] = _clean_dim_series(df, ["Category Name", "Category", "categoryName", "category_name", "category"], "Unspecified")
    out["_ProductMix"] = _clean_dim_series(df, ["Product Mix", "productMix", "product_mix"], "Unspecified")
    out["_ItemGroup"] = _clean_dim_series(df, ["Item Group Name", "Item Group", "itemGroupName", "item_group"], "Unspecified")
    out["_Product"] = _clean_dim_series(df, ["Item Name", "Product Name", "Product", "Item", "itemName", "item_name"], "Unspecified")
    out["_Variant"] = _clean_dim_series(df, ["Variant", "Size", "variant"], "Unspecified")
    out["_OrderType"] = _clean_dim_series(df, ["Order Type", "orderType", "order_type"], "Unspecified")
    out["_Session"] = _clean_dim_series(df, ["Session", "session"], "Unspecified")

    out["_GrossAmount"] = _clean_num_series(df, ["Gross Amount", "Gross Sales", "Gross", "grossAmount", "gross_amount"], 0.0)
    out["_Discount"] = _clean_num_series(df, ["Discount", "Discount Amount", "discount"], 0.0)
    out["_NetAmount"] = _clean_num_series(df, ["Net Amount", "Net Sales", "Net", "netAmount", "net_amount"], 0.0)
    out["_Qty"] = _clean_num_series(df, ["Qty", "Quantity", "Units", "qty", "quantity"], 0.0)
    out["_Orders"] = _clean_num_series(df, ["Orders", "Invoices", "Order Count", "orders"], 0.0)
    out["_AlacartOrders"] = _clean_num_series(df, ["Alacart Orders", "Ala Carte Orders", "alacart_orders"], 0.0)
    out["_ClubbedOrders"] = _clean_num_series(df, ["Clubbed Orders", "Combo Orders", "clubbed_orders"], 0.0)

    for raw_col in df.columns:
        if raw_col not in out.columns:
            out[raw_col] = df[raw_col]

    out = _attach_date_fields(out)

    for c in [
        "_Month", "_Brand", "_Ownership", "_Region", "_City", "_Store",
        "_Source", "_CategoryGroup", "_Category", "_ProductMix",
        "_ItemGroup", "_Product", "_Variant", "_OrderType", "_Session",
    ]:
        out[c] = out[c].astype("category")

    return out


# =========================================================
# DIMENSION LABELS & AGGREGATION ENGINES
# =========================================================
SALES_DIM_LABELS = {
    "Month": "_Month",
    "Week": "_Week",
    "Brand": "_Brand",
    "Store Type": "_StoreType",
    "Region": "_Region",
    "City": "_City",
    "Store": "_Store",
    "Source": "_Source",
    "Session": "_Session",
}

PRODUCT_DIM_LABELS = {
    "Month": "_Month",
    "Brand": "_Brand",
    "Ownership": "_Ownership",
    "Region": "_Region",
    "City": "_City",
    "Store": "_Store",
    "Source": "_Source",
    "Category Group": "_CategoryGroup",
    "Category": "_Category",
    "Product Mix": "_ProductMix",
    "Item Group": "_ItemGroup",
    "Product / Item": "_Product",
    "Variant": "_Variant",
    "Order Type": "_OrderType",
    "Session": "_Session",
}


def _map_dims(df: pd.DataFrame, labels: list[str], mapping: dict[str, str]) -> list[str]:
    cols = []
    for lbl in (labels or []):
        internal = mapping.get(lbl, lbl)
        if internal in df.columns and internal not in cols:
            cols.append(internal)
    return cols


def _unmap_cols(res: pd.DataFrame, mapping: dict[str, str]) -> pd.DataFrame:
    rev = {v: k for k, v in mapping.items()}
    rename_map = {c: rev[c] for c in res.columns if c in rev}
    return res.rename(columns=rename_map)


def aggregate_sales(df: pd.DataFrame, group_labels: list[str]) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()

    valid_cols = _map_dims(df, group_labels, SALES_DIM_LABELS)
    work = df.copy()
    for c in valid_cols:
        work[c] = work[c].astype("string").fillna("Unspecified")

    if valid_cols:
        res = work.groupby(valid_cols, as_index=False, observed=True).agg(
            Gross_Sales=("_GrossSales", "sum"),
            Discount_Sum=("_Discount", "sum"),
            Net_Sales=("_NetSales", "sum"),
            Taxes_Sum=("_Taxes", "sum"),
            Orders_Sum=("_Orders", "sum"),
            Quantity_Sum=("_Quantity", "sum"),
        )
    else:
        res = pd.DataFrame([{
            "Gross_Sales": float(work["_GrossSales"].sum()),
            "Discount_Sum": float(work["_Discount"].sum()),
            "Net_Sales": float(work["_NetSales"].sum()),
            "Taxes_Sum": float(work["_Taxes"].sum()),
            "Orders_Sum": float(work["_Orders"].sum()),
            "Quantity_Sum": float(work["_Quantity"].sum()),
        }])

    res = res.reset_index(drop=True)
    n = len(res)
    gross = res["Gross_Sales"].to_numpy(dtype="float64")
    disc = res["Discount_Sum"].to_numpy(dtype="float64")
    net = res["Net_Sales"].to_numpy(dtype="float64")
    taxes = res["Taxes_Sum"].to_numpy(dtype="float64")
    orders = np.rint(res["Orders_Sum"].to_numpy(dtype="float64")).astype("int64")
    qty = np.rint(res["Quantity_Sum"].to_numpy(dtype="float64")).astype("int64")

    aov = np.where(orders > 0, net / np.maximum(orders, 1), 0.0)
    dis_pct = np.where(gross > 0, (disc / np.maximum(gross, 1e-9)) * 100.0, 0.0)

    out = pd.DataFrame(index=range(n))
    for c in valid_cols:
        out[c] = res[c].astype(str).tolist()
    out["Net Sales"] = pd.Series(np.round(net, 2), dtype="float64")
    out["Gross Sales"] = pd.Series(np.round(gross, 2), dtype="float64")
    out["Discount"] = pd.Series(np.round(disc, 2), dtype="float64")
    out["Dis %"] = pd.Series(np.round(dis_pct, 1), dtype="float64")
    out["Orders"] = pd.Series(orders, dtype="int64")
    out["AOV"] = pd.Series(np.round(aov, 2), dtype="float64")
    out["Quantity"] = pd.Series(qty, dtype="int64")
    out["Taxes"] = pd.Series(np.round(taxes, 2), dtype="float64")

    out = _unmap_cols(out, SALES_DIM_LABELS)
    return out.sort_values("Net Sales", ascending=False).reset_index(drop=True)


def aggregate_products(df: pd.DataFrame, group_labels: list[str]) -> pd.DataFrame:
    if df is None or df.empty:
        return pd.DataFrame()

    valid_cols = _map_dims(df, group_labels, PRODUCT_DIM_LABELS)
    work = df.copy()
    for c in valid_cols:
        work[c] = work[c].astype("string").fillna("Unspecified")

    if valid_cols:
        res = work.groupby(valid_cols, as_index=False, observed=True).agg(
            Gross_Amt=("_GrossAmount", "sum"),
            Disc_Amt=("_Discount", "sum"),
            Net_Amt=("_NetAmount", "sum"),
            Qty_Sum=("_Qty", "sum"),
            Orders_Sum=("_Orders", "sum"),
            Ala_Sum=("_AlacartOrders", "sum"),
            Clb_Sum=("_ClubbedOrders", "sum"),
        )
    else:
        res = pd.DataFrame([{
            "Gross_Amt": float(work["_GrossAmount"].sum()),
            "Disc_Amt": float(work["_Discount"].sum()),
            "Net_Amt": float(work["_NetAmount"].sum()),
            "Qty_Sum": float(work["_Qty"].sum()),
            "Orders_Sum": float(work["_Orders"].sum()),
            "Ala_Sum": float(work["_AlacartOrders"].sum()),
            "Clb_Sum": float(work["_ClubbedOrders"].sum()),
        }])

    res = res.reset_index(drop=True)
    n = len(res)
    gross = res["Gross_Amt"].to_numpy(dtype="float64")
    disc = res["Disc_Amt"].to_numpy(dtype="float64")
    net = res["Net_Amt"].to_numpy(dtype="float64")
    qty = np.rint(res["Qty_Sum"].to_numpy(dtype="float64")).astype("int64")
    orders = np.rint(res["Orders_Sum"].to_numpy(dtype="float64")).astype("int64")
    ala = np.rint(res["Ala_Sum"].to_numpy(dtype="float64")).astype("int64")
    clb = np.rint(res["Clb_Sum"].to_numpy(dtype="float64")).astype("int64")

    asp = np.where(qty > 0, net / np.maximum(qty, 1), 0.0)
    dis_pct = np.where(gross > 0, (disc / np.maximum(gross, 1e-9)) * 100.0, 0.0)
    ala_pct = np.where(orders > 0, (ala / np.maximum(orders, 1)) * 100.0, 0.0)
    clb_pct = np.where(orders > 0, (clb / np.maximum(orders, 1)) * 100.0, 0.0)

    out = pd.DataFrame(index=range(n))
    for c in valid_cols:
        out[c] = res[c].astype(str).tolist()
    out["Net Amount"] = pd.Series(np.round(net, 2), dtype="float64")
    out["Gross Amount"] = pd.Series(np.round(gross, 2), dtype="float64")
    out["Discount"] = pd.Series(np.round(disc, 2), dtype="float64")
    out["Dis %"] = pd.Series(np.round(dis_pct, 1), dtype="float64")
    out["Qty"] = pd.Series(qty, dtype="int64")
    out["ASP"] = pd.Series(np.round(asp, 2), dtype="float64")
    out["Orders"] = pd.Series(orders, dtype="int64")
    out["Alacart Orders"] = pd.Series(ala, dtype="int64")
    out["Alacart %"] = pd.Series(np.round(ala_pct, 1), dtype="float64")
    out["Clubbed Orders"] = pd.Series(clb, dtype="int64")
    out["Clubbed %"] = pd.Series(np.round(clb_pct, 1), dtype="float64")

    out = _unmap_cols(out, PRODUCT_DIM_LABELS)
    return out.sort_values("Net Amount", ascending=False).reset_index(drop=True)


# =========================================================
# 1ST-TO-TILL-DATE (MTD) VS LAST MONTH SAME PERIOD RCA
# =========================================================
def _get_previous_ym(ym_str: str) -> str:
    try:
        yr, mo = map(int, str(ym_str).split("-")[:2])
        if mo == 1:
            return f"{yr - 1:04d}-12"
        return f"{yr:04d}-{mo - 1:02d}"
    except Exception:
        return ""


def _slice_mtd(df: pd.DataFrame, month_str: str, cutoff_day: int) -> tuple[pd.DataFrame, bool]:
    m_df = df[df["_Month"].astype(str) == str(month_str)].copy()
    if m_df.empty:
        return m_df, False
    has_days = "_Day" in m_df.columns and (m_df["_Day"] > 0).any()
    if has_days and cutoff_day > 0:
        sliced = m_df[(m_df["_Day"] >= 1) & (m_df["_Day"] <= cutoff_day)]
        if not sliced.empty:
            return sliced, True
    return m_df, False


def run_sales_mtd_rca(df: pd.DataFrame, curr_m: str, prev_m: str, cutoff_day: int, dim_labels: list[str]):
    c_df, c_has_day = _slice_mtd(df, curr_m, cutoff_day)
    p_df, p_has_day = _slice_mtd(df, prev_m, cutoff_day)
    is_mtd = bool(c_has_day and p_has_day)

    c_net = float(c_df["_NetSales"].sum()) if not c_df.empty else 0.0
    p_net = float(p_df["_NetSales"].sum()) if not p_df.empty else 0.0
    net_diff = c_net - p_net
    net_pct = (net_diff / p_net * 100.0) if p_net > 0 else 0.0

    c_ord = float(c_df["_Orders"].sum()) if not c_df.empty else 0.0
    p_ord = float(p_df["_Orders"].sum()) if not p_df.empty else 0.0
    ord_diff = c_ord - p_ord
    ord_pct = (ord_diff / p_ord * 100.0) if p_ord > 0 else 0.0

    c_aov = (c_net / c_ord) if c_ord > 0 else 0.0
    p_aov = (p_net / p_ord) if p_ord > 0 else 0.0
    vol_impact = ord_diff * p_aov
    aov_impact = (c_aov - p_aov) * c_ord

    mapped_cols = _map_dims(df, dim_labels, SALES_DIM_LABELS)
    rev_map = {v: k for k, v in SALES_DIM_LABELS.items()}
    tables = {}
    highlights = []

    for col in mapped_cols:
        disp_name = rev_map.get(col, col)
        cg = (
            c_df.assign(_k=c_df[col].astype(str))
            .groupby("_k", as_index=False, observed=True)
            .agg(Curr_Net=("_NetSales", "sum"), Curr_Orders=("_Orders", "sum"))
            if not c_df.empty
            else pd.DataFrame(columns=["_k", "Curr_Net", "Curr_Orders"])
        )
        pg = (
            p_df.assign(_k=p_df[col].astype(str))
            .groupby("_k", as_index=False, observed=True)
            .agg(Prev_Net=("_NetSales", "sum"), Prev_Orders=("_Orders", "sum"))
            if not p_df.empty
            else pd.DataFrame(columns=["_k", "Prev_Net", "Prev_Orders"])
        )

        m = pd.merge(cg, pg, on="_k", how="outer").fillna(0.0).reset_index(drop=True)
        m = m.rename(columns={"_k": disp_name})
        m["Curr Net (₹)"] = m["Curr_Net"].astype("float64").round(2)
        m["Prev Net (₹)"] = m["Prev_Net"].astype("float64").round(2)
        m["Variance (₹)"] = (m["Curr_Net"] - m["Prev_Net"]).astype("float64").round(2)
        m["Variance %"] = np.where(
            m["Prev_Net"] > 0,
            ((m["Curr_Net"] - m["Prev_Net"]) / np.maximum(m["Prev_Net"], 1e-9)) * 100.0,
            np.where(m["Curr_Net"] > 0, 100.0, 0.0),
        ).round(1)
        m["Order Shift"] = (m["Curr_Orders"] - m["Prev_Orders"]).round(0).astype("int64")
        m["Share of Shift %"] = np.where(
            abs(net_diff) > 0,
            (m["Variance (₹)"] / max(abs(net_diff), 1e-9)) * 100.0,
            0.0,
        ).round(1)

        keep_cols = [disp_name, "Curr Net (₹)", "Prev Net (₹)", "Variance (₹)", "Variance %", "Order Shift", "Share of Shift %"]
        m = m[keep_cols].sort_values("Variance (₹)", ascending=(net_diff < 0)).reset_index(drop=True)
        tables[disp_name] = m

        if not m.empty:
            top = m.iloc[0]
            highlights.append(
                f"**{disp_name}**: `{top[disp_name]}` (`₹{top['Variance (₹)']:+,.0f}`, `{top['Variance %']:+.1f}%`)"
            )

    return {
        "is_mtd": is_mtd,
        "c_net": c_net, "p_net": p_net, "net_diff": net_diff, "net_pct": net_pct,
        "c_ord": int(round(c_ord)), "p_ord": int(round(p_ord)),
        "ord_diff": int(round(ord_diff)), "ord_pct": ord_pct,
        "c_aov": c_aov, "p_aov": p_aov, "vol_impact": vol_impact, "aov_impact": aov_impact,
        "highlights": highlights,
    }, tables


def run_product_mtd_rca(df: pd.DataFrame, curr_m: str, prev_m: str, cutoff_day: int, dim_labels: list[str]):
    c_df, c_has_day = _slice_mtd(df, curr_m, cutoff_day)
    p_df, p_has_day = _slice_mtd(df, prev_m, cutoff_day)
    is_mtd = bool(c_has_day and p_has_day)

    c_net = float(c_df["_NetAmount"].sum()) if not c_df.empty else 0.0
    p_net = float(p_df["_NetAmount"].sum()) if not p_df.empty else 0.0
    net_diff = c_net - p_net
    net_pct = (net_diff / p_net * 100.0) if p_net > 0 else 0.0

    c_qty = float(c_df["_Qty"].sum()) if not c_df.empty else 0.0
    p_qty = float(p_df["_Qty"].sum()) if not p_df.empty else 0.0
    qty_diff = c_qty - p_qty
    qty_pct = (qty_diff / p_qty * 100.0) if p_qty > 0 else 0.0

    c_asp = (c_net / c_qty) if c_qty > 0 else 0.0
    p_asp = (p_net / p_qty) if p_qty > 0 else 0.0
    vol_impact = qty_diff * p_asp
    price_impact = (c_asp - p_asp) * c_qty

    mapped_cols = _map_dims(df, dim_labels, PRODUCT_DIM_LABELS)
    rev_map = {v: k for k, v in PRODUCT_DIM_LABELS.items()}
    tables = {}
    highlights = []

    for col in mapped_cols:
        disp_name = rev_map.get(col, col)
        cg = (
            c_df.assign(_k=c_df[col].astype(str))
            .groupby("_k", as_index=False, observed=True)
            .agg(Curr_Net=("_NetAmount", "sum"), Curr_Qty=("_Qty", "sum"))
            if not c_df.empty
            else pd.DataFrame(columns=["_k", "Curr_Net", "Curr_Qty"])
        )
        pg = (
            p_df.assign(_k=p_df[col].astype(str))
            .groupby("_k", as_index=False, observed=True)
            .agg(Prev_Net=("_NetAmount", "sum"), Prev_Qty=("_Qty", "sum"))
            if not p_df.empty
            else pd.DataFrame(columns=["_k", "Prev_Net", "Prev_Qty"])
        )

        m = pd.merge(cg, pg, on="_k", how="outer").fillna(0.0).reset_index(drop=True)
        m = m.rename(columns={"_k": disp_name})
        m["Curr Net (₹)"] = m["Curr_Net"].astype("float64").round(2)
        m["Prev Net (₹)"] = m["Prev_Net"].astype("float64").round(2)
        m["Variance (₹)"] = (m["Curr_Net"] - m["Prev_Net"]).astype("float64").round(2)
        m["Variance %"] = np.where(
            m["Prev_Net"] > 0,
            ((m["Curr_Net"] - m["Prev_Net"]) / np.maximum(m["Prev_Net"], 1e-9)) * 100.0,
            np.where(m["Curr_Net"] > 0, 100.0, 0.0),
        ).round(1)
        m["Qty Shift"] = (m["Curr_Qty"] - m["Prev_Qty"]).round(0).astype("int64")

        keep_cols = [disp_name, "Curr Net (₹)", "Prev Net (₹)", "Variance (₹)", "Variance %", "Qty Shift"]
        m = m[keep_cols].sort_values("Variance (₹)", ascending=(net_diff < 0)).reset_index(drop=True)
        tables[disp_name] = m

        if not m.empty:
            top = m.iloc[0]
            highlights.append(
                f"**{disp_name}**: `{top[disp_name]}` (`₹{top['Variance (₹)']:+,.0f}`, `{top['Variance %']:+.1f}%`)"
            )

    return {
        "is_mtd": is_mtd,
        "c_net": c_net, "p_net": p_net, "net_diff": net_diff, "net_pct": net_pct,
        "c_qty": int(round(c_qty)), "p_qty": int(round(p_qty)),
        "qty_diff": int(round(qty_diff)), "qty_pct": qty_pct,
        "c_asp": c_asp, "p_asp": p_asp, "vol_impact": vol_impact, "price_impact": price_impact,
        "highlights": highlights,
    }, tables


# =========================================================
# UNRESTRICTED QUESTION & INSIGHT ENGINE (ANY LENGTH)
# =========================================================
def run_open_question(question: str, df: pd.DataFrame, selected_labels: list[str], mode: str, gemini_key: str = ""):
    q_text = (question or "").strip()
    q_lower = q_text.lower()
    dim_map = SALES_DIM_LABELS if mode == "sales" else PRODUCT_DIM_LABELS
    val_col = "Net Sales" if mode == "sales" else "Net Amount"

    if q_text and (gemini_key or "").strip():
        try:
            import google.generativeai as genai
            genai.configure(api_key=gemini_key.strip())
            model = genai.GenerativeModel("gemini-2.5-flash")
            available_dims = [k for k, v in dim_map.items() if v in df.columns]
            prompt = (
                f"You are an F&B retail analytics assistant. Given a pandas DataFrame `df` with dimensions {available_dims}, "
                f"write ONLY valid Python code (no markdown fences) that sets `result_df` (a pandas DataFrame) and `insight_md` "
                f"(a concise markdown summary with key numbers and insights) answering the user's query: {q_text}"
            )
            code = model.generate_content(prompt).text.replace("```python", "").replace("```", "").strip()
            ns = {"df": df.copy(), "pd": pd, "np": np}
            exec(code, {}, ns)
            if "result_df" in ns and isinstance(ns["result_df"], pd.DataFrame):
                return str(ns.get("insight_md", f"Insights for: **{q_text}**")), ns["result_df"].reset_index(drop=True)
        except Exception as e:
            st.warning(f"Gemini AI fallback to local analytics engine ({e})")

    work = df.copy()

    # Apply natural filters mentioned in question
    if "_StoreType" in work.columns:
        if re.search(r"\bcoco\b", q_lower):
            work = work[work["_StoreType"].astype(str).str.upper() == "COCO"]
        elif re.search(r"\bfofo\b", q_lower):
            work = work[work["_StoreType"].astype(str).str.upper() == "FOFO"]

    if "_Ownership" in work.columns:
        if re.search(r"\bcoco\b", q_lower):
            work = work[work["_Ownership"].astype(str).str.upper() == "COCO"]
        elif re.search(r"\bfofo\b", q_lower):
            work = work[work["_Ownership"].astype(str).str.upper() == "FOFO"]

    if "_Source" in work.columns:
        for src in ["Swiggy", "Zomato", "In Store", "Flipkart", "Ownly", "Magicpin", "Website", "HOGR", "Toing"]:
            if src.lower() in q_lower:
                matched = work[work["_Source"].astype(str).str.lower() == src.lower()]
                if not matched.empty:
                    work = matched
                    break

    if "_OrderType" in work.columns:
        if "alacart" in q_lower or "a la carte" in q_lower:
            matched = work[work["_OrderType"].astype(str).str.lower().str.contains("alacart|ala carte", na=False)]
            if not matched.empty:
                work = matched
        elif "clubbed" in q_lower or "combo" in q_lower:
            matched = work[work["_OrderType"].astype(str).str.lower().str.contains("clubbed|combo", na=False)]
            if not matched.empty:
                work = matched

    # Match explicit dimension values if present in column values
    for lbl, col in dim_map.items():
        if col not in work.columns or lbl == "Month":
            continue
        vals = work[col].astype(str).unique().tolist()
        for v in vals:
            v_clean = str(v).strip()
            if len(v_clean) >= 3 and v_clean.lower() != "unspecified" and v_clean.lower() in q_lower:
                sub = work[work[col].astype(str).str.lower() == v_clean.lower()]
                if not sub.empty:
                    work = sub
                    break

    grp_labels = list(selected_labels or [])
    if not grp_labels and q_lower:
        keyword_to_label = [
            ("brand", "Brand"),
            ("region", "Region"),
            ("zone", "Region"),
            ("city", "City"),
            ("town", "City"),
            ("branch", "City"),
            ("store", "Store"),
            ("outlet", "Store"),
            ("source", "Source"),
            ("channel", "Source"),
            ("session", "Session"),
            ("week", "Week"),
            ("month", "Month"),
            ("category group", "Category Group"),
            ("category", "Category"),
            ("product mix", "Product Mix"),
            ("item group", "Item Group"),
            ("product", "Product / Item"),
            ("item", "Product / Item"),
            ("variant", "Variant"),
            ("alacart", "Order Type"),
            ("clubbed", "Order Type"),
            ("order type", "Order Type"),
            ("ownership", "Ownership"),
            ("store type", "Store Type"),
        ]
        for kw, lbl in keyword_to_label:
            if kw in q_lower and lbl in dim_map and dim_map[lbl] in work.columns and lbl not in grp_labels:
                grp_labels.append(lbl)

    if not grp_labels:
        default_order = ["Brand", "Region", "Source", "City", "Store"] if mode == "sales" else ["Category", "Product / Item"]
        grp_labels = [lbl for lbl in default_order if lbl in dim_map and dim_map[lbl] in work.columns][:2]

    res_df = aggregate_sales(work, grp_labels) if mode == "sales" else aggregate_products(work, grp_labels)

    top_m = re.search(r"\btop\s+(\d+)\b", q_lower)
    if top_m and not res_df.empty:
        res_df = res_df.head(max(1, int(top_m.group(1)))).reset_index(drop=True)

    tot_val = float(res_df[val_col].sum()) if (not res_df.empty and val_col in res_df.columns) else 0.0
    if not res_df.empty:
        leader = res_df.iloc[0]
        lbl_txt = " | ".join(str(leader[c]) for c in grp_labels if c in res_df.columns) or "All Rows"
        lead_val = float(leader[val_col])
        share = (lead_val / tot_val * 100.0) if tot_val > 0 else 0.0
        dis_v = float(leader["Dis %"]) if "Dis %" in leader else 0.0
        extra_metric = (
            f"AOV **₹{float(leader['AOV']):,.1f}**"
            if (mode == "sales" and "AOV" in leader)
            else (f"ASP **₹{float(leader['ASP']):,.1f}**" if "ASP" in leader else "")
        )
        q_prefix = f"**Query:** `{q_text}` • " if q_text else ""
        insight_md = (
            f"{q_prefix}**Group By:** `{', '.join(grp_labels) or 'Summary'}` • "
            f"**Total {val_col}:** **₹{tot_val:,.2f}** across **{len(res_df):,}** rows. "
            f"**Top Driver:** **{lbl_txt}** at **₹{lead_val:,.2f}** (**{share:.1f}%** share), "
            f"Discount **{dis_v:.1f}%**{f', {extra_metric}' if extra_metric else ''}."
        )
    else:
        insight_md = f"**Query:** `{q_text}` — No matching records found for the current filters."

    return insight_md, res_df


# =========================================================
# SIDEBAR CONFIGURATION
# =========================================================
with st.sidebar:
    st.title("⚙️ Cube Sync & AI Settings")
    secret_pat = ""
    try:
        secret_pat = str(st.secrets.get("GH_PAT", "") or "")
    except Exception:
        secret_pat = ""
    gh_token = st.text_input("GitHub Token (If repo is private)", value=secret_pat, type="password")
    gemini_key = st.text_input("Optional: Gemini API Key", type="password")

    if st.button("🔄 Refresh Cubes", width="stretch"):
        st.cache_data.clear()
        st.rerun()

    updated_ts = fetch_meta(gh_token)
    if updated_ts:
        st.caption(f"🕒 Cubes Last Built: `{updated_ts}`")


# =========================================================
# HEADER & DUAL-TAB NAVIGATION
# =========================================================
st.title("📊 Frozen Bottle | Executive Sales & Product Analytics Studio")
tab_sales, tab_product = st.tabs(["💰 Sales Analysis", "🍨 Product Analysis"])


# =========================================================
# TAB 1: SALES ANALYSIS (BRAND, REGION, SOURCE, CITY, STORE + 1ST-TO-MTD RCA)
# =========================================================
with tab_sales:
    try:
        sales_df = load_sales_cube(gh_token)
        if sales_df.empty:
            st.warning(
                "Could not load `historical_data/sales_cube.parquet`. "
                "Verify the cube build workflow ran and add `GH_PAT` in App Settings → Secrets if private."
            )
        else:
            s_months = sorted([m for m in sales_df["_Month"].astype(str).unique().tolist() if m != "Unspecified"], reverse=True)
            if not s_months:
                s_months = sales_df["_Month"].astype(str).unique().tolist()

            s_brands = sorted(sales_df["_Brand"].astype(str).unique().tolist())
            s_regions = sorted(sales_df["_Region"].astype(str).unique().tolist())
            s_sources = sorted(sales_df["_Source"].astype(str).unique().tolist())
            s_cities = sorted(sales_df["_City"].astype(str).unique().tolist())
            s_stores = sorted(sales_df["_Store"].astype(str).unique().tolist())

            f1, f2, f3 = st.columns(3)
            sel_s_months = f1.multiselect("Month", s_months, default=s_months[:2] if len(s_months) >= 2 else s_months, key="s_m")
            sel_s_brands = f2.multiselect("Brand", s_brands, default=s_brands, key="s_br")
            sel_s_regions = f3.multiselect("Region", s_regions, default=s_regions, key="s_reg")

            f4, f5, f6 = st.columns(3)
            sel_s_sources = f4.multiselect("Source", s_sources, default=s_sources, key="s_src")
            sel_s_cities = f5.multiselect("City", s_cities, default=[], placeholder="All Cities", key="s_cty")
            sel_s_stores = f6.multiselect("Store", s_stores, default=[], placeholder="All Stores", key="s_str")

            s_filt = sales_df.copy()
            if sel_s_months:
                s_filt = s_filt[s_filt["_Month"].astype(str).isin(sel_s_months)]
            if sel_s_brands:
                s_filt = s_filt[s_filt["_Brand"].astype(str).isin(sel_s_brands)]
            if sel_s_regions:
                s_filt = s_filt[s_filt["_Region"].astype(str).isin(sel_s_regions)]
            if sel_s_sources:
                s_filt = s_filt[s_filt["_Source"].astype(str).isin(sel_s_sources)]
            if sel_s_cities:
                s_filt = s_filt[s_filt["_City"].astype(str).isin(sel_s_cities)]
            if sel_s_stores:
                s_filt = s_filt[s_filt["_Store"].astype(str).isin(sel_s_stores)]

            t_net = float(s_filt["_NetSales"].sum()) if not s_filt.empty else 0.0
            t_gross = float(s_filt["_GrossSales"].sum()) if not s_filt.empty else 0.0
            t_disc = float(s_filt["_Discount"].sum()) if not s_filt.empty else 0.0
            t_ord = int(round(float(s_filt["_Orders"].sum()))) if not s_filt.empty else 0
            t_aov = (t_net / t_ord) if t_ord > 0 else 0.0
            t_dis_pct = (t_disc / t_gross * 100.0) if t_gross > 0 else 0.0

            k1, k2, k3, k4, k5 = st.columns(5)
            k1.metric("Net Sales", f"₹{t_net:,.0f}")
            k2.metric("Gross Sales", f"₹{t_gross:,.0f}")
            k3.metric("Total Orders", f"{t_ord:,}")
            k4.metric("AOV", f"₹{t_aov:,.1f}")
            k5.metric("Discount %", f"{t_dis_pct:.1f}%")

            with st.expander("📋 Master Sales Cube Columns", expanded=False):
                st.write(", ".join([c for c in sales_df.columns if not c.startswith("_")]))

            # Multi-level breakdown tabs: Brand, Region, Source, City, Store
            st.divider()
            st.subheader("🧭 Sales Breakdown by Brand, Region, Source, City & Store")
            lvl_tabs = st.tabs(["🏷️ Brand", "🗺️ Region", "📡 Source", "🏙️ City", "🏪 Store"])
            for tab_ui, lvl_name in zip(lvl_tabs, ["Brand", "Region", "Source", "City", "Store"]):
                with tab_ui:
                    lvl_df = aggregate_sales(s_filt, [lvl_name])
                    st.dataframe(lvl_df, width="stretch", height=260, hide_index=True)

            # Open Question & Custom Column Builder (no minimum length check)
            st.divider()
            st.subheader("💬 Sales Question & Custom Column Report Builder")
            avail_s_dims = [lbl for lbl, col in SALES_DIM_LABELS.items() if col in sales_df.columns]
            sc1, sc2 = st.columns([1.1, 1.9])
            with sc1:
                sel_s_cols = st.multiselect(
                    "Group By Dimensions:",
                    options=avail_s_dims,
                    default=[c for c in ["Brand", "Region", "Source"] if c in avail_s_dims],
                    key="s_cols",
                )
                s_question = st.text_input(
                    "Ask any Sales Question (any length):",
                    value="",
                    placeholder="e.g., Top 10 stores by net sales or Bengaluru source performance",
                    key="s_q",
                )

            with sc2:
                s_insight, s_rep_df = run_open_question(s_question, s_filt, sel_s_cols, "sales", gemini_key)
                st.info(s_insight)
                st.dataframe(s_rep_df, width="stretch", height=320, hide_index=True)
                d1, d2 = st.columns(2)
                d1.download_button(
                    "⬇️ Download Sales Report (CSV)",
                    s_rep_df.to_csv(index=False).encode("utf-8"),
                    "sales_report.csv",
                    "text/csv",
                    width="stretch",
                )
                d2.download_button(
                    "⬇️ Download Sales Report (Excel)",
                    to_excel_bytes(s_rep_df, "Sales_Report"),
                    "sales_report.xlsx",
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    width="stretch",
                )

            # 1st-to-Till-Date (MTD) vs Last Month Same Period RCA
            st.divider()
            st.subheader("🔍 Sales Root-Cause Analysis (1st to Till Date vs. Last Month Same Period)")
            default_curr_m = s_months[0] if s_months else ""
            inferred_prev = _get_previous_ym(default_curr_m)
            prev_idx = s_months.index(inferred_prev) if inferred_prev in s_months else (1 if len(s_months) > 1 else 0)

            now_ist = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
            max_day_in_cube = int(sales_df["_Day"].max()) if "_Day" in sales_df.columns else 0
            default_cutoff = min(now_ist.day, max_day_in_cube) if max_day_in_cube > 0 else now_ist.day

            rc1, rc2, rc3, rc4 = st.columns([1, 1, 1, 2])
            s_curr = rc1.selectbox("Current Month", s_months, index=0, key="s_rca_c") if s_months else ""
            s_prev = rc2.selectbox("Last Month", s_months, index=prev_idx, key="s_rca_p") if s_months else ""
            s_cutoff = rc3.number_input("Till Day (1st to Day)", min_value=1, max_value=31, value=max(1, int(default_cutoff)), step=1, key="s_rca_day")
            s_rca_dims = rc4.multiselect(
                "RCA Breakdown Levels",
                options=[c for c in ["Brand", "Region", "Source", "City", "Store", "Store Type"] if c in avail_s_dims],
                default=[c for c in ["Brand", "Region", "Source", "City", "Store"] if c in avail_s_dims],
                key="s_rca_d",
            )

            if s_curr and s_prev:
                s_sum, s_tbls = run_sales_mtd_rca(sales_df, s_curr, s_prev, int(s_cutoff), s_rca_dims)
                period_tag = f"1st–{int(s_cutoff)}" if s_sum["is_mtd"] else "Full/Available Month (no daily date column in cube)"
                st.caption(f"📅 Comparison Window: **{s_curr} ({period_tag})** vs. **{s_prev} ({period_tag})**")

                m1, m2, m3, m4 = st.columns(4)
                m1.metric(f"{s_curr} Net Sales", f"₹{s_sum['c_net']:,.0f}", f"{s_sum['net_pct']:+.1f}% (₹{s_sum['net_diff']:+,.0f})")
                m2.metric("Order Volume Impact", f"₹{s_sum['vol_impact']:+,.0f}", f"{s_sum['ord_pct']:+.1f}% Orders")
                m3.metric("AOV Impact", f"₹{s_sum['aov_impact']:+,.0f}", f"₹{s_sum['c_aov'] - s_sum['p_aov']:+.1f} AOV")
                m4.metric("Orders Shift", f"{s_sum['c_ord']:,}", f"{s_sum['ord_diff']:+,} vs {s_prev}")

                if s_sum["highlights"]:
                    st.markdown("**Top Root-Cause Drivers:** " + " • ".join(s_sum["highlights"]))

                if s_tbls:
                    st_tabs = st.tabs(list(s_tbls.keys()))
                    for t, (_, t_df) in zip(st_tabs, s_tbls.items()):
                        with t:
                            st.dataframe(t_df, width="stretch", height=280, hide_index=True)
    except Exception as e:
        st.error(f"Sales Analysis error: {e}")


# =========================================================
# TAB 2: PRODUCT ANALYSIS (CATEGORY, PRODUCT/ITEM + 1ST-TO-MTD RCA)
# =========================================================
with tab_product:
    st.info(
        "Product cube contains 1.14M+ rows. Click below to load and run Category, Product/Item, "
        "and 1st-to-Till-Date RCA analysis within Streamlit Community Cloud's memory limit."
    )
    if st.button("🍨 Load / Run Product Analysis", width="stretch", key="btn_run_prod"):
        st.session_state["prod_cube_active"] = True

    if st.session_state.get("prod_cube_active"):
        try:
            prod_df = load_product_cube(gh_token)
            if prod_df.empty:
                st.warning(
                    "Could not load `historical_data/product_cube.parquet`. "
                    "Verify the cube build workflow ran and add `GH_PAT` in App Settings → Secrets if private."
                )
            else:
                p_months = sorted([m for m in prod_df["_Month"].astype(str).unique().tolist() if m != "Unspecified"], reverse=True)
                if not p_months:
                    p_months = prod_df["_Month"].astype(str).unique().tolist()

                p_brands = sorted(prod_df["_Brand"].astype(str).unique().tolist())
                p_regions = sorted(prod_df["_Region"].astype(str).unique().tolist())
                p_sources = sorted(prod_df["_Source"].astype(str).unique().tolist())
                p_cats = sorted(prod_df["_Category"].astype(str).unique().tolist())
                p_prods = sorted(prod_df["_Product"].astype(str).unique().tolist())

                pf1, pf2, pf3 = st.columns(3)
                sel_p_months = pf1.multiselect("Month", p_months, default=p_months[:1], key="p_m")
                sel_p_brands = pf2.multiselect("Brand", p_brands, default=p_brands, key="p_br")
                sel_p_regions = pf3.multiselect("Region", p_regions, default=p_regions, key="p_reg")

                pf4, pf5, pf6 = st.columns(3)
                sel_p_sources = pf4.multiselect("Source", p_sources, default=p_sources, key="p_src")
                sel_p_cats = pf5.multiselect("Category", p_cats, default=[], placeholder="All Categories", key="p_cat")
                sel_p_prods = pf6.multiselect("Product / Item", p_prods, default=[], placeholder="All Products", key="p_prd")

                p_filt = prod_df.copy()
                if sel_p_months:
                    p_filt = p_filt[p_filt["_Month"].astype(str).isin(sel_p_months)]
                if sel_p_brands:
                    p_filt = p_filt[p_filt["_Brand"].astype(str).isin(sel_p_brands)]
                if sel_p_regions:
                    p_filt = p_filt[p_filt["_Region"].astype(str).isin(sel_p_regions)]
                if sel_p_sources:
                    p_filt = p_filt[p_filt["_Source"].astype(str).isin(sel_p_sources)]
                if sel_p_cats:
                    p_filt = p_filt[p_filt["_Category"].astype(str).isin(sel_p_cats)]
                if sel_p_prods:
                    p_filt = p_filt[p_filt["_Product"].astype(str).isin(sel_p_prods)]

                pt_net = float(p_filt["_NetAmount"].sum()) if not p_filt.empty else 0.0
                pt_gross = float(p_filt["_GrossAmount"].sum()) if not p_filt.empty else 0.0
                pt_disc = float(p_filt["_Discount"].sum()) if not p_filt.empty else 0.0
                pt_qty = int(round(float(p_filt["_Qty"].sum()))) if not p_filt.empty else 0
                pt_ord = int(round(float(p_filt["_Orders"].sum()))) if not p_filt.empty else 0
                pt_asp = (pt_net / pt_qty) if pt_qty > 0 else 0.0
                pt_dis_pct = (pt_disc / pt_gross * 100.0) if pt_gross > 0 else 0.0

                pk1, pk2, pk3, pk4, pk5 = st.columns(5)
                pk1.metric("Product Net Amount", f"₹{pt_net:,.0f}")
                pk2.metric("Item Qty Sold", f"{pt_qty:,}")
                pk3.metric("ASP", f"₹{pt_asp:,.1f}")
                pk4.metric("Orders", f"{pt_ord:,}")
                pk5.metric("Discount %", f"{pt_dis_pct:.1f}%")

                st.divider()
                st.subheader("🧭 Category & Product Breakdown")
                cp_tabs = st.tabs(["🗂️ Category Level", "🍨 Product / Item Level"])
                with cp_tabs[0]:
                    st.dataframe(aggregate_products(p_filt, ["Category"]), width="stretch", height=260, hide_index=True)
                with cp_tabs[1]:
                    st.dataframe(aggregate_products(p_filt, ["Category", "Product / Item"]).head(500), width="stretch", height=280, hide_index=True)

                st.divider()
                st.subheader("💬 Product Question & Custom Column Report Builder")
                avail_p_dims = [lbl for lbl, col in PRODUCT_DIM_LABELS.items() if col in prod_df.columns]
                pc1, pc2 = st.columns([1.1, 1.9])
                with pc1:
                    sel_p_cols = st.multiselect(
                        "Group By Dimensions:",
                        options=avail_p_dims,
                        default=[c for c in ["Category", "Product / Item"] if c in avail_p_dims],
                        key="p_cols",
                    )
                    p_question = st.text_input(
                        "Ask any Product Question (any length):",
                        value="",
                        placeholder="e.g., Top 15 products by net amount or category discount %",
                        key="p_q",
                    )

                with pc2:
                    p_insight, p_rep_df = run_open_question(p_question, p_filt, sel_p_cols, "product", gemini_key)
                    st.info(p_insight)
                    st.dataframe(p_rep_df, width="stretch", height=320, hide_index=True)
                    pd1, pd2 = st.columns(2)
                    pd1.download_button(
                        "⬇️ Download Product Report (CSV)",
                        p_rep_df.to_csv(index=False).encode("utf-8"),
                        "product_report.csv",
                        "text/csv",
                        width="stretch",
                    )
                    pd2.download_button(
                        "⬇️ Download Product Report (Excel)",
                        to_excel_bytes(p_rep_df, "Product_Report"),
                        "product_report.xlsx",
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        width="stretch",
                    )

                st.divider()
                st.subheader("🔍 Product Root-Cause Analysis (1st to Till Date vs. Last Month Same Period)")
                if len(p_months) >= 2:
                    default_p_curr = p_months[0]
                    inferred_p_prev = _get_previous_ym(default_p_curr)
                    p_prev_idx = p_months.index(inferred_p_prev) if inferred_p_prev in p_months else 1

                    now_ist = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
                    p_max_day = int(prod_df["_Day"].max()) if "_Day" in prod_df.columns else 0
                    p_default_day = min(now_ist.day, p_max_day) if p_max_day > 0 else now_ist.day

                    prc1, prc2, prc3, prc4 = st.columns([1, 1, 1, 2])
                    p_curr = prc1.selectbox("Current Month", p_months, index=0, key="p_rca_c")
                    p_prev = prc2.selectbox("Last Month", p_months, index=p_prev_idx, key="p_rca_p")
                    p_cutoff = prc3.number_input("Till Day (1st to Day)", min_value=1, max_value=31, value=max(1, int(p_default_day)), step=1, key="p_rca_day")
                    p_rca_dims = prc4.multiselect(
                        "Product RCA Levels",
                        options=[c for c in ["Brand", "Region", "Source", "City", "Store", "Category", "Product / Item", "Order Type"] if c in avail_p_dims],
                        default=[c for c in ["Category", "Product / Item", "Source", "Region"] if c in avail_p_dims],
                        key="p_rca_d",
                    )

                    p_sum, p_tbls = run_product_mtd_rca(prod_df, p_curr, p_prev, int(p_cutoff), p_rca_dims)
                    p_period_tag = f"1st–{int(p_cutoff)}" if p_sum["is_mtd"] else "Full/Available Month (no daily date column in cube)"
                    st.caption(f"📅 Comparison Window: **{p_curr} ({p_period_tag})** vs. **{p_prev} ({p_period_tag})**")

                    pm1, pm2, pm3, pm4 = st.columns(4)
                    pm1.metric(f"{p_curr} Net Amount", f"₹{p_sum['c_net']:,.0f}", f"{p_sum['net_pct']:+.1f}% (₹{p_sum['net_diff']:+,.0f})")
                    pm2.metric("Item Volume Impact", f"₹{p_sum['vol_impact']:+,.0f}", f"{p_sum['qty_pct']:+.1f}% Qty")
                    pm3.metric("ASP / Price Mix Impact", f"₹{p_sum['price_impact']:+,.0f}", f"₹{p_sum['c_asp'] - p_sum['p_asp']:+.1f} ASP")
                    pm4.metric("Qty Shift", f"{p_sum['c_qty']:,}", f"{p_sum['qty_diff']:+,} vs {p_prev}")

                    if p_sum["highlights"]:
                        st.markdown("**Top Product Root-Cause Drivers:** " + " • ".join(p_sum["highlights"]))

                    if p_tbls:
                        pt_tabs = st.tabs(list(p_tbls.keys()))
                        for t, (_, t_df) in zip(pt_tabs, p_tbls.items()):
                            with t:
                                st.dataframe(t_df, width="stretch", height=280, hide_index=True)
                else:
                    st.info("At least 2 months in `product_cube.parquet` are required for month-over-month RCA.")
        except Exception as e:
            st.error(f"Product Analysis error: {e}")
