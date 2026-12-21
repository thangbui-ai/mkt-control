# -*- coding: utf-8 -*-
"""
Inventory / Demand & Restock Planner — per-SKU (WEEKLY, Chủ nhật). Bản CLOUD.

DATA (đọc từ Supabase, không DuckDB/stock.json/Claude):
- Số bán tuần : Supabase RPC inv_weekly_sku (MV refresh hằng ngày).
- Tồn kho     : Supabase RPC inv_stock_all (ads.sellerboard_stock, refresh ~09h VN).
- NCC/ETA     : Supabase bảng inventory_planning (đọc + ghi).

LOGIC (giữ nguyên bản local):
- History = tuần TRỌN; tuần hiện tại = cột forecast đầu (không dùng actual dở dang).
- Forecast: Auto(YoY↔EWMA)/YoY(3 tuần)/TB trượt/Tuyến tính/EWMA/Holt-Winters(guard ≥104 tuần).
- Tồn kho: FBA+Reserved bán ngay; In-transfer theo NGÀY từng lô; AWD về sau ~1 tuần (arrive_wk); NCC theo ETA.
- Restock: Đặt trước = ngày hết hàng − lead time.
"""
import datetime
import numpy as np
import pandas as pd
import streamlit as st
import plotly.graph_objects as go
import data_sources as ds
from forecasting import forecast, FC_NOTES, seasonal_factors, backcast

DAYS = 7
LABEL = "%d/%m"

# ─────────────────────────── Data (cache theo SKU) ──────────────────────────
@st.cache_data(ttl=1800, show_spinner=False)
def load_weekly(sku):
    return ds.load_weekly(sku)

@st.cache_data(ttl=1800, show_spinner=False)
def load_product(sku):
    return ds.load_product(sku)

@st.cache_data(ttl=1800, show_spinner=False)
def load_stock_all():
    """Bulk cả snapshot tồn kho 1 lần/30′ → dict {sku: tồn kho}. Mỗi SKU sau = tra RAM."""
    return ds.load_stock_all()

@st.cache_data(ttl=1800, show_spinner=False)
def load_sales_asof():
    return ds.load_sales_asof()

@st.cache_data(ttl=1800, show_spinner=False)
def load_reports(source):
    return ds.load_reports(source)

@st.cache_data(ttl=1800, show_spinner=False)
def load_sku_report(sku, source):
    return ds.load_sku_report(sku, source)

@st.cache_data(ttl=1800, show_spinner=False)
def load_market_months(niche, source):
    return ds.load_market_months(niche, source)

@st.cache_data(ttl=1800, show_spinner=False)
def load_root_demand():
    return ds.load_root_demand()

@st.cache_data(ttl=1800, show_spinner=False)
def load_sku_roots(sku):
    return ds.load_sku_roots(sku)

MONTH_COLS = [f"{m:02d}" for m in range(1, 13)]

# ─────────────────────────── Forecast ───────────────────────────────────────
# forecast() + FC_NOTES tách sang forecasting.py (thuần Python, test riêng).
def yoy_map(full, col):
    return {(r["wk"] + pd.Timedelta(days=364)).strftime("%Y-%m-%d"): r[col] for _, r in full.iterrows()}

# ─────────────────────────── UI ─────────────────────────────────────────────
st.title("📦 Demand & Restock Planner")

# ── CSS nén mật độ sidebar: giảm gap/padding, nhỏ label+input, ẩn nút −/+ để ô hẹp (nhét 3 cột) ──
st.markdown("""
<style>
section[data-testid="stSidebar"] [data-testid="stVerticalBlock"]{gap:.28rem;}
section[data-testid="stSidebar"] [data-testid="stWidgetLabel"] p{font-size:.72rem;margin-bottom:.05rem;line-height:1.1;}
section[data-testid="stSidebar"] input{padding:.12rem .35rem !important;font-size:.8rem;}
section[data-testid="stSidebar"] [data-testid="stNumberInputStepUp"],
section[data-testid="stSidebar"] [data-testid="stNumberInputStepDown"]{display:none;}
section[data-testid="stSidebar"] [data-testid="stHorizontalBlock"]{gap:.3rem;}
section[data-testid="stSidebar"] hr{margin:.35rem 0;}
section[data-testid="stSidebar"] .stButton button{padding:.08rem .5rem;font-size:.78rem;min-height:0;}
section[data-testid="stSidebar"] [data-testid="stExpander"] summary{padding:.25rem .55rem;font-size:.85rem;}
section[data-testid="stSidebar"] [data-testid="stCaptionContainer"] p{font-size:.68rem;line-height:1.15;}
section[data-testid="stSidebar"] [data-testid="stMarkdownContainer"] p{margin-bottom:.1rem;}
</style>
""", unsafe_allow_html=True)

# ── KHO root purchases (data CHUNG, không dính SKU) → POPUP (st.dialog) ──────
# Dòng = root × năm · cột = 12 tháng. Dán cả khối từ Excel (Ctrl+V). Dùng cho method Root.
@st.dialog("📊 KHO root purchases — data chung", width="large")
def _kho_root_dialog():
    st.caption("Kho dữ liệu gốc. Dòng = **root × năm**, cột = **12 tháng** (số đơn/tháng). "
               "Dán cả khối từ Excel: chọn ô góc trái rồi **Ctrl+V**. "
               "Thêm root/năm mới = gõ vào dòng trống cuối bảng. Xong bấm **💾 Lưu kho**. "
               "→ Mỗi SKU **pick** root ở lưới dưới (khi chọn phương pháp *Root purchases*).")
    _rd_ok = True
    try:
        _rd_all = load_root_demand()
    except Exception as _e:
        _rd_all, _rd_ok = [], False
        st.warning(f"⚠️ Chưa đọc được kho root (Supabase chậm?) → KHÔNG lưu lúc này để tránh xoá nhầm. Lỗi: {_e}")
    _grid = {}
    for _d in _rd_all:
        _grid.setdefault((_d["root"], int(_d["year"])), {})[f"{int(_d['month']):02d}"] = _d.get("purchases")
    _rows = []
    for (_rt, _yr), _mv in _grid.items():
        _rows.append({"root": _rt, "year": _yr, **{mc: _mv.get(mc) for mc in MONTH_COLS}})
    _df0 = pd.DataFrame(_rows, columns=["root", "year"] + MONTH_COLS)
    if _df0.empty:
        _df0 = pd.DataFrame([{"root": "", "year": None, **{mc: None for mc in MONTH_COLS}}])
    _edited = st.data_editor(
        _df0, num_rows="dynamic", width="stretch", key="root_grid",
        column_config={
            "root": st.column_config.TextColumn("Root", width="medium"),
            "year": st.column_config.NumberColumn("Năm", format="%d", step=1, min_value=2000, max_value=2100),
            **{mc: st.column_config.NumberColumn(mc, format="%d", min_value=0) for mc in MONTH_COLS},
        })
    if st.button("💾 Lưu kho root", key="root_save", disabled=not _rd_ok):
        _recs = []
        for _, _r in _edited.iterrows():
            _rt = str(_r.get("root") or "").strip()
            _yr = _r.get("year")
            if not _rt or pd.isna(_yr):
                continue
            for mc in MONTH_COLS:
                _v = _r.get(mc)
                if pd.notna(_v):
                    _recs.append({"root": _rt, "year": int(_yr), "month": int(mc), "purchases": float(_v)})
        try:
            ds.save_root_demand(_recs)
            load_root_demand.clear()
            st.success(f"✓ Đã lưu {len(_recs)} ô ({len({(x['root'], x['year']) for x in _recs})} dòng root×năm).")
            st.rerun()
        except Exception as _e:
            st.error(f"Lưu lỗi: {_e}")


if st.button("📊 Kho root purchases (data chung)", key="open_kho_root",
             help="Kho số đơn theo root — dùng chung mọi SKU, không dính SKU đang xem. Cho method Root."):
    _kho_root_dialog()

with st.sidebar:
    st.header("Cấu hình")
    sku = st.text_input("SKU", value="XB-LZXO-ZRDE").strip()
    n_hist = st.slider("Số TUẦN quá khứ hiển thị", 4, 40, 12)
    n_fut  = st.slider("Số TUẦN dự phóng", 2, 26, 12)

    try:
        sd = load_stock_all().get(sku, {}) if sku else {}
    except Exception:
        sd = {}
    with st.expander("📦 Tồn kho & lô" + (f" · bán ngay {sd.get('fba',0)+sd.get('reserved',0):,}" if sd else ""),
                     expanded=False):
        st.caption(("Sellerboard qua Supabase, " + str(sd.get("as_of", "?")) if sd
                    else "⏳ SKU chưa có trong snapshot tồn kho.")
                   + " · tự cập nhật hằng ngày · FBA+Reserved: bán ngay · In-transfer: theo ngày lô · AWD: về sau ~1 tuần · NCC: theo ETA.")
        a, b, cc = st.columns(3)
        fba      = a.number_input("FBA", 0, value=int(sd.get("fba", 0)), step=10, key=f"fba_{sku}")
        reserved = b.number_input("Reserved", 0, value=int(sd.get("reserved", 0)), step=10, key=f"res_{sku}",
                                  help="⚠️ full reserved (gồm hàng khách đã đặt).")
        awd      = cc.number_input("AWD", 0, value=int(sd.get("awd", 0)), step=10, key=f"awd_{sku}")
        aw1, _awx = st.columns([1, 2])
        arrive_wk = aw1.number_input("AWD sau (tuần)", 0, value=1, step=1, key=f"arr_{sku}",
                                     help="AWD vào kho sau mấy tuần (mặc định 1).")
        try:
            _pl = ds.load_plan(sku) if sku else {}
        except Exception:
            _pl = {}

        # In-transfer nhiều lô (tối đa 3): mỗi lô SL + NGÀY vào hàng (date). Lô 1 seed từ snapshot. Tự lưu.
        st.markdown("**🚚 Lô In-transfer** (SL + ngày vào hàng mỗi lô)")
        _itdb = _pl.get("intransfer", [])
        _itkey = f"nit_{sku}"
        if _itkey not in st.session_state:
            st.session_state[_itkey] = max(1, len(_itdb))
        n_it = min(3, max(1, st.session_state[_itkey]))
        _def_it = datetime.date.today() + datetime.timedelta(days=7)
        it_batches = []
        for i in range(n_it):
            if i < len(_itdb):
                _q0 = int(_itdb[i]["qty"])
                _e0 = datetime.date.fromisoformat(_itdb[i]["eta"]) if _itdb[i].get("eta") else _def_it
            else:
                _q0 = int(sd.get("transfer", 0)) if i == 0 else 0   # lô 1 seed từ snapshot Sellerboard
                _e0 = _def_it
            ic1, ic2 = st.columns(2)
            _q = ic1.number_input(f"Lô {i+1} — SL", 0, value=_q0, step=50, key=f"itq_{sku}_{i}")
            _e = ic2.date_input(f"Lô {i+1} — ngày vào", value=_e0, key=f"ite_{sku}_{i}")
            it_batches.append((_q, _e))
        _itb1, _itb2 = st.columns(2)
        if n_it < 3 and _itb1.button("➕ Thêm lô", key=f"addit_{sku}"):
            st.session_state[_itkey] = n_it + 1; st.rerun()
        if n_it > 1 and _itb2.button("➖ Bớt lô", key=f"delit_{sku}"):
            st.session_state[_itkey] = n_it - 1; st.rerun()
        transfer = sum(q for q, _ in it_batches if q)

        # NCC nhiều lô (tối đa 3): mỗi lô SL + ETA + cờ "dự kiến (chưa đặt)"; nút ➕ thêm lô.
        st.markdown("**📦 Lô đặt NCC** (SL + ETA + dự kiến mỗi lô)")
        _bdb = _pl.get("ncc", [])
        _nkey = f"npo_{sku}"
        if _nkey not in st.session_state:
            st.session_state[_nkey] = max(1, len(_bdb))
        n_po = min(3, max(1, st.session_state[_nkey]))
        po_batches = []
        for i in range(n_po):
            _q0 = int(_bdb[i]["qty"]) if i < len(_bdb) else 0
            _e0 = (datetime.date.fromisoformat(_bdb[i]["eta"])
                   if (i < len(_bdb) and _bdb[i].get("eta")) else datetime.date(2027, 1, 15))
            _p0 = bool(_bdb[i].get("planned")) if i < len(_bdb) else False
            pc1, pc2, pc3 = st.columns([1.1, 1.3, 1], vertical_alignment="bottom")
            _q = pc1.number_input(f"Lô {i+1} SL", 0, value=_q0, step=50, key=f"poq_{sku}_{i}")
            _e = pc2.date_input(f"Lô {i+1} ETA", value=_e0, key=f"poe_{sku}_{i}")
            _p = pc3.checkbox("dự kiến", value=_p0, key=f"pop_{sku}_{i}",
                              help="Tick = lô DỰ TÍNH đặt, chưa đặt thật — vẫn tính vào chiếu tồn dự kiến.")
            po_batches.append((_q, _e, _p))
        _pob1, _pob2 = st.columns(2)
        if n_po < 3 and _pob1.button("➕ Thêm lô", key=f"addpo_{sku}"):
            st.session_state[_nkey] = n_po + 1; st.rerun()
        if n_po > 1 and _pob2.button("➖ Bớt lô", key=f"delpo_{sku}"):
            st.session_state[_nkey] = n_po - 1; st.rerun()

        # tự lưu cả In-transfer + NCC khi đổi
        _ui_ncc = [(int(q), e.isoformat(), bool(p)) for q, e, p in po_batches if q]
        _db_ncc = [(b["qty"], b.get("eta"), bool(b.get("planned"))) for b in _bdb]
        _ui_it = [(int(q), e.isoformat()) for q, e in it_batches if q]
        _db_it = [(b["qty"], b.get("eta")) for b in _itdb]
        if _ui_ncc != _db_ncc or _ui_it != _db_it:
            try:
                ds.save_plan(sku, po_batches, it_batches)
            except Exception as _ex:
                st.warning(f"Chưa lưu được kế hoạch: {_ex}")
        _po_ordered = sum(q for q, _e, p in po_batches if q and not p)
        _po_planned = sum(q for q, _e, p in po_batches if q and p)
        st.caption(f"In-transfer: **{transfer:,}u** · {sum(1 for q,_ in it_batches if q)} lô  |  "
                   f"NCC: **{_po_ordered:,}u** đã đặt"
                   + (f" + **{_po_planned:,}u** dự kiến" if _po_planned else ""))
        for i, (q, _e) in enumerate(it_batches):
            if q and _e < datetime.date.today():
                st.warning(f"⚠️ Lô {i+1} In-transfer: ngày vào ({_e:%d/%m/%y}) ĐÃ QUA — kiểm hàng.")
        for i, (q, _e, p) in enumerate(po_batches):
            if q and not p and _e < datetime.date.today():
                st.warning(f"⚠️ Lô {i+1} NCC: ETA ({_e:%d/%m/%y}) ĐÃ QUA — kiểm hàng về / cập nhật lại.")
        avail_now = fba+reserved+transfer+awd
        st.metric("Bán được ngay (FBA+Reserved)", f"{fba+reserved:,}", help=f"Tổng gồm đang về: {avail_now:,}")
        if sd.get("velocity_sb"):
            _dl = sd.get("days_left_sb")
            st.caption(f"Sellerboard: velocity {sd['velocity_sb']}/ngày"
                       + (f" · còn ~{int(_dl)} ngày tồn (Sellerboard ước tính)" if _dl else ""))
        if sd and fba+reserved == 0:
            st.warning("Bán-được-ngay (FBA+Reserved) = 0 → cháy hàng, chờ lô đang về.")

    st.divider(); st.header("Forecast")
    method = st.selectbox("Phương pháp (seed Total unit)", list(FC_NOTES.keys()))
    with st.popover("❓ Giải thích các phương pháp dự báo", width="stretch"):
        st.markdown("#### Các phương pháp dự báo")
        for _n, _d in FC_NOTES.items():
            st.markdown(f"**{_n}**  \n{_d}")

    # ── External method (Market OE / Đối thủ SellerSprite): driver + report (gán inline per SKU/nguồn) ──
    # load bọc @st.cache_data (fetch 1 lần/30′) + try/except → Supabase chậm/timeout thì lùi WMA, KHÔNG sập.
    market_seas = None
    _ext = method.startswith("Market") or method.startswith("Đối thủ")
    if _ext:
        mkt_source = "sellersprite" if method.startswith("Đối thủ") else "amazon_oe"
        driver_mkt = None
        if mkt_source == "amazon_oe":
            driver_mkt = st.radio("Driver", ["SV×CR (mua)", "SV (search)"], horizontal=True,
                                  help="SV×CR = cầu mua (khuyến nghị); SV = lượng tìm kiếm thô")
        else:
            st.caption("Driver: **Sales (units) đối thủ** (ASIN lẻ)")
        try:
            reports = load_reports(mkt_source)
            labels = {r["niche"]: (r.get("label") or r["niche"]) for r in reports}
            cur_map = load_sku_report(sku, mkt_source)
        except Exception as _e:
            labels, cur_map = {}, {}
            st.warning(f"⚠️ Chưa đọc được report (Supabase chậm/timeout) → tạm dùng WMA. Lỗi: {_e}")
        if mkt_source == "amazon_oe":
            with st.expander("⬆️ Nạp Purchase Intent CSV"):
                up = st.file_uploader("CSV export từ Opportunity Explorer", type="csv", key=f"mkt_up_{sku}")
                if up is not None:
                    niche_u, months_u = ds.parse_purchase_intent_csv(up.getvalue().decode("utf-8", "ignore"))
                    if niche_u and months_u:
                        if st.button(f"Nạp '{niche_u}' · {len(months_u)} tháng", key=f"mkt_save_{sku}"):
                            ds.upsert_market_report(niche_u, months_u)
                            load_reports.clear(); load_market_months.clear(); st.rerun()
                    else:
                        st.error("CSV không đúng định dạng Purchase Intent Trends.")
        else:
            st.caption("ℹ️ Report đối thủ hiện nạp qua SQL. Thêm đối thủ mới → báo tôi (từ file SellerSprite).")
        opts = list(labels.keys())
        if not opts:
            st.warning(f"Chưa có report nguồn '{mkt_source}'.")
        else:
            _di = opts.index(cur_map["niche"]) if cur_map.get("niche") in opts else 0
            sel = st.selectbox("Report cho SKU này", opts, index=_di,
                               format_func=lambda n: labels.get(n, n))
            if sel and sel != cur_map.get("niche"):
                try:
                    ds.save_sku_report(sku, sel, mkt_source); load_sku_report.clear()
                    st.caption("✓ đã gán report cho SKU")
                except Exception as _e:
                    st.warning(f"Chưa lưu mapping: {_e}")
            try:
                months_m = load_market_months(sel, mkt_source)
            except Exception as _e:
                months_m = []
                st.warning(f"⚠️ Chưa đọc được số tháng (timeout) → tạm WMA. Lỗi: {_e}")
            if months_m:
                if mkt_source == "sellersprite":
                    vals = [float(m.get("sales_units") or 0) for m in months_m]; drv = "Sales đối thủ"
                else:
                    vals = [(m["search_volume"] * m["conv_rate"]) if driver_mkt.startswith("SV×CR")
                            else m["search_volume"] for m in months_m]; drv = driver_mkt
                market_seas = seasonal_factors([m["month"] for m in months_m], vals)
                st.caption(f"Dùng **{labels.get(sel, sel)}** · {drv} · {len(months_m)} tháng")
            else:
                st.warning("Report rỗng.")

    # (method Root: pick root + trọng số chuyển xuống "lưới hiện tại" ở trang chính — trực quan hơn)

    _fc1, _fc2, _fc3 = st.columns(3)
    growth = _fc1.number_input("Δ %/tuần", -100.0, 500.0, 0.0, step=5.0, help="overlay tăng/giảm mỗi tuần")
    fut_price_in = _fc2.number_input("Giá BQ ($)", 0.0, value=0.0, step=0.5, help="0 = TB 4 tuần gần")
    fut_tacos = _fc3.number_input("TACoS %", 0.0, 200.0, 0.0, step=1.0, help="0 = TB 4 tuần gần")
    show_insample = st.checkbox("Hiện 'Dự báo (in-sample)'", value=True,
                                help="Đường/dòng mà phương pháp 'dự' cho quá khứ — để so với bán thực. Tắt nếu rối.")
    with st.expander("🔁 Restock — khi nào đặt, đặt bao nhiêu", expanded=False):
        st.caption("Lead time = ngày từ lúc đặt tới khi vào bán được. Target = muốn luôn đủ hàng bán bao nhiêu ngày. "
                   "→ ra 'Đặt ~ Xu' và 'phải đặt trước ngày…'")
        # Lead time theo PRODUCT STYLE: prefill từ style của SKU, sửa → 💾 lưu cho CẢ style.
        _style = None
        if sku:
            try:
                _style = (load_product(sku) or {}).get("style")
            except Exception:
                _style = None
        _saved_lt = None
        if _style:
            try:
                _saved_lt = ds.load_style_lead_time(_style)
            except Exception:
                _saved_lt = None
        _lt_def = int(_saved_lt) if _saved_lt is not None else 45
        r1, r2, r3 = st.columns(3)
        lead_time = r1.number_input("Lead (ngày)", 0, value=_lt_def, step=5, key=f"lt_{sku}",
                                    help="Ngày từ lúc đặt tới khi vào bán được.")
        target_cover = r2.number_input("Target (ngày)", 0, value=60, step=5,
                                       help="Muốn luôn đủ hàng bán bao nhiêu ngày.")
        buffer_days = r3.number_input("Buffer (ngày)", 0, value=14, step=5,
                                      help="Hàng dự phòng — đệm bán nhanh/lô về trễ. "
                                           "Safety = buffer × velocity; Reorder = lead × velocity + Safety.")
        if _style:
            st.caption(f"⏱ Lead time theo **style: {_style}** (dùng chung mọi SKU cùng style).")
            if lead_time != _lt_def and st.button(f"💾 Lưu lead time {int(lead_time)}d cho style này",
                                                  key=f"savelt_{_style}"):
                try:
                    ds.save_style_lead_time(_style, lead_time); st.success("✓ đã lưu lead time cho style")
                except Exception as _e:
                    st.error(f"Lưu lỗi: {_e}")
        else:
            st.caption("SKU chưa có product_style_mkt → lead time dùng tạm, không lưu theo style.")

if not sku:
    st.info("Nhập SKU ở thanh bên để bắt đầu."); st.stop()
try:
    full = load_weekly(sku)
    info = load_product(sku)
except Exception as _e:
    st.error("⏳ **Supabase đang chậm/timeout** (backend quá tải, không phải lỗi SKU). "
             "Đã tự thử lại vài lần. **Chờ vài giây rồi bấm lại / đổi SKU lại** — số bán sẽ hiện khi backend hồi.")
    st.caption(f"Chi tiết: {type(_e).__name__}: {_e}")
    st.stop()
if full.empty:
    st.error(f"Không có dữ liệu số bán cho SKU `{sku}`."); st.stop()
full["wk"] = pd.to_datetime(full["wk"]); full = full.sort_values("wk").reset_index(drop=True)
_idx = pd.date_range(full["wk"].min(), full["wk"].max(), freq="7D")
full = full.set_index("wk").reindex(_idx).rename_axis("wk").reset_index()
for _c in ["units", "ppc_units", "org_units", "sales", "spend"]:
    full[_c] = pd.to_numeric(full[_c], errors="coerce").fillna(0)
today = pd.Timestamp(datetime.date.today())
full["partial"] = (full["wk"] <= today) & (today < full["wk"] + pd.Timedelta(days=DAYS))
full["price"] = full["sales"]/full["units"].replace(0, pd.NA)
full["tacos"] = full["spend"]/full["sales"].replace(0, pd.NA)*100
yoy_u = yoy_map(full, "units"); yoy_s = yoy_map(full, "spend")
yoy_sales = yoy_map(full, "sales"); yoy_price = yoy_map(full, "price")
comp = full[~full["partial"]]
hist = comp.tail(n_hist).reset_index(drop=True)

st.markdown(f"**{sku}** · `{info.get('asin','?')}` · {info.get('product_name','?')} · "
            f"{info.get('brand','?')} / {info.get('product_line','?')} · {info.get('status','?')}")
st.caption(f"Số bán: Supabase (MV refresh hằng ngày) · Tồn kho: Sellerboard (Supabase) as-of {sd.get('as_of','?')} · "
           "data tự cập nhật, không cần bấm nút.")
if not sd:
    st.warning("⏳ **SKU này chưa có trong snapshot tồn kho** (ads.sellerboard_stock). "
               "Có thể là SKU mới / ngừng bán / chưa sync đợt gần nhất. "
               "Số bán & forecast bên dưới vẫn đúng; phần tồn kho/restock đang tạm để 0.")

# ── ② Lưới root HIỆN TẠI (chỉ khi method = Root): pick root → hiện data (chỉ xem) → feed forecast ──
# Data gốc nhập ở KHO (expander đầu trang); đây chỉ hiện các root đã PICK cho SKU này + trọng số (sửa được).
# market_seas đã khởi tạo ở sidebar (None + set cho Market/Đối thủ); Root dời pick xuống đây nên set tại chỗ.
if method.startswith("Root"):
    st.markdown("### 🌱 Root purchases cho SKU này")
    try:
        _rd_all = load_root_demand()
        _cur_sr = load_sku_roots(sku)
    except Exception as _e:
        _rd_all, _cur_sr = [], []
        st.warning(f"⚠️ Chưa đọc được kho root (Supabase chậm?) → forecast tạm dùng WMA. Lỗi: {_e}")
    _root_names = sorted({d["root"] for d in _rd_all})
    if not _root_names:
        st.info("Kho root đang trống → mở **📊 KHO root purchases** ở đầu trang để nhập data gốc.")
    else:
        _cur_names = [c["root"] for c in _cur_sr if c["root"] in _root_names]
        _cur_w = {c["root"]: float(c.get("weight", 1) or 1) for c in _cur_sr}
        sel_roots = st.multiselect("Pick root (ra đơn chính của SKU này)", _root_names, default=_cur_names,
                                   help="Chọn các root → data của chúng hiện ở lưới dưới + feed forecast.")
        if not sel_roots:
            st.info("Chưa pick root nào → forecast tạm dùng WMA 3 tuần cuốn chiếu.")
        else:
            # Bảng nhập TRỌNG SỐ = tỷ lệ đóng góp đơn của root cho SKU (1 dòng/root, sửa cột Trọng số).
            # Chỉ TỶ LỆ quan trọng (1.5 : 1 = 3 : 2). Gộp = chuẩn-hoá mỗi root rồi ×trọng số (combine_root_series).
            _wdf = pd.DataFrame([{"Root": rt, "Trọng số (đóng góp đơn)": float(_cur_w.get(rt, 1.0))}
                                 for rt in sel_roots])
            _wed = st.data_editor(
                _wdf, width="stretch", hide_index=True, key=f"root_w_{sku}", disabled=["Root"],
                column_config={"Trọng số (đóng góp đơn)": st.column_config.NumberColumn(
                    "Trọng số (đóng góp đơn)", min_value=0.0, step=0.5, format="%.2f",
                    help="Tỷ lệ đơn SKU này ra từ root đó (vd 5x7=1.5, không-size=1). Chỉ tỷ lệ quan trọng.")})
            weights = {str(r["Root"]): float(r["Trọng số (đóng góp đơn)"] or 0) for _, r in _wed.iterrows()}
            _grid = {}
            for d in _rd_all:
                if d["root"] in sel_roots:
                    _grid.setdefault((d["root"], int(d["year"])), {})[f"{int(d['month']):02d}"] = d.get("purchases")
            _rows = [{"Root": rt, "Năm": yr, **{mc: _grid[(rt, yr)].get(mc) for mc in MONTH_COLS}}
                     for (rt, yr) in sorted(_grid.keys())]
            if _rows:
                st.dataframe(pd.DataFrame(_rows, columns=["Root", "Năm"] + MONTH_COLS),
                             width="stretch", hide_index=True,
                             column_config={"Năm": st.column_config.NumberColumn("Năm", format="%d"),
                                            **{mc: st.column_config.NumberColumn(mc, format="%d") for mc in MONTH_COLS}})
                st.caption("Bảng dưới **chỉ xem** (số từ kho) — sửa purchases thì vào **📊 KHO root purchases** đầu trang. "
                           "Forecast = chuẩn-hoá mỗi root rồi gộp theo **trọng số** ở bảng trên.")
            if st.button("💾 Lưu pick + trọng số cho SKU", key=f"save_roots_{sku}"):
                try:
                    ds.save_sku_roots(sku, [{"root": rt, "weight": w} for rt, w in weights.items()])
                    load_sku_roots.clear(); st.success("✓ đã lưu pick + trọng số")
                except Exception as _e:
                    st.error(f"Lưu lỗi: {_e}")
            _months_r, _vals_r = ds.combine_root_series(_rd_all, weights)
            if _months_r:
                market_seas = seasonal_factors(_months_r, _vals_r)
                st.caption(f"✅ Forecast theo **{len(sel_roots)} root** · {len(_months_r)} tháng (gộp trọng số).")
            else:
                st.warning("Các root đã pick chưa có số purchases trong kho → forecast tạm WMA.")

def tail_mean(col, src=comp):
    s = src[col].dropna().tail(4); return float(s.mean()) if len(s) else 0.0
base_p = fut_price_in if fut_price_in > 0 else tail_mean("price")
base_t = fut_tacos if fut_tacos > 0 else tail_mean("tacos")
r_now = r_ly = 0.0
for _, r in comp.tail(3).iterrows():
    lv = yoy_u.get(r["wk"].strftime("%Y-%m-%d"))
    if lv and pd.notna(lv): r_now += r["units"]; r_ly += lv
yoy_ratio = (r_now/r_ly) if r_ly else None

def _sunday(d): return d - datetime.timedelta(days=(d.weekday()+1) % 7)
cur_wk = pd.Timestamp(_sunday(datetime.date.today()))
fut_dates = [cur_wk + i*pd.Timedelta(days=DAYS) for i in range(n_fut)]
# Tuần HIỆN TẠI (cột cam) = run-rate theo NGÀY CÓ DATA: units đã bán ÷ số ngày có data × 7.
# "số ngày có data" = (ngày data mới nhất − Chủ nhật đầu tuần + 1), KHÔNG phải ngày lịch (số bán trễ 1-2 ngày).
# Tính TRƯỚC forecast rồi truyền cur_seed → WMA cuốn chiếu dùng đúng giá trị tuần hiện tại cho các tuần sau.
try:
    _sales_asof = load_sales_asof()
except Exception:
    _sales_asof = None
_curw_units = float(full.loc[full["wk"] == cur_wk, "units"].iloc[0]) if (full["wk"] == cur_wk).any() else 0.0
_days_data = ((_sales_asof - cur_wk.date()).days + 1) if _sales_asof else 0
runrate_units = None
if _days_data >= 1 and _curw_units > 0:
    _days_data = min(_days_data, DAYS)
    runrate_units = round(_curw_units / _days_data * DAYS)
fc_units, fc_note = forecast(method, comp, fut_dates, yoy_u, yoy_ratio, growth,
                             cur_seed=runrate_units, market_seas=market_seas)
fut_labels = [pd.Timestamp(d).strftime(LABEL) for d in fut_dates]

# Backcast in-sample: units mà method này "dự" cho các tuần LỊCH SỬ (mốc = tuần trọn gần nhất)
# → đặt cạnh "Bán thực" để xem quá khứ lệch nhiều không (forecast KHÔNG đổi).
anchor_units = float(comp["units"].iloc[-1]) if len(comp) else 0.0
anchor_date = comp["wk"].iloc[-1] if len(comp) else cur_wk
bc_units = backcast(method, comp, list(hist["wk"]), yoy_u, yoy_ratio,
                    market_seas=market_seas, anchor_units=anchor_units, anchor_date=anchor_date)
method_implied = {}
for _w, _v in zip(hist["wk"], bc_units):
    if _v is not None:
        method_implied[pd.Timestamp(_w).strftime("%Y-%m-%d")] = _v

# ── Lưới tương lai (1 bảng, sửa được) + unit/ngày
st.markdown("### ✏️ Lưới tương lai — sửa được")
st.info("**" + method + "** — " + FC_NOTES[method])
if fc_note: st.warning("⚠️ " + fc_note)
if runrate_units is not None:
    st.caption(f"ℹ️ **Tuần hiện tại (cột cam) = run-rate**: {int(_curw_units)} u đã bán ÷ {_days_data} ngày có data "
               f"× 7 = **{runrate_units} u** (ngày tính theo data mới nhất {_sales_asof:%d/%m}, không phải ngày lịch). "
               f"Các tuần sau theo {method}.")
_cur = full[full["wk"] == cur_wk]
cur_price = float(_cur["sales"].iloc[0]/_cur["units"].iloc[0]) if (len(_cur) and _cur["units"].iloc[0] > 0) else base_p
prices = [cur_price] + [base_p]*(n_fut-1)
seed = pd.DataFrame(
    [[f"{int(v)}" for v in fc_units],
     [f"{p:.2f}" for p in prices],
     [f"{fc_units[i]*prices[i]*base_t/100:.0f}" for i in range(n_fut)],
     [""]*n_fut],
    index=["Total unit", "Giá ($)", "Spend ($)", "Note"], columns=fut_labels)
ed_key = f"ed|{sku}|{n_fut}|{method}|{growth}|{base_p:.2f}|{base_t:.2f}|{cur_price:.2f}"
fut_edit = st.data_editor(seed, width="stretch", key=ed_key)
def num(row, i):
    try: return float(str(fut_edit.iloc[row, i]).replace(",", "") or 0)
    except Exception: return 0.0
uday = pd.DataFrame([[f"{num(0,i)/DAYS:.1f}" for i in range(n_fut)]], index=["unit/ngày"], columns=fut_labels)
st.dataframe(uday, width="stretch")

# ── chiếu tương lai
remain = {"FBA": float(fba), "Reserved": float(reserved), "In-transfer": 0.0, "AWD": 0.0,
          "NCC1": 0.0, "NCC2": 0.0, "NCC3": 0.0}
incoming_soon = {"AWD": float(awd)}   # AWD vào sau arrive_wk tuần; In-transfer theo ngày từng lô; Khác đã bỏ
order = ["FBA", "Reserved", "In-transfer", "AWD", "NCC1", "NCC2", "NCC3"]
proj = []; stockout = None
for i, d in enumerate(fut_dates):
    tot = num(0, i); price = num(1, i); spd = num(2, i); note = str(fut_edit.iloc[3, i] or "")
    if i == int(arrive_wk):
        for nm, q in incoming_soon.items(): remain[nm] += q
    for (_bq, _be) in it_batches:                   # mỗi lô In-transfer về ở tuần chứa NGÀY của nó (gộp 1 layer)
        if _bq and d.date() <= _be < (d+pd.Timedelta(days=DAYS)).date():
            remain["In-transfer"] += _bq
    for _bi, (_bq, _be, _bp) in enumerate(po_batches):   # mỗi lô NCC về ở tuần chứa ETA (dự kiến vẫn cộng)
        if _bq and d.date() <= _be < (d+pd.Timedelta(days=DAYS)).date():
            remain[f"NCC{_bi+1}"] += _bq
    # TỒN ĐẦU TUẦN = sau khi cộng hàng về, TRƯỚC khi trừ bán tuần này → hiển thị (chart + lưới).
    # NOW sẽ hiện đúng tồn hiện tại (FBA+Reserved), không phải số đã trừ bán tuần hiện tại.
    start_layers = {nm: max(remain[nm], 0.0) for nm in order}
    start_total = max(sum(remain.values()), 0.0)
    total_before = sum(remain.values()); sold = tot
    for nm in order:
        take = min(remain[nm], sold); remain[nm] -= take; sold -= take
    if sold > 0 and stockout is None:
        frac = total_before/tot if tot else 0; stockout = (d+pd.Timedelta(days=DAYS*frac)).date()
    rec = dict(wk=d, units=tot, sales=tot*price, price=price, spend=spd,
               tacos=(spd/(tot*price)*100 if tot*price else np.nan), note=note,
               total_rem=start_total)
    for nm in order: rec["L_"+nm] = start_layers[nm]
    proj.append(rec)
proj_df = pd.DataFrame(proj)
for _w, _v in zip(proj_df["wk"], proj_df["units"]):
    method_implied[pd.Timestamp(_w).strftime("%Y-%m-%d")] = float(_v)

sellable_now = fba + reserved
base_v = tail_mean("units")/DAYS
so = stockout or (datetime.date.today()+datetime.timedelta(days=round(avail_now/base_v)) if base_v else None)
days_cover = (so - datetime.date.today()).days if so else None
reorder_by = (so - datetime.timedelta(days=lead_time)) if so else None
need_qty = max(0, round(target_cover*base_v - avail_now))
k = st.columns(5)
k[0].metric("Velocity gần", f"{base_v:.1f} u/ngày")
k[1].metric("Bán được ngay", f"{sellable_now:,}", help="FBA + Reserved (bán được ngay)")
k[2].metric("Days of cover", f"{days_cover} ngày" if days_cover is not None else "—",
            help="tới ngày hết hàng (đã tính lô đang về)")
k[3].metric("Dự kiến hết hàng", so.strftime("%d/%m/%Y") if so else "còn hàng")
k[4].metric(f"Đặt ~ (phủ {target_cover}d)", f"{need_qty:,} u",
            help=f"Đặt trước {reorder_by.strftime('%d/%m/%Y')}" if reorder_by else None)

c1, c2, c3 = st.columns([1, 1, 2])
unit_mode = c1.selectbox("▾ Unit", ["Gộp", "Tách PPC+Organic"])
stock_mode = c2.selectbox("▾ Tồn kho", ["Gọn (tổng còn lại)", "Chi tiết các lớp"])
anchor = c3.date_input("Mốc TACoS lũy kế", value=hist["wk"].min().date())

tl = pd.concat([hist[["wk", "spend", "sales"]], proj_df[["wk", "spend", "sales"]]], ignore_index=True).sort_values("wk")
a_ts = pd.Timestamp(anchor); tl["w"] = tl["wk"] >= a_ts
tl["cs"] = (tl["spend"]*tl["w"]).cumsum(); tl["cv"] = (tl["sales"]*tl["w"]).cumsum()
tl["tc"] = tl["cs"]/tl["cv"].replace(0, pd.NA)*100
cum = {pd.Timestamp(w).strftime("%Y-%m-%d"): v for w, v in zip(tl["wk"], tl["tc"])}

# ── LƯỚI HEATMAP
def fval(v, kind):
    try:
        if v is None or pd.isna(v): return None
    except Exception: pass
    return float(v)
def ftxt(v, kind):
    if v is None: return ""
    if kind == "int": return f"{v:,.0f}"
    if kind == "$":   return f"${v:,.2f}"
    if kind == "$0":  return f"${v:,.0f}"
    if kind == "%":   return f"{v:.1f}%"
    return str(v)
def heat(v, lo, hi, base=(31, 78, 121)):
    if v is None or hi <= lo: return ""
    t = max(0, min(1, (v-lo)/(hi-lo)))
    r = int(255+(base[0]-255)*t); g = int(255+(base[1]-255)*t); b = int(255+(base[2]-255)*t)
    fgc = "#fff" if t > 0.6 else "#222"
    return f"background:rgb({r},{g},{b});color:{fgc}"

def gv_units(rec, where, wk): return fval(rec.get("units"), "int")
def gv_ly_u(rec, where, wk): return fval(yoy_u.get(wk), "int")
def gv_spend(rec, where, wk): return fval(rec.get("spend"), "$0")
def gv_ly_s(rec, where, wk): return fval(yoy_s.get(wk), "$0")
def gv_price(rec, where, wk): return fval(rec.get("price"), "$")
def gv_ly_price(rec, where, wk): return fval(yoy_price.get(wk), "$")
def gv_sales(rec, where, wk): return fval(rec.get("sales"), "$0")
def gv_ly_sales(rec, where, wk): return fval(yoy_sales.get(wk), "$0")
def gv_tacos(rec, where, wk): return fval(rec.get("tacos"), "%")
def gv_cum(rec, where, wk): return fval(cum.get(wk), "%")
def gv_rem(rec, where, wk): return fval(rec.get("total_rem"), "int") if where == "fut" else None
def gv_layer(nm):
    return lambda rec, where, wk: (fval(rec.get("L_"+nm), "int") if where == "fut" else None)
def gv_ppc(rec, where, wk): return fval(rec.get("ppc_units"), "int") if where == "past" else None
def gv_org(rec, where, wk): return fval(rec.get("org_units"), "int") if where == "past" else None
def gv_method(rec, where, wk): return fval(method_implied.get(wk), "int")

rows = [("Tổng tồn còn lại", gv_rem, "int", "stock")]
active = [nm for nm, q in [("FBA", fba), ("Reserved", reserved), ("In-transfer", transfer),
                           ("AWD", awd)] if q > 0]
active += [f"NCC{i+1}" for i, (q, _e, _p) in enumerate(po_batches) if q]
# nhãn NCC động: lô dự kiến (chưa đặt) gắn hậu tố "(dự kiến)"
ncc_label = {}
for i in range(3):
    _bb = po_batches[i] if i < len(po_batches) else None
    _pp = bool(_bb[2]) if (_bb and len(_bb) > 2) else False
    ncc_label[f"NCC{i+1}"] = f"NCC lô {i+1}" + (" (dự kiến)" if _pp else "")
if stock_mode.startswith("Chi tiết"):
    nmp = {"FBA": "FBA", "Reserved": "Reserved", "In-transfer": "In-transfer", "AWD": "AWD", **ncc_label}
    for nm in order:
        if nm in active: rows.append(("  • "+nmp[nm], gv_layer(nm), "int", "stock"))
rows.append(("Total unit — hiện tại", gv_units, "int", "unit"))
if unit_mode.startswith("Tách"):
    rows += [("  • PPC unit", gv_ppc, "int", "unit"), ("  • Organic unit", gv_org, "int", "unit")]
if show_insample and any(v is not None for v in bc_units):
    rows.append(("Dự báo (in-sample)", gv_method, "int", "unit"))
rows.append(("Total unit — năm ngoái", gv_ly_u, "int", "unit"))
rows += [("Total sales — hiện tại", gv_sales, "$0", "sales"),
         ("Total sales — năm ngoái", gv_ly_sales, "$0", "sales"),
         ("Spend — hiện tại", gv_spend, "$0", "spend"),
         ("Spend — năm ngoái", gv_ly_s, "$0", "spend"),
         ("TACoS kỳ", gv_tacos, "%", "tacos"),
         ("TACoS lũy kế", gv_cum, "%", "tacos"),
         ("Giá BQ — hiện tại", gv_price, "$", "noheat"),
         ("Giá BQ — năm ngoái", gv_ly_price, "$", "noheat")]

labels_all = list(hist["wk"]) + list(proj_df["wk"])
recs_all = [("past", r) for _, r in hist.iterrows()] + [("fut", r) for _, r in proj_df.iterrows()]
grp_vals = {}
cellcache = {}
for disp, gv, kind, grp in rows:
    for (where, rec) in recs_all:
        wk = pd.Timestamp(rec["wk"]).strftime("%Y-%m-%d")
        v = gv(rec, where, wk); cellcache[(disp, wk)] = (v, kind)
        if v is not None: grp_vals.setdefault(grp, []).append(v)
grp_lo = {g: min(v) for g, v in grp_vals.items()}; grp_hi = {g: max(v) for g, v in grp_vals.items()}

past_labels = [pd.Timestamp(r["wk"]).strftime(LABEL)+("*" if r["partial"] else "") for _, r in hist.iterrows()]
th_past = "".join(f'<th>{l}</th>' for l in past_labels)
th_fut = "".join(f'<th class="{"cur sep" if i == 0 else "fu"}">{l}</th>' for i, l in enumerate(fut_labels))
html = ['<style>',
        '.ipwrap{overflow-x:auto;max-width:100%;border:1px solid #d9d9d9}',
        '.ipg{border-collapse:collapse;font-size:12px;font-family:Segoe UI,Arial}',
        '.ipg td,.ipg th{border:1px solid #e3e3e3;padding:3px 7px;text-align:right;white-space:nowrap}',
        '.ipg th{background:#f2f2f2;position:sticky;top:0}.ipg th.fu{background:#1f4e79;color:#fff}'
        '.ipg th.cur{background:#c47f17;color:#fff}',
        '.ipg td.m,.ipg th.m{text-align:left;font-weight:600;background:#fafafa;position:sticky;left:0;z-index:2}',
        '.ipg th.m{z-index:3}.ipg td.sep,.ipg th.sep{border-left:2px solid #1f4e79}',
        '</style><div class="ipwrap"><table class="ipg"><thead><tr><th class="m">chỉ số \\ tuần</th>',
        th_past, th_fut, '</tr></thead><tbody>']
for disp, gv, kind, grp in rows:
    lo, hi = grp_lo.get(grp, 0), grp_hi.get(grp, 0)
    tds = [f'<td class="m">{disp}</td>']
    for col, (where, rec) in enumerate(recs_all):
        wk = pd.Timestamp(rec["wk"]).strftime("%Y-%m-%d")
        v, _ = cellcache[(disp, wk)]
        sep = ' sep' if (where == "fut" and rec["wk"] == proj_df["wk"].iloc[0]) else ''
        style = heat(v, lo, hi) if grp != "noheat" else ""
        tds.append(f'<td class="{sep.strip()}" style="{style}">{ftxt(v, kind)}</td>')
    html.append("<tr>"+"".join(tds)+"</tr>")
html.append("</tbody></table></div>")
st.markdown("### Lưới chỉ số × thời gian (heatmap theo dòng)")
st.caption("Tuần CN→CN · history = tuần TRỌN · header CAM = tuần hiện tại (điểm giao thoa) · header XANH = forecast · "
           "heatmap theo nhóm (nay & năm ngoái cùng thang); Giá BQ không heatmap · cuộn ngang, cột chỉ số dính trái")
st.markdown("".join(html), unsafe_allow_html=True)

st.markdown("### Khuyến nghị restock")
c = st.columns(3)
c[0].metric("Hết hàng (chiếu)", stockout.strftime("%d/%m/%Y") if stockout else "còn hàng toàn kỳ")
c[1].metric("Phải đặt trước", reorder_by.strftime("%d/%m/%Y") if reorder_by else "—")
c[2].metric(f"Đặt ~ phủ {target_cover}d", f"{need_qty:,} u")

# ── CHARTS
st.markdown("### Biểu đồ (có forecast)")
# Tick mức ngang + nút giải thích — để NGAY TRÊN chart cho dễ nhìn.
_lc1, _lc2, _lc3, _lc4, _lc5 = st.columns([1, 1, 1, 1.4, 1.4])
show_reorder = _lc1.checkbox("Reorder", value=True, help="= (lead_time + buffer) × velocity. Chạm mức này → đặt ngay.")
show_safety = _lc2.checkbox("Safety", value=True, help="= buffer × velocity. Mức đệm tối thiểu.")
show_ideal = _lc3.checkbox("Ideal", value=False,
                           help="= Target cover × velocity. Mặc định tắt vì hay TRÙNG Reorder khi Target ≈ lead+buffer; "
                                "bật khi Target cover dài hơn (mùa cao điểm).")
show_ly_sales = _lc4.checkbox("Bán năm ngoái", value=False,
                              help="Đường xám liền = units bán cùng kỳ NĂM NGOÁI (để so sánh nhịp).")
with _lc5.popover("❓ Giải thích", width="stretch"):
    st.markdown(
        "#### Chỉ số & cách tính\n"
        "- **Velocity (bán/ngày)** = TB units bán **4 tuần trọn gần nhất** ÷ 7.\n"
        "- **Days of cover** = số ngày bán hết tồn **bán-được-ngay + đang về** (theo velocity).\n"
        "- **Safety Stock** (mức đỏ) = `Buffer × velocity` — đệm phòng bán nhanh/về trễ, muốn luôn còn.\n"
        "- **Reorder Point** (mức vàng) = `lead_time × velocity + Safety` — tồn chạm mức này → **đặt ngay**; "
        "khi lô mới về vừa tụt tới ~Safety, không cháy hàng.\n"
        "- **Ideal / Target** (mức xanh) = `Target cover × velocity` — mức tồn mục tiêu 'đặt đầy tới'.\n"
        "- **Đặt ~ (phủ Xd)** = `Target cover × velocity − tồn hiện có`.\n\n"
        "#### Mốc dọc trên Forecast Chart\n"
        "- **NOW (ngày)** = tuần hiện tại (điểm giao thoa thực↔forecast).\n"
        "- **Reorder (ngày)** = ngày **phải đặt hàng trước** = ngày hết hàng − lead_time "
        "(đặt muộn hơn thì lô mới về không kịp).\n"
        "- **Out of stock (ngày)** = ngày **dự kiến hết hàng** (tồn chiếu về 0 theo số bán forecast, đã tính lô đang về).\n\n"
        "*Tồn trên chart = tồn ĐẦU tuần (trước khi trừ bán tuần đó); trừ dần FBA→Reserved→In-transfer→AWD→NCC.*"
    )
px = hist["wk"]; fx = proj_df["wk"]
_allx = list(px)+list(fx); _tv = _allx[::2]
def xfmt(fig):
    fig.update_xaxes(tickmode="array", tickvals=_tv,
                     ticktext=[pd.Timestamp(d).strftime("%d/%m/%y") for d in _tv], tickangle=-45,
                     range=[_allx[0]-pd.Timedelta(days=3), _allx[-1]+pd.Timedelta(days=3)])
    return fig
def line(fig, x, y, name, dash=None, color=None, fmt="{:.0f}", lab="all"):
    txt = [(fmt.format(v) if (pd.notna(v) and (lab == "all" or (lab == "alt" and i % 2 == 0))) else "")
           for i, v in enumerate(y)]
    fig.add_trace(go.Scatter(x=x, y=y, name=name, mode="lines+markers+text",
        text=txt, textposition="top center", textfont=dict(size=9), line=dict(dash=dash, color=color)))
def nowline(fig): fig.add_vline(x=cur_wk, line_dash="dash", line_color="#c47f17")
def ly_trace(fig, m, name):
    fig.add_trace(go.Scatter(x=list(px)+list(fx),
        y=[m.get(pd.Timestamp(d).strftime("%Y-%m-%d")) for d in list(px)+list(fx)],
        name=name, mode="lines", line=dict(dash="dot", color="#b0b0b0")))

LAYER_C = {"FBA": "#1f4e79", "Reserved": "#5b9bd5", "In-transfer": "#70ad47", "AWD": "#ffc000",
           "Khác": "#a5a5a5", "NCC1": "#c55a11", "NCC2": "#e8873c", "NCC3": "#f4b183"}
def vmark(fig, x, color, text, y=1.0):
    xs = pd.Timestamp(x); fig.add_vline(x=xs, line_color=color, line_dash="dash")
    fig.add_annotation(x=xs, y=y, yref="paper", text=text, showarrow=False, yanchor="bottom",
                       font=dict(color=color, size=10))
figs = go.Figure()
# Từng lớp tồn = đường có MARKER, vẫn xếp chồng + PHỦ MÀU xuống trục X (stackgroup fill); hover ra số.
for nm in order:
    if proj_df["L_"+nm].abs().sum() > 0:
        figs.add_trace(go.Scatter(x=fx, y=proj_df["L_"+nm], name=ncc_label.get(nm, nm), mode="lines+markers", stackgroup="one",
            line=dict(width=1.2, color=LAYER_C[nm]), marker=dict(size=5, color=LAYER_C[nm]),
            hovertemplate=f"{ncc_label.get(nm, nm)} (còn đầu tuần): %{{y:,.0f}}u<extra></extra>"))
figs.add_trace(go.Scatter(x=px, y=hist["units"], name="Bán (thực)", yaxis="y2",
    mode="lines+markers", line=dict(color="#222", width=2),
    hovertemplate="Bán thực: %{y:,.0f}u<extra></extra>"))
figs.add_trace(go.Scatter(x=[px.iloc[-1]]+list(fx), y=[hist["units"].iloc[-1]]+list(proj_df["units"]),
    name="Bán (dự báo)", yaxis="y2", mode="lines+markers", line=dict(color="#222", width=2, dash="dash"),
    hovertemplate="Bán dự báo: %{y:,.0f}u<extra></extra>"))
if show_ly_sales:   # Sales cùng kỳ NĂM NGOÁI (đường xám liền) — so sánh nhịp
    _lyx = list(px) + list(fx)
    _lyy = [yoy_u.get(pd.Timestamp(d).strftime("%Y-%m-%d")) for d in _lyx]
    figs.add_trace(go.Scatter(x=_lyx, y=_lyy, name="Bán năm ngoái", yaxis="y2",
        mode="lines", line=dict(color="#9e9e9e", width=2), connectgaps=False,
        hovertemplate="Bán năm ngoái: %{y:,.0f}u<extra></extra>"))
# Đường in-sample của method trên LỊCH SỬ (so với "Bán thực" → quá khứ lệch nhiều không)
if show_insample and any(v is not None for v in bc_units):
    figs.add_trace(go.Scatter(x=px, y=bc_units, name="Dự báo (in-sample)", yaxis="y2",
        mode="lines", line=dict(color="#e67e22", width=1.5, dash="dot"), connectgaps=False,
        hovertemplate="In-sample: %{y:,.0f}u<extra></extra>"))
# Mức ngang (stock-control chart): Ideal / Reorder / Safety — mỗi mức có ô tick hiện/ẩn ở sidebar.
tgt = target_cover*base_v              # Ideal / Target
safety_lv = buffer_days*base_v         # Safety Stock
reorder_lv = lead_time*base_v + safety_lv   # Reorder Point
_levels = []
if show_ideal and tgt > 0:
    _levels.append((f"Ideal (Target {target_cover}d)", tgt, "#2e7d32"))
if show_reorder and reorder_lv > 0:
    _levels.append(("Reorder Point", reorder_lv, "#f9a825"))
if show_safety and safety_lv > 0:
    _levels.append(("Safety Stock", safety_lv, "#c62828"))
for _lbl, _val, _col in _levels:
    figs.add_hline(y=_val, line_dash="dot", line_color=_col,
                   annotation_text=f"{_lbl} ≈ {_val:.0f}u", annotation_position="top left",
                   annotation_font=dict(color=_col, size=10))
vmark(figs, cur_wk, "#c47f17", f"NOW ({cur_wk:%d/%m/%y})")
if stockout: vmark(figs, stockout, "#c0392b", f"Out of stock ({stockout:%d/%m/%y})")
if reorder_by and pd.Timestamp(reorder_by) >= cur_wk: vmark(figs, reorder_by, "#e67e22", f"Reorder ({reorder_by:%d/%m/%y})", y=0.9)
# Thang trục: tồn ≤ 3× bán/tuần → KHÓA 2 trục cùng thang (so cột tồn vs line bán đúng tỉ lệ thật);
# tồn > 3× bán → để 2 trục riêng tự co (tránh đường bán bị dí sát đáy khi tồn quá lớn).
_sales_max = max(float(hist["units"].max() if len(hist) else 0),
                 float(proj_df["units"].max() if len(proj_df) else 0), 1.0)
_stock_max = float(proj_df["total_rem"].max() if len(proj_df) else 0)
_lvl_max = max([v for _, v, _ in _levels], default=0.0)   # để mức ngang không bị cắt
_yax = dict(title="Tồn còn lại (u)")
_yax2 = dict(title="Bán/tuần (u)", overlaying="y", side="right", showgrid=False)
if _stock_max <= 3*_sales_max:
    _cmax = max(_stock_max, _sales_max, _lvl_max) * 1.08
    _yax["range"] = [0, _cmax]; _yax2["range"] = [0, _cmax]
    _axnote = "2 trục CÙNG thang (tồn ≈ bán → so trực tiếp)"
else:
    _axnote = "2 trục RIÊNG thang (tồn ≫ bán)"
figs.update_layout(title="Forecast Chart",
                   height=430, margin=dict(t=40, b=10), legend=dict(orientation="h", y=-0.2),
                   hovermode="x unified", yaxis=_yax, yaxis2=_yax2)
st.plotly_chart(xfmt(figs), width="stretch")
st.caption(f"ℹ️ {_axnote}. Tồn (vùng màu, trục trái) vs Bán/tuần (line đen, trục phải) · "
           "mức ngang Ideal/Reorder/Safety bật/tắt ở sidebar · ❓ nút giải thích chỉ số trong sidebar.")

# Chuỗi tuần chung + helper lũy kế / năm-ngoái theo tuần (mốc từ ĐẦU KỲ = tuần hiển thị đầu)
_wkall = list(px) + list(fx)
_keys = [pd.Timestamp(d).strftime("%Y-%m-%d") for d in _wkall]
def _series_now(col):      # hist (thực) + proj (forecast) nối liền
    return list(hist[col]) + list(proj_df[col])
def _series_ly(m):         # năm ngoái theo tuần từ map
    return [m.get(k) for k in _keys]
def _cum(vals):
    return list(np.cumsum([float(v or 0) for v in vals]))

cc = st.columns(3)
with cc[0]:   # Total unit LŨY KẾ: hiện tại vs năm ngoái
    figu = go.Figure()
    figu.add_trace(go.Scatter(x=_wkall, y=_cum(_series_now("units")), name="Hiện tại",
        mode="lines+markers", line=dict(color="#1f4e79"),
        hovertemplate="Lũy kế nay: %{y:,.0f}u<extra></extra>"))
    figu.add_trace(go.Scatter(x=_wkall, y=_cum(_series_ly(yoy_u)), name="Năm ngoái",
        mode="lines", line=dict(color="#b0b0b0", dash="dot"),
        hovertemplate="Lũy kế năm ngoái: %{y:,.0f}u<extra></extra>"))
    nowline(figu)
    figu.update_layout(title="Total unit — lũy kế (từ đầu kỳ)", height=300, margin=dict(t=40, b=10),
                       hovermode="x unified", legend=dict(orientation="h", y=-0.3))
    st.plotly_chart(xfmt(figu), width="stretch")
with cc[1]:   # Spend lũy kế (CỘT, nay + năm ngoái) + TACoS lũy kế (ĐƯỜNG)
    figd = go.Figure()
    figd.add_trace(go.Bar(x=_wkall, y=_cum(_series_now("spend")), name="Spend nay (lũy kế)",
        marker_color="#2980b9", hovertemplate="Spend lũy kế nay: $%{y:,.0f}<extra></extra>"))
    figd.add_trace(go.Bar(x=_wkall, y=_cum(_series_ly(yoy_s)), name="Spend năm ngoái (lũy kế)",
        marker_color="#c9d8ea", hovertemplate="Spend lũy kế năm ngoái: $%{y:,.0f}<extra></extra>"))
    figd.add_trace(go.Scatter(x=_wkall, y=[cum.get(k) for k in _keys], name="TACoS lũy kế %",
        yaxis="y2", mode="lines", line=dict(color="#c0392b"),
        hovertemplate="TACoS lũy kế: %{y:.1f}%<extra></extra>"))
    nowline(figd)
    figd.update_layout(title="Spend lũy kế (cột) + TACoS (đường)", height=300, margin=dict(t=40, b=10),
                       barmode="group", hovermode="x unified", legend=dict(orientation="h", y=-0.3),
                       yaxis=dict(title="Spend $"),
                       yaxis2=dict(title="TACoS %", overlaying="y", side="right", showgrid=False))
    st.plotly_chart(xfmt(figd), width="stretch")
with cc[2]:   # Giá bán: hiện tại vs năm ngoái (đường, không lũy kế)
    figp = go.Figure()
    figp.add_trace(go.Scatter(x=_wkall, y=_series_now("price"), name="Hiện tại",
        mode="lines+markers", line=dict(color="#117a65"),
        hovertemplate="Giá nay: $%{y:,.2f}<extra></extra>"))
    figp.add_trace(go.Scatter(x=_wkall, y=_series_ly(yoy_price), name="Năm ngoái",
        mode="lines", line=dict(color="#b0b0b0", dash="dot"),
        hovertemplate="Giá năm ngoái: $%{y:,.2f}<extra></extra>"))
    nowline(figp)
    figp.update_layout(title="Giá bán ($)", height=300, margin=dict(t=40, b=10),
                       hovermode="x unified", legend=dict(orientation="h", y=-0.3))
    st.plotly_chart(xfmt(figp), width="stretch")

st.caption("Nguồn: Supabase (inv_weekly_sku, MV refresh hằng ngày) · Tồn kho Jodoo (Sellerboard qua email) · "
           "Forecast theo phương pháp đã chọn (seed; sửa tay được).")
