import os
import json
from datetime import datetime, timedelta, timezone
import pandas as pd

# =========================================================
# CONFIGURATION
# =========================================================
HISTORICAL_DIR = "historical_data"
INVENTORY_DIR = "inventory_activity_data"

HELP_SHEET_CSV_URL = (
    "https://docs.google.com/spreadsheets/d/"
    "1CVUS-BSBfDIoQI4Yk2GB4_Zp1CIJRF-9YRfpvCih-FM/export?format=csv&gid=1217602119"
)

MONTH_NUM_TO_MMM = {
    "01": "Jan", "02": "Feb", "03": "Mar", "04": "Apr",
    "05": "May", "06": "Jun", "07": "Jul", "08": "Aug",
    "09": "Sep", "10": "Oct", "11": "Nov", "12": "Dec"
}

IST = timezone(timedelta(hours=5, minutes=30))

def norm_code(val):
    s = str(val or "").strip().upper()
    if s.endswith(".0"):
        s = s[:-2]
    return s

def norm_date_iso(val):
    s = str(val or "").strip().split(" ")[0].split("T")[0]
    if not s or s.lower() == "nan":
        return ""
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return s
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y/%m/%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return s

def load_helpsheet_meta():
    """Loads branchCode -> {storeName, region, amName} from Help Sheet."""
    meta = {}
    try:
        hs = pd.read_csv(HELP_SHEET_CSV_URL)
        cmap = {str(c).strip().lower(): c for c in hs.columns}
        c_code = cmap.get("branchcode")
        c_store = cmap.get("store name")
        c_reg = cmap.get("region")
        c_am = cmap.get("am name")
        if not c_code:
            return meta
        for _, row in hs.iterrows():
            bc = norm_code(row.get(c_code, ""))
            if not bc:
                continue
            reg = str(row.get(c_reg, "Unassigned") or "Unassigned").strip()
            if reg.upper() == "KL" or reg.lower() == "kerala":
                reg = "Kerela"
            meta[bc] = {
                "storeName": str(row.get(c_store, "") or "").strip(),
                "region": reg,
                "amName": str(row.get(c_am, "Unassigned") or "Unassigned").strip()
            }
        print(f"Loaded {len(meta)} branch mappings from Help Sheet.", flush=True)
    except Exception as exc:
        print(f"Help Sheet load skipped ({exc}); using CSV store/region columns.", flush=True)
    return meta

def find_col(df, candidates):
    cmap = {str(c).strip().lower(): c for c in df.columns}
    for cand in candidates:
        if cand.lower() in cmap:
            return cmap[cand.lower()]
    return None

def build_month_food_cost(month_key, hs_meta):
    parts = month_key.split("_")
    if len(parts) != 2:
        return False
    yyyy, mm = parts[0], parts[1]
    mmm = MONTH_NUM_TO_MMM.get(mm)
    if not mmm:
        return False

    sales_file = f"daily_item_level_history_{mmm}-{yyyy}.csv"
    sales_path = os.path.join(HISTORICAL_DIR, sales_file)
    inv_json_path = os.path.join(INVENTORY_DIR, month_key, f"dashboard_agg_{month_key}.json")

    if not os.path.exists(sales_path):
        print(f"  [Skip {month_key}] Missing {sales_path}", flush=True)
        return False
    if not os.path.exists(inv_json_path):
        print(f"  [Skip {month_key}] Missing {inv_json_path}", flush=True)
        return False

    print(f"Processing {month_key} ({sales_file})...", flush=True)

    # 1. Load Inventory Sales Cost, Variance, Shrinkage by branchCode (storeCode) from dashboard_agg
    with open(inv_json_path, "r", encoding="utf-8") as f:
        inv_data = json.load(f)

    inv_by_code = {}
    for r in (inv_data.get("storeSkuRows") or []):
        if str(r.get("storeCategory", "")).upper() != "COCO":
            continue
        bc = norm_code(r.get("storeCode", ""))
        if not bc:
            continue
        if bc not in inv_by_code:
            inv_by_code[bc] = {"invSales": 0.0, "varCost": 0.0, "shrinkCost": 0.0}
        inv_by_code[bc]["invSales"] += float(r.get("Sale Cost") or 0.0)
        inv_by_code[bc]["varCost"] += float(r.get("Variance Cost") or 0.0)
        inv_by_code[bc]["shrinkCost"] += float(r.get("Shrinkage Cost") or 0.0)

    daily_inv_map = {}
    for d in (inv_data.get("dailyTrend") or []):
        if str(d.get("storeCategory", "")).upper() != "COCO":
            continue
        dt = norm_date_iso(d.get("businessDate", ""))
        if not dt:
            continue
        if dt not in daily_inv_map:
            daily_inv_map[dt] = {"invSales": 0.0, "varCost": 0.0, "shrinkCost": 0.0}
        daily_inv_map[dt]["invSales"] += float(d.get("Sale Cost") or 0.0)
        daily_inv_map[dt]["varCost"] += float(d.get("Variance Cost") or 0.0)
        daily_inv_map[dt]["shrinkCost"] += float(d.get("Shrinkage Cost") or 0.0)

    # 2. Read full historical sales CSV (no 50 MB truncation!)
    df = pd.read_csv(sales_path, low_memory=False)

    c_date = find_col(df, ["Business Date", "businessDate", "date"])
    c_branch = find_col(df, ["branchCode", "branch code", "branch_code", "storeCode"])
    c_store = find_col(df, ["Store Name", "storeName", "branch name"])
    c_own = find_col(df, ["Ownership", "ownership"])
    c_reg = find_col(df, ["Region", "region"])
    c_brand = find_col(df, ["brandName", "brand name", "brand"])
    c_src = find_col(df, ["Source Group", "sourceGroup", "channel"])
    c_status = find_col(df, ["status", "order status"])
    c_net = find_col(df, ["item_netAmount", "item_net_amount", "netAmount"])
    c_chg = find_col(df, ["chargeAmount", "charge_amount", "charges"])
    c_icost = find_col(df, ["item_itemCost", "item_item_cost", "item_itemMaterialCost", "itemCost"])
    c_qty = find_col(df, ["item_quantity", "quantity", "qty"])
    c_cat = find_col(df, ["item_category", "item_categoryName", "categoryName", "category"])
    c_item = find_col(df, ["item_longName", "item_name", "itemName", "name"])

    if not c_branch or not c_status or not c_net:
        print(f"  [Error {month_key}] Missing required columns in {sales_file}", flush=True)
        return False

    # Filter Status == Closed and Ownership == COCO (using CSV Ownership column; fallback to Help Sheet if Ownership missing)
    df["_status"] = df[c_status].astype(str).str.strip().str.lower()
    df = df[df["_status"] == "closed"].copy()

    df["_bc"] = df[c_branch].apply(norm_code)
    if c_own:
        own_up = df[c_own].astype(str).str.strip().str.upper()
        # Include rows where Ownership is COCO OR branchCode is in Help Sheet COCO list
        df = df[(own_up == "COCO") | (df["_bc"].isin(hs_meta.keys()))].copy()
    else:
        df = df[df["_bc"].isin(hs_meta.keys())].copy()

    if df.empty:
        print(f"  [Skip {month_key}] No COCO Closed rows found.", flush=True)
        return False

    # Numeric columns: Net Sales = item_netAmount + chargeAmount
    net_amt = pd.to_numeric(df[c_net], errors="coerce").fillna(0.0)
    chg_amt = pd.to_numeric(df[c_chg], errors="coerce").fillna(0.0) if c_chg else 0.0
    df["_netSales"] = net_amt + chg_amt
    df["_idealCost"] = pd.to_numeric(df[c_icost], errors="coerce").fillna(0.0) if c_icost else 0.0
    df["_qty"] = pd.to_numeric(df[c_qty], errors="coerce").fillna(0.0) if c_qty else 0.0

    df["_date"] = df[c_date].apply(norm_date_iso) if c_date else ""
    df["_brand"] = df[c_brand].fillna("Unknown").astype(str).str.strip() if c_brand else "Unknown"
    df["_src"] = df[c_src].fillna("Other").astype(str).str.strip() if c_src else "Other"
    df["_cat"] = df[c_cat].fillna("Uncategorized").astype(str).str.strip() if c_cat else "Uncategorized"
    df["_item"] = df[c_item].fillna("Unknown Item").astype(str).str.strip() if c_item else "Unknown Item"

    # Enrich canonical Store Name, Region, AM Name from Help Sheet (fallback to CSV Store Name & Region)
    csv_store = df[c_store].fillna("").astype(str).str.strip() if c_store else ""
    csv_reg = df[c_reg].fillna("Unassigned").astype(str).str.strip() if c_reg else "Unassigned"

    def resolve_store(bc, fallback):
        m = hs_meta.get(bc)
        return (m["storeName"] if m and m["storeName"] else fallback) or bc

    def resolve_reg(bc, fallback):
        m = hs_meta.get(bc)
        r = (m["region"] if m and m["region"] else fallback) or "Unassigned"
        return "Kerela" if r.upper() == "KL" or r.lower() == "kerala" else r

    def resolve_am(bc):
        m = hs_meta.get(bc)
        return m["amName"] if m and m["amName"] else "Unassigned"

    df["_store"] = [resolve_store(bc, st) for bc, st in zip(df["_bc"], csv_store)]
    df["_region"] = [resolve_reg(bc, rg) for bc, rg in zip(df["_bc"], csv_reg)]
    df["_am"] = [resolve_am(bc) for bc in df["_bc"]]

    # Aggregate Store-level totals (keyed by _bc so Inventory Sales Cost joins 100% by branchCode)
    st_grp = df.groupby(["_bc", "_store", "_region", "_am"], as_index=False)[["_netSales", "_idealCost", "_qty"]].sum()

    store_rows = []
    bc_to_totals = {}
    region_map = {}
    am_map = {}

    for _, row in st_grp.iterrows():
        bc = row["_bc"]
        st = row["_store"]
        reg = row["_region"]
        am = row["_am"]
        ns = float(row["_netSales"])
        ic = float(row["_idealCost"])
        qty = float(row["_qty"])

        inv_rec = inv_by_code.get(bc, {"invSales": 0.0, "varCost": 0.0, "shrinkCost": 0.0})
        inv_s = inv_rec["invSales"]
        var_c = inv_rec["varCost"]
        shr_c = inv_rec["shrinkCost"]

        bc_to_totals[bc] = {"netSales": ns, "idealCost": ic, "invSales": inv_s}

        store_rows.append({
            "branchCode": bc,
            "store": st,
            "region": reg,
            "amName": am,
            "netSales": round(ns),
            "invSales": round(inv_s),
            "fcPct": round((inv_s / ns) * 100, 2) if ns > 0 else 0.0,
            "shrinkCost": round(shr_c),
            "varCost": round(var_c),
            "qty": round(qty)
        })

        if reg not in region_map:
            region_map[reg] = {"region": reg, "stores": 0, "netSales": 0.0, "invSales": 0.0, "shrinkCost": 0.0, "varCost": 0.0, "qty": 0.0}
        region_map[reg]["stores"] += 1
        region_map[reg]["netSales"] += ns
        region_map[reg]["invSales"] += inv_s
        region_map[reg]["shrinkCost"] += shr_c
        region_map[reg]["varCost"] += var_c
        region_map[reg]["qty"] += qty

        if am not in am_map:
            am_map[am] = {"amName": am, "regions": set(), "stores": 0, "netSales": 0.0, "invSales": 0.0, "shrinkCost": 0.0, "varCost": 0.0, "qty": 0.0}
        am_map[am]["regions"].add(reg)
        am_map[am]["stores"] += 1
        am_map[am]["netSales"] += ns
        am_map[am]["invSales"] += inv_s
        am_map[am]["shrinkCost"] += shr_c
        am_map[am]["varCost"] += var_c
        am_map[am]["qty"] += qty

    def alloc_inv(bc, ns, ic):
        t = bc_to_totals.get(bc)
        if not t or t["invSales"] <= 0:
            return 0.0
        if t["idealCost"] > 0:
            return t["invSales"] * (ic / t["idealCost"])
        if t["netSales"] > 0:
            return t["invSales"] * (ns / t["netSales"])
        return 0.0

    # Brand Level
    sb_grp = df.groupby(["_bc", "_store", "_brand"], as_index=False)[["_netSales", "_idealCost", "_qty"]].sum()
    brand_map = {}
    for _, row in sb_grp.iterrows():
        b = row["_brand"]
        ns, ic, qty = float(row["_netSales"]), float(row["_idealCost"]), float(row["_qty"])
        ai = alloc_inv(row["_bc"], ns, ic)
        if b not in brand_map:
            brand_map[b] = {"brand": b, "stores": set(), "netSales": 0.0, "invSales": 0.0, "qty": 0.0}
        brand_map[b]["stores"].add(row["_store"])
        brand_map[b]["netSales"] += ns
        brand_map[b]["invSales"] += ai
        brand_map[b]["qty"] += qty

    # Source Group Level
    ss_grp = df.groupby(["_bc", "_store", "_src"], as_index=False)[["_netSales", "_idealCost", "_qty"]].sum()
    src_map = {}
    for _, row in ss_grp.iterrows():
        s = row["_src"]
        ns, ic, qty = float(row["_netSales"]), float(row["_idealCost"]), float(row["_qty"])
        ai = alloc_inv(row["_bc"], ns, ic)
        if s not in src_map:
            src_map[s] = {"sourceGroup": s, "stores": set(), "netSales": 0.0, "invSales": 0.0, "qty": 0.0}
        src_map[s]["stores"].add(row["_store"])
        src_map[s]["netSales"] += ns
        src_map[s]["invSales"] += ai
        src_map[s]["qty"] += qty

    # Category -> Item | Region Wise
    sci_grp = df.groupby(["_bc", "_region", "_cat", "_item"], as_index=False)[["_netSales", "_idealCost", "_qty"]].sum()
    item_agg = {}
    for _, row in sci_grp.iterrows():
        ns, ic, qty = float(row["_netSales"]), float(row["_idealCost"]), float(row["_qty"])
        ai = alloc_inv(row["_bc"], ns, ic)
        cat, item, reg = row["_cat"], row["_item"], row["_region"]
        k = (cat, item)
        if k not in item_agg:
            item_agg[k] = {"cat": cat, "item": item, "qty": 0.0, "netSales": 0.0, "invSales": 0.0, "byReg": {}}
        o = item_agg[k]
        o["qty"] += qty
        o["netSales"] += ns
        o["invSales"] += ai
        if reg not in o["byReg"]:
            o["byReg"][reg] = [0.0, 0.0]
        o["byReg"][reg][0] += ns
        o["byReg"][reg][1] += ai

    item_rows = []
    for o in item_agg.values():
        if o["netSales"] <= 0 and o["invSales"] <= 0:
            continue
        by_reg_clean = {rg: [round(v[0]), round(v[1])] for rg, v in o["byReg"].items()}
        item_rows.append({
            "cat": o["cat"],
            "item": o["item"],
            "qty": round(o["qty"]),
            "netSales": round(o["netSales"]),
            "invSales": round(o["invSales"]),
            "fcPct": round((o["invSales"] / o["netSales"]) * 100, 2) if o["netSales"] > 0 else 0.0,
            "byReg": by_reg_clean
        })
    item_rows.sort(key=lambda x: x["netSales"], reverse=True)

    # Day-Level Food Cost
    daily_net = df[df["_date"] != ""].groupby("_date")["_netSales"].sum().to_dict()
    all_dates = sorted(set(daily_net.keys()) | set(daily_inv_map.keys()))
    daily_fc_rows = []
    for dt in all_dates:
        ns = float(daily_net.get(dt, 0.0))
        inv_obj = daily_inv_map.get(dt, {"invSales": 0.0, "varCost": 0.0, "shrinkCost": 0.0})
        inv_s, var_c, shr_c = inv_obj["invSales"], inv_obj["varCost"], inv_obj["shrinkCost"]
        daily_fc_rows.append({
            "date": dt,
            "netSales": round(ns),
            "invSales": round(inv_s),
            "fcPct": round((inv_s / ns) * 100, 2) if ns > 0 else 0.0,
            "varCost": round(var_c),
            "varPct": round((var_c / ns) * 100, 2) if ns > 0 else 0.0,
            "shrinkCost": round(shr_c),
            "shrinkPct": round((shr_c / ns) * 100, 2) if ns > 0 else 0.0
        })

    def finalize_list(items, extra_fn=None):
        out = []
        for x in items:
            ns, inv_s = x["netSales"], x["invSales"]
            rec = {
                **x,
                "netSales": round(ns),
                "invSales": round(inv_s),
                "fcPct": round((inv_s / ns) * 100, 2) if ns > 0 else 0.0,
                "qty": round(x["qty"])
            }
            if extra_fn:
                extra_fn(rec, x)
            out.append(rec)
        return sorted(out, key=lambda r: r["netSales"], reverse=True)

    region_rows = finalize_list(region_map.values(), lambda r, x: r.update({"shrinkCost": round(x["shrinkCost"]), "varCost": round(x["varCost"])}))
    am_rows = finalize_list(am_map.values(), lambda r, x: r.update({"regions": ", ".join(sorted(x["regions"])), "shrinkCost": round(x["shrinkCost"]), "varCost": round(x["varCost"])}))
    brand_rows = finalize_list(brand_map.values(), lambda r, x: r.update({"stores": len(x["stores"])}))
    source_rows = finalize_list(src_map.values(), lambda r, x: r.update({"stores": len(x["stores"])}))
    store_rows.sort(key=lambda x: x["fcPct"], reverse=True)

    mtd_net = sum(x["netSales"] for x in store_rows)
    mtd_inv = sum(x["invSales"] for x in store_rows)
    mtd_var = sum(x["varCost"] for x in store_rows)
    mtd_shr = sum(x["shrinkCost"] for x in store_rows)

    payload = {
        "month": month_key,
        "salesFile": sales_file,
        "generatedAt": datetime.now(IST).isoformat(),
        "matchedItemRows": int(len(df)),
        "uniqueDates": len(daily_net),
        "summary": {
            "stores": len(store_rows),
            "netSales": mtd_net,
            "invSales": mtd_inv,
            "fcPct": round((mtd_inv / mtd_net) * 100, 2) if mtd_net > 0 else 0.0,
            "varCost": mtd_var,
            "varPct": round((mtd_var / mtd_net) * 100, 2) if mtd_net > 0 else 0.0,
            "shrinkCost": mtd_shr,
            "shrinkPct": round((mtd_shr / mtd_net) * 100, 2) if mtd_net > 0 else 0.0
        },
        "dailyFcRows": daily_fc_rows,
        "brandRows": brand_rows,
        "regionRows": region_rows,
        "sourceRows": source_rows,
        "amRows": am_rows,
        "storeRows": store_rows,
        "itemRows": item_rows
    }

    out_path = os.path.join(INVENTORY_DIR, month_key, f"food_cost_{month_key}.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, separators=(",", ":"))

    print(
        f"  [Saved {out_path}] Dates: {len(daily_net)} | Stores: {len(store_rows)} | "
        f"Net Sales: ₹{mtd_net/100000:.2f} L | Inv Sales: ₹{mtd_inv/100000:.2f} L | "
        f"FC%: {payload['summary']['fcPct']}%",
        flush=True
    )
    return True

def main():
    hs_meta = load_helpsheet_meta()
    months = sorted([
        d for d in os.listdir(INVENTORY_DIR)
        if os.path.isdir(os.path.join(INVENTORY_DIR, d))
        and os.path.exists(os.path.join(INVENTORY_DIR, d, f"dashboard_agg_{d}.json"))
    ])
    print(f"Building Food Cost JSONs for months: {months}\n", flush=True)
    for m in months:
        build_month_food_cost(m, hs_meta)

if __name__ == "__main__":
    main()
