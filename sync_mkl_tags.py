# -*- coding: utf-8 -*-
"""Sync KW tag "Rank" tu tab MKL cua Google Sheet (link lay tu form Jodoo) -> Supabase tracking_main_keywords.

Chay nhu 1 buoc trong build_tracking_db (Action nightly). THIET KE NON-FATAL:
thieu credential / loi mang / 1 sheet khong doc duoc -> bo qua, KHONG lam hong build.

ENV can (deu la GitHub Secret cua Action):
  JODOO_API_KEY    - key doc form Product (app/entry duoi) de lay link sheet moi ASIN
  GOOGLE_SA_JSON   - noi dung file key service account (JSON), co quyen XEM cac Google Sheet san pham
  SUPABASE_DB_URL  - Postgres DSN (da co san trong Action) de GHI tracking_main_keywords

Quy uoc tag: o tab "MKL", cot D=KW, E=Main Phrase, F=Tag. KW chinh = dong co cot Tag
CHUA chu "rank" (khong phan biet hoa thuong) -> lay Main Phrase (strip + lowercase).
"""
import os, json, re, urllib.request

JODOO_URL   = "https://api.jodoo.com/api/v5/app/entry/data/list"
JODOO_APP   = "67f159687668457fbab1d83b"
JODOO_ENTRY = "680f56a93866a1b08338f24a"
MKL_RANGE   = "MKL!D1:F400"   # D=KW, E=Main Phrase, F=Tag


def _jodoo_sheet_ids(asins, key):
    """{asin: spreadsheet_id} tu form Product, loc theo danh sach asins."""
    out, cursor = {}, None
    hdr = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
    flt = {"rel": "and", "cond": [{"field": "asin", "type": "text", "method": "in", "value": list(asins)}]}
    for _ in range(50):   # chong vong lap vo han
        body = {"app_id": JODOO_APP, "entry_id": JODOO_ENTRY,
                "fields": ["asin", "product_sheet_url"], "filter": flt, "limit": 100}
        if cursor:
            body["data_id"] = cursor
        req = urllib.request.Request(JODOO_URL, data=json.dumps(body).encode(), headers=hdr)
        rows = json.loads(urllib.request.urlopen(req, timeout=60).read()).get("data", [])
        if not rows:
            break
        for r in rows:
            a = r.get("asin"); url = r.get("product_sheet_url") or ""
            m = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)", url)
            if a and m:
                out[a] = m.group(1)
        if len(rows) < 100:
            break
        cursor = rows[-1].get("_id")
    return out


def _read_mkl_tags(sid, sess):
    """List KW (strip+lower, da dedup) co Tag chua 'rank' o tab MKL.
    Tra None neu KHONG doc duoc sheet/tab (vd thieu quyen, khong co tab MKL) -> de giu tag cu, khong xoa nham."""
    url = "https://sheets.googleapis.com/v4/spreadsheets/%s/values/%s" % (sid, MKL_RANGE)
    r = sess.get(url, timeout=60)
    if r.status_code != 200:
        return None, r.status_code
    vals = r.json().get("values", [])
    seen, out = set(), []
    for row in vals[1:]:   # bo dong header
        phrase = (row[1].strip() if len(row) > 1 and row[1] else "")
        tag = (row[2].strip().lower() if len(row) > 2 and row[2] else "")
        if phrase and "rank" in tag:
            k = phrase.lower()
            if k not in seen:
                seen.add(k); out.append(k)
    return out, 200


def sync(asins):
    """Doc tag MKL cho cac ASIN -> full-replace PER ASIN trong tracking_main_keywords.
    Chi dong vao ASIN doc duoc sheet; ASIN khong doc duoc (quyen/loi) giu nguyen tag cu."""
    asins = [a for a in (asins or []) if a]
    jkey = os.environ.get("JODOO_API_KEY")
    sa = os.environ.get("GOOGLE_SA_JSON")
    dsn = os.environ.get("SUPABASE_DB_URL")
    if not asins:
        print("  (skip tag-sync: khong co ASIN)")
        return
    if not (jkey and sa and dsn):
        thieu = [n for n, v in (("JODOO_API_KEY", jkey), ("GOOGLE_SA_JSON", sa), ("SUPABASE_DB_URL", dsn)) if not v]
        print("  (skip tag-sync: thieu " + ", ".join(thieu) + ")")
        return
    try:
        from google.oauth2 import service_account
        from google.auth.transport.requests import AuthorizedSession
        import psycopg2, psycopg2.extras
    except Exception as e:
        print("  (skip tag-sync: thieu lib google-auth/psycopg2: %s)" % str(e)[:80])
        return

    try:
        ids = _jodoo_sheet_ids(asins, jkey)
    except Exception as e:
        print("  !! tag-sync: doc Jodoo loi, bo qua: %s" % str(e)[:100])
        return
    print("  tag-sync: %d/%d ASIN co link sheet trong Jodoo" % (len(ids), len(asins)))

    try:
        creds = service_account.Credentials.from_service_account_info(
            json.loads(sa), scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"])
        sess = AuthorizedSession(creds)
    except Exception as e:
        print("  !! tag-sync: service account loi, bo qua: %s" % str(e)[:100])
        return

    per_asin = {}
    for a, sid in ids.items():
        try:
            kws, code = _read_mkl_tags(sid, sess)
        except Exception as e:
            print("    !! %s doc sheet loi, giu tag cu: %s" % (a, str(e)[:60]))
            continue
        if kws is None:
            hint = "403=SA chua duoc share sheet" if code == 403 else ("400/404=khong co tab MKL hoac sid sai" if code in (400, 404) else "")
            print("    !! %s khong doc duoc MKL (HTTP %s %s), giu tag cu" % (a, code, hint))
            continue
        per_asin[a] = kws
    if not per_asin:
        print("  tag-sync: khong ASIN nao doc duoc sheet -> khong doi gi")
        return

    try:
        conn = psycopg2.connect(dsn)
        conn.autocommit = False
        cur = conn.cursor()
        tot = 0
        for a, kws in per_asin.items():
            cur.execute("DELETE FROM public.tracking_main_keywords WHERE asin=%s", (a,))
            if kws:
                psycopg2.extras.execute_values(
                    cur, "INSERT INTO public.tracking_main_keywords (asin, kw) VALUES %s",
                    [(a, k) for k in kws])
                tot += len(kws)
        conn.commit()
        conn.close()
        print("  tag-sync XONG: %d ASIN doc duoc sheet, %d KW ghi vao tracking_main_keywords" % (len(per_asin), tot))
    except Exception as e:
        try: conn.rollback(); conn.close()
        except Exception: pass
        print("  !! tag-sync GHI Supabase loi, rollback: %s" % str(e)[:120])
