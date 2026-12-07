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


def forecast(method, comp, fut_dates, yoy_u, yoy_ratio, growth, cur_seed=None):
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

    if not out:
        out = _roll_wma_yoy(y, fut_dates, {}, None, False, cur_seed)
    return [round(v*((1+growth/100)**i), 0) for i, v in enumerate(out)], note
