# Inventory Planner (cloud)

Công cụ dự trù hàng per-SKU cho team. Streamlit multipage, đọc **Supabase** (số bán) + **Jodoo** (tồn kho từ Sellerboard qua email). Không cần DuckDB/Claude/máy local.

## Kiến trúc
```
Supabase  ── RPC inv_weekly_sku (MV refresh hằng ngày)  ─┐
Jodoo     ── form Inventory (email Sellerboard, daily)  ─┼─► Streamlit app (cloud) ─► team (allowlist email)
Supabase  ── bảng inventory_planning (NCC/ETA, đọc+ghi) ─┘
```

## File
- `streamlit_app.py` — entry multipage (thêm trang mới ở đây).
- `app_pages/inventory.py` — trang Inventory Planner.
- `data_sources.py` — đọc/ghi Supabase + Jodoo (cấu hình qua secrets).
- `requirements.txt` · `.streamlit/config.toml` · `.streamlit/secrets.toml.example`.

## Chạy local (tùy chọn)
1. `pip install -r requirements.txt`
2. Copy `.streamlit/secrets.toml.example` → `.streamlit/secrets.toml`, điền `service_key` (Supabase) + `api_key` (Jodoo).
3. `streamlit run streamlit_app.py`

## Deploy lên Streamlit Community Cloud (miễn phí)
1. **Đưa code lên GitHub** (private repo). KHÔNG commit `.streamlit/secrets.toml` (đã có trong `.gitignore`).
2. Vào **share.streamlit.io** → đăng nhập GitHub → **Create app** → chọn repo, nhánh, file `streamlit_app.py`.
3. **App settings → Secrets**: dán nội dung `secrets.toml` thật (lấy `service_key` ở Supabase Dashboard → Project Settings → API).
4. **App settings → Sharing**: chọn **"Only specific people can view this app"** → thêm email từng người trong team. (Mặc định app là public — BẮT BUỘC đổi sang private.)
5. Deploy. Team mở link, đăng nhập Google (email trong danh sách) là vào.

## Data tự cập nhật
- **Số bán**: Supabase materialized view `ads.inv_weekly_sku_mv`, pg_cron refresh `0 14 * * *` (21:00 VN).
- **Tồn kho**: Jodoo nhận email Sellerboard Inventory, refresh hằng ngày.
- **NCC/ETA**: user nhập trong app → ghi thẳng `public.inventory_planning`.

## Ghi chú map tồn kho (Jodoo → app)
`fba←fbafbm_stock · reserved←reserved (⚠️ full reserved, gồm hàng khách đặt) · transfer←sent_to_fba · awd←awd_stock · other←sent_to_awd (xấp xỉ) · onorder←ordered · velocity←estimated_sales_velocity`. Các số là **seed**, sửa tay trong app được.
