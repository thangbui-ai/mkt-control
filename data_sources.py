# -*- coding: utf-8 -*-
"""
Nguồn data cho Inventory Planner bản CLOUD (không DuckDB / stock.json / Claude).

- Số bán tuần  : Supabase RPC public.inv_weekly_sku(p_sku)  (jodoo_sales + fact_ads_daily, tuần CN, đã rải rollup)
- Nhãn sản phẩm: Supabase public.multi_channel_products
- Tồn kho      : Jodoo form (Sellerboard Inventory đổ qua email, refresh hằng ngày)
- NCC/ETA      : Supabase public.inventory_planning (đọc + upsert)

Cấu hình đọc từ st.secrets (khi chạy Streamlit) HOẶC biến môi trường (khi test).
  [supabase] url, service_key     | SUPABASE_URL, SUPABASE_SERVICE_KEY
  [jodoo]    base_url, api_key, app_id, entry_id
             | JODOO_BASE_URL, JODOO_API_KEY, JODOO_APP_ID, JODOO_ENTRY_ID
"""
import os
import datetime
import pandas as pd
import requests


# ─────────────────────────── HTTP session có retry ─────────────────────────
# Supabase project nặng → REST/RPC thỉnh thoảng chậm/timeout (blip pooler).
# Session retry (connect/read/5xx) để ĐỠ crash do blip tạm; outage dài thì tầng app bắt lỗi báo nhẹ.
def _mk_session():
    s = requests.Session()
    try:
        from requests.adapters import HTTPAdapter
        from urllib3.util.retry import Retry
        retry = Retry(total=3, connect=3, read=3, backoff_factor=0.6,
                      status_forcelist=[500, 502, 503, 504],
                      allowed_methods=frozenset(["GET", "POST"]))
        ad = HTTPAdapter(max_retries=retry)
        s.mount("https://", ad); s.mount("http://", ad)
    except Exception:
        pass
    return s


_SESSION = _mk_session()


# ─────────────────────────── config ────────────────────────────────────────
def _cfg(section, key, default=None):
    try:
        import streamlit as st
        if section in st.secrets and key in st.secrets[section]:
            return st.secrets[section][key]
    except Exception:
        pass
    return os.environ.get(f"{section.upper()}_{key.upper()}", default)


def _sb_base():
    url = (_cfg("supabase", "url") or "").rstrip("/")
    key = _cfg("supabase", "service_key") or ""
    return url, key


def _sb_headers():
    _, key = _sb_base()
    return {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}


# ─────────────────────────── số bán tuần (Supabase RPC) ─────────────────────
WEEKLY_COLS = ["units", "ppc_units", "org_units", "sales", "spend"]


def load_weekly(sku):
    """Trả DataFrame cột: wk(datetime), units, ppc_units, org_units, sales, spend. Rỗng nếu không có."""
    url, _ = _sb_base()
    r = _SESSION.post(f"{url}/rest/v1/rpc/inv_weekly_sku",
                      headers=_sb_headers(), json={"p_sku": sku}, timeout=60)
    r.raise_for_status()
    df = pd.DataFrame(r.json() or [])
    if df.empty:
        return pd.DataFrame(columns=["wk"] + WEEKLY_COLS)
    df["wk"] = pd.to_datetime(df["wk"])
    for c in WEEKLY_COLS:
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0)
    return df.sort_values("wk").reset_index(drop=True)


def load_sales_asof():
    """Ngày data số-bán mới nhất (max date jodoo_sales) → datetime.date, hoặc None."""
    url, _ = _sb_base()
    r = _SESSION.post(f"{url}/rest/v1/rpc/inv_sales_asof", headers=_sb_headers(), json={}, timeout=30)
    r.raise_for_status()
    v = r.json()
    if not v:
        return None
    try:
        return datetime.date.fromisoformat(str(v)[:10])
    except Exception:
        return None


def load_product(sku):
    """Nhãn sản phẩm: asin / product_name / product_line / brand / status. {} nếu không có."""
    url, _ = _sb_base()
    r = _SESSION.get(f"{url}/rest/v1/multi_channel_products",
                     headers=_sb_headers(),
                     params={"sku": f"eq.{sku}",
                             "select": "asin,product_name,product_line,brand,summarized_product_status",
                             "limit": 1},
                     timeout=30)
    r.raise_for_status()
    rows = r.json() or []
    if not rows:
        return {}
    d = rows[0]
    return {"asin": d.get("asin"), "product_name": d.get("product_name"),
            "product_line": d.get("product_line"), "brand": d.get("brand"),
            "status": d.get("summarized_product_status")}


# ─────────────────────────── NCC/ETA (Supabase table) ──────────────────────
_PO_SUF = ["", "2", "3"]   # lô 1 = onorder/onorder_eta; lô 2/3 = onorder2.., onorder3..


def load_plan(sku):
    """NCC tối đa 3 lô → [{qty:int, eta:'YYYY-MM-DD'|None}, ...] (chỉ lô có qty>0). {} rỗng nếu không có."""
    url, _ = _sb_base()
    cols = ",".join([f"onorder{s},onorder_eta{s}" for s in _PO_SUF])
    r = _SESSION.get(f"{url}/rest/v1/inventory_planning",
                     headers=_sb_headers(),
                     params={"sku": f"eq.{sku}", "select": cols, "limit": 1}, timeout=30)
    r.raise_for_status()
    rows = r.json() or []
    if not rows:
        return {"batches": []}
    d = rows[0]
    batches = []
    for s in _PO_SUF:
        q = d.get(f"onorder{s}")
        if q:
            batches.append({"qty": int(q), "eta": d.get(f"onorder_eta{s}")})
    return {"batches": batches}


def save_plan(sku, batches):
    """Upsert NCC nhiều lô. batches = list (qty, eta:datetime.date|None), tối đa 3. Lô trống → null."""
    url, _ = _sb_base()
    row = {"sku": sku, "updated_at": datetime.datetime.utcnow().isoformat() + "Z"}
    for i, s in enumerate(_PO_SUF):
        q, e = (batches[i] if i < len(batches) else (0, None))
        row[f"onorder{s}"] = int(q) if q else None
        row[f"onorder_eta{s}"] = e.isoformat() if (q and e) else None
    h = dict(_sb_headers()); h["Prefer"] = "resolution=merge-duplicates"
    r = _SESSION.post(f"{url}/rest/v1/inventory_planning",
                      headers=h, params={"on_conflict": "sku"}, json=[row], timeout=30)
    r.raise_for_status()
    return True


# ─────────────────────────── Market demand (Supabase tables) ───────────────
def load_reports(source="amazon_oe"):
    """List report đã nạp: [{niche, label}]. Rỗng nếu chưa có."""
    url, _ = _sb_base()
    r = _SESSION.get(f"{url}/rest/v1/market_report", headers=_sb_headers(),
                     params={"source": f"eq.{source}", "select": "niche,label",
                             "order": "niche"}, timeout=30)
    r.raise_for_status()
    return r.json() or []


def load_sku_report(sku, source="amazon_oe"):
    """{niche, source} đã gán cho SKU Ở NGUỒN này, hoặc {}. (1 SKU map nhiều nguồn — key (sku,source))."""
    url, _ = _sb_base()
    r = _SESSION.get(f"{url}/rest/v1/sku_report", headers=_sb_headers(),
                     params={"sku": f"eq.{sku}", "source": f"eq.{source}",
                             "select": "niche,source", "limit": 1}, timeout=30)
    r.raise_for_status()
    rows = r.json() or []
    return rows[0] if rows else {}


def save_sku_report(sku, niche, source="amazon_oe"):
    """Upsert mapping SKU → report (theo nguồn). Key (sku, source)."""
    url, _ = _sb_base()
    body = [{"sku": sku, "source": source, "niche": niche,
             "updated_at": datetime.datetime.utcnow().isoformat() + "Z"}]
    h = dict(_sb_headers()); h["Prefer"] = "resolution=merge-duplicates"
    r = _SESSION.post(f"{url}/rest/v1/sku_report", headers=h,
                      params={"on_conflict": "sku,source"}, json=body, timeout=30)
    r.raise_for_status()
    return True


def load_market_months(niche, source="amazon_oe"):
    """Số theo tháng của report (cả cột OE lẫn sales đối thủ — tuỳ nguồn cột nào có)."""
    url, _ = _sb_base()
    r = _SESSION.get(f"{url}/rest/v1/market_demand", headers=_sb_headers(),
                     params={"source": f"eq.{source}", "niche": f"eq.{niche}",
                             "select": "month,search_volume,conv_rate,units_per_prod,"
                                       "avg_price,product_count,sales_units,revenue",
                             "order": "month"}, timeout=30)
    r.raise_for_status()
    return r.json() or []


def parse_purchase_intent_csv(text):
    """Parse CSV export 'Purchase Intent Trends' → (niche, [row dict theo tháng]).
    Dòng 1: 'Purchase Intent','<niche>' · dòng 3: header · từ dòng 4: data tháng."""
    import csv
    import io
    rows = list(csv.reader(io.StringIO(text)))
    if len(rows) < 4 or not rows[0]:
        return None, []
    niche = rows[0][1].strip() if len(rows[0]) > 1 else None
    out = []
    for row in rows[3:]:
        if not row or not row[0].strip():
            continue
        try:
            out.append({
                "month": row[0].strip(),
                "search_volume": int(row[2].replace(",", "")),
                "conv_rate": float(row[3].replace("%", "")) / 100,
                "units_per_prod": float(row[4]),
                "avg_price": float(row[5].replace("$", "").replace(",", "")),
                "product_count": int(row[7].replace(",", "")),
            })
        except (ValueError, IndexError):
            continue
    return niche, out


def upsert_market_report(niche, months, source="amazon_oe"):
    """Upsert 1 report (header + các tháng). months = list dict từ parse_purchase_intent_csv."""
    url, _ = _sb_base()
    h = dict(_sb_headers()); h["Prefer"] = "resolution=merge-duplicates"
    _SESSION.post(f"{url}/rest/v1/market_report", headers=h,
                  params={"on_conflict": "source,niche"},
                  json=[{"source": source, "niche": niche, "label": f"{niche} (Amazon OE)"}],
                  timeout=30).raise_for_status()
    body = [{"source": source, "niche": niche, **m} for m in months]
    _SESSION.post(f"{url}/rest/v1/market_demand", headers=h,
                  params={"on_conflict": "source,niche,month"}, json=body,
                  timeout=60).raise_for_status()
    return len(body)


# ─────────────────────────── Root purchases (Supabase tables) ──────────────
# Kho root dùng CHUNG (lưới paste đầu trang): root_demand(root,year,month,purchases).
# Map root→SKU (+trọng số): sku_roots(sku,root,weight). 1 SKU gộp nhiều root chính.
def load_root_demand():
    """Toàn bộ kho root → list {root, year, month, purchases}. [] nếu chưa có."""
    url, _ = _sb_base()
    r = _SESSION.get(f"{url}/rest/v1/root_demand", headers=_sb_headers(),
                     params={"select": "root,year,month,purchases",
                             "order": "root,year,month"}, timeout=30)
    r.raise_for_status()
    return r.json() or []


def save_root_demand(rows):
    """THAY TOÀN BỘ kho root (lưới = bản đầy đủ). rows = list {root, year, month, purchases}.
    Full-replace: xoá hết rồi insert lại các ô có số (ô trống / dòng xoá tự biến mất).
    ⚠️ Chỉ gọi khi đã đọc kho thành công — rows rỗng vẫn xoá sạch (user chủ ý)."""
    url, _ = _sb_base()
    clean = []
    for d in rows:
        root = (str(d.get("root") or "")).strip()
        try:
            yr = int(d["year"]); mo = int(d["month"])
        except (KeyError, TypeError, ValueError):
            continue
        if not root or not (1 <= mo <= 12):
            continue
        p = d.get("purchases")
        if p in (None, ""):
            continue
        try:
            p = float(p)
        except (TypeError, ValueError):
            continue
        clean.append({"root": root, "year": yr, "month": mo, "purchases": p})
    # xoá hết (year>=0 luôn đúng — filter bắt buộc của PostgREST) rồi insert
    _SESSION.delete(f"{url}/rest/v1/root_demand", headers=_sb_headers(),
                    params={"year": "gte.0"}, timeout=30).raise_for_status()
    if clean:
        h = dict(_sb_headers()); h["Prefer"] = "resolution=merge-duplicates"
        _SESSION.post(f"{url}/rest/v1/root_demand", headers=h,
                      params={"on_conflict": "root,year,month"}, json=clean,
                      timeout=60).raise_for_status()
    return len(clean)


def load_sku_roots(sku):
    """Root (+trọng số) đã gán cho SKU → [{root, weight}]. []"""
    url, _ = _sb_base()
    r = _SESSION.get(f"{url}/rest/v1/sku_roots", headers=_sb_headers(),
                     params={"sku": f"eq.{sku}", "select": "root,weight",
                             "order": "root"}, timeout=30)
    r.raise_for_status()
    return r.json() or []


def save_sku_roots(sku, items):
    """THAY TOÀN BỘ map root của 1 SKU. items = list {root, weight}. Full-replace per sku."""
    url, _ = _sb_base()
    _SESSION.delete(f"{url}/rest/v1/sku_roots", headers=_sb_headers(),
                    params={"sku": f"eq.{sku}"}, timeout=30).raise_for_status()
    body = []
    for it in items:
        root = (str(it.get("root") or "")).strip()
        if not root:
            continue
        try:
            w = float(it.get("weight", 1) or 1)
        except (TypeError, ValueError):
            w = 1.0
        body.append({"sku": sku, "root": root, "weight": w})
    if body:
        h = dict(_sb_headers()); h["Prefer"] = "resolution=merge-duplicates"
        _SESSION.post(f"{url}/rest/v1/sku_roots", headers=h,
                      params={"on_conflict": "sku,root"}, json=body, timeout=30).raise_for_status()
    return len(body)


def combine_root_series(all_rows, weights):
    """Gộp các root theo trọng số → (months:list['YYYY-MM-01'], vals). purchases[tháng] = Σ w×purchases.
    all_rows = load_root_demand(); weights = {root: weight}. Dùng cho seasonal_factors.
    Gộp SỐ TUYỆT ĐỐI trước (giữ tỉ lệ đóng góp đơn của từng root) rồi mới detrend ở seasonal_factors."""
    agg = {}  # (year, month) -> weighted sum
    for d in all_rows:
        rt = d.get("root")
        if rt not in weights:
            continue
        p = d.get("purchases")
        if p in (None, ""):
            continue
        try:
            key = (int(d["year"]), int(d["month"]))
            agg[key] = agg.get(key, 0.0) + float(weights[rt]) * float(p)
        except (TypeError, ValueError):
            continue
    if not agg:
        return [], []
    keys = sorted(agg.keys())
    return [f"{y:04d}-{m:02d}-01" for (y, m) in keys], [agg[k] for k in keys]


# ─────────────────────────── tồn kho (Jodoo) ───────────────────────────────
def _jodoo_date(s):
    """'07.12.2026' → '2026-12-07'; else None."""
    if not s or not isinstance(s, str):
        return None
    s = s.strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.datetime.strptime(s, fmt).date().isoformat()
        except Exception:
            continue
    return None


def _map_stock_row(d):
    """1 dòng Jodoo → lớp app (fba/reserved/transfer/awd/other/onorder/velocity/reorder/as_of).
    ⚠️ reserved = full reserved (gồm hàng khách đã đặt). other ≈ sent_to_awd (Jodoo không tách inbound/prep)."""
    def n(k):
        try:
            return int(float(d.get(k) or 0))
        except Exception:
            return 0
    reorder_qty = d.get("recommended_quantity_for__reordering")
    if reorder_qty in (None, "", 0, "0"):
        reorder_qty = d.get("recommended_shipin_quantity_by_amazon")
    try:
        reorder_qty = int(float(reorder_qty)) if reorder_qty not in (None, "") else 0
    except Exception:
        reorder_qty = 0
    try:
        vel = float(d.get("estimated_sales_velocity") or 0)
    except Exception:
        vel = 0.0
    return {
        "fba": n("fbafbm_stock"),
        "reserved": n("reserved"),      # ⚠️ full reserved
        "transfer": n("sent_to_fba"),
        "awd": n("awd_stock"),
        "other": n("sent_to_awd"),      # ⚠️ xấp xỉ
        "onorder": n("ordered"),
        "velocity_sb": vel,
        "reorder_qty": reorder_qty,
        "reorder_date": _jodoo_date(d.get("recommended_shipin_date_by_amazon")),
        "as_of": (d.get("updateTime") or "")[:10],
    }


def load_stock_all():
    """Kéo CẢ form tồn kho 1 lần (lọc marketplace=Amazon.com, phân trang) → dict {sku: tồn kho}.
    Form ~2.6k dòng, bị xoá-trắng-nạp-lại mỗi chiều nên là snapshot daily cả kho.
    Cache ở tầng app (@st.cache_data) → mỗi SKU sau = tra RAM, không gọi lại Jodoo.
    Lọc Amazon.com: SKU đa-market (US/CA/MX) có nhiều dòng; chỉ lấy dòng US (app US-focused)."""
    base = (_cfg("jodoo", "base_url") or "https://api.jodoo.com/api").rstrip("/")
    key = _cfg("jodoo", "api_key") or ""
    app = _cfg("jodoo", "app_id"); entry = _cfg("jodoo", "entry_id")
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    out = {}
    data_id = None
    LIMIT = 1000
    for _ in range(20):  # chặn vòng lặp vô hạn; 20×1000 thừa cho ~2.6k dòng
        body = {"app_id": app, "entry_id": entry, "limit": LIMIT,
                "filter": {"rel": "and", "cond": [
                    {"field": "marketplace", "type": "text", "method": "eq", "value": ["Amazon.com"]}]}}
        if data_id:
            body["data_id"] = data_id   # phân trang theo cursor _id (Jodoo v5)
        r = _SESSION.post(f"{base}/v5/app/entry/data/list", headers=headers, json=body, timeout=60)
        r.raise_for_status()
        rows = r.json().get("data", []) or []
        if not rows:
            break
        for d in rows:
            sku = d.get("sku")
            if sku and sku not in out:   # 1 dòng/SKU (form đã dedup theo ngày)
                out[sku] = _map_stock_row(d)
        if len(rows) < LIMIT:
            break
        data_id = rows[-1].get("_id")
    return out


def load_stock(sku):
    """Tồn kho 1 SKU — tra trong bulk load_stock_all() (không gọi Jodoo riêng từng SKU). {} nếu không có."""
    return load_stock_all().get(sku, {})
