# -*- coding: utf-8 -*-
"""
Inventory Planner — entry (multipage).
Thêm trang Task Tracking sau = thêm 1 st.Page vào danh sách dưới.
"""
import streamlit as st

st.set_page_config(page_title="Inventory Planner", layout="wide")

pages = [
    st.Page("app_pages/inventory.py", title="Inventory Planner", icon="📦", default=True),
    # st.Page("app_pages/tracking.py", title="Task Tracking", icon="📋"),  # fold sau
]
st.navigation(pages).run()
