# -*- coding: utf-8 -*-
"""
Nguồn data cho Inventory Planner bản CLOUD (không DuckDB / stock.json / Claude).

- Số bán tuần  : Supabase RPC public.inv_weekly_sku(p_sku)  (jodoo_sales + fact_ads_daily, tuần CN, đã rải rollup)
- Nhãn sản phẩm: Supabase public.multi_channel_products
- Tồn kho      : Supabase RPC public.inv_stock_all()  (ads.sellerboard_stock, tool SYNC Stock refresh ~09h VN)
- NCC/ETA      : Supabase public.inventory_planning (đọc + upsert)

Cấu hình đọc từ st.secrets (khi chạy Streamlit) HOẶC biến môi trường (khi test).
  [supabase] url, service_key     | SUPABASE_URL, SUPABASE_SERVICE_KEY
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
                             "select": "asin,product_name,product_line,product_style_mkt,brand,summarized_product_status",
                             "limit": 1},
                     timeout=30)
    r.raise_for_status()
    rows = r.json() or []
    if not rows:
        return {}
    d = rows[0]
    return {"asin": d.get("asin"), "product_name": d.get("product_name"),
            "product_line": d.get("product_line"), "style": d.get("product_style_mkt"),
            "brand": d.get("brand"), "status": d.get("summarized_product_status")}


# ─────────────────────────── Lead time theo product style ──────────────────
def load_style_lead_time(style):
    """Lead time (ngày) đã lưu cho 1 product_style_mkt → int, hoặc None nếu chưa có."""
    if not style:
        return None
    url, _ = _sb_base()
    r = _SESSION.get(f"{url}/rest/v1/style_lead_time", headers=_sb_headers(),
                     params={"style": f"eq.{style}", "select": "lead_time", "limit": 1}, timeout=30)
    r.raise_for_status()
    rows = r.json() or []
    return int(rows[0]["lead_time"]) if rows else None


def save_style_lead_time(style, lead_time):
    """Upsert lead time cho 1 style (dùng chung mọi SKU cùng style)."""
    if not style:
        return False
    url, _ = _sb_base()
    body = [{"style": style, "lead_time": int(lead_time),
             "updated_at": datetime.datetime.utcnow().isoformat() + "Z"}]
    h = dict(_sb_headers()); h["Prefer"] = "resolution=merge-duplicates"
    r = _SESSION.post(f"{url}/rest/v1/style_lead_time", headers=h,
                      params={"on_conflict": "style"}, json=body, timeout=30)
    r.raise_for_status()
    return True


# ─────────────────────────── NCC/ETA (Supabase table) ──────────────────────
_PO_SUF = ["", "2", "3"]   # lô 1 = onorder/onorder_eta; lô 2/3 = onorder2.., onorder3..


_IT_SUF = ["1", "2", "3"]   # In-transfer: intransfer1/intransfer_eta1, ...2, ...3


def load_plan(sku):
    """NCC (onorder*) + In-transfer (intransfer*), mỗi loại tối đa 3 lô.
    NCC lô có thêm cờ `planned` (dự kiến chưa đặt). → {"ncc":[{qty,eta,planned}], "intransfer":[{qty,eta}]}."""
    url, _ = _sb_base()
    cols = ",".join([f"onorder{s},onorder_eta{s}" for s in _PO_SUF]
                    + [f"onorder_planned{i+1}" for i in range(3)]
                    + [f"intransfer{s},intransfer_eta{s}" for s in _IT_SUF])
    r = _SESSION.get(f"{url}/rest/v1/inventory_planning",
                     headers=_sb_headers(),
                     params={"sku": f"eq.{sku}", "select": cols, "limit": 1}, timeout=30)
    r.raise_for_status()
    rows = r.json() or []
    if not rows:
        return {"ncc": [], "intransfer": []}
    d = rows[0]
    ncc = [{"qty": int(d[f"onorder{s}"]), "eta": d.get(f"onorder_eta{s}"),
            "planned": bool(d.get(f"onorder_planned{i+1}"))}
           for i, s in enumerate(_PO_SUF) if d.get(f"onorder{s}")]
    it = [{"qty": int(d[f"intransfer{s}"]), "eta": d.get(f"intransfer_eta{s}")}
          for s in _IT_SUF if d.get(f"intransfer{s}")]
    return {"ncc": ncc, "intransfer": it}


def save_plan(sku, ncc_batches, it_batches):
    """Upsert NCC + In-transfer, mỗi loại tối đa 3 lô. Lô trống → null.
    NCC lô = (qty, eta:date|None, planned:bool) (planned optional, mặc định False); In-transfer = (qty, eta)."""
    url, _ = _sb_base()
    row = {"sku": sku, "updated_at": datetime.datetime.utcnow().isoformat() + "Z"}
    for i, s in enumerate(_PO_SUF):
        b = ncc_batches[i] if i < len(ncc_batches) else (0, None, False)
        q, e = b[0], b[1]
        planned = bool(b[2]) if len(b) > 2 else False
        row[f"onorder{s}"] = int(q) if q else None
        row[f"onorder_eta{s}"] = e.isoformat() if (q and e) else None
        row[f"onorder_planned{i+1}"] = planned if q else False
    for i, s in enumerate(_IT_SUF):
        q, e = (it_batches[i] if i < len(it_batches) else (0, None))
        row[f"intransfer{s}"] = int(q) if q else None
        row[f"intransfer_eta{s}"] = e.isoformat() if (q and e) else None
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
    """Gộp các root theo trọng số → (months:list['YYYY-MM-01'], vals). Dùng cho seasonal_factors.
    all_rows = load_root_demand(); weights = {root: weight (= tỷ lệ đóng góp đơn cho SKU)}.

    CHUẨN-HOÁ mỗi root về chỉ số (chia cho TRUNG BÌNH của chính nó) TRƯỚC khi ×trọng số, rồi mới cộng:
        combined[tháng] = Σ_root  weight_root × (purchases_root[tháng] / mean_root)
    → trọng số = đúng tỷ lệ ĐÓNG GÓP thật, KHÔNG bị scale thị trường lấn (root ngách to số thô lớn).
    (Nếu cộng RAW thì root số thô lớn luôn nuốt ~hết dù trọng số nhỏ — xem PROJECT_LOG v14.6.2.)"""
    by_root = {}  # root -> [((year,month), purchases)]
    for d in all_rows:
        rt = d.get("root")
        if rt not in weights:
            continue
        p = d.get("purchases")
        if p in (None, ""):
            continue
        try:
            by_root.setdefault(rt, []).append(((int(d["year"]), int(d["month"])), float(p)))
        except (TypeError, ValueError):
            continue
    agg = {}  # (year, month) -> Σ weight × (purchases / mean_root)
    for rt, series in by_root.items():
        vals = [v for _, v in series]
        mean = (sum(vals) / len(vals)) if vals else 0.0
        if mean <= 0:
            continue
        w = float(weights[rt])
        for key, v in series:
            agg[key] = agg.get(key, 0.0) + w * (v / mean)
    if not agg:
        return [], []
    keys = sorted(agg.keys())
    return [f"{y:04d}-{m:02d}-01" for (y, m) in keys], [agg[k] for k in keys]


# ─────────────────────────── tồn kho (Supabase RPC) ────────────────────────
# Nguồn: ads.sellerboard_stock (tool SYNC Stock Supabase, refresh ~09h VN) qua RPC
# public.inv_stock_all() (schema ads không expose REST → đọc gián tiếp như inv_weekly_sku).
# ⚠️ Nguồn này KHÔNG có 'ordered' (hàng đang đặt) + khuyến nghị reorder Amazon → để 0/None.
#    reserved = full reserved (gồm hàng khách đã đặt). other = inbound_awd (hàng đang về AWD).
def load_stock_all():
    """Kéo CẢ snapshot tồn kho 1 lần qua RPC → dict {sku: tồn kho} (US, 1 dòng/SKU mới nhất).
    Cache ở tầng app (@st.cache_data) → mỗi SKU sau = tra RAM, không gọi lại."""
    url, _ = _sb_base()
    r = _SESSION.post(f"{url}/rest/v1/rpc/inv_stock_all",
                      headers=_sb_headers(), json={}, timeout=60)
    r.raise_for_status()
    out = {}
    for d in r.json() or []:
        sku = d.get("sku")
        if not sku or sku in out:
            continue

        def n(k, _d=d):
            try:
                return int(float(_d.get(k) or 0))
            except (TypeError, ValueError):
                return 0
        try:
            vel = float(d.get("velocity") or 0)
        except (TypeError, ValueError):
            vel = 0.0
        try:
            dleft = float(d.get("days_left") or 0)
        except (TypeError, ValueError):
            dleft = 0.0
        out[sku] = {
            "fba": n("fba"),
            "reserved": n("reserved"),       # ⚠️ full reserved
            "transfer": n("transfer"),       # = sent_to_fba
            "awd": n("awd"),
            "other": n("other"),             # = inbound_awd
            "onorder": 0,                    # nguồn mới không có 'ordered'
            "velocity_sb": vel,
            "days_left_sb": dleft,
            "reorder_qty": 0,                # nguồn mới không có khuyến nghị reorder Amazon
            "reorder_date": None,
            "as_of": (str(d.get("as_of") or "")[:10]),
        }
    return out


def load_stock(sku):
    """Tồn kho 1 SKU — tra trong bulk load_stock_all() (không gọi riêng từng SKU). {} nếu không có."""
    return load_stock_all().get(sku, {})
