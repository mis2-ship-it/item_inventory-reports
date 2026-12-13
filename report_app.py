import os
import io
import re
import json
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
# SHARED HELPERS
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


@st.cache_data(ttl=600, show_spinner="Loading Sales Parquet Cube...")
def load_sales_cube(github_token: str = "") -> pd.DataFrame:
    df = read_parquet_source("sales_cube.parquet", github_token)
    if df is None or df.empty:
        return pd.DataFrame()

    df.columns = [str(c).strip() for c in df.columns]
    for col in ["Gross Sales", "Discount", "Net Sales", "Taxes", "Orders", "Quantity"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0).astype("float32")
        else:
            df[col] = np.float32(0.0)

    for dim in [
        "Month", "Week", "Brand Name", "Store Type", "Region",
        "Branch", "Source", "Session", "AOV Bucket", "Discount Bucket",
    ]:
        if dim in df.columns:
            df[dim] = (
                df[dim]
                .fillna("Unspecified")
                .astype(str)
                .str.strip()
                .replace("", "Unspecified")
                .astype("category")
            )
    return df


@st.cache_data(ttl=600, show_spinner="Loading Product Parquet Cube...")
def load_product_cube(github_token: str = "") -> pd.DataFrame:
    df = read_parquet_source("product_cube.parquet", github_token)
    if df is None or df.empty:
        return pd.DataFrame()

    df.columns = [str(c).strip() for c in df.columns]
    for col in ["Gross Amount", "Discount", "Net Amount", "Qty", "Orders", "Alacart Orders", "Clubbed Orders"]:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0.0).astype("float32")
        else:
            df[col] = np.float32(0.0)

    for dim in [
        "Month", "Ownership", "Region", "Store Name", "branchCode",
        "Source", "channel", "brandName", "Category Group", "Category Name",
        "Product Mix", "Item Group Name", "Item Name", "Variant",
        "Session", "Swiggy Code", "Zomato Code", "Discount Code", "Order Type",
    ]:
        if dim in df.columns:
            df[dim] = (
                df[dim]
                .fillna("Unspecified")
                .astype(str)
                .str.strip()
                .replace("", "Unspecified")
                .astype("category")
            )
    return df


# =========================================================
# AGGREGATION & RCA ENGINES
# =========================================================
def aggregate_sales(df: pd.DataFrame, group_cols: list) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame()

    valid_cols = [c for c in (group_cols or []) if c in df.columns]
    agg_spec = {
        "Gross Sales": ("Gross Sales", "sum"),
        "Discount": ("Discount", "sum"),
        "Net Sales": ("Net Sales", "sum"),
        "Taxes": ("Taxes", "sum"),
        "Orders": ("Orders", "sum"),
        "Quantity": ("Quantity", "sum"),
    }

    if valid_cols:
        res = df.groupby(valid_cols, as_index=False, observed=False).agg(**agg_spec)
    else:
        res = pd.DataFrame([{k: float(df[v[0]].sum()) for k, v in agg_spec.items()}])

    res["AOV"] = np.where(res["Orders"] > 0, res["Net Sales"] / res["Orders"], 0.0)
    res["Dis %"] = np.where(res["Gross Sales"] > 0, (res["Discount"] / res["Gross Sales"]) * 100.0, 0.0)

    for c in ["Gross Sales", "Discount", "Net Sales", "Taxes", "AOV"]:
        res[c] = res[c].astype(float).round(2)
    res["Dis %"] = res["Dis %"].astype(float).round(1)
    res["Orders"] = res["Orders"].round(0).astype(int)
    res["Quantity"] = res["Quantity"].round(0).astype(int)

    for c in valid_cols:
        res[c] = res[c].astype(str)

    return res.sort_values("Net Sales", ascending=False)


def aggregate_products(df: pd.DataFrame, group_cols: list) -> pd.DataFrame:
    if df.empty:
        return pd.DataFrame()

    valid_cols = [c for c in (group_cols or []) if c in df.columns]
    agg_spec = {
        "Gross Amount": ("Gross Amount", "sum"),
        "Discount": ("Discount", "sum"),
        "Net Amount": ("Net Amount", "sum"),
        "Qty": ("Qty", "sum"),
        "Orders": ("Orders", "sum"),
        "Alacart Orders": ("Alacart Orders", "sum"),
        "Clubbed Orders": ("Clubbed Orders", "sum"),
    }

    if valid_cols:
        res = df.groupby(valid_cols, as_index=False, observed=False).agg(**agg_spec)
    else:
        res = pd.DataFrame([{k: float(df[v[0]].sum()) for k, v in agg_spec.items()}])

    res["Dis %"] = np.where(res["Gross Amount"] > 0, (res["Discount"] / res["Gross Amount"]) * 100.0, 0.0)
    res["ASP"] = np.where(res["Qty"] > 0, res["Net Amount"] / res["Qty"], 0.0)
    res["Alacart %"] = np.where(res["Orders"] > 0, (res["Alacart Orders"] / res["Orders"]) * 100.0, 0.0)
    res["Clubbed %"] = np.where(res["Orders"] > 0, (res["Clubbed Orders"] / res["Orders"]) * 100.0, 0.0)

    for c in ["Gross Amount", "Discount", "Net Amount", "ASP"]:
        res[c] = res[c].astype(float).round(2)
    for c in ["Dis %", "Alacart %", "Clubbed %"]:
        res[c] = res[c].astype(float).round(1)
    for c in ["Qty", "Orders", "Alacart Orders", "Clubbed Orders"]:
        res[c] = res[c].round(0).astype(int)

    for c in valid_cols:
        res[c] = res[c].astype(str)

    return res.sort_values("Net Amount", ascending=False)


def run_sales_rca(df: pd.DataFrame, curr_m: str, prev_m: str, dims: list):
    c_df = df[df["Month"].astype(str) == str(curr_m)]
    p_df = df[df["Month"].astype(str) == str(prev_m)]

    c_net = float(c_df["Net Sales"].sum())
    p_net = float(p_df["Net Sales"].sum())
    net_diff = c_net - p_net
    net_pct = (net_diff / p_net * 100.0) if p_net > 0 else 0.0

    c_ord = float(c_df["Orders"].sum())
    p_ord = float(p_df["Orders"].sum())
    ord_diff = c_ord - p_ord
    ord_pct = (ord_diff / p_ord * 100.0) if p_ord > 0 else 0.0

    c_aov = (c_net / c_ord) if c_ord > 0 else 0.0
    p_aov = (p_net / p_ord) if p_ord > 0 else 0.0
    vol_impact = ord_diff * p_aov
    aov_impact = (c_aov - p_aov) * c_ord

    tables = {}
    highlights = []
    for dim in (dims or []):
        if dim not in df.columns:
            continue
        cg = c_df.groupby(dim, as_index=False, observed=False).agg(
            Curr_Net=("Net Sales", "sum"),
            Curr_Orders=("Orders", "sum"),
        )
        pg = p_df.groupby(dim, as_index=False, observed=False).agg(
            Prev_Net=("Net Sales", "sum"),
            Prev_Orders=("Orders", "sum"),
        )
        cg[dim] = cg[dim].astype(str)
        pg[dim] = pg[dim].astype(str)
        m = pd.merge(cg, pg, on=dim, how="outer").fillna(0.0)
        m["Variance (₹)"] = (m["Curr_Net"] - m["Prev_Net"]).astype(float).round(2)
        m["Variance %"] = np.where(
            m["Prev_Net"] > 0,
            ((m["Curr_Net"] - m["Prev_Net"]) / m["Prev_Net"]) * 100.0,
            100.0,
        ).astype(float).round(1)
        m["Share of Shift %"] = np.where(
            abs(net_diff) > 0,
            (m["Variance (₹)"] / abs(net_diff)) * 100.0,
            0.0,
        ).astype(float).round(1)
        m = m.sort_values("Variance (₹)", ascending=(net_diff < 0))
        tables[dim] = m
        if not m.empty:
            top = m.iloc[0]
            highlights.append(
                f"**{dim}**: `{top[dim]}` (`₹{top['Variance (₹)']:+,.0f}`, `{top['Variance %']:+.1f}%`)"
            )

    return {
        "c_net": c_net, "p_net": p_net, "net_diff": net_diff, "net_pct": net_pct,
        "c_ord": int(round(c_ord)), "p_ord": int(round(p_ord)),
        "ord_diff": int(round(ord_diff)), "ord_pct": ord_pct,
        "c_aov": c_aov, "p_aov": p_aov, "vol_impact": vol_impact, "aov_impact": aov_impact,
        "highlights": highlights,
    }, tables


def run_product_rca(df: pd.DataFrame, curr_m: str, prev_m: str, dims: list):
    c_df = df[df["Month"].astype(str) == str(curr_m)]
    p_df = df[df["Month"].astype(str) == str(prev_m)]

    c_net = float(c_df["Net Amount"].sum())
    p_net = float(p_df["Net Amount"].sum())
    net_diff = c_net - p_net
    net_pct = (net_diff / p_net * 100.0) if p_net > 0 else 0.0

    c_qty = float(c_df["Qty"].sum())
    p_qty = float(p_df["Qty"].sum())
    qty_diff = c_qty - p_qty
    qty_pct = (qty_diff / p_qty * 100.0) if p_qty > 0 else 0.0

    c_asp = (c_net / c_qty) if c_qty > 0 else 0.0
    p_asp = (p_net / p_qty) if p_qty > 0 else 0.0
    vol_impact = qty_diff * p_asp
    price_impact = (c_asp - p_asp) * c_qty

    tables = {}
    highlights = []
    for dim in (dims or []):
        if dim not in df.columns:
            continue
        cg = c_df.groupby(dim, as_index=False, observed=False).agg(
            Curr_Net=("Net Amount", "sum"),
            Curr_Qty=("Qty", "sum"),
        )
        pg = p_df.groupby(dim, as_index=False, observed=False).agg(
            Prev_Net=("Net Amount", "sum"),
            Prev_Qty=("Qty", "sum"),
        )
        cg[dim] = cg[dim].astype(str)
        pg[dim] = pg[dim].astype(str)
        m = pd.merge(cg, pg, on=dim, how="outer").fillna(0.0)
        m["Variance (₹)"] = (m["Curr_Net"] - m["Prev_Net"]).astype(float).round(2)
        m["Variance %"] = np.where(
            m["Prev_Net"] > 0,
            ((m["Curr_Net"] - m["Prev_Net"]) / m["Prev_Net"]) * 100.0,
            100.0,
        ).astype(float).round(1)
        m["Qty Shift"] = (m["Curr_Qty"] - m["Prev_Qty"]).round(0).astype(int)
        m = m.sort_values("Variance (₹)", ascending=(net_diff < 0))
        tables[dim] = m
        if not m.empty:
            top = m.iloc[0]
            highlights.append(
                f"**{dim}**: `{top[dim]}` (`₹{top['Variance (₹)']:+,.0f}`, `{top['Variance %']:+.1f}%`)"
            )

    return {
        "c_net": c_net, "p_net": p_net, "net_diff": net_diff, "net_pct": net_pct,
        "c_qty": int(round(c_qty)), "p_qty": int(round(p_qty)),
        "qty_diff": int(round(qty_diff)), "qty_pct": qty_pct,
        "c_asp": c_asp, "p_asp": p_asp, "vol_impact": vol_impact, "price_impact": price_impact,
        "highlights": highlights,
    }, tables


# =========================================================
# NATURAL-LANGUAGE Q&A ENGINE
# =========================================================
def run_nl_query(question: str, df: pd.DataFrame, selected_cols: list, mode: str, gemini_key: str = ""):
    q_lower = (question or "").lower().strip()

    if (gemini_key or "").strip():
        try:
            import google.generativeai as genai
            genai.configure(api_key=gemini_key.strip())
            model = genai.GenerativeModel("gemini-2.5-flash")
            cols_str = ", ".join(selected_cols or df.columns.tolist())
            prompt = (
                f"You are a senior F&B retail data analyst. Given a pre-aggregated pandas DataFrame `df` with columns [{cols_str}], "
                f"write ONLY valid Python code (no markdown fences) that assigns `result_df` (a DataFrame) and `rca_text` "
                f"(a concise 2-sentence root-cause insight string) answering: {question}"
            )
            code = model.generate_content(prompt).text.replace("```python", "").replace("```", "").strip()
            ns = {"df": df.copy(), "pd": pd, "np": np}
            exec(code, {}, ns)
            if "result_df" in ns and isinstance(ns["result_df"], pd.DataFrame):
                return str(ns.get("rca_text", "AI Analysis complete.")), ns["result_df"]
        except Exception as e:
            st.warning(f"Gemini AI fallback to built-in engine ({e})")

    work = df.copy()
    type_col = "Store Type" if "Store Type" in work.columns else ("Ownership" if "Ownership" in work.columns else None)
    if type_col:
        if "coco" in q_lower:
            work = work[work[type_col].astype(str).str.upper() == "COCO"]
        elif "fofo" in q_lower:
            work = work[work[type_col].astype(str).str.upper() == "FOFO"]

    if "Source" in work.columns:
        for src in ["Swiggy", "Zomato", "In Store", "Ownly", "Magicpin", "Website", "HOGR", "Toing"]:
            if src.lower() in q_lower:
                work = work[work["Source"].astype(str).str.lower() == src.lower()]

    if "Order Type" in work.columns:
        if "alacart" in q_lower or "a la carte" in q_lower:
            work = work[work["Order Type"].astype(str) == "Alacart"]
        elif "clubbed" in q_lower:
            work = work[work["Order Type"].astype(str) == "Clubbed"]

    grp = [c for c in (selected_cols or []) if c in work.columns]
    if not grp:
        kw_map = {
            "month": "Month",
            "week": "Week",
            "source": "Source",
            "brand": "Brand Name" if "Brand Name" in work.columns else "brandName",
            "region": "Region",
            "store type": "Store Type",
            "ownership": "Ownership",
            "branch": "Branch",
            "store": "Store Name",
            "session": "Session",
            "category group": "Category Group",
            "category": "Category Name",
            "product mix": "Product Mix",
            "item group": "Item Group Name",
            "product": "Item Name",
            "item": "Item Name",
            "variant": "Variant",
            "swiggy code": "Swiggy Code",
            "zomato code": "Zomato Code",
            "discount code": "Discount Code",
            "alacart": "Order Type",
            "clubbed": "Order Type",
            "aov bucket": "AOV Bucket",
            "discount bucket": "Discount Bucket",
        }
        for kw, col in kw_map.items():
            if kw in q_lower and col in work.columns and col not in grp:
                grp.append(col)

    if not grp:
        grp = ["Month", "Source"] if ("Month" in work.columns and "Source" in work.columns) else [work.columns[0]]

    res_df = aggregate_sales(work, grp) if mode == "sales" else aggregate_products(work, grp)
    val_col = "Net Sales" if mode == "sales" else "Net Amount"

    top_m = re.search(r"\btop\s+(\d+)\b", q_lower)
    if top_m:
        res_df = res_df.head(int(top_m.group(1)))

    tot_val = float(res_df[val_col].sum()) if not res_df.empty else 0.0
    leader = res_df.iloc[0] if not res_df.empty else None
    if leader is not None:
        lbl = " | ".join(str(leader[c]) for c in grp)
        share = (float(leader[val_col]) / tot_val * 100.0) if tot_val > 0 else 0.0
        rca = (
            f"**Breakdown by `{', '.join(grp)}`**: Total {val_col} = **₹{tot_val:,.2f}**. "
            f"Top contributor is **{lbl}** at **₹{float(leader[val_col]):,.2f} ({share:.1f}% share)** "
            f"with **Discount {float(leader['Dis %']):.1f}%**."
        )
    else:
        rca = "No matching rows found for the selected filters/question."
    return rca, res_df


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
# HEADER & TOP NAVIGATION TABS
# =========================================================
st.title("📊 Frozen Bottle | Executive Sales & Product Analytics Studio")
tab_sales, tab_product = st.tabs(["💰 Sales Analysis", "🍨 Product Analysis"])


# =========================================================
# TAB 1: SALES ANALYSIS (sales_cube.parquet)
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
            f1, f2, f3, f4 = st.columns(4)
            s_months = sorted(sales_df["Month"].astype(str).unique().tolist(), reverse=True) if "Month" in sales_df.columns else []
            sel_s_months = f1.multiselect("Month", s_months, default=s_months, key="s_m")

            s_types = sorted(sales_df["Store Type"].astype(str).unique().tolist()) if "Store Type" in sales_df.columns else []
            sel_s_types = f2.multiselect("Store Type", s_types, default=s_types, key="s_st")

            s_regions = sorted(sales_df["Region"].astype(str).unique().tolist()) if "Region" in sales_df.columns else []
            sel_s_regions = f3.multiselect("Region", s_regions, default=s_regions, key="s_reg")

            s_sources = sorted(sales_df["Source"].astype(str).unique().tolist()) if "Source" in sales_df.columns else []
            sel_s_sources = f4.multiselect("Source", s_sources, default=s_sources, key="s_src")

            s_filt = sales_df.copy()
            if s_months and sel_s_months:
                s_filt = s_filt[s_filt["Month"].astype(str).isin(sel_s_months)]
            if s_types and sel_s_types:
                s_filt = s_filt[s_filt["Store Type"].astype(str).isin(sel_s_types)]
            if s_regions and sel_s_regions:
                s_filt = s_filt[s_filt["Region"].astype(str).isin(sel_s_regions)]
            if s_sources and sel_s_sources:
                s_filt = s_filt[s_filt["Source"].astype(str).isin(sel_s_sources)]

            t_net = float(s_filt["Net Sales"].sum())
            t_gross = float(s_filt["Gross Sales"].sum())
            t_ord = int(round(float(s_filt["Orders"].sum())))
            t_aov = (t_net / t_ord) if t_ord > 0 else 0.0
            t_dis = (float(s_filt["Discount"].sum()) / t_gross * 100.0) if t_gross > 0 else 0.0

            k1, k2, k3, k4, k5 = st.columns(5)
            k1.metric("Net Sales", f"₹{t_net:,.0f}")
            k2.metric("Gross Sales", f"₹{t_gross:,.0f}")
            k3.metric("Total Orders", f"{t_ord:,}")
            k4.metric("AOV", f"₹{t_aov:,.1f}")
            k5.metric("Discount %", f"{t_dis:.1f}%")

            with st.expander("📋 Available Sales Cube Columns", expanded=False):
                st.write(", ".join(sales_df.columns.tolist()))

            st.divider()
            st.subheader("💬 Sales Question & Column Report Builder")
            sales_dims = [
                c for c in [
                    "Month", "Week", "Brand Name", "Store Type", "Region",
                    "Branch", "Source", "Session", "AOV Bucket", "Discount Bucket",
                ]
                if c in sales_df.columns
            ]

            sc1, sc2 = st.columns([1.1, 1.9])
            with sc1:
                sel_s_cols = st.multiselect(
                    "Select Sales Columns to Group By:",
                    sales_dims,
                    default=[c for c in ["Month", "Source"] if c in sales_dims],
                    key="s_cols",
                )
                s_question = st.text_input(
                    "Ask a Sales Question:",
                    placeholder="e.g., COCO Net Sales by Source and Region",
                    key="s_q",
                )

            with sc2:
                if s_question.strip():
                    s_rca_txt, s_rep_df = run_nl_query(s_question, s_filt, sel_s_cols, "sales", gemini_key)
                    st.info(s_rca_txt)
                else:
                    s_rep_df = aggregate_sales(s_filt, sel_s_cols)
                    st.success(f"Sales Report grouped by **{', '.join(sel_s_cols) or 'Total'}** ({len(s_rep_df):,} rows)")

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

            st.divider()
            st.subheader("🔍 Sales Root-Cause Analysis (MoM Variance & Driver Decomposition)")
            if len(s_months) >= 2:
                rc1, rc2, rc3 = st.columns([1, 1, 2])
                s_curr = rc1.selectbox("Target Month", s_months, index=0, key="s_rca_c")
                s_prev = rc2.selectbox("Baseline Month", s_months, index=1, key="s_rca_p")
                s_rca_dims = rc3.multiselect(
                    "RCA Dimensions",
                    sales_dims,
                    default=[c for c in ["Store Type", "Region", "Source", "Branch"] if c in sales_dims],
                    key="s_rca_d",
                )

                s_sum, s_tbls = run_sales_rca(sales_df, s_curr, s_prev, s_rca_dims)
                m1, m2, m3, m4 = st.columns(4)
                m1.metric(f"{s_curr} Net Sales", f"₹{s_sum['c_net']:,.0f}", f"{s_sum['net_pct']:+.1f}% (₹{s_sum['net_diff']:+,.0f})")
                m2.metric("Order Volume Impact", f"₹{s_sum['vol_impact']:+,.0f}", f"{s_sum['ord_pct']:+.1f}% Orders")
                m3.metric("AOV Impact", f"₹{s_sum['aov_impact']:+,.0f}", f"₹{s_sum['c_aov'] - s_sum['p_aov']:+.1f} AOV")
                m4.metric(f"{s_curr} Orders", f"{s_sum['c_ord']:,}", f"{s_sum['ord_diff']:+,} vs {s_prev}")

                if s_sum["highlights"]:
                    st.markdown("**Top Root-Cause Drivers:** " + " • ".join(s_sum["highlights"]))

                if s_tbls:
                    st_tabs = st.tabs(list(s_tbls.keys()))
                    for t, (dim_n, t_df) in zip(st_tabs, s_tbls.items()):
                        with t:
                            st.dataframe(t_df, width="stretch", height=280, hide_index=True)
    except Exception as e:
        st.error(f"Sales Analysis error: {e}")


# =========================================================
# TAB 2: PRODUCT ANALYSIS (product_cube.parquet)
# =========================================================
with tab_product:
    st.info(
        "Product cube contains 1.14M+ rows. Click below to load and run Product Analysis "
        "within Streamlit Community Cloud's memory limit."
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
                pf1, pf2, pf3, pf4, pf5 = st.columns(5)
                p_months = sorted(prod_df["Month"].astype(str).unique().tolist(), reverse=True) if "Month" in prod_df.columns else []
                sel_p_months = pf1.multiselect("Month", p_months, default=p_months[:1], key="p_m")

                p_own = sorted(prod_df["Ownership"].astype(str).unique().tolist()) if "Ownership" in prod_df.columns else []
                sel_p_own = pf2.multiselect("Ownership", p_own, default=p_own, key="p_own")

                p_src = sorted(prod_df["Source"].astype(str).unique().tolist()) if "Source" in prod_df.columns else []
                sel_p_src = pf3.multiselect("Source", p_src, default=p_src, key="p_src")

                p_cat = sorted(prod_df["Category Name"].astype(str).unique().tolist()) if "Category Name" in prod_df.columns else []
                sel_p_cat = pf4.multiselect("Category Name", p_cat, default=[], placeholder="All Categories", key="p_cat")

                p_otype = sorted(prod_df["Order Type"].astype(str).unique().tolist()) if "Order Type" in prod_df.columns else []
                sel_p_otype = pf5.multiselect("Order Type", p_otype, default=p_otype, key="p_ot")

                p_filt = prod_df.copy()
                if p_months and sel_p_months:
                    p_filt = p_filt[p_filt["Month"].astype(str).isin(sel_p_months)]
                if p_own and sel_p_own:
                    p_filt = p_filt[p_filt["Ownership"].astype(str).isin(sel_p_own)]
                if p_src and sel_p_src:
                    p_filt = p_filt[p_filt["Source"].astype(str).isin(sel_p_src)]
                if sel_p_cat:
                    p_filt = p_filt[p_filt["Category Name"].astype(str).isin(sel_p_cat)]
                if p_otype and sel_p_otype:
                    p_filt = p_filt[p_filt["Order Type"].astype(str).isin(sel_p_otype)]

                pt_net = float(p_filt["Net Amount"].sum())
                pt_qty = int(round(float(p_filt["Qty"].sum())))
                pt_ord = int(round(float(p_filt["Orders"].sum())))
                pt_ala = int(round(float(p_filt["Alacart Orders"].sum())))
                pt_clb = int(round(float(p_filt["Clubbed Orders"].sum())))
                pt_gross = float(p_filt["Gross Amount"].sum())
                pt_dis = (float(p_filt["Discount"].sum()) / pt_gross * 100.0) if pt_gross > 0 else 0.0

                pk1, pk2, pk3, pk4, pk5, pk6 = st.columns(6)
                pk1.metric("Product Net Amount", f"₹{pt_net:,.0f}")
                pk2.metric("Item Qty Sold", f"{pt_qty:,}")
                pk3.metric("Invoices", f"{pt_ord:,}")
                pk4.metric("Alacart Orders", f"{pt_ala:,}", f"{(pt_ala / pt_ord * 100.0) if pt_ord else 0:.1f}%")
                pk5.metric("Clubbed Orders", f"{pt_clb:,}", f"{(pt_clb / pt_ord * 100.0) if pt_ord else 0:.1f}%")
                pk6.metric("Discount %", f"{pt_dis:.1f}%")

                with st.expander("📋 Available Product Cube Columns", expanded=False):
                    st.write(", ".join(prod_df.columns.tolist()))

                st.divider()
                st.subheader("💬 Product Question & Custom Column Report Builder")

                all_product_dims = [
                    c for c in [
                        "Month", "Ownership", "Region", "Store Name", "branchCode",
                        "Source", "channel", "brandName", "Category Group", "Category Name",
                        "Product Mix", "Item Group Name", "Item Name", "Variant",
                        "Order Type", "Session", "Swiggy Code", "Zomato Code", "Discount Code",
                    ]
                    if c in prod_df.columns
                ]

                pc1, pc2 = st.columns([1.1, 1.9])
                with pc1:
                    sel_p_cols = st.multiselect(
                        "Select Product Columns to Group By:",
                        options=all_product_dims,
                        default=[c for c in ["Category Name", "Item Name"] if c in all_product_dims],
                        key="p_cols",
                    )
                    p_question = st.text_input(
                        "Ask a Product Question:",
                        placeholder="e.g., Top 15 Item Name by Net Amount or Compare Alacart vs Clubbed by Category Name",
                        key="p_q",
                    )

                with pc2:
                    if p_question.strip():
                        p_rca_txt, p_rep_df = run_nl_query(p_question, p_filt, sel_p_cols, "product", gemini_key)
                        st.info(p_rca_txt)
                    else:
                        p_rep_df = aggregate_products(p_filt, sel_p_cols)
                        st.success(f"Product Report grouped by **{', '.join(sel_p_cols) or 'Total'}** ({len(p_rep_df):,} rows)")

                    st.dataframe(p_rep_df, width="stretch", height=340, hide_index=True)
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
                st.subheader("🔍 Product Root-Cause Analysis (MoM Category, Item, Promo Code & Mix Drivers)")
                if len(p_months) >= 2:
                    prc1, prc2, prc3 = st.columns([1, 1, 2])
                    p_curr = prc1.selectbox("Target Month", p_months, index=0, key="p_rca_c")
                    p_prev = prc2.selectbox("Baseline Month", p_months, index=1, key="p_rca_p")
                    p_rca_dims = prc3.multiselect(
                        "Product RCA Dimensions",
                        options=all_product_dims,
                        default=[c for c in ["Category Name", "Item Name", "Product Mix", "Swiggy Code", "Zomato Code", "Order Type"] if c in all_product_dims],
                        key="p_rca_d",
                    )

                    p_sum, p_tbls = run_product_rca(prod_df, p_curr, p_prev, p_rca_dims)
                    pm1, pm2, pm3, pm4 = st.columns(4)
                    pm1.metric(f"{p_curr} Net Amount", f"₹{p_sum['c_net']:,.0f}", f"{p_sum['net_pct']:+.1f}% (₹{p_sum['net_diff']:+,.0f})")
                    pm2.metric("Item Volume Impact", f"₹{p_sum['vol_impact']:+,.0f}", f"{p_sum['qty_pct']:+.1f}% Qty")
                    pm3.metric("ASP / Price Mix Impact", f"₹{p_sum['price_impact']:+,.0f}", f"₹{p_sum['c_asp'] - p_sum['p_asp']:+.1f} ASP")
                    pm4.metric(f"{p_curr} Qty Sold", f"{p_sum['c_qty']:,}", f"{p_sum['qty_diff']:+,} vs {p_prev}")

                    if p_sum["highlights"]:
                        st.markdown("**Top Product Root-Cause Drivers:** " + " • ".join(p_sum["highlights"]))

                    if p_tbls:
                        pt_tabs = st.tabs(list(p_tbls.keys()))
                        for t, (dim_n, t_df) in zip(pt_tabs, p_tbls.items()):
                            with t:
                                st.dataframe(t_df, width="stretch", height=280, hide_index=True)
                else:
                    st.info("Load at least 2 months in `product_cube.parquet` to view Product MoM RCA.")
        except Exception as e:
            st.error(f"Product Analysis error: {e}")
