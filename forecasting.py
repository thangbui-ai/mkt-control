# -*- coding: utf-8 -*-
"""
Các phương pháp dự báo units/tuần (thuần Python, không phụ thuộc Streamlit → test được trực tiếp).

Bộ đã chốt:
- Auto (YoY / WMA 3 tuần)  [mặc định]: mỗi tuần có năm ngoái → YoY; không → WMA 3 tuần (cuốn chiếu).
- Mùa vụ năm trước (YoY)
- WMA 3 tuần (0.2/0.3/0.5)  — trung bình trượt có trọng số, CUỐN CHIẾU (tuần đã dự báo thành đầu vào tuần sau).
- Damped Trend (φ=0.85)     — Holt's damped trend: bắt đà nhưng ghìm dần, cần ≥6 tuần.
- Xu hướng tuyến tính       — hồi quy đường thẳng, không ghìm.

cur_seed: giá trị áp riêng cho TUẦN HIỆN TẠI (tuần đầu) — vd run-rate; đưa vào để cuốn chiếu dùng nó.
(Treo: ARIMA, Regression nhân-quả — đã kiểm, giá→units R²~0 + sai dấu nên chưa dùng.)
"""
import numpy as np
import pandas as pd

FC_NOTES = {
    "Auto (YoY / WMA 3 tuần)":
        "**Mặc định.** Mỗi tuần: **CÓ** data năm ngoái → dùng **YoY** (bắt mùa vụ); **CHƯA** có → **WMA 3 tuần cuốn chiếu**. "
        "Hàng mới tự chuyển sang YoY khi tích đủ data năm ngoái.",
    "Mùa vụ năm trước (YoY)":
        "**units cùng tuần năm trước × tỷ lệ YoY** (tỷ lệ = tổng 3 tuần trọn gần ÷ cùng kỳ năm trước). "
        "Bắt mùa vụ. Thiếu năm ngoái → tạm dùng WMA 3 tuần cuốn chiếu.",
    "WMA 3 tuần (0.2/0.3/0.5)":
        "**Trung bình trượt có trọng số, CUỐN CHIẾU**: mỗi tuần = 0.2×(tuần −3) + 0.3×(tuần −2) + 0.5×(tuần −1); "
        "tuần vừa dự báo thành đầu vào cho tuần kế. Đơn giản, chống spike; **không bắt đà mạnh** (hàng tăng gắt → dùng Damped Trend).",
    "Damped Trend (φ=0.85)":
        "**Holt's damped trend**: nối theo độ dốc gần đây nhưng **độ dốc nhỏ dần ×0.85 mỗi tuần** → lên/xuống rồi "
        "**tự phẳng**. Bắt đà mà không phóng lố. Cần ≥6 tuần; thiếu → lùi về WMA 3 tuần cuốn chiếu.",
    "Xu hướng tuyến tính":
        "**Hồi quy đường thẳng** trên ≤26 tuần gần, kéo dài ra. Bắt đà mạnh nhưng **KHÔNG ghìm** "
        "(tăng phóng mãi / giảm về 0). Dùng khi chắc đà còn tiếp.",
    "Market – Amazon OE (ngoài)":
        "**Giống YoY nhưng mùa vụ lấy từ data thị trường ngoài** (report ngách đã gán cho SKU). "
        "Neo = run-rate tuần hiện tại; nhân theo **chỉ số mùa vụ** của ngách: "
        "`forecast = run-rate × seasonal[tháng đích] / seasonal[tháng này]`. "
        "Hợp cho **hàng mới chưa có năm ngoái** trong ngách có mùa vụ. "
        "⚠️ Seasonal detrend từ ~1 chu kỳ data → chỉ ra HƯỚNG; SKU chưa gán report → lùi về WMA 3 tuần. "
        "Thêm trend tay bằng ô 'Điều chỉnh %/tuần'.",
    "Đối thủ – SellerSprite (sales)":
        "**Giống Market nhưng mùa vụ lấy từ SALES THẬT của 1 ASIN đối thủ** (SellerSprite, đã gán cho SKU). "
        "Neo = run-rate hiện tại; nhân theo seasonal factor của sales đối thủ. "
        "Sát units của mình hơn SV (vì là đơn vị bán thật của sản phẩm tương tự). "
        "⚠️ Sales SellerSprite là ƯỚC TÍNH + làm tròn thô (100/300/1000…) → ở mức thấp nhiễu nhiều; "
        "1 đối thủ dễ dính bất thường riêng (promo/hết hàng). SKU chưa gán → lùi WMA 3 tuần.",
}


def _wma_of(s):
    """WMA 3 giá trị cuối của chuỗi s, trọng số 0.2/0.3/0.5. Fallback khi <3 phần tử."""
    if len(s) >= 3:
        return 0.2*float(s[-3]) + 0.3*float(s[-2]) + 0.5*float(s[-1])
    if len(s) >= 1:
        return float(np.mean(s))
    return 0.0


def _roll_wma_yoy(y, fut_dates, yoy_u, yoy_ratio, use_yoy, cur_seed):
    """Cuốn chiếu: mỗi tuần = YoY (nếu use_yoy & có năm ngoái) else WMA 3 tuần của chuỗi tới-thời-điểm.
    Tuần đầu (i=0) dùng cur_seed nếu được cấp (vd run-rate)."""
    s = [float(v) for v in y]
    out = []
    for i, d in enumerate(fut_dates):
        if i == 0 and cur_seed is not None:
            f = float(cur_seed)
        else:
            lv = yoy_u.get(pd.Timestamp(d).strftime("%Y-%m-%d")) if use_yoy else None
            if use_yoy and lv is not None and pd.notna(lv) and yoy_ratio:
                f = float(lv) * yoy_ratio
            else:
                f = _wma_of(s)
        out.append(f)
        s.append(f)
    return out


def seasonal_factors(months, vals):
    """months: list ngày (cuối tháng, 'YYYY-MM-DD' hoặc Timestamp); vals: driver tương ứng.
    Trả dict {1..12: factor} đã detrend (ratio-to-CMA12), TB 12 factor ≈ 1.
    <13 tháng → fallback mean-tháng/mean-tổng. Thiếu tháng nào → factor 1.0."""
    import calendar  # noqa: F401 (dùng ở _interp_factor)
    if not months or not vals or len(months) != len(vals):
        return None
    s = sorted(zip([pd.Timestamp(m) for m in months], [float(v) for v in vals]), key=lambda t: t[0])
    ts = [t[0] for t in s]; v = [t[1] for t in s]
    n = len(v)
    by_month = {}
    if n >= 13:
        for i in range(n):
            if i - 6 < 0 or i + 6 >= n:
                continue
            w = [0.5] + [1] * 11 + [0.5]
            ma = sum(a * b for a, b in zip(v[i - 6:i + 7], w)) / 12
            if ma > 0:
                by_month.setdefault(ts[i].month, []).append(v[i] / ma)
    if not by_month:  # fallback: mean tháng / mean tổng
        overall = float(np.mean(v)) or 1.0
        tmp = {}
        for t, x in zip(ts, v):
            tmp.setdefault(t.month, []).append(x)
        by_month = {m: [float(np.mean(xs)) / overall] for m, xs in tmp.items()}
    fac = {m: float(np.mean(r)) for m, r in by_month.items()}
    mean_f = float(np.mean(list(fac.values()))) or 1.0
    return {m: fac.get(m, mean_f) / mean_f for m in range(1, 13)}


def _interp_factor(seas, d):
    """Nội suy tuyến tính factor theo vị trí trong tháng (tâm = ngày 15) để tránh bậc thang."""
    import calendar
    if not seas:
        return 1.0
    t = pd.Timestamp(d); m = t.month; day = t.day
    dim = calendar.monthrange(t.year, m)[1]
    if day >= 15:
        m0, m1 = m, (m % 12) + 1
        frac = (day - 15) / dim
    else:
        m0 = ((m - 2) % 12) + 1; m1 = m
        pdim = calendar.monthrange(t.year if m > 1 else t.year - 1, m0)[1]
        frac = (day + (pdim - 15)) / pdim
    f0 = seas.get(m0, 1.0); f1 = seas.get(m1, 1.0)
    return f0 + (f1 - f0) * max(0.0, min(1.0, frac))


def backcast(method, comp, hist_dates, yoy_u, yoy_ratio,
             market_seas=None, anchor_units=None, anchor_date=None):
    """In-sample: units mà PHƯƠNG PHÁP 'dự' cho từng tuần LỊCH SỬ (để so với thực,
    xem quá khứ lệch nhiều không). Trả list aligned hist_dates (None nếu không tính được).
    Mốc (cho Market/YoY) = anchor_units tại anchor_date (vd tuần trọn gần nhất)."""
    a = [float(v) for v in comp["units"].values]
    wks = [pd.Timestamp(w) for w in comp["wk"]]
    pos = {w.strftime("%Y-%m-%d"): i for i, w in enumerate(wks)}
    n = len(a)

    damped_fit = None
    lin_ab = None
    lin_n = 0
    if method.startswith("Damped") and n >= 6:
        try:
            from statsmodels.tsa.holtwinters import Holt
            fit = Holt(np.asarray(a, dtype=float), damped_trend=True,
                       initialization_method="estimated").fit(damping_trend=0.85)
            damped_fit = [float(v) for v in fit.fittedvalues]
        except Exception:
            damped_fit = None
    if method.startswith("Xu hướng"):
        lin_n = min(n, 26)
        if lin_n >= 2:
            lin_ab = np.polyfit(np.arange(lin_n), a[-lin_n:], 1)

    def wma_at(i):
        if i is None or i < 1:
            return None
        return _wma_of(a[max(0, i - 3):i])

    out = []
    for d in hist_dates:
        ds_ = pd.Timestamp(d).strftime("%Y-%m-%d")
        i = pos.get(ds_)
        v = None
        if method.startswith("Market") or method.startswith("Đối thủ"):
            if market_seas and anchor_units and anchor_date is not None:
                cf = _interp_factor(market_seas, anchor_date) or 1.0
                v = max(0.0, float(anchor_units) * _interp_factor(market_seas, d) / cf)
        elif method.startswith("Mùa vụ"):
            lv = yoy_u.get(ds_)
            v = float(lv) * yoy_ratio if (lv is not None and pd.notna(lv) and yoy_ratio) else None
        elif method.startswith("Auto"):
            lv = yoy_u.get(ds_)
            if lv is not None and pd.notna(lv) and yoy_ratio:
                v = float(lv) * yoy_ratio
            else:
                v = wma_at(i)
        elif method.startswith("WMA"):
            v = wma_at(i)
        elif method.startswith("Damped"):
            if damped_fit is not None and i is not None and i < len(damped_fit):
                v = max(0.0, damped_fit[i])
        elif method.startswith("Xu hướng"):
            if lin_ab is not None and i is not None:
                x = i - (n - lin_n)
                if x >= 0:
                    v = max(0.0, float(lin_ab[0] * x + lin_ab[1]))
        out.append(round(v) if v is not None else None)
    return out


def forecast(method, comp, fut_dates, yoy_u, yoy_ratio, growth, cur_seed=None, market_seas=None):
    """Trả (list units theo từng fut_date, note|None). cur_seed = giá trị tuần hiện tại (run-rate) nếu có."""
    y = comp["units"].astype(float).values
    H = len(fut_dates)
    note = None
    out = []

    if method.startswith("Auto") or method.startswith("Mùa vụ") or method.startswith("WMA"):
        use_yoy = not method.startswith("WMA")
        out = _roll_wma_yoy(y, fut_dates, yoy_u, yoy_ratio, use_yoy, cur_seed)
        if method.startswith("Mùa vụ") and not any(
                yoy_u.get(pd.Timestamp(d).strftime("%Y-%m-%d")) for d in fut_dates):
            note = "Chưa có data năm ngoái cho các tuần này → tạm dùng WMA 3 tuần cuốn chiếu."
    elif method.startswith("Damped"):
        ok = False
        if len(y) >= 6:
            try:
                from statsmodels.tsa.holtwinters import Holt
                fit = Holt(np.asarray(y, dtype=float), damped_trend=True,
                           initialization_method="estimated").fit(damping_trend=0.85)
                fc = [max(0.0, float(v)) for v in fit.forecast(H)]
                band = 5*float(np.max(y[-8:]))
                if max(fc) <= band:
                    out, ok = fc, True
            except Exception:
                pass
        if not ok:
            note = f"Damped Trend cần ≥6 tuần ổn (hiện {len(y)}) → tạm dùng WMA 3 tuần cuốn chiếu."
            out = _roll_wma_yoy(y, fut_dates, {}, None, False, cur_seed)
        elif cur_seed is not None and out:
            out[0] = float(cur_seed)   # run-rate áp cho tuần hiện tại; các tuần sau theo model
    elif method.startswith("Xu hướng"):
        n = min(len(y), 26)
        if n >= 2:
            a, b = np.polyfit(np.arange(n), y[-n:], 1)
            out = [max(0, float(a*(n+i)+b)) for i in range(H)]
        else:
            out = _roll_wma_yoy(y, fut_dates, {}, None, False, cur_seed)
        if cur_seed is not None and out:
            out[0] = float(cur_seed)
    elif method.startswith("Market") or method.startswith("Đối thủ"):
        if not market_seas:
            note = "SKU chưa gán report (hoặc report rỗng) → tạm dùng WMA 3 tuần cuốn chiếu."
            out = _roll_wma_yoy(y, fut_dates, {}, None, False, cur_seed)
        else:
            anchor = float(cur_seed) if cur_seed else _wma_of([float(x) for x in y])
            cf = _interp_factor(market_seas, fut_dates[0]) or 1.0
            out = [max(0.0, anchor * (_interp_factor(market_seas, d) / cf if cf else 1.0))
                   for d in fut_dates]

    if not out:
        out = _roll_wma_yoy(y, fut_dates, {}, None, False, cur_seed)
    return [round(v*((1+growth/100)**i), 0) for i, v in enumerate(out)], note
