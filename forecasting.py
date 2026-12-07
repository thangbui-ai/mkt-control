# -*- coding: utf-8 -*-
"""
Các phương pháp dự báo units/tuần (thuần Python, không phụ thuộc Streamlit → test được trực tiếp).

Bộ đã chốt:
- Auto (YoY / WMA 3 tuần)  [mặc định]: có năm ngoái → YoY; không → WMA 3 tuần.
- Mùa vụ năm trước (YoY)
- WMA 3 tuần (0.2/0.3/0.5)  — trung bình trượt có trọng số, giữ phẳng (default khi không YoY).
- Damped Trend (φ=0.85)     — Holt's damped trend: bắt đà nhưng ghìm dần, cần ≥6 tuần.
- Xu hướng tuyến tính       — hồi quy đường thẳng, không ghìm.

(Treo: ARIMA, Regression nhân-quả — đã kiểm, giá→units R²~0 + sai dấu nên chưa dùng.)
"""
import numpy as np
import pandas as pd

FC_NOTES = {
    "Auto (YoY / WMA 3 tuần)":
        "**Mặc định.** Mỗi tuần: **CÓ** data năm ngoái → dùng **YoY** (bắt mùa vụ); **CHƯA** có → **WMA 3 tuần**. "
        "Hàng mới tự chuyển sang YoY khi tích đủ data năm ngoái.",
    "Mùa vụ năm trước (YoY)":
        "**units cùng tuần năm trước × tỷ lệ YoY** (tỷ lệ = tổng 3 tuần trọn gần ÷ cùng kỳ năm trước). "
        "Bắt mùa vụ. Thiếu năm ngoái → tạm dùng WMA 3 tuần.",
    "WMA 3 tuần (0.2/0.3/0.5)":
        "**Trung bình trượt có trọng số** 3 tuần gần nhất: tuần gần nhất ×0.5, kế ×0.3, trước nữa ×0.2 → giữ phẳng. "
        "Đơn giản, chống spike; **KHÔNG bắt đà** (hàng tăng mạnh sẽ hụt → đổi sang Damped Trend).",
    "Damped Trend (φ=0.85)":
        "**Holt's damped trend**: nối theo độ dốc gần đây nhưng **độ dốc nhỏ dần ×0.85 mỗi tuần** → lên/xuống rồi "
        "**tự phẳng**. Bắt đà mà không phóng lố. Cần ≥6 tuần; thiếu → lùi về WMA 3 tuần.",
    "Xu hướng tuyến tính":
        "**Hồi quy đường thẳng** trên ≤26 tuần gần, kéo dài ra. Bắt đà mạnh nhưng **KHÔNG ghìm** "
        "(tăng phóng mãi / giảm về 0). Dùng khi chắc đà còn tiếp.",
}


def wma3(y):
    """WMA 3 tuần, trọng số 0.2/0.3/0.5 (gần nhất nặng nhất). Fallback khi <3 tuần."""
    if len(y) >= 3:
        return 0.2*float(y[-3]) + 0.3*float(y[-2]) + 0.5*float(y[-1])
    if len(y) >= 1:
        return float(np.mean(y))
    return 0.0


def forecast(method, comp, fut_dates, yoy_u, yoy_ratio, growth):
    """
    Trả (list units theo từng fut_date, note|None).
    comp: DataFrame tuần TRỌN (cột 'units'); fut_dates: list ngày tuần tương lai;
    yoy_u: {YYYY-MM-DD: units năm ngoái}; yoy_ratio: hệ số YoY; growth: % overlay/tuần.
    """
    y = comp["units"].astype(float).values
    wma = wma3(y)
    H = len(fut_dates)
    note = None

    def yoy_or(base):
        o = []
        for d in fut_dates:
            lv = yoy_u.get(pd.Timestamp(d).strftime("%Y-%m-%d"))
            o.append(float(lv)*yoy_ratio if (lv is not None and pd.notna(lv) and yoy_ratio) else base)
        return o

    out = []
    if method.startswith("Auto") or method.startswith("Mùa vụ"):
        out = yoy_or(wma)   # có năm ngoái → YoY; thiếu → WMA 3 tuần
        has_yoy = any(yoy_u.get(pd.Timestamp(d).strftime("%Y-%m-%d")) for d in fut_dates)
        if method.startswith("Mùa vụ") and not has_yoy:
            note = "Chưa có data năm ngoái cho các tuần này → tạm dùng WMA 3 tuần."
    elif method.startswith("WMA"):
        out = [wma]*H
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
            note = f"Damped Trend cần ≥6 tuần ổn (hiện {len(y)}) → tạm dùng WMA 3 tuần."
            out = [wma]*H
    elif method.startswith("Xu hướng"):
        n = min(len(y), 26)
        if n >= 2:
            a, b = np.polyfit(np.arange(n), y[-n:], 1)
            out = [max(0, float(a*(n+i)+b)) for i in range(H)]
        else:
            out = [wma]*H

    if not out:
        out = [wma]*H
    return [round(v*((1+growth/100)**i), 0) for i, v in enumerate(out)], note
