# -*- coding: utf-8 -*-
"""
TACOS Dashboard (module 1.5) — đọc data/tacos.duckdb (local, nhẹ).
3 thành phần: Tổng quan · Theo Style · Trend ASIN. Filter dùng chung.
Chạy:  streamlit run app.py   (hoặc nút .bat)
"""
import os
import json
import hashlib
import datetime as dt
import tempfile
import duckdb
import pandas as pd
import requests
import streamlit as st
import plotly.graph_objects as go
from plotly.subplots import make_subplots

# ───────── config: st.secrets (cloud) hoặc local (dev) ─────────
def _cfg(section, key, default=None):
    try:
        if section in st.secrets and key in st.secrets[section]:
            return st.secrets[section][key]
    except Exception:
        pass
    return os.environ.get(f"{section.upper()}_{key.upper()}", default)

SB_URL    = (_cfg("supabase", "url") or "").rstrip("/")
SB_KEY    = _cfg("supabase", "service_key") or ""
DB_BUCKET = _cfg("tracking", "db_bucket", "tracking-data")
DB_OBJECT = _cfg("tracking", "db_object", "tacos.duckdb")
CLOUD     = bool(SB_URL and SB_KEY)
# dev fallback (khi KHÔNG có secrets Supabase) — đọc file local của 2 project
LOCAL_DB      = _cfg("tracking", "local_db",      r"D:\Working Space\Research Lab\261203 Tracking Task app\data\tacos.duckdb")
LOCAL_STOCK   = _cfg("tracking", "local_stock",   r"D:\Working Space\Research Lab\261203 Inventory Planner\data\stock.json")
LOCAL_MKW     = _cfg("tracking", "local_mkw",     r"D:\Working Space\Research Lab\261203 Tracking Task app\data\main_keywords.json")
LOCAL_HANDLED = _cfg("tracking", "local_handled", r"D:\Working Space\Research Lab\261203 Tracking Task app\data\handled.json")

def _sbh(extra=None):
    h = {"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}", "Content-Type": "application/json"}
    if extra: h.update(extra)
    return h

GRAN = {"Tháng": "date_trunc('month', date)", "Tuần": "date_trunc('week', date)", "Ngày": "CAST(date AS DATE)"}
C_SALES, C_SPEND, C_TACOS = "#4c9be8", "#1f3b8c", "#e8734c"


# ---------------- data layer ----------------
@st.cache_resource(show_spinner="Đang tải dữ liệu…", ttl=3600)
def _dbfile():
    """Cloud: tải tacos.duckdb từ Supabase Storage (ttl 1h → tự bắt data mới, khỏi reboot tay). Dev: file local."""
    if CLOUD:
        dst = os.path.join(tempfile.gettempdir(), "tracking_tacos.duckdb")
        tmp = dst + ".dl"
        url = f"{SB_URL}/storage/v1/object/{DB_BUCKET}/{DB_OBJECT}"
        r = requests.get(url, headers=_sbh(), timeout=180)
        r.raise_for_status()
        with open(tmp, "wb") as fh:
            fh.write(r.content)
        os.replace(tmp, dst)   # atomic: tránh đọc file dở + không đè file đang mở
        return dst
    return LOCAL_DB

@st.cache_resource(ttl=3600)
def con():
    p = _dbfile()
    if not p or not os.path.exists(p):
        st.error("Chưa có dữ liệu `tacos.duckdb` (cloud: kiểm tra Storage bucket; dev: chạy sync_data.py).")
        st.stop()
    return duckdb.connect(p, read_only=True)

@st.cache_data(ttl=3600)
def meta():
    r = con().execute("SELECT min_date, max_date, n_rows, synced_at FROM meta").fetchone()
    return {"min": r[0], "max": r[1], "rows": r[2], "synced": r[3]}

@st.cache_data(ttl=3600)
def opts(col):
    df = con().execute(f"SELECT DISTINCT {col} v FROM f WHERE {col} IS NOT NULL ORDER BY 1").df()
    return df["v"].tolist()

def where(f):
    cl, p = ["date >= ? AND date <= ?"], [f["d0"], f["d1"]]
    for col, key in [("status", "status"), ("brand", "brand"), ("account", "account"),
                     ("sales_channel", "channel"), ("style", "style"), ("line", "line"),
                     ("specialist", "specialist")]:
        v = f.get(key) or []
        if v:
            cl.append(f"{col} IN ({','.join(['?'] * len(v))})"); p += v
    # lọc ASIN/SKU (chứa, nhiều từ cách nhau = OR)
    terms = [t.strip() for t in (f.get("asin_sku") or "").replace(",", " ").split() if t.strip()]
    if terms:
        ors = []
        for t in terms:
            ors.append("(asin ILIKE ? OR sku ILIKE ?)"); p += [f"%{t}%", f"%{t}%"]
        cl.append("(" + " OR ".join(ors) + ")")
    return " AND ".join(cl), p

def run(sql, params):
    return con().execute(sql, params).df()

@st.cache_data(ttl=3600, show_spinner=False)
def _hero_metrics(fhash, synced, bw, bp, asins, anc):
    """Query nặng tab③ (metric 22 Hero + SKU chính) — cache theo (filter, phiên bản data)
    để tick/chọn dòng KHỎI chạy lại. synced trong key → data mới (sau sync) tự invalidate."""
    c7a, c7b = anc - dt.timedelta(days=6), anc
    p7a, p7b = anc - dt.timedelta(days=13), anc - dt.timedelta(days=7)
    y7a, y7b = anc - dt.timedelta(days=371), anc - dt.timedelta(days=365)
    u14a = anc - dt.timedelta(days=13); d30 = anc - dt.timedelta(days=29)
    ql = ",".join(["?"] * len(asins))
    met = con().execute(f"""SELECT asin, any_value(product_name) name,
        sum(CASE WHEN date BETWEEN ? AND ? THEN units END)    u7_cur,
        sum(CASE WHEN date BETWEEN ? AND ? THEN units END)    u7_prev,
        sum(CASE WHEN date BETWEEN ? AND ? THEN units END)    u7_yoy,
        sum(CASE WHEN date BETWEEN ? AND ? THEN units END)    u14,
        sum(CASE WHEN date BETWEEN ? AND ? THEN sales END)    sales30,
        sum(CASE WHEN date BETWEEN ? AND ? THEN spend END)    spend30,
        sum(CASE WHEN date BETWEEN ? AND ? THEN units END)    units30,
        sum(CASE WHEN date BETWEEN ? AND ? THEN sessions END) sess30
      FROM f WHERE {bw} AND asin IN ({ql}) GROUP BY asin""",
        [c7a, c7b, p7a, p7b, y7a, y7b, u14a, anc, d30, anc, d30, anc, d30, anc, d30, anc] + bp + asins).df()
    smap = con().execute(f"""SELECT asin, sku FROM (
        SELECT asin, sku, row_number() OVER (PARTITION BY asin ORDER BY sum(sales) DESC) rn
        FROM f WHERE {bw} AND asin IN ({ql}) GROUP BY asin, sku) WHERE rn=1""", bp + asins).df()
    return met, smap

# ---- KW chính (tag Rank): cloud = bảng duckdb `main_keywords` / dev = json ----
@st.cache_data(ttl=3600)
def load_main_keywords():
    try:
        df = con().execute("SELECT asin, kw FROM main_keywords").df()
        out = {}
        for a, k in zip(df["asin"], df["kw"]):
            out.setdefault(str(a), []).append(str(k))
        if out:
            return out
    except Exception:
        pass
    try:
        return json.load(open(LOCAL_MKW, encoding="utf-8"))
    except Exception:
        return {}

# ---- stock tab③: cloud = Sellerboard qua Supabase (data_sources.load_stock) / dev = stock.json ----
@st.cache_data(ttl=1800, show_spinner=False)   # cache: khỏi gọi Supabase ~22 lần MỖI lần tick/rerun (thủ phạm chính làm tick chậm trên cloud)
def load_stock_map(skus):
    if CLOUD:
        import data_sources as ds
        out = {}
        for s in skus:
            try:
                d = ds.load_stock(s)
                if d: out[s] = d
            except Exception:
                pass
        return out, "Sellerboard (Supabase, hằng ngày)"
    try:
        d = json.load(open(LOCAL_STOCK, encoding="utf-8"))
        asof = next((v.get("as_of") for v in d.values() if isinstance(v, dict) and v.get("as_of")), "—")
        return d, asof
    except Exception:
        return {}, "—"

# ---- trạng thái Xử lý: cloud = bảng `tracking_handled` (chung team) / dev = json ----
HSTATE = {"done": "✅ Xong", "wip": "🔄 Đang", "": "⬜ Chưa"}
def load_handled():
    if CLOUD:
        try:
            r = requests.get(f"{SB_URL}/rest/v1/tracking_handled",
                             headers=_sbh(), params={"select": "asin,state"}, timeout=30)
            r.raise_for_status()
            return {d["asin"]: d["state"] for d in (r.json() or [])}
        except Exception:
            return {}
    try:
        return json.load(open(LOCAL_HANDLED, encoding="utf-8"))
    except Exception:
        return {}
def save_handled(d):
    if CLOUD:
        try:
            if d:
                body = [{"asin": a, "state": s, "updated_at": dt.datetime.utcnow().isoformat() + "Z"}
                        for a, s in d.items()]
                requests.post(f"{SB_URL}/rest/v1/tracking_handled",
                              headers=_sbh({"Prefer": "resolution=merge-duplicates"}),
                              params={"on_conflict": "asin"}, json=body, timeout=30).raise_for_status()
                keep = ",".join(f'"{a}"' for a in d.keys())
                requests.delete(f"{SB_URL}/rest/v1/tracking_handled",
                                headers=_sbh(), params={"asin": f"not.in.({keep})"}, timeout=30).raise_for_status()
            else:
                requests.delete(f"{SB_URL}/rest/v1/tracking_handled",
                                headers=_sbh(), params={"asin": "not.is.null"}, timeout=30).raise_for_status()
        except Exception as e:
            st.warning(f"Lưu trạng thái Xử lý lỗi: {e}")
        return
    json.dump(d, open(LOCAL_HANDLED, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


# ---------------- top filters (thanh ngang, không sidebar) ----------------
m = meta()

_d1 = m["max"]; _d0 = (pd.Timestamp(_d1) - pd.DateOffset(months=3)).date()
if _d0 < m["min"]: _d0 = m["min"]
if "dr" not in st.session_state: st.session_state["dr"] = (_d0, _d1)
RANGES = {"Past Week": ("d", 7), "Past Month": ("m", 1), "Past 3 Months": ("m", 3),
          "Past 6 Months": ("m", 6), "Past Year": ("m", 12), "Past 2 Years": ("m", 24)}
def _apply_range():
    sel = st.session_state.get("range_sel")
    if not sel or sel == "Tùy chọn": return
    kind, n = RANGES[sel]; d1x = m["max"]
    d0x = (d1x - dt.timedelta(days=n - 1)) if kind == "d" else (pd.Timestamp(d1x) - pd.DateOffset(months=n)).date()
    if d0x < m["min"]: d0x = m["min"]
    st.session_state["dr"] = (d0x, d1x)

with st.container(key="filterbar"):
    with st.expander("🔍 Bộ lọc (bấm mở/đóng)", expanded=False):
        r = st.columns([1.3, 3.2, 1.9])
        gran = r[0].radio("Granularity", list(GRAN), index=1, horizontal=True)
        r[1].segmented_control("Date range (nhanh)", list(RANGES), key="range_sel",
                               on_change=_apply_range, selection_mode="single")
        _dr = r[2].date_input("Khoảng thời gian (tùy chọn)", key="dr", min_value=m["min"], max_value=m["max"])
        d0, d1 = _dr if isinstance(_dr, (tuple, list)) and len(_dr) == 2 else st.session_state["dr"]
        f = {"d0": d0, "d1": d1}
        fc = st.columns(7)
        f["status"]     = fc[0].multiselect("Status", opts("status"))
        f["brand"]      = fc[1].multiselect("Brand", opts("brand"))
        f["account"]    = fc[2].multiselect("Account", opts("account"))
        f["channel"]    = fc[3].multiselect("Sales Channel", opts("sales_channel"))
        f["style"]      = fc[4].multiselect("Product Style", opts("style"))
        f["line"]       = fc[5].multiselect("Line", opts("line"))
        f["specialist"] = fc[6].multiselect("Ads Specialist", opts("specialist"))
        f["asin_sku"]   = st.text_input("🔎 ASIN / SKU (chứa; nhiều cái cách nhau bởi dấu phẩy/khoảng trắng)",
                                         key="flt_asinsku", placeholder="vd: B0DWJZ21CH, RB-9QHK").strip()
W, P = where(f)
PE = GRAN[gran]
fhash = hashlib.md5(str((W, [str(x) for x in P], gran)).encode()).hexdigest()[:8]  # đổi filter → key bảng đổi → reset selection

def fmt_period(s):
    s = pd.to_datetime(s)
    return s.dt.strftime("%m/%y") if gran == "Tháng" else s.dt.strftime("%d/%m/%y")

st.title("TACOS Dashboard — 1.5 Tối ưu performance tài khoản")
st.caption(f"Data: {m['rows']:,} dòng · {m['min']} → **{m['max']}** · sync {str(m['synced'])[:16]}")
tot = run(f"SELECT sum(units) u, sum(sales) s, sum(spend) sp FROM f WHERE {W}", P)
TU, TS, TP = (tot["u"][0] or 0), (tot["s"][0] or 0), (tot["sp"][0] or 0)
c0, c1, c2, c3 = st.columns(4)
c0.metric("Total Units", f"{TU:,.0f}", border=True)
c1.metric("Total Sales", f"${TS:,.0f}", border=True)
c2.metric("Total Spend", f"${TP:,.0f}", border=True)
c3.metric("TACOS", f"{(TP / TS * 100 if TS else 0):.1f}%", border=True)

# ---------- helpers: Δ windows (7d & 14d) + styler màu ----------
Wnd, Pnd = where({**f, "d0": m["min"], "d1": m["max"]})   # chỉ non-date filters (cho cửa sổ Δ)
_anchor = pd.Timestamp(min(pd.to_datetime(f["d1"]).date(), m["max"]))
def _wb(s, e): return (_anchor - pd.Timedelta(days=s)).date(), (_anchor - pd.Timedelta(days=e)).date()
C7, Pr7, C14, Pr14, Y7 = _wb(6, 0), _wb(13, 7), _wb(13, 0), _wb(27, 14), _wb(371, 365)
DELTA_COLS = ["ΔSpend7d", "ΔSales7d", "ΔSpend14d", "ΔSales14d"]
UNIT_DELTA = ["ΔU7", "ΔU7 YoY"]

def arrow(v):
    if pd.isna(v): return "—"
    a = "▲▲" if v >= 30 else "▲" if v >= 10 else "▬" if v > -10 else "▼" if v > -30 else "▼▼"
    return f"{a} {v:+.0f}%"
def col_spend(v):  # chi tăng = đỏ, giảm = xanh
    if pd.isna(v): return ""
    return "color:#c0392b;font-weight:600" if v > 10 else "color:#1e8449" if v < -10 else "color:#888"
def col_sales(v):  # bán tăng = xanh, giảm = đỏ
    if pd.isna(v): return ""
    return "color:#1e8449;font-weight:600" if v > 10 else "color:#c0392b" if v < -10 else "color:#888"
def col_tacos(v):  # <=10% không tô; 10–15% xanh lá; >15% vàng đậm
    if pd.isna(v) or v <= 10: return ""
    return "color:#1e8449;font-weight:600" if v <= 15 else "color:#b8860b;font-weight:700"
def col_balance(v):  # cán cân %Spend−%Sales: dương=chi lệch hơn bán (xấu, đỏ); âm=bán hơn chi (tốt, xanh)
    if pd.isna(v): return ""
    return "color:#c0392b;font-weight:600" if v > 5 else "color:#1e8449;font-weight:600" if v < -5 else "color:#888"

def deltas(group_sql, extra="", extra_p=None):
    """% thay đổi 7d & 14d (kỳ gần nhất vs kỳ trước) theo group_sql; giữ non-date filters (+extra)."""
    extra_p = extra_p or []
    q = (f"SELECT {group_sql} g, "
         "sum(CASE WHEN date BETWEEN ? AND ? THEN spend END) sp_c7,  sum(CASE WHEN date BETWEEN ? AND ? THEN spend END) sp_p7, "
         "sum(CASE WHEN date BETWEEN ? AND ? THEN sales END) sa_c7,  sum(CASE WHEN date BETWEEN ? AND ? THEN sales END) sa_p7, "
         "sum(CASE WHEN date BETWEEN ? AND ? THEN spend END) sp_c14, sum(CASE WHEN date BETWEEN ? AND ? THEN spend END) sp_p14, "
         "sum(CASE WHEN date BETWEEN ? AND ? THEN sales END) sa_c14, sum(CASE WHEN date BETWEEN ? AND ? THEN sales END) sa_p14 "
         f"FROM f WHERE {Wnd}{extra} GROUP BY 1")
    p = [*C7, *Pr7, *C7, *Pr7, *C14, *Pr14, *C14, *Pr14] + Pnd + extra_p
    d = run(q, p)
    d["ΔSpend7d"]  = (d.sp_c7  - d.sp_p7)  / d.sp_p7.replace(0, pd.NA)  * 100
    d["ΔSales7d"]  = (d.sa_c7  - d.sa_p7)  / d.sa_p7.replace(0, pd.NA)  * 100
    d["ΔSpend14d"] = (d.sp_c14 - d.sp_p14) / d.sp_p14.replace(0, pd.NA) * 100
    d["ΔSales14d"] = (d.sa_c14 - d.sa_p14) / d.sa_p14.replace(0, pd.NA) * 100
    d["TACOS7"]  = d.sp_c7  / d.sa_c7.replace(0, pd.NA)  * 100   # TACOS cửa sổ 7d gần nhất
    d["TACOS14"] = d.sp_c14 / d.sa_c14.replace(0, pd.NA) * 100   # TACOS cửa sổ 14d gần nhất
    return d[["g"] + DELTA_COLS + ["TACOS7", "TACOS14"]]

def units_win(group_sql, extra="", extra_p=None):
    """U7/U14 + ΔU7 (vs 7d trước) + ΔU7 YoY (vs cùng 7d năm ngoái) theo group_sql."""
    extra_p = extra_p or []
    q = (f"SELECT {group_sql} g, "
         "sum(CASE WHEN date BETWEEN ? AND ? THEN units END) u7, "
         "sum(CASE WHEN date BETWEEN ? AND ? THEN units END) u7p, "
         "sum(CASE WHEN date BETWEEN ? AND ? THEN units END) u14, "
         "sum(CASE WHEN date BETWEEN ? AND ? THEN units END) u7y "
         f"FROM f WHERE {Wnd}{extra} GROUP BY 1")
    d = run(q, [*C7, *Pr7, *C14, *Y7] + Pnd + extra_p)
    d["U7"] = d.u7; d["U14"] = d.u14
    d["ΔU7"] = (d.u7 - d.u7p) / d.u7p.replace(0, pd.NA) * 100
    d["ΔU7 YoY"] = (d.u7 - d.u7y) / d.u7y.replace(0, pd.NA) * 100
    return d[["g", "U7", "ΔU7", "ΔU7 YoY", "U14"]]

def make_styler(df):
    fmt = {"Sales $": "${:,.0f}", "Spend $": "${:,.0f}", "%Sales": "{:.1f}%", "%Spend": "{:.1f}%",
           "TACOS": "{:.0f}%", "TACOS7": "{:.0f}%", "TACOS14": "{:.0f}%", "Cán cân": "{:+.1f}",
           "U7": "{:.0f}", "U14": "{:.0f}", "Units": "{:,.0f}"}
    fmt = {k: v for k, v in fmt.items() if k in df.columns}
    for c in DELTA_COLS + UNIT_DELTA:
        if c in df.columns: fmt[c] = arrow
    s = df.style.format(fmt)
    for c in ["ΔSpend7d", "ΔSpend14d"]:
        if c in df.columns: s = s.map(col_spend, subset=[c])
    for c in ["ΔSales7d", "ΔSales14d"] + UNIT_DELTA:   # units tăng = tốt = xanh
        if c in df.columns: s = s.map(col_sales, subset=[c])
    for c in ["TACOS", "TACOS7", "TACOS14"]:
        if c in df.columns: s = s.map(col_tacos, subset=[c])
    if "Cán cân" in df.columns: s = s.map(col_balance, subset=["Cán cân"])
    return s

def pickrows(ev):
    sel = getattr(ev, "selection", None)
    if sel is None: return []
    try: return list(sel["rows"])
    except Exception:
        try: return list(sel.rows)
        except Exception: return []

VIEWS = ["① Tổng quan", "② Theo Style & Trend", "③ Hero/A Watchlist"]
TAB = st.segmented_control("view", VIEWS, default=VIEWS[0], key="active_tab",
                           label_visibility="collapsed")
if not TAB: TAB = st.session_state.get("active_tab") or VIEWS[0]   # giữ tab khi lọc (st.tabs không giữ được)

# ================= TAB 1 =================
if TAB == VIEWS[0]:
    bd = st.radio("Breakdown", ["Không", "Theo Status", "Theo Brand"], horizontal=True)
    dim = {"Theo Status": "status_pit", "Theo Brand": "brand"}.get(bd)
    dimlabel = {"status_pit": "status (theo thời điểm)", "brand": "brand"}.get(dim, str(dim))
    if dim == "status_pit":
        st.caption("Status breakdown = **theo thời điểm phát sinh sale** (`product_status_history`, khớp Power BI), "
                   "KHÁC status hiện tại ở cột Status bảng sản phẩm. Lịch sử bắt đầu 2026-02 → sale cũ hơn = (trống).")

    if not dim:
        d = run(f"SELECT {PE} period, sum(sales) sales, sum(spend) spend FROM f WHERE {W} GROUP BY 1 ORDER BY 1", P)
        d["lbl"] = fmt_period(d["period"]); d["tacos"] = (d["spend"] / d["sales"] * 100).round(1)
        fig = make_subplots(specs=[[{"secondary_y": True}]])
        fig.add_bar(x=d["lbl"], y=d["sales"], name="Sales", marker_color=C_SALES,
                    text=d["sales"], texttemplate="%{text:.2s}", textposition="outside")
        fig.add_bar(x=d["lbl"], y=d["spend"], name="Spend", marker_color=C_SPEND,
                    text=d["spend"], texttemplate="%{text:.2s}", textposition="outside")
        fig.add_scatter(x=d["lbl"], y=d["tacos"], name="TACOS %", mode="lines+markers+text",
                        marker_color=C_TACOS, secondary_y=True,
                        text=d["tacos"], texttemplate="%{text:.0f}%", textposition="top center")
        fig.update_layout(barmode="group", height=460, legend_orientation="h", margin=dict(t=30))
        fig.update_yaxes(title="Sales / Spend", secondary_y=False)
        fig.update_yaxes(title="TACOS %", secondary_y=True)
        st.plotly_chart(fig, width="stretch")
    else:
        d = run(f"SELECT {PE} period, {dim} k, sum(sales) sales, sum(spend) spend FROM f WHERE {W} "
                f"GROUP BY 1,2 ORDER BY 1", P)
        d["lbl"] = fmt_period(d["period"]); d = d.fillna({"k": "(trống)"})
        # chart chính: Sales theo dim (cột nhóm) + TACOS line theo dim (bật qua legend)
        fig = make_subplots(specs=[[{"secondary_y": True}]])
        for k in sorted(d["k"].unique()):
            dk = d[d["k"] == k]
            tac = (dk["spend"] / dk["sales"] * 100).round(1)
            fig.add_bar(x=dk["lbl"], y=dk["sales"], name=str(k),
                        text=dk["sales"], texttemplate="%{text:.2s}", textposition="outside")
            _vis = "legendonly" if (dim == "status_pit" and str(k) != "Maintain") else True
            fig.add_scatter(x=dk["lbl"], y=tac, name=f"TACOS {k}", mode="lines+markers+text",
                            secondary_y=True, visible=_vis,
                            text=tac, texttemplate="%{text:.0f}%", textposition="top center")
        fig.update_layout(barmode="group", height=480, legend_orientation="h", margin=dict(t=30),
                          title=f"Sales (cột) + TACOS (đường) theo {dimlabel}")
        fig.update_yaxes(title="Sales", secondary_y=False); fig.update_yaxes(title="TACOS %", secondary_y=True)
        st.plotly_chart(fig, width="stretch")
        if "(trống)" in d["k"].astype(str).values:
            if dim == "status_pit":
                st.caption("ℹ️ Cột **(trống)** = sale phát sinh **trước khi có lịch sử status** (history từ 2026-02) hoặc SKU chưa vào history.")
            else:
                st.caption("ℹ️ Cột **(trống)** = sản phẩm chưa gán `brand` (phần lớn SKU chưa có trong danh bạ mcp, gồm `Amazon.Found.*`).")
            with st.expander(f"🔍 Danh sách sản phẩm (trống) `{dimlabel}` — để đi bổ sung"):
                nl = run(f"SELECT sku, asin, any_value(product_name) ten, any_value(account) acc, "
                         f"round(sum(sales)) sales, round(sum(spend)) spend "
                         f"FROM f WHERE {W} AND {dim} IS NULL AND asin IS NOT NULL "
                         f"GROUP BY sku, asin ORDER BY sales DESC", P)
                st.caption(f"{len(nl)} dòng — copy để tra/điền. (toàn bộ sku thiếu `{dim}` trong khoảng lọc)")
                st.dataframe(nl, width="stretch", hide_index=True, height=360)

        # dưới: %Sales & %Spend theo dim per kỳ (cột chồng 100%, lớn nhất xếp cuối + label)
        st.markdown("**Cơ cấu % theo kỳ** (tỷ trọng lớn nhất nằm trên cùng)")
        d["tot_s"] = d.groupby("lbl")["sales"].transform("sum")
        d["tot_p"] = d.groupby("lbl")["spend"].transform("sum")
        d["pct_s"] = (d["sales"] / d["tot_s"] * 100)
        d["pct_p"] = (d["spend"] / d["tot_p"] * 100)
        cc1, cc2 = st.columns(2)
        for cbox, val, tot, ttl in [(cc1, "pct_s", "sales", "% Sales"), (cc2, "pct_p", "spend", "% Spend")]:
            order = d.groupby("k")[tot].sum().sort_values().index.tolist()  # nhỏ→lớn: lớn nhất add cuối (trên cùng)
            fg = go.Figure()
            for k in order:
                dk = d[d["k"] == k]
                fg.add_bar(x=dk["lbl"], y=dk[val], name=str(k),
                           text=dk[val], texttemplate="%{text:.0f}%", textposition="inside")
            fg.update_layout(barmode="stack", height=360, title=ttl, legend_orientation="h",
                             legend_traceorder="reversed", margin=dict(t=40))
            cbox.plotly_chart(fg, width="stretch")

        with st.expander("Bảng pivot (số tuyệt đối + %)"):
            piv = d.pivot_table(index="lbl", columns="k", values=["sales", "spend"], aggfunc="sum").fillna(0)
            st.dataframe(piv.style.format("{:,.0f}"), width="stretch")

# ================= TAB 2 =================
if TAB == VIEWS[1]:
    st.caption("% so TỔNG bộ lọc · Δ7d/Δ14d = kỳ gần nhất vs liền trước · "
               "bấm 1 style → chart + sản phẩm; bấm (nhiều) sản phẩm → trend ASIN bên dưới.")
    base = run(f"SELECT style, sum(sales) sales, sum(spend) spend FROM f WHERE {W} GROUP BY 1", P)
    dl = deltas("style")
    t = base.merge(dl, left_on="style", right_on="g", how="left")
    t["%Sales"] = (t["sales"] / TS * 100) if TS else 0
    t["%Spend"] = (t["spend"] / TP * 100) if TP else 0
    t["TACOS"]  = (t["spend"] / t["sales"].replace(0, pd.NA) * 100)
    t = t.sort_values("spend", ascending=False)
    disp = pd.DataFrame({
        "Style": t["style"].fillna("(trống)").astype(str),
        "Sales $": t["sales"], "%Sales": t["%Sales"], "Spend $": t["spend"], "%Spend": t["%Spend"],
        "Cán cân": t["%Spend"] - t["%Sales"], "TACOS": t["TACOS"],
        # 7 ngày
        "TACOS7": t["TACOS7"], "ΔSpend7d": t["ΔSpend7d"], "ΔSales7d": t["ΔSales7d"],
        # 14 ngày
        "TACOS14": t["TACOS14"], "ΔSpend14d": t["ΔSpend14d"], "ΔSales14d": t["ΔSales14d"],
    })
    nonce = st.session_state.get("style_nonce", 0)
    ev = st.dataframe(make_styler(disp), width="stretch", height=520, hide_index=True,
                      on_select="rerun", selection_mode="single-row", key=f"styletbl_{fhash}_{nonce}")
    rows = pickrows(ev)
    if rows:
        st.session_state["active_style"] = str(disp.iloc[rows[0]]["Style"])
    active = st.session_state.get("active_style")
    if active is not None and active not in set(disp["Style"].astype(str).values):
        st.session_state["active_style"] = None; active = None   # style không còn trong filter → bỏ
    pick = active or ""

    if pick:
        hc1, hc2 = st.columns([5, 1])
        hc1.markdown(f"### 🎯 Style: {pick}  (giữ khi đổi filter nếu style còn)")
        if hc2.button("⟲ Bỏ chọn"):
            st.session_state["active_style"] = None
            st.session_state["style_nonce"] = nonce + 1
            st.rerun()
        scond, sp_ = ("style IS NULL", []) if pick == "(trống)" else ("style = ?", [pick])
        od = run(f"SELECT {PE} period, sum(sales) sales, sum(spend) spend FROM f WHERE {W} AND {scond} "
                 f"GROUP BY 1 ORDER BY 1", P + sp_)
        if len(od):
            od["lbl"] = fmt_period(od["period"]); od["tacos"] = (od["spend"] / od["sales"] * 100).round(1)
            of = make_subplots(specs=[[{"secondary_y": True}]])
            of.add_bar(x=od["lbl"], y=od["sales"], name="Sales", marker_color=C_SALES,
                       text=od["sales"], texttemplate="%{text:.2s}", textposition="outside")
            of.add_bar(x=od["lbl"], y=od["spend"], name="Spend", marker_color=C_SPEND,
                       text=od["spend"], texttemplate="%{text:.2s}", textposition="outside")
            of.add_scatter(x=od["lbl"], y=od["tacos"], name="TACOS %", mode="lines+markers+text",
                           marker_color=C_TACOS, secondary_y=True,
                           text=od["tacos"], texttemplate="%{text:.0f}%", textposition="top center")
            of.update_layout(barmode="group", height=360, legend_orientation="h", margin=dict(t=30))
            of.update_yaxes(title="Sales/Spend", secondary_y=False); of.update_yaxes(title="TACOS %", secondary_y=True)
            st.plotly_chart(of, width="stretch")
        st.caption(f"Sản phẩm trong style **{pick}** — bấm (Ctrl/Shift chọn nhiều) để xem trend bên dưới")
    else:
        scond, sp_ = ("1=1", [])
        st.markdown("### Tất cả sản phẩm")
        st.caption("Chưa lọc style → tất cả ASIN. Bấm 1 style ở trên để lọc; bấm (nhiều) sản phẩm để xem trend.")

    pb = run(f"SELECT asin, any_value(product_name) product, any_value(status) status, "
             f"any_value(specialist) specialist, any_value(brand) brand, any_value(style) style, any_value(line) line, "
             f"string_agg(DISTINCT sku, ', ') skus, "
             f"sum(units) units, sum(sales) sales, sum(spend) spend FROM f WHERE {W} AND {scond} AND asin IS NOT NULL "
             f"GROUP BY 1 HAVING sum(sales)>0 OR sum(spend)>0 ORDER BY spend DESC", P + sp_)
    pb = pb.merge(deltas("asin", f" AND {scond}", sp_), left_on="asin", right_on="g", how="left")
    pb = pb.merge(units_win("asin", f" AND {scond}", sp_), on="g", how="left")
    pb["%Sales"] = (pb["sales"] / TS * 100) if TS else 0
    pb["%Spend"] = (pb["spend"] / TP * 100) if TP else 0
    pb["TACOS"]  = (pb["spend"] / pb["sales"].replace(0, pd.NA) * 100)

    # --- lọc riêng CHỈ cho bảng sản phẩm (không đụng filter tổng / style table / chart) ---
    def _o(col): return sorted([x for x in pb[col].dropna().unique() if str(x) != ""])
    with st.expander("⚙️ Lọc riêng bảng sản phẩm (Spend/Sales between + dim) — không đụng filter tổng", expanded=False):
        fcp = st.columns(4)
        sp_lo = fcp[0].number_input("Spend ≥ $", min_value=0.0, value=0.0, step=50.0, key=f"spmin_{fhash}")
        sp_hi = fcp[1].number_input("Spend ≤ $ (0 = ∞)", min_value=0.0, value=0.0, step=50.0, key=f"spmax_{fhash}")
        sa_lo = fcp[2].number_input("Sales ≥ $", min_value=0.0, value=0.0, step=50.0, key=f"samin_{fhash}")
        sa_hi = fcp[3].number_input("Sales ≤ $ (0 = ∞)", min_value=0.0, value=0.0, step=50.0, key=f"samax_{fhash}")
        fcd = st.columns(5)
        lf_spec  = fcd[0].multiselect("Ads Specialist", _o("specialist"), key=f"lspec_{fhash}")
        lf_stat  = fcd[1].multiselect("Status",         _o("status"),     key=f"lstat_{fhash}")
        lf_brand = fcd[2].multiselect("Brand",          _o("brand"),      key=f"lbrand_{fhash}")
        lf_style = fcd[3].multiselect("Product Style",  _o("style"),      key=f"lstyle_{fhash}")
        lf_line  = fcd[4].multiselect("Line",           _o("line"),       key=f"lline_{fhash}")
        lf_as    = st.text_input("🔎 ASIN / SKU (chứa; nhiều cái cách nhau bởi dấu phẩy/khoảng trắng)",
                                 key=f"lasinsku_{fhash}", placeholder="vd: B0DWJZ, RB-9QHK").strip()
    n_before = len(pb)
    if sp_lo: pb = pb[pb["spend"] >= sp_lo]
    if sp_hi: pb = pb[pb["spend"] <= sp_hi]
    if sa_lo: pb = pb[pb["sales"] >= sa_lo]
    if sa_hi: pb = pb[pb["sales"] <= sa_hi]
    if lf_spec:  pb = pb[pb["specialist"].isin(lf_spec)]
    if lf_stat:  pb = pb[pb["status"].isin(lf_stat)]
    if lf_brand: pb = pb[pb["brand"].isin(lf_brand)]
    if lf_style: pb = pb[pb["style"].isin(lf_style)]
    if lf_line:  pb = pb[pb["line"].isin(lf_line)]
    if lf_as:
        _terms = [t.strip().lower() for t in lf_as.replace(",", " ").split() if t.strip()]
        if _terms:
            _hay = (pb["asin"].fillna("") + " " + pb["skus"].fillna("")).str.lower()
            pb = pb[_hay.apply(lambda s: any(t in s for t in _terms))]
    bactive = any([sp_lo, sp_hi, sa_lo, sa_hi, lf_spec, lf_stat, lf_brand, lf_style, lf_line, lf_as])
    if bactive:
        st.caption(f"⚙️ Đang lọc riêng: **{len(pb)}/{n_before}** sản phẩm. "
                   "% & Cán cân vẫn tính theo TỔNG bộ lọc chính (không đổi theo lọc riêng).")
    bhash = hashlib.md5(str((sp_lo, sp_hi, sa_lo, sa_hi, lf_spec, lf_stat, lf_brand, lf_style, lf_line)).encode()).hexdigest()[:4]

    handled = load_handled()
    pdisp = pd.DataFrame({
        "Xử lý": pb["asin"].map(lambda a: HSTATE.get(handled.get(a, ""), "⬜ Chưa")),
        "ASIN": pb["asin"], "Sản phẩm": pb["product"].astype(str),
        "Status": pb["status"].fillna("—"),
        # cố định theo filter chính
        "Units": pb["units"], "Spend $": pb["spend"], "%Spend": pb["%Spend"],
        "Sales $": pb["sales"], "%Sales": pb["%Sales"],
        "Cán cân": pb["%Spend"] - pb["%Sales"], "TACOS": pb["TACOS"],
        # --- 7 ngày ---
        "U7": pb["U7"], "ΔU7": pb["ΔU7"], "ΔU7 YoY": pb["ΔU7 YoY"],
        "TACOS7": pb["TACOS7"], "ΔSpend7d": pb["ΔSpend7d"], "ΔSales7d": pb["ΔSales7d"],
        # --- 14 ngày ---
        "U14": pb["U14"], "TACOS14": pb["TACOS14"], "ΔSpend14d": pb["ΔSpend14d"], "ΔSales14d": pb["ΔSales14d"],
    })
    st.caption("Bấm 1 dòng = chọn 1 ASIN · giữ **Ctrl/Cmd** bấm = chọn nhiều · **Shift** = dải "
               "(chọn xong hiện nút đánh dấu **Xử lý** bên dưới: ⬜ Chưa · 🔄 Đang · ✅ Xong). "
               "**Cán cân** = %Spend−%Sales (pp): + đỏ = chi lệch hơn bán · − xanh = bán hơn chi.")
    _h = min(740, 36 * (len(pdisp) + 1) + 3)   # co theo số dòng, trần 740 (tránh khung trống khi lọc còn ít dòng)
    pev = st.dataframe(make_styler(pdisp), width="stretch", height=_h, hide_index=True,
                       on_select="rerun", selection_mode="multi-row", key=f"prodtbl_{fhash}_{pick}_{bhash}",
                       column_config={"Sản phẩm": st.column_config.TextColumn(width="large")})
    asins = [str(pdisp.iloc[i]["ASIN"]) for i in pickrows(pev)]

    # ---- đánh dấu trạng thái xử lý cho (các) dòng đang chọn ----
    if asins:
        st.caption(f"🖈 Đánh dấu **Xử lý** cho {len(asins)} ASIN đang chọn (lưu lại, nhớ qua lần mở sau):")
        tb = st.columns([1.3, 1.1, 1.4, 5])
        if tb[0].button("🔄 ĐANG xử lý"):
            for a in asins: handled[a] = "wip"
            save_handled(handled); st.rerun()
        if tb[1].button("✅ XONG"):
            for a in asins: handled[a] = "done"
            save_handled(handled); st.rerun()
        if tb[2].button("⬜ Bỏ đánh dấu"):
            for a in asins: handled.pop(a, None)
            save_handled(handled); st.rerun()

    # ---- TREND ASIN (gộp từ tab 3 cũ) ----
    if asins:
        st.markdown("### 📈 Trend ASIN đã chọn (" + ", ".join(asins[:5]) + (" …" if len(asins) > 5 else "") + ")")
        ql = ",".join(["?"] * len(asins))
        da = run(f"SELECT {PE} period, asin, sum(sales) sales, sum(spend) spend FROM f "
                 f"WHERE {W} AND asin IN ({ql}) GROUP BY 1,2 ORDER BY 1", P + asins)
        da["lbl"] = fmt_period(da["period"])
        fig = make_subplots(specs=[[{"secondary_y": True}]])
        for a in asins:
            dk = da[da["asin"] == a]
            tac = (dk["spend"] / dk["sales"] * 100).round(1)
            fig.add_bar(x=dk["lbl"], y=dk["sales"], name=f"Sales {a}", text=dk["sales"], texttemplate="%{text:.2s}", textposition="outside")
            fig.add_bar(x=dk["lbl"], y=dk["spend"], name=f"Spend {a}", text=dk["spend"], texttemplate="%{text:.2s}", textposition="outside")
            fig.add_scatter(x=dk["lbl"], y=tac, name=f"TACOS {a}", mode="lines+markers+text", secondary_y=True, text=tac, texttemplate="%{text:.0f}%", textposition="top center")
        fig.update_layout(barmode="group", height=460, legend_orientation="h", margin=dict(t=30))
        fig.update_yaxes(title="Sales / Spend", secondary_y=False); fig.update_yaxes(title="TACOS %", secondary_y=True)
        st.plotly_chart(fig, width="stretch")
        if st.checkbox("Chart bổ sung: cột Sales/Spend + đường %Sales & %Spend (so tổng filter)"):
            metric = st.radio("Cột (giá trị tuyệt đối)", ["Sales", "Spend"], horizontal=True, key="supp_metric")
            mcol = metric.lower()
            tt = run(f"SELECT {PE} period, sum(sales) ts, sum(spend) tp FROM f WHERE {W} GROUP BY 1", P)
            tt["lbl"] = fmt_period(tt["period"])
            g = da.merge(tt[["lbl", "ts", "tp"]], on="lbl", how="left")
            g["%Sales"] = (g["sales"] / g["ts"] * 100).round(1); g["%Spend"] = (g["spend"] / g["tp"] * 100).round(1)
            fg = make_subplots(specs=[[{"secondary_y": True}]])
            for a in asins:
                dk = g[g["asin"] == a]
                fg.add_bar(x=dk["lbl"], y=dk[mcol], name=f"{metric} {a}", text=dk[mcol], texttemplate="%{text:.2s}", textposition="outside")
                fg.add_scatter(x=dk["lbl"], y=dk["%Sales"], name=f"%Sales {a}", mode="lines+markers+text", secondary_y=True, text=dk["%Sales"], texttemplate="%{text:.1f}%", textposition="top center")
                fg.add_scatter(x=dk["lbl"], y=dk["%Spend"], name=f"%Spend {a}", mode="lines+markers+text", secondary_y=True, text=dk["%Spend"], texttemplate="%{text:.1f}%", textposition="bottom center")
            fg.update_layout(barmode="group", height=440, legend_orientation="h", margin=dict(t=30), title=f"{metric} (cột) + %Sales & %Spend so tổng filter (đường)")
            fg.update_yaxes(title=metric, secondary_y=False); fg.update_yaxes(title="% so tổng filter", secondary_y=True)
            st.plotly_chart(fg, width="stretch")
    else:
        st.caption("⬑ Bấm 1+ sản phẩm ở bảng trên để xem trend.")
        st.container(height=500, border=False)   # chừa chỗ ≈ chart → bỏ chọn KHÔNG làm bảng nhảy (mất dấu)

# (Tab "Trend ASIN" cũ đã gộp vào Tab ② Style & Trend)

# ================= TAB 3: Hero/A Watchlist =================
if TAB == VIEWS[2]:
    st.caption("22 sản phẩm **Hero/A** (US) — soát 2×/tuần. Metric = **Supabase** (US) · Stock = **Sellerboard** · Lark chỉ cấp danh sách Hero/A. "
               f"Cửa sổ tính tới data **{m['max']}**. Cờ: 📉Vel (u7<7d trước) · 📦Stock (DaysLeft<21) · 🔴TACOS (>15%).")
    hero = run("SELECT asin, score, status FROM lark WHERE score IN ('Hero','A')", [])  # status LẤY TỪ LARK (Supabase stale)
    if hero.empty:
        st.info("Chưa có Hero/A trong bảng Lark — chạy lại `1. Sync data.bat`.")
    else:
        anc = m["max"]
        asins = hero["asin"].dropna().tolist()
        bw, bp = Wnd, list(Pnd)                       # BẢNG: lọc sidebar (trừ ngày — dùng cửa sổ u7/30d riêng)
        if not f.get("channel"): bw = bw + " AND sales_channel='AMZ-US'"   # mặc định US nếu chưa chọn channel
        cw, cp = W, list(P)                           # CHART: lọc sidebar ĐẦY ĐỦ (gồm cả ngày)
        if not f.get("channel"): cw = cw + " AND sales_channel='AMZ-US'"
        met, smap = _hero_metrics(fhash, m["synced"], bw, list(bp), asins, anc)
        h = hero.merge(met, on="asin", how="left")
        h["TACOS"] = h["spend30"] / h["sales30"].replace(0, pd.NA) * 100
        h["ΔU7"] = (h["u7_cur"] - h["u7_prev"]) / h["u7_prev"].replace(0, pd.NA) * 100
        h["ΔU7_yoy"] = (h["u7_cur"] - h["u7_yoy"]) / h["u7_yoy"].replace(0, pd.NA) * 100
        h["CVR"] = h["units30"] / h["sess30"].replace(0, pd.NA)

        # STOCK: cloud = Sellerboard qua Supabase (data_sources.load_stock) / dev = stock.json (chung Inventory Planner)
        a2s = dict(zip(smap["asin"], smap["sku"]))
        stockd, stock_asof = load_stock_map([s for s in a2s.values() if s])
        def _stk(asin):
            s = stockd.get(a2s.get(asin, ""))
            if not isinstance(s, dict): return pd.Series({"FBA": None, "Incoming": None, "DaysLeft": None, "Reorder": None})
            fba = s.get("fba") or 0
            inc = sum(s.get(k, 0) or 0 for k in ("transfer", "awd", "other"))
            tot = fba + (s.get("reserved", 0) or 0) + inc
            vel = s.get("velocity_sb")
            return pd.Series({"FBA": fba, "Incoming": inc,
                              "DaysLeft": (tot / vel) if vel else None, "Reorder": s.get("reorder_date")})
        h = pd.concat([h, h["asin"].apply(_stk)], axis=1)

        # SQP alert cho KW chính (tag Rank trong MKL). Chỉ sản phẩm đã tag.
        mkw = load_main_keywords()
        sqp_all = run("SELECT asin, kw, wk, is_pct, cs_pct, ps_pct, a_impr, a_clk, a_pur, sv FROM sqp", [])
        try: rank_all = run("SELECT asin, kw, wk, rnk FROM rankw", [])
        except Exception: rank_all = pd.DataFrame(columns=["asin", "kw", "wk", "rnk"])
        def rank_cell(asin, kw):
            """Latest weekly organic rank + icon cảnh báo (rank nhỏ=tốt; so median 3 tuần trước)."""
            rr = rank_all[(rank_all["asin"] == asin) & (rank_all["kw"] == kw)].drop_duplicates("wk").sort_values("wk")
            if rr.empty: return "⚪"                               # không có radar (có thể bẫy family-ASIN)
            latest = float(rr.iloc[-1]["rnk"]); prior = rr.iloc[:-1].tail(3)["rnk"]
            base = float(prior.median()) if len(prior) else latest
            if latest >= 101 and base < 101: ic = "🔴"             # mất rank
            elif latest - base >= 20: ic = "🔴"                     # tụt mạnh
            elif latest - base >= 8: ic = "⚠️"                      # tụt vừa
            else: ic = "✅"
            return f"{ic} {'NR' if latest >= 101 else int(round(latest))}"
        _wks = sorted(sqp_all["wk"].unique())
        _gmax = _wks[-1] if _wks else None   # tuần mới nhất GLOBAL (để cảnh báo data account cũ)
        # "mất" tính theo 2 tuần mới nhất CỦA CHÍNH ASIN — tránh báo mất GIẢ khi account về Supabase chậm
        _amax2 = {a: set(sorted(g["wk"].unique())[-2:]) for a, g in sqp_all.groupby("asin")}
        def kw_status(asin, kw):
            r = sqp_all[(sqp_all["asin"] == asin) & (sqp_all["kw"] == kw)].sort_values("wk")
            if r.empty: return "chua"                       # chưa từng có (không alert)
            if r[r["wk"].isin(_amax2.get(asin, set()))].empty: return "mat"  # vắng ở 2 tuần mới nhất CỦA ASIN → ALERT
            latest_is = r.iloc[-1]["is_pct"]; prior = r.iloc[:-1].tail(3)["is_pct"]
            if len(prior) and pd.notna(latest_is) and latest_is < 0.7 * prior.mean(): return "tut"
            return "giu"
        def sqp_cell(asin):
            kws = mkw.get(asin)
            if not isinstance(kws, list): return "⚠️ chưa tag"
            from collections import Counter
            c = Counter(kw_status(asin, str(k).strip().lower()) for k in kws)
            s = f"✅{c['giu']}"
            if c['tut']: s += f" ⚠️{c['tut']}"
            if c['mat']: s += f" 🔴{c['mat']}"
            if c['chua']: s += f" ⚪{c['chua']}"
            g = sqp_all[sqp_all["asin"] == asin]
            amax = g["wk"].max() if len(g) else None
            if amax is not None and _gmax is not None and (pd.Timestamp(_gmax) - pd.Timestamp(amax)).days >= 14:
                s += f" 🕗{pd.Timestamp(amax).strftime('%d/%m')}"   # SQP account này cũ tới ngày này
            return s
        h["SQP"] = h["asin"].apply(sqp_cell)

        def _flags(r):
            fl = []
            if pd.notna(r["u7_cur"]) and pd.notna(r["u7_prev"]) and r["u7_cur"] < r["u7_prev"]: fl.append("📉Vel")
            if pd.notna(r["DaysLeft"]) and r["DaysLeft"] < 21: fl.append("📦Stock")
            if pd.notna(r["TACOS"]) and r["TACOS"] > 15: fl.append("🔴TACOS")
            return " ".join(fl)
        h["flags"] = h.apply(_flags, axis=1)
        h["_ord"] = h["score"].map({"Hero": 0, "A": 1}).fillna(9)
        h = h.sort_values(["_ord", "TACOS"], ascending=[True, False]).reset_index(drop=True)

        a, b, cc = st.columns(3)
        a.metric("📉 Velocity tụt (u7<7d trước)", f"{h['flags'].str.contains('Vel').sum()}/22", border=True)
        b.metric("📦 Stock sắp hết (<21d)", f"{h['flags'].str.contains('Stock').sum()}/22", border=True)
        cc.metric("🔴 TACOS cao (>15%)", f"{h['flags'].str.contains('TACOS').sum()}/22", border=True)

        disp = pd.DataFrame({
            "ASIN": h["asin"], "Sản phẩm": h["name"].astype(str), "Score": h["score"],
            "Status": h["status"].fillna("—"),
            "U7": h["u7_cur"], "ΔU7": h["ΔU7"], "ΔU7 YoY": h["ΔU7_yoy"],
            "CVR": h["CVR"], "TACOS": h["TACOS"],
            "FBA": h["FBA"], "Incoming": h["Incoming"], "DaysLeft": h["DaysLeft"],
            "🔎 SQP": h["SQP"], "U14": h["u14"], "U30": h["units30"],
        })

        def c_tac(v):
            if pd.isna(v): return ""
            return "color:#c0392b;font-weight:700" if v > 15 else "color:#1e8449" if v <= 10 else ""
        def c_du(v):
            if pd.isna(v): return ""
            return "color:#1e8449;font-weight:600" if v > 0 else "color:#c0392b;font-weight:600"
        def c_days(v):  # <21 đỏ (sắp hết) · >120 vàng đậm (tồn lâu)
            if pd.isna(v): return ""
            if v < 21: return "color:#c0392b;font-weight:700"
            if v > 120: return "color:#b8860b;font-weight:700"
            return ""
        sty = (disp.style
               .format({"U7": "{:.0f}", "ΔU7": arrow, "ΔU7 YoY": arrow, "CVR": "{:.1%}", "TACOS": "{:.0f}%",
                        "FBA": "{:.0f}", "Incoming": "{:.0f}", "DaysLeft": "{:.0f}",
                        "U14": "{:.0f}", "U30": "{:.0f}"}, na_rep="—")
               .map(c_du, subset=["ΔU7"]).map(c_du, subset=["ΔU7 YoY"]).map(c_tac, subset=["TACOS"])
               .map(c_days, subset=["DaysLeft"]))
        st.caption(f"📦 Stock = **Sellerboard** (as-of **{stock_asof}**). "
                   "DaysLeft = (FBA+Reserved+Incoming) ÷ velocity · Incoming = transfer+awd+other.")
        sqp_max = pd.Timestamp(max(_wks)).date() if _wks else None
        st.caption(f"🔎 SQP (Supabase) tới tuần **{sqp_max}**" + ("" if sqp_max else " — chưa có data.")
                   + " · 🕗dd/mm ở ô SQP = account sp đó về Supabase CHẬM (data cũ tới ngày đó, KHÔNG phải rớt rank).")
        hev = st.dataframe(sty, width="stretch", height=600, hide_index=True,
                           on_select="rerun", selection_mode="single-row", key=f"herotbl_{fhash}",
                           column_config={"Sản phẩm": st.column_config.TextColumn(width="large")})
        st.caption("U7/U14/U30 = units 7/14/30 ngày (US) · ΔU7 so 7d trước · **ΔU7 YoY** so cùng 7d năm ngoái · "
                   "CVR=units/sessions 30d · TACOS 30d · cờ 📉/📦/🔴 xem 3 ô trên. Bấm 1 dòng → SQP + chart trend.")

        hrows = pickrows(hev)
        if hrows:
            sa = str(disp.iloc[hrows[0]]["ASIN"])
            st.markdown(f"### 📈 {sa} · {h.iloc[hrows[0]]['name']}")
            # --- SQP: cảnh báo tụt/mất (nếu có) + LUÔN có bảng trend IS/CS mọi KW chính ---
            kws = mkw.get(sa)
            if isinstance(kws, list):
                recent_wks = _wks[-8:]
                wcols = [pd.Timestamp(w).strftime("%d/%m") for w in recent_wks]
                ICON = {"giu": "✅", "tut": "⚠️", "mat": "🔴", "chua": "⚪"}
                statuses = [(k, kw_status(sa, str(k).strip().lower())) for k in kws]
                bad = [(k, s) for k, s in statuses if s in ("tut", "mat")]
                if bad:
                    st.warning("🔎 SQP cảnh báo (IS): " + " · ".join(
                        f"{'⚠️ tụt' if s == 'tut' else '🔴 mất'} {k}" for k, s in bad))
                else:
                    st.caption("🔎 SQP: các KW chính đều **giữ ✅** (IS) — bảng trend bên dưới để theo dõi.")
                # cảnh báo RANK (từ cột 📊Rank): KW nào 🔴/⚠️
                rbad = [(k, rank_cell(sa, str(k).strip().lower())) for k in kws]
                rbad = [(k, c) for k, c in rbad if c.startswith(("🔴", "⚠️"))]
                if rbad:
                    st.warning("📊 Rank cảnh báo: " + " · ".join(f"{c} — {k}" for k, c in rbad))
                # bảng trend đầy đủ — mọi KW chính; cột 📊Rank luôn hiện; toggle nhiều chỉ số (ASIN-level)
                METRICS = {
                    "IS% (impr share)":    ("is_pct", "pct"),
                    "CS% (click share)":   ("cs_pct", "pct"),
                    "PS% (purch share)":   ("ps_pct", "pct"),
                    "CTR% (click/impr)":   ("ctr",    "pct"),
                    "CVR% (order/click)":  ("cvr",    "pct"),
                    "Clicks (lượt click)": ("a_clk",  "cnt"),
                    "Order (lượt mua)":    ("a_pur",  "cnt"),
                    "Rank (organic)":      ("rank",   "cnt"),
                    "SV (search volume)":  ("sv",     "cnt"),
                }
                metric = st.radio("Chỉ số theo dõi", list(METRICS), horizontal=True, key=f"sqpmetric_{sa}")
                mcol, mkind = METRICS[metric]
                trows = []
                for k, stt in statuses:
                    k2 = str(k).strip().lower()
                    if mcol == "rank":
                        src = rank_all[(rank_all["asin"] == sa) & (rank_all["kw"] == k2)].drop_duplicates("wk").set_index("wk")
                    else:
                        src = sqp_all[(sqp_all["asin"] == sa) & (sqp_all["kw"] == k2)].drop_duplicates("wk").set_index("wk")
                    row = {"TT": ICON.get(stt, ""), "📊Rank": rank_cell(sa, k2), "KW chính": k}
                    for w, wc in zip(recent_wks, wcols):
                        if w not in src.index:
                            row[wc] = None; continue
                        rr = src.loc[w]
                        if mcol == "ctr":
                            v = (rr["a_clk"] / rr["a_impr"] * 100) if rr["a_impr"] else None
                        elif mcol == "cvr":
                            v = (rr["a_pur"] / rr["a_clk"] * 100) if rr["a_clk"] else None
                        elif mcol == "rank":
                            v = rr["rnk"]
                        else:
                            v = rr[mcol]
                        row[wc] = float(v) if (v is not None and pd.notna(v)) else None
                    trows.append(row)
                tdf = pd.DataFrame(trows)
                _fmt = "{:.1f}" if mkind == "pct" else "{:.0f}"
                st.dataframe(tdf.style.format({c: _fmt for c in wcols}, na_rep="—"),
                             width="stretch", hide_index=True)
                st.caption(f"{metric} theo tuần (dd/mm) · **TT** ✅giữ/⚠️tụt/🔴mất/⚪chưa (theo IS) · "
                           "**📊Rank** = rank organic mới nhất + cảnh báo (✅ổn/⚠️tụt 8-19 bậc/🔴 rớt ≥20 hoặc mất-NR/⚪ không có radar) · "
                           "CTR=click/impr · CVR=order/click · Clicks/Order/SV = số đếm · Rank: nhỏ=tốt, NR=ngoài top 100 · "
                           "đều ASIN-level · ô trống = tuần đó không có data.")
            else:
                st.caption("🔎 SQP: sản phẩm **chưa tag KW chính** trong MKL → không có bảng trend.")
            da = run(f"SELECT {PE} period, sum(sales) sales, sum(spend) spend FROM f "
                     f"WHERE {cw} AND asin=? GROUP BY 1 ORDER BY 1", cp + [sa])
            if len(da):
                da["lbl"] = fmt_period(da["period"]); da["tacos"] = (da["spend"] / da["sales"] * 100).round(1)
                fg = make_subplots(specs=[[{"secondary_y": True}]])
                fg.add_bar(x=da["lbl"], y=da["sales"], name="Sales", marker_color=C_SALES,
                           text=da["sales"], texttemplate="%{text:.2s}", textposition="outside")
                fg.add_bar(x=da["lbl"], y=da["spend"], name="Spend", marker_color=C_SPEND,
                           text=da["spend"], texttemplate="%{text:.2s}", textposition="outside")
                fg.add_scatter(x=da["lbl"], y=da["tacos"], name="TACOS %", mode="lines+markers+text",
                               marker_color=C_TACOS, secondary_y=True,
                               text=da["tacos"], texttemplate="%{text:.0f}%", textposition="top center")
                fg.update_layout(barmode="group", height=400, legend_orientation="h", margin=dict(t=30))
                fg.update_yaxes(title="Sales/Spend", secondary_y=False); fg.update_yaxes(title="TACOS %", secondary_y=True)
                st.plotly_chart(fg, width="stretch")

                if st.checkbox("Chart phụ: %Sales & %Spend so tổng filter", key="hero_pct"):
                    tt = run(f"SELECT {PE} period, sum(sales) ts, sum(spend) tp FROM f WHERE {cw} GROUP BY 1", cp)
                    tt["lbl"] = fmt_period(tt["period"])
                    g = da.merge(tt[["lbl", "ts", "tp"]], on="lbl", how="left")
                    g["%Sales"] = (g["sales"] / g["ts"] * 100).round(2)
                    g["%Spend"] = (g["spend"] / g["tp"] * 100).round(2)
                    fp = go.Figure()
                    fp.add_scatter(x=g["lbl"], y=g["%Sales"], name="%Sales", mode="lines+markers+text",
                                   text=g["%Sales"], texttemplate="%{text:.1f}%", textposition="top center")
                    fp.add_scatter(x=g["lbl"], y=g["%Spend"], name="%Spend", mode="lines+markers+text",
                                   text=g["%Spend"], texttemplate="%{text:.1f}%", textposition="bottom center")
                    fp.update_layout(height=340, title=f"{sa}: %Sales & %Spend so tổng filter",
                                     legend_orientation="h", margin=dict(t=40))
                    st.plotly_chart(fp, width="stretch")
