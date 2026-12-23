# -*- coding: utf-8 -*-
"""
Kéo SLIM data từ Supabase (Management API + PAT, KHÔNG cần mật khẩu DB) → DuckDB local.
Bỏ cột raw_data (thủ phạm phình 3.8GB) → file chỉ vài chục MB, app query tức thì.

  python sync_data.py           # full rebuild (mặc định) → data/tacos.duckdb
  python sync_data.py probe     # test: kéo 1 tháng gần nhất + so count, không ghi DB

Nguồn: ads.jodoo_sales (SỐ) + public.multi_channel_products (NHÃN, status CURRENT).
"""
import os, sys, json, time, datetime, urllib.request
import sync_mkl_tags

try: sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception: pass

def _heroA_asins(lark):
    """ASIN score Hero/A tu Lark (de biet doc tag sheet nao)."""
    return [r["ASIN"] for r in (lark or [])
            if r.get("ASIN") and str(r.get("Product Score", "")).strip() in ("Hero", "A")]

REF  = "imkodlhkcsbaacygdztq"
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
DB   = os.path.join(DATA, "tacos.duckdb")
START = datetime.date.fromisoformat(os.environ.get("TRK_START", "2024-06-01"))  # dải jodoo_sales (TRK_START để test range ngắn)

JCOLS = "date,marketplace,asin,sku,name,sales_organic,sales_ppc,units_organic,units_ppc,ads_spend,sessions,account_code"

# ---- Postgres trực tiếp (psycopg2): ENV SUPABASE_DB_URL (Action) hoặc file pg_dsn.txt (dev) ----
import psycopg2, psycopg2.extras
# NUMERIC -> float (nếu để Decimal, duckdb suy ra DECIMAL hẹp rồi TRÀN với giá trị lớn)
psycopg2.extensions.register_type(psycopg2.extensions.new_type(
    psycopg2.extensions.DECIMAL.values, "NUM2FLOAT",
    lambda v, cur: float(v) if v is not None else None))
_PG = {"conn": None}
def _dsn():
    d = os.environ.get("SUPABASE_DB_URL")
    if d: return d
    p = os.path.join(HERE, "pg_dsn.txt")
    if os.path.exists(p):
        for l in open(p, encoding="utf-8"):
            if l.strip().lower().startswith("postgres"):
                return l.strip()
    raise SystemExit("Thieu SUPABASE_DB_URL (env) hoac pg_dsn.txt")
def _conn():
    c = _PG["conn"]
    if c is None or c.closed:
        c = psycopg2.connect(_dsn())
        c.set_session(readonly=True, autocommit=True)
        _PG["conn"] = c
    return c
def dbquery(sql, retries=2):
    last = None
    for i in range(retries):
        try:
            cur = _conn().cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute(sql); rows = cur.fetchall(); cur.close()
            return [dict(r) for r in rows]
        except Exception as e:
            last = e; _PG["conn"] = None
            if i < retries - 1:
                print("  retry (%s): %s" % (i + 1, str(e)[:80])); time.sleep(2)
    raise last

def months(start, end):
    y, m, out = start.year, start.month, []
    while (y, m) <= (end.year, end.month):
        out.append((y, m))
        m += 1
        if m > 12: m, y = 1, y + 1
    return out

def month_bounds(y, m):
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    return f"{y}-{m:02d}-01", f"{ny}-{nm:02d}-01"

def pull_jodoo_range(s, e):
    """Kéo [s, e). Nếu 524/timeout (khoảng quá lớn hoặc Cloudflare nghẽn) → chia đôi ngày, đệ quy."""
    try:
        return dbquery(f"SELECT {JCOLS} FROM ads.jodoo_sales WHERE date>='{s}' AND date<'{e}'", retries=2)
    except Exception as ex:
        ds = datetime.date.fromisoformat(s); de = datetime.date.fromisoformat(e)
        if (de - ds).days <= 1:
            raise
        mid = (ds + (de - ds) // 2).isoformat()
        print(f"    chia nho [{s} .. {e}) do loi: {str(ex)[:40]}")
        return pull_jodoo_range(s, mid) + pull_jodoo_range(mid, e)

def pull_jodoo_month(y, m):
    s, e = month_bounds(y, m)
    return pull_jodoo_range(s, e)

def count_jodoo_month(y, m):
    s, e = month_bounds(y, m)
    r = dbquery(f"SELECT count(*) n FROM ads.jodoo_sales WHERE date>='{s}' AND date<'{e}'")
    return int(r[0]["n"])

def pull_mcp():
    return dbquery("SELECT sku,asin,product_name,product_line,brand,product_style_mkt,"
                   "summarized_product_status,ads_specialist,product_channel_id FROM public.multi_channel_products")

def pull_status_changes():
    # Mốc ĐỔI status point-in-time per (sku, KÊNH). Đọc từ Materialized View
    # public.product_status_changes (pg_cron REFRESH mỗi ngày 05:30 UTC) thay vì tự
    # xay 1.12M dòng product_status_history mỗi lần chạy (~10 phút). Output 4 cột y hệt cũ.
    return dbquery(
        "SELECT sku, channel, captured_at, status "
        "FROM public.product_status_changes "
        "ORDER BY sku, channel, captured_at")

# ---- Lark "Product US PPC" base (Hero/A watchlist: Score/Status/velocity/stock/PPC, US) ----
LARK_ENV = r"D:\Working Space\Lark\.env"
LARK_APP = "J0gMb3rUjaGPxVssnsPlNDssgHg"; LARK_TBL = "tblehzgHbvy2vagC"
LARK_FIELDS = ["ASIN", "Product Name", "Product Score", "Product Status", "Estimated Sales Velocity",
               "Days of stock left", "Available", "On Order", "CTR", "CVR", "% Ads Order"]
def _lark_creds():
    # ENV (cloud/Action) trước, fallback .env (dev local)
    aid, sec = os.environ.get("LARK_APP_ID"), os.environ.get("LARK_APP_SECRET")
    if aid and sec: return aid, sec
    d = {}
    for line in open(LARK_ENV, encoding="utf-8-sig"):
        line = line.strip()
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1); d[k.strip()] = v.strip()
    return d["APP_ID"], d["APP_SECRET"]
def _lark_token():
    aid, sec = _lark_creds()
    body = json.dumps({"app_id": aid, "app_secret": sec}).encode()
    req = urllib.request.Request("https://open.larksuite.com/open-apis/auth/v3/tenant_access_token/internal",
                                 data=body, headers={"Content-Type": "application/json"})
    return json.loads(urllib.request.urlopen(req).read())["tenant_access_token"]
def _lv(v):
    if isinstance(v, list): return " ".join(str(x.get("text", x) if isinstance(x, dict) else x) for x in v)
    if isinstance(v, dict): return str(v.get("text", v.get("link", "")))
    return v
def load_mk():
    """{asin:[kw,...]} từ Supabase public.tracking_main_keywords (nguồn tag Rank)."""
    rows = dbquery("SELECT asin, kw FROM public.tracking_main_keywords ORDER BY asin, kw")
    mk = {}
    for r in rows:
        mk.setdefault(r["asin"], []).append(r["kw"])
    return mk

def pull_sqp():
    # KW chính (tag Rank) từ bảng tracking_main_keywords → IS/CS tất cả tuần.
    mk = load_mk()
    asins = list(mk)
    kws = sorted({k.strip().lower() for a in asins for k in mk[a]})
    if not asins or not kws: return []
    def q(s): return "'" + s.replace("'", "''") + "'"
    sql = ("SELECT asin, lower(trim(search_query)) kw, week_start_date, "
           "impressions_asin_share_pct is_pct, clicks_asin_share_pct cs_pct, "
           "purchases_asin_share_pct ps_pct, "
           "impressions_asin_count a_impr, clicks_asin_count a_clk, purchases_asin_count a_pur, "
           "search_query_volume sv "
           "FROM public.amazon_search_performance "
           f"WHERE asin IN ({','.join(q(a) for a in asins)}) "
           f"AND lower(trim(search_query)) IN ({','.join(q(k) for k in kws)}) "
           "ORDER BY asin, kw, week_start_date")
    return dbquery(sql)

def pull_rank():
    # Rank organic theo tuần (median/tuần Sunday) cho KW chính tag Rank — bẫy family-ASIN: chỉ ASIN tracked mới có.
    mk = load_mk()
    asins = list(mk)
    kws = sorted({k.strip().lower() for a in asins for k in mk[a]})
    if not asins or not kws: return []
    def q(s): return "'" + s.replace("'", "''") + "'"
    sql = ("SELECT asin, lower(trim(keyword)) kw, "
           "(rank_date - CAST(EXTRACT(dow FROM rank_date) AS INT)) wk, "
           "percentile_cont(0.5) WITHIN GROUP (ORDER BY organic_rank) rnk "
           "FROM public.rank_radar_daily "
           f"WHERE asin IN ({','.join(q(a) for a in asins)}) "
           f"AND lower(trim(keyword)) IN ({','.join(q(k) for k in kws)}) "
           "AND rank_date >= CURRENT_DATE - 190 "
           "GROUP BY 1,2,3 ORDER BY 1,2,3")
    return dbquery(sql)

def pull_lark_products():
    tk = _lark_token(); out = []; page = None
    for _ in range(20):
        url = (f"https://open.larksuite.com/open-apis/bitable/v1/apps/{LARK_APP}/tables/{LARK_TBL}/records"
               f"?page_size=500" + (f"&page_token={page}" if page else ""))
        d = json.loads(urllib.request.urlopen(urllib.request.Request(url, headers={"Authorization": "Bearer " + tk})).read())["data"]
        for r in d.get("items", []):
            fx = r["fields"]; row = {w: _lv(fx.get(w)) for w in LARK_FIELDS}
            if row.get("ASIN"): out.append(row)
        page = d.get("page_token")
        if not d.get("has_more"): break
    return out

# ---------------- PROBE ----------------
def probe():
    today = datetime.date.today()
    y, m = today.year, today.month
    rows = pull_jodoo_month(y, m)
    cnt  = count_jodoo_month(y, m)
    print(f"Thang {y}-{m:02d}: API tra {len(rows)} dong | server count {cnt} | "
          f"{'OK (khop)' if len(rows)==cnt else 'LECH!! (co the bi cap row)'}")
    if rows: print("mau cot:", list(rows[0].keys()))
    mcp = pull_mcp()
    print(f"mcp (danh ba): {len(mcp)} dong | cot: {list(mcp[0].keys()) if mcp else '-'}")

# ---------------- FULL BUILD ----------------
def build():
    import duckdb, pandas as pd
    os.makedirs(DATA, exist_ok=True)
    end = datetime.date.today()
    allrows = []
    ms = months(START, end)
    print(f"Keo jodoo_sales {len(ms)} thang ({START} -> {end})...")
    for y, m in ms:
        r = pull_jodoo_month(y, m)
        allrows.extend(r)
        print(f"  {y}-{m:02d}: {len(r):>6} dong  (tong {len(allrows)})")
    print("Keo danh ba mcp...")
    mcp = pull_mcp()
    print(f"  mcp: {len(mcp)} dong")
    print("Keo status change-points (point-in-time)...")
    sch = pull_status_changes()
    print(f"  change-points: {len(sch)} dong")
    print("Keo Lark Product US PPC (Hero/A + stock/velocity/PPC)...")
    try:
        lark = pull_lark_products()
        print(f"  lark: {len(lark)} dong")
    except Exception as e:
        print(f"  !! Lark pull loi, bo qua: {e}")
        lark = []
    print("Sync tag MKL (sheet -> tracking_main_keywords)...")
    try:
        sync_mkl_tags.sync(_heroA_asins(lark))
    except Exception as e:
        print(f"  !! tag-sync loi, bo qua: {e}")
    print("Keo SQP (KW chinh tag Rank)...")
    try:
        sqp = pull_sqp()
        print(f"  sqp: {len(sqp)} dong")
    except Exception as e:
        print(f"  !! SQP pull loi, bo qua: {e}")
        sqp = []
    print("Keo Rank (rank_radar KW chinh)...")
    try:
        rnk = pull_rank()
        print(f"  rank: {len(rnk)} dong")
    except Exception as e:
        print(f"  !! Rank pull loi, bo qua: {e}")
        rnk = []

    jdf = pd.DataFrame(allrows)
    mdf = pd.DataFrame(mcp)
    sdf = pd.DataFrame(sch)
    ldf = pd.DataFrame(lark) if lark else pd.DataFrame(columns=LARK_FIELDS)
    qdf = pd.DataFrame(sqp) if sqp else pd.DataFrame(columns=["asin", "kw", "week_start_date", "is_pct", "cs_pct", "ps_pct", "a_impr", "a_clk", "a_pur", "sv"])
    rdf = pd.DataFrame(rnk) if rnk else pd.DataFrame(columns=["asin", "kw", "wk", "rnk"])

    tmp = DB + ".tmp"
    if os.path.exists(tmp): os.remove(tmp)
    con = duckdb.connect(tmp)
    con.register("jdf", jdf)
    con.register("mdf", mdf)
    con.register("sdf", sdf)
    con.register("ldf", ldf)
    con.register("qdf", qdf)
    con.execute("CREATE TABLE sqp AS SELECT asin, kw, CAST(week_start_date AS DATE) wk, "
                "TRY_CAST(is_pct AS DOUBLE) is_pct, TRY_CAST(cs_pct AS DOUBLE) cs_pct, "
                "TRY_CAST(ps_pct AS DOUBLE) ps_pct, TRY_CAST(a_impr AS BIGINT) a_impr, "
                "TRY_CAST(a_clk AS BIGINT) a_clk, TRY_CAST(a_pur AS BIGINT) a_pur, "
                "TRY_CAST(sv AS DOUBLE) sv FROM qdf")
    con.register("rdf", rdf)
    con.execute("CREATE TABLE rankw AS SELECT asin, kw, CAST(wk AS DATE) wk, TRY_CAST(rnk AS DOUBLE) rnk FROM rdf")
    # main_keywords (tag Rank) nhồi vào duckdb để app cloud đọc thẳng (khỏi gọi Supabase riêng)
    mkdf = pd.DataFrame([(a, k) for a, ks in load_mk().items() for k in ks], columns=["asin", "kw"])
    con.register("mkdf", mkdf)
    con.execute("CREATE TABLE main_keywords AS SELECT asin, kw FROM mkdf")
    con.execute("""CREATE TABLE lark AS SELECT
        \"ASIN\" AS asin, \"Product Name\" AS name, \"Product Score\" AS score,
        \"Product Status\" AS status, TRY_CAST(\"Estimated Sales Velocity\" AS DOUBLE) AS velocity,
        TRY_CAST(\"Days of stock left\" AS DOUBLE) AS days_left, TRY_CAST(\"Available\" AS DOUBLE) AS available,
        TRY_CAST(\"On Order\" AS DOUBLE) AS on_order, TRY_CAST(\"CTR\" AS DOUBLE) AS ctr,
        TRY_CAST(\"CVR\" AS DOUBLE) AS cvr, TRY_CAST(\"% Ads Order\" AS DOUBLE) AS pct_ads_order
        FROM ldf WHERE \"ASIN\" IS NOT NULL""")
    # danh ba: 1 dong / sku (thuoc tinh san pham giong nhau moi kenh)
    con.execute("""CREATE TABLE mcp AS
        SELECT * FROM (SELECT *, row_number() OVER (PARTITION BY sku
          ORDER BY CASE WHEN product_channel_id LIKE '%-AMZ-US-%' THEN 0 ELSE 1 END, product_channel_id) rn
          FROM mdf) WHERE rn=1""")
    # lich su status (mốc đổi) per (sku, channel) de ASOF join theo dung kenh cua sale
    con.execute("CREATE TABLE statushist AS SELECT sku, channel, CAST(captured_at AS DATE) captured_at, status "
                "FROM sdf ORDER BY sku, channel, captured_at")
    con.execute("""CREATE TABLE f AS
        WITH base AS (
          SELECT
            CAST(j.date AS DATE)                              AS date,
            j.asin, j.sku,
            CAST(j.sales_organic AS DOUBLE)+CAST(j.sales_ppc AS DOUBLE) AS sales,
            CAST(j.ads_spend AS DOUBLE)*-1                    AS spend,
            CAST(j.units_organic AS BIGINT)+CAST(j.units_ppc AS BIGINT) AS units,
            CAST(j.sessions AS BIGINT)                        AS sessions,
            j.account_code                                    AS account,
            j.marketplace,
            CASE WHEN j.marketplace='Amazon.com' THEN 'AMZ-US'
                 WHEN j.marketplace IN ('Non-Amazon','Unknown') THEN 'AMZ-Non'
                 ELSE 'AMZ-'||upper(right(j.marketplace,2)) END AS sales_channel,
            m.brand, m.product_line AS line, m.product_style_mkt AS style,
            m.summarized_product_status AS status, m.ads_specialist AS specialist,
            COALESCE(m.product_name, j.name) AS product_name
          FROM jdf j LEFT JOIN mcp m ON j.sku=m.sku
        ),
        b2 AS (SELECT *, (sales_channel || '-' || account) AS chankey FROM base)
        SELECT b2.* EXCLUDE (chankey), sh.status AS status_pit   -- status TẠI THỜI ĐIỂM + ĐÚNG KÊNH của sale
        FROM b2
        ASOF LEFT JOIN statushist sh
          ON b2.sku = sh.sku AND b2.chankey = sh.channel AND b2.date >= sh.captured_at""")
    # refresh current-attrs (status/specialist/brand/line/style) cho TOAN BO f tu mcp tuoi
    # (status la "hien tai" -> dong nhat moi ngay; tranh stale + any_value nhat bua)
    con.execute("""UPDATE f SET status=m.summarized_product_status, specialist=m.ads_specialist,
                     brand=m.brand, line=m.product_line, style=m.product_style_mkt
                   FROM mcp m WHERE f.sku=m.sku""")
    con.execute("""CREATE TABLE meta AS SELECT max(date) AS max_date, min(date) AS min_date,
                   count(*) AS n_rows, now() AS synced_at FROM f""")
    info = con.execute("SELECT * FROM meta").fetchone()
    con.close()

    if os.path.exists(DB):
        try: os.remove(DB)
        except Exception: pass
    os.replace(tmp, DB)
    size_mb = os.path.getsize(DB) / 1e6
    print(f"\nXONG -> {DB}  ({size_mb:.1f} MB)")
    print(f"  rows={info[2]}  date {info[1]} -> {info[0]}  synced {info[3]}")

# ---------------- UPLOAD lên Supabase Storage (ghi đè) ----------------
def _storage_urlopen(req, timeout=300, tries=4):
    # Supabase Storage thỉnh thoảng trả 5xx (vd 544) — retry server-side error + loi mang.
    for i in range(tries):
        try:
            return urllib.request.urlopen(req, timeout=timeout)
        except (urllib.error.HTTPError, urllib.error.URLError) as e:
            code = getattr(e, "code", None)
            if (code is not None and code < 500) or i == tries - 1:
                raise  # 4xx (sai key/path...) thi khoi retry; het luot thi raise
            wait = 10 * (i + 1)
            print(f"  !! Storage loi {code or e.reason}, retry {i+1}/{tries-1} sau {wait}s")
            time.sleep(wait)

def upload_to_storage():
    url = (os.environ.get("SUPABASE_URL") or f"https://{REF}.supabase.co").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_KEY")
    if not key:
        print("  (bo qua upload: thieu SUPABASE_SERVICE_KEY env)"); return
    bucket = os.environ.get("TRACKING_DB_BUCKET", "tracking-data")
    obj = os.environ.get("TRACKING_DB_OBJECT", "tacos.duckdb")
    data = open(DB, "rb").read()
    req = urllib.request.Request(
        f"{url}/storage/v1/object/{bucket}/{obj}", data=data, method="POST",
        headers={"Authorization": f"Bearer {key}", "apikey": key,
                 "Content-Type": "application/octet-stream", "x-upsert": "true"})
    r = _storage_urlopen(req, timeout=300)
    print(f"  upload Storage: HTTP {r.status} -> {bucket}/{obj} ({len(data)/1e6:.1f} MB)")

def download_from_storage():
    url = (os.environ.get("SUPABASE_URL") or f"https://{REF}.supabase.co").rstrip("/")
    key = os.environ.get("SUPABASE_SERVICE_KEY")
    if not key: raise SystemExit("Thieu SUPABASE_SERVICE_KEY env (de tai duckdb cu)")
    bucket = os.environ.get("TRACKING_DB_BUCKET", "tracking-data")
    obj = os.environ.get("TRACKING_DB_OBJECT", "tacos.duckdb")
    req = urllib.request.Request(f"{url}/storage/v1/object/{bucket}/{obj}",
        headers={"Authorization": f"Bearer {key}", "apikey": key})
    data = _storage_urlopen(req, timeout=300).read()
    os.makedirs(DATA, exist_ok=True)
    with open(DB, "wb") as fh: fh.write(data)
    print(f"  tai Storage: {len(data)/1e6:.1f} MB -> duckdb cu")

# ---------------- INCREMENTAL (daily): tai file cu + refresh N ngay gan nhat ----------------
def build_incremental(days=30):
    import duckdb, pandas as pd
    end = datetime.date.today(); cutoff = end - datetime.timedelta(days=days)
    print(f"INCREMENTAL: tai duckdb cu + refresh {days} ngay ({cutoff} -> {end})")
    download_from_storage()
    jrows = pull_jodoo_range(cutoff.isoformat(), (end + datetime.timedelta(days=1)).isoformat())
    print(f"  jodoo delta: {len(jrows)} dong")
    mcp = pull_mcp(); print(f"  mcp: {len(mcp)}")
    sch = pull_status_changes(); print(f"  change-points: {len(sch)}")
    try: lark = pull_lark_products()
    except Exception as e: print("  !! lark loi:", e); lark = []
    print("Sync tag MKL (sheet -> tracking_main_keywords)...")
    try: sync_mkl_tags.sync(_heroA_asins(lark))
    except Exception as e: print("  !! tag-sync loi, bo qua:", e)
    try: sqp = pull_sqp()
    except Exception as e: print("  !! sqp loi:", e); sqp = []
    try: rnk = pull_rank()
    except Exception as e: print("  !! rank loi:", e); rnk = []

    jdf = pd.DataFrame(jrows)
    mdf = pd.DataFrame(mcp)
    sdf = pd.DataFrame(sch)
    ldf = pd.DataFrame(lark) if lark else pd.DataFrame(columns=LARK_FIELDS)
    qdf = pd.DataFrame(sqp) if sqp else pd.DataFrame(columns=["asin", "kw", "week_start_date", "is_pct", "cs_pct", "ps_pct", "a_impr", "a_clk", "a_pur", "sv"])
    rdf = pd.DataFrame(rnk) if rnk else pd.DataFrame(columns=["asin", "kw", "wk", "rnk"])
    mkdf = pd.DataFrame([(a, k) for a, ks in load_mk().items() for k in ks], columns=["asin", "kw"])

    con = duckdb.connect(DB)  # read-write tren file vua tai ve
    con.register("jdf", jdf); con.register("mdf", mdf); con.register("sdf", sdf)
    con.register("ldf", ldf); con.register("qdf", qdf); con.register("rdf", rdf); con.register("mkdf", mkdf)
    # bang nho: dung lai toan bo (re)
    con.execute("DROP TABLE IF EXISTS sqp")
    con.execute("CREATE TABLE sqp AS SELECT asin, kw, CAST(week_start_date AS DATE) wk, "
                "TRY_CAST(is_pct AS DOUBLE) is_pct, TRY_CAST(cs_pct AS DOUBLE) cs_pct, "
                "TRY_CAST(ps_pct AS DOUBLE) ps_pct, TRY_CAST(a_impr AS BIGINT) a_impr, "
                "TRY_CAST(a_clk AS BIGINT) a_clk, TRY_CAST(a_pur AS BIGINT) a_pur, TRY_CAST(sv AS DOUBLE) sv FROM qdf")
    con.execute("DROP TABLE IF EXISTS rankw")
    con.execute("CREATE TABLE rankw AS SELECT asin, kw, CAST(wk AS DATE) wk, TRY_CAST(rnk AS DOUBLE) rnk FROM rdf")
    con.execute("DROP TABLE IF EXISTS main_keywords")
    con.execute("CREATE TABLE main_keywords AS SELECT asin, kw FROM mkdf")
    con.execute("DROP TABLE IF EXISTS lark")
    con.execute("""CREATE TABLE lark AS SELECT
        \"ASIN\" AS asin, \"Product Name\" AS name, \"Product Score\" AS score,
        \"Product Status\" AS status, TRY_CAST(\"Estimated Sales Velocity\" AS DOUBLE) AS velocity,
        TRY_CAST(\"Days of stock left\" AS DOUBLE) AS days_left, TRY_CAST(\"Available\" AS DOUBLE) AS available,
        TRY_CAST(\"On Order\" AS DOUBLE) AS on_order, TRY_CAST(\"CTR\" AS DOUBLE) AS ctr,
        TRY_CAST(\"CVR\" AS DOUBLE) AS cvr, TRY_CAST(\"% Ads Order\" AS DOUBLE) AS pct_ads_order
        FROM ldf WHERE \"ASIN\" IS NOT NULL""")
    con.execute("DROP TABLE IF EXISTS mcp")
    con.execute("""CREATE TABLE mcp AS
        SELECT * FROM (SELECT *, row_number() OVER (PARTITION BY sku
          ORDER BY CASE WHEN product_channel_id LIKE '%-AMZ-US-%' THEN 0 ELSE 1 END, product_channel_id) rn
          FROM mdf) WHERE rn=1""")
    con.execute("DROP TABLE IF EXISTS statushist")
    con.execute("CREATE TABLE statushist AS SELECT sku, channel, CAST(captured_at AS DATE) captured_at, status "
                "FROM sdf ORDER BY sku, channel, captured_at")
    # f: xoa N ngay cuoi roi chen lai (lich su cu giu nguyen)
    con.execute(f"DELETE FROM f WHERE date >= DATE '{cutoff.isoformat()}'")
    con.execute("""INSERT INTO f BY NAME
        WITH base AS (
          SELECT CAST(j.date AS DATE) AS date, j.asin, j.sku,
            CAST(j.sales_organic AS DOUBLE)+CAST(j.sales_ppc AS DOUBLE) AS sales,
            CAST(j.ads_spend AS DOUBLE)*-1 AS spend,
            CAST(j.units_organic AS BIGINT)+CAST(j.units_ppc AS BIGINT) AS units,
            CAST(j.sessions AS BIGINT) AS sessions, j.account_code AS account, j.marketplace,
            CASE WHEN j.marketplace='Amazon.com' THEN 'AMZ-US'
                 WHEN j.marketplace IN ('Non-Amazon','Unknown') THEN 'AMZ-Non'
                 ELSE 'AMZ-'||upper(right(j.marketplace,2)) END AS sales_channel,
            m.brand, m.product_line AS line, m.product_style_mkt AS style,
            m.summarized_product_status AS status, m.ads_specialist AS specialist,
            COALESCE(m.product_name, j.name) AS product_name
          FROM jdf j LEFT JOIN mcp m ON j.sku=m.sku
        ),
        b2 AS (SELECT *, (sales_channel || '-' || account) AS chankey FROM base)
        SELECT b2.* EXCLUDE (chankey), sh.status AS status_pit
        FROM b2 ASOF LEFT JOIN statushist sh
          ON b2.sku = sh.sku AND b2.chankey = sh.channel AND b2.date >= sh.captured_at""")
    # refresh current-attrs cho TOAN BO f (ca dong cu >30d, von giu status baked cu/stale) tu mcp tuoi
    con.execute("""UPDATE f SET status=m.summarized_product_status, specialist=m.ads_specialist,
                     brand=m.brand, line=m.product_line, style=m.product_style_mkt
                   FROM mcp m WHERE f.sku=m.sku""")
    con.execute("DROP TABLE IF EXISTS meta")
    con.execute("CREATE TABLE meta AS SELECT max(date) AS max_date, min(date) AS min_date, "
                "count(*) AS n_rows, now() AS synced_at FROM f")
    info = con.execute("SELECT * FROM meta").fetchone()
    con.close()
    print(f"XONG incremental  rows={info[2]}  date {info[1]} -> {info[0]}")

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "incremental"
    days = int(sys.argv[2]) if len(sys.argv) > 2 else int(os.environ.get("TRK_DAYS", "30"))
    if cmd == "probe":
        probe()
    elif cmd == "build-only":          # full, KHONG upload (test local)
        build()
    elif cmd == "full":                # full rebuild + upload (chay 1 lan dau)
        build(); upload_to_storage()
    else:                              # incremental (mac dinh, cho Action daily)
        build_incremental(days); upload_to_storage()
