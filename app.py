"""學區好物交換所｜第二階段整合與改造版：目前位置 + OSM 選點 + Nominatim 地標反查 + 直線距離。"""
from datetime import date, time
import math
import os
import threading
import time as time_mod
from urllib.parse import quote_plus

import folium
import requests
import streamlit as st
from streamlit_folium import st_folium
from streamlit_geolocation import streamlit_geolocation

st.set_page_config(page_title="學區好物交換所", page_icon="♻️", layout="wide")

CATEGORIES = ["課本講義", "3C 數位", "宿舍家電", "日用雜貨", "以物易物"]
MAP_START = [24.1500, 120.6840]
NOMINATIM_URL = "https://nominatim.openstreetmap.org/reverse"
NOMINATIM_USER_AGENT = "CampusGoodExchange/1.0 (https://openstreetmap.org; edu-nearby-gathering)"

_nominatim_lock = threading.Lock()
_last_nominatim_call = 0.0

DEMO = [
    {
        "id": "D001",
        "title": "微積分原文書＋筆記交換",
        "category": "課本講義",
        "date": "2026-12-12",
        "time": "17:30",
        "place": "臺中科大中商大樓門口",
        "address": "臺中市北區三民路三段129號",
        "lat": 24.1500,
        "lng": 120.6840,
        "capacity": 2,
        "joined": 1,
        "host": "林同學",
        "participants": ["林同學"],
    },
    {
        "id": "D002",
        "title": "二手機械鍵盤（青軸）面交",
        "category": "3C 數位",
        "date": "2026-12-13",
        "time": "14:00",
        "place": "一中街水利大樓廣場",
        "address": "臺中市北區尊賢街7號前",
        "lat": 24.1489,
        "lng": 120.6854,
        "capacity": 2,
        "joined": 2,
        "host": "阿凱",
        "participants": ["阿凱", "小宇"],
    },
    {
        "id": "D003",
        "title": "畢業出清：桌面小風扇與檯燈",
        "category": "宿舍家電",
        "date": "2026-12-14",
        "time": "19:00",
        "place": "中友百貨星巴克旁",
        "address": "臺中市北區三民路三段161號",
        "lat": 24.1519,
        "lng": 120.6848,
        "capacity": 2,
        "joined": 1,
        "host": "雅婷",
        "participants": ["雅婷"],
    },
]


def secret(name):
    try:
        return str(st.secrets.get(name, "")).strip()
    except Exception:
        return os.getenv(name, "").strip()


URL, TOKEN = secret("GAS_WEB_APP_URL"), secret("GAS_API_TOKEN")

if "demo_events" not in st.session_state:
    st.session_state.demo_events = [
        {
            **item,
            "participants": list(item.get("participants") or ([item["host"]] if item.get("host") else [])),
        }
        for item in DEMO
    ]
if "demo_joins" not in st.session_state:
    st.session_state.demo_joins = [
        {"eventId": item["id"], "name": name}
        for item in st.session_state.demo_events
        for name in item["participants"]
    ]

for key, value in {
    "pick_lat": MAP_START[0],
    "pick_lng": MAP_START[1],
    "picked": False,
    "handled_click": None,
    "map_center": MAP_START[:],
    "map_zoom": 16,
    "map_key_id": 0,
    "place": "",
    "address": "",
    "geocode_notice": "",
    "pending_reset_place_fields": False,
    "origin_lat": None,
    "origin_lng": None,
}.items():
    if key not in st.session_state:
        st.session_state[key] = value

if st.session_state.pending_reset_place_fields:
    st.session_state.place = ""
    st.session_state.address = ""
    st.session_state.geocode_notice = ""
    st.session_state.pending_reset_place_fields = False


def request_api(endpoint, token, payload):
    response = requests.post(endpoint, json={**payload, "token": token}, timeout=20)
    response.raise_for_status()
    try:
        data = response.json()
    except ValueError as exc:
        raise RuntimeError("GAS 回傳的不是 JSON，請檢查部署存取權與 /exec 網址") from exc
    if data.get("status") != "ok":
        raise RuntimeError(data.get("message", "GAS 回傳錯誤"))
    return data


def gas_post(payload):
    return request_api(URL, TOKEN, payload)


@st.cache_data(ttl=20)
def fetch_events(endpoint, token):
    return request_api(endpoint, token, {"action": "listEvents"}).get("events", [])


def get_events():
    if URL:
        if not TOKEN:
            raise RuntimeError("請設定 GAS_API_TOKEN")
        return fetch_events(URL, TOKEN)
    return st.session_state.demo_events


def extract_participants(item):
    raw = item.get("participants") or item.get("attendees") or item.get("members") or item.get("joinedNames")
    names = []
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, dict):
                n = str(entry.get("name", "")).strip()
            else:
                n = str(entry).strip()
            if n:
                names.append(n)
    elif isinstance(raw, str) and raw.strip():
        for part in raw.replace("、", ",").replace("，", ",").split(","):
            n = part.strip()
            if n:
                names.append(n)

    host = str(item.get("host", "")).strip()
    if host and all(n.casefold() != host.casefold() for n in names):
        names.insert(0, host)

    deduped = []
    for n in names:
        if all(existing.casefold() != n.casefold() for existing in deduped):
            deduped.append(n)
    return deduped


def event_booking_state(item):
    """將活動人數統一換算為一對一預約狀態（0/1 或報名已滿）。"""
    host_name = str(item.get("host", "")).strip()
    joined_count = int(item.get("joined") or 0)
    capacity_count = int(item.get("capacity") or 0)
    reserved_count = max(0, joined_count - 1) if host_name else joined_count
    is_full = reserved_count >= 1 or (capacity_count > 0 and joined_count >= capacity_count)
    return host_name, reserved_count, is_full


def validate_join(item, raw_name):
    clean_name = (raw_name or "").strip()
    if not clean_name:
        raise ValueError("請填報名暱稱")

    _, _, is_full = event_booking_state(item)
    if is_full:
        raise ValueError("報名已滿")

    participants = extract_participants(item)
    if any(existing.casefold() == clean_name.casefold() for existing in participants):
        raise ValueError("這個暱稱已預約，或與發起人暱稱重複")

    return clean_name


def distance_km(lat1, lng1, lat2, lng2):
    """Haversine 公式：兩點間地表直線距離，非道路里程。"""
    earth_km = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    value = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * earth_km * math.asin(math.sqrt(min(1.0, max(0.0, value))))


@st.cache_data(ttl=3600, show_spinner=False)
def _fetch_nominatim_reverse(lat_round, lng_round):
    """透過 OSM Nominatim 反向查詢座標對應地標與地址（嚴格限制每秒最多 1 次請求）。"""
    global _last_nominatim_call
    with _nominatim_lock:
        elapsed = time_mod.monotonic() - _last_nominatim_call
        if elapsed < 1.05:
            time_mod.sleep(1.05 - elapsed)
        try:
            response = requests.get(
                NOMINATIM_URL,
                params={
                    "format": "jsonv2",
                    "lat": lat_round,
                    "lon": lng_round,
                    "zoom": 18,
                    "addressdetails": 1,
                    "accept-language": "zh-TW,zh;q=0.9,en;q=0.8",
                },
                headers={"User-Agent": NOMINATIM_USER_AGENT},
                timeout=8,
            )
        finally:
            _last_nominatim_call = time_mod.monotonic()
    response.raise_for_status()
    return response.json()


def reverse_geocode_place(lat, lng):
    """將 Nominatim 回傳整理為建議地標與地址；失敗時回傳空值與提示訊息。"""
    try:
        data = _fetch_nominatim_reverse(round(float(lat), 5), round(float(lng), 5))
    except Exception as exc:
        return "", "", f"地標自動查詢失敗，請手動填寫（{exc}）"

    addr = data.get("address") or {}
    place_candidates = [data.get("name")] + [
        addr.get(k)
        for k in (
            "amenity",
            "shop",
            "building",
            "university",
            "school",
            "college",
            "leisure",
            "tourism",
            "road",
            "neighbourhood",
            "suburb",
        )
    ]
    suggested_place = next((str(v).strip() for v in place_candidates if v and str(v).strip()), "")

    city = str(addr.get("city") or addr.get("county") or "").strip()
    district = str(addr.get("city_district") or addr.get("town") or addr.get("district") or "").strip()
    suburb = str(addr.get("suburb") or addr.get("neighbourhood") or "").strip()
    road = str(addr.get("road") or "").strip()
    house_number = str(addr.get("house_number") or "").strip()

    parts = []
    for part in (city, district):
        if part and part not in parts:
            parts.append(part)
    if road:
        road_part = f"{road}{house_number}" if house_number else road
        parts.append(road_part)
    elif suburb and suburb not in parts:
        parts.append(suburb)

    suggested_address = "".join(parts).strip() or str(data.get("display_name") or "").strip()
    if not suggested_place and suggested_address:
        suggested_place = road or suburb or "地圖選取面交點"

    return suggested_place, suggested_address, "已依 OSM Nominatim 自動帶入建議地標與地址（可自由修改）。"


def show_flash_message():
    message = st.session_state.pop("success_message", None)
    if message:
        st.success(message)


st.title("♻️ 學區好物交換所")
st.caption("一中商圈／中科大周邊二手物交換與面交市集：瀏覽器定位、OSM 地圖選點與 Nominatim 地標反查、直線距離；未使用 Google Maps API Key。")
st.info("GAS 試算表雲端資料" if URL else "示範資料模式（只存在目前程式執行記憶體）")
show_flash_message()

with st.sidebar:
    st.header("我的位置")
    mode = st.radio("選擇出發位置", ["瀏覽器目前位置", "手動輸入座標"])
    origin_lat = origin_lng = None
    if mode == "瀏覽器目前位置":
        position = streamlit_geolocation()
        if position and position.get("latitude") is not None and position.get("longitude") is not None:
            st.session_state.origin_lat = float(position["latitude"])
            st.session_state.origin_lng = float(position["longitude"])
        origin_lat, origin_lng = st.session_state.origin_lat, st.session_state.origin_lng
        if origin_lat is not None:
            st.success("已取得目前位置（切換模式後仍保留）")
        else:
            st.caption("按定位按鈕並允許瀏覽器存取位置；也可改用手動輸入。")
    else:
        origin_lat = st.number_input("緯度", min_value=-90.0, max_value=90.0, value=24.1500, format="%.5f")
        origin_lng = st.number_input("經度", min_value=-180.0, max_value=180.0, value=120.6840, format="%.5f")

    st.header("篩選與搜尋")
    keyword = st.text_input("關鍵字搜尋", placeholder="搜尋好物、面交地點或發起人")
    category_filter = st.selectbox("物品類別", ["全部"] + CATEGORIES)
    max_km = st.slider("距離範圍（直線）公里", 1, 50, 20)
    hide_full = st.checkbox("隱藏報名已滿活動", value=False)
    include_unknown = st.checkbox("顯示無法計算距離的活動", value=True)
    st.caption("無法計算距離時，可能是尚未允許定位或活動沒有座標。出發位置不寫入試算表。")

left, right = st.columns([1.4, 1])
with left:
    st.header("面交／交換清單")
    try:
        events = get_events()
    except Exception as exc:
        st.error(f"讀取失敗：{exc}")
        events = []

    kw = keyword.strip().casefold()
    shown = []
    for raw_item in events:
        item = dict(raw_item)
        participants = extract_participants(item)
        item["participants"] = participants
        joined_count = int(item.get("joined") or 0)
        if joined_count < len(participants):
            joined_count = len(participants)
            item["joined"] = joined_count
        _, _, is_full = event_booking_state(item)

        if hide_full and is_full:
            continue

        if kw:
            searchable = " ".join(
                [
                    str(item.get("title", "")),
                    str(item.get("category", "")),
                    str(item.get("place", "")),
                    str(item.get("address", "")),
                    str(item.get("host", "")),
                ]
            ).casefold()
            if kw not in searchable:
                continue

        lat, lng = item.get("lat"), item.get("lng")
        try:
            item["distance"] = (
                distance_km(origin_lat, origin_lng, float(lat), float(lng))
                if origin_lat is not None and origin_lng is not None and lat is not None and lng is not None
                else None
            )
        except (TypeError, ValueError):
            item["distance"] = None

        if category_filter != "全部" and item.get("category") != category_filter:
            continue

        if item["distance"] is None:
            if include_unknown:
                shown.append(item)
        elif item["distance"] <= max_km:
            shown.append(item)

    shown.sort(key=lambda item: item["distance"] if item["distance"] is not None else math.inf)

    if not shown:
        st.info("目前範圍內沒有符合條件的活動。")

    for item in shown:
        host_name, reserved_count, is_full = event_booking_state(item)
        participants = item.get("participants") or []

        with st.container(border=True):
            status_badge = " 🔴 報名已滿" if is_full else ""
            st.subheader(f"{item.get('title', '未命名活動')}{status_badge}")
            st.write(f"{item.get('category', '')}｜{item.get('date', '')} {item.get('time', '')}")
            st.write(f"📍 {item.get('place', '')}｜{item.get('address', '')}")

            slot_text = "報名已滿" if is_full else "名額：0 / 1"
            st.write(f"發起人：{host_name}｜{slot_text}")

            attendees = [p for p in participants if p.casefold() != host_name.casefold()]
            with st.expander(f"已預約名單（{reserved_count} 人）"):
                if attendees:
                    st.write("、".join(attendees))
                elif reserved_count == 0:
                    st.caption("目前尚無人預約。")
                if reserved_count > len(attendees):
                    st.caption(f"另有 {reserved_count - len(attendees)} 位已預約成員（目前 GAS 後端僅回傳總人數與發起人）。")

            dist = item.get("distance")
            st.metric("直線距離", f"{dist:.1f} 公里" if dist is not None else "尚無座標或尚未定位")

            destination = (
                f"{item.get('lat')},{item.get('lng')}"
                if item.get("lat") is not None and item.get("lng") is not None
                else item.get("address", "")
            )
            if origin_lat is not None and origin_lng is not None:
                url = (
                    f"https://www.google.com/maps/dir/?api=1"
                    f"&origin={quote_plus(f'{origin_lat},{origin_lng}')}"
                    f"&destination={quote_plus(str(destination))}"
                )
            else:
                url = f"https://www.google.com/maps/search/?api=1&query={quote_plus(str(destination))}"
            st.link_button("開啟 Google Maps 導航（網址連結）", url)

            with st.form(f"join_{item.get('id')}"):
                name = st.text_input("報名暱稱", key=f"name_{item.get('id')}", disabled=is_full)
                join = st.form_submit_button("報名已滿" if is_full else "報名", disabled=is_full)

            if join:
                try:
                    clean_name = validate_join(item, name)
                    if URL:
                        with st.spinner("正在送出報名至雲端試算表..."):
                            gas_post({"action": "joinEvent", "eventId": item["id"], "name": clean_name})
                            fetch_events.clear()
                    else:
                        target = next(row for row in st.session_state.demo_events if row["id"] == item["id"])
                        target_checked = {
                            "host": target.get("host", ""),
                            "joined": int(target.get("joined") or 0),
                            "capacity": int(target.get("capacity") or 0),
                            "participants": extract_participants(target),
                        }
                        clean_name = validate_join(target_checked, name)
                        target["joined"] = target_checked["joined"] + 1
                        target["participants"] = target_checked["participants"] + [clean_name]
                        st.session_state.demo_joins.append({"eventId": item["id"], "name": clean_name})
                    st.session_state.success_message = "報名完成"
                    st.rerun()
                except Exception as exc:
                    st.error(str(exc))

with right:
    st.header("在地圖選面交地點")
    st.caption("地圖初始顯示一中商圈／中科大周邊；點選地圖後將自動查詢並帶入地標與地址。資料來源：© OpenStreetMap contributors（Nominatim 限流每秒 1 次）。")
    map_obj = folium.Map(
        location=st.session_state.map_center,
        zoom_start=st.session_state.map_zoom,
        tiles="OpenStreetMap",
        control_scale=True,
    )
    if st.session_state.picked:
        selected = [float(st.session_state.pick_lat), float(st.session_state.pick_lng)]
        folium.Marker(selected, tooltip="目前選取的面交位置").add_to(map_obj)

    map_key = f"place_picker_{st.session_state.map_key_id}"
    result = st_folium(
        map_obj,
        height=330,
        width=None,
        key=map_key,
        returned_objects=["last_clicked", "bounds", "zoom"],
    )
    if result:
        bounds = result.get("bounds") or {}
        southwest, northeast = bounds.get("_southWest"), bounds.get("_northEast")
        if southwest and northeast:
            try:
                st.session_state.map_center = [
                    (float(southwest["lat"]) + float(northeast["lat"])) / 2,
                    (float(southwest["lng"]) + float(northeast["lng"])) / 2,
                ]
            except (KeyError, TypeError, ValueError):
                pass
        zoom = result.get("zoom")
        if isinstance(zoom, (int, float)):
            st.session_state.map_zoom = int(zoom)
        click = result.get("last_clicked")
        if click and click.get("lat") is not None and click.get("lng") is not None:
            new_click = (round(float(click["lat"]), 7), round(float(click["lng"]), 7))
            if new_click != st.session_state.handled_click:
                st.session_state.handled_click = new_click
                st.session_state.pick_lat, st.session_state.pick_lng = new_click
                st.session_state.picked = True
                with st.spinner("正在查詢 OSM Nominatim 地標與地址..."):
                    suggested_place, suggested_address, notice = reverse_geocode_place(*new_click)
                if suggested_place:
                    st.session_state.place = suggested_place
                if suggested_address:
                    st.session_state.address = suggested_address
                st.session_state.geocode_notice = notice
                st.rerun()

    if st.session_state.picked:
        st.caption(f"已選位置：{st.session_state.pick_lat:.5f}, {st.session_state.pick_lng:.5f}")
        if st.session_state.geocode_notice:
            st.caption(st.session_state.geocode_notice)
    else:
        st.warning("尚未選擇地點。請先在地圖上點選位置，再發起交換／面交。")

    with st.form("create_event"):
        title = st.text_input("交換／面交主題")
        category = st.selectbox("物品類別", CATEGORIES)
        event_date = st.date_input("預計面交日期", value=date.today())
        event_time = st.time_input("預計面交時間", value=time(18, 0))
        place = st.text_input("面交地標／大樓名稱", key="place")
        address = st.text_input("地址或面交補充說明", key="address")
        host = st.text_input("發起人暱稱")
        capacity = 2
        st.caption("一對一面交模式：建立後自動開放 1 位預約名額（0 / 1）。")
        submit = st.form_submit_button("建立面交活動", type="primary")

    if submit:
        clean_title = title.strip()
        clean_place = place.strip()
        clean_address = address.strip()
        clean_host = host.strip()
        if not st.session_state.picked:
            st.warning("請先在地圖上點選位置，再建立面交活動。")
        elif not all([clean_title, clean_place, clean_address, clean_host]):
            st.warning("請填主題、地標、地址和發起人暱稱")
        else:
            payload = {
                "action": "createEvent",
                "title": clean_title,
                "category": category,
                "date": event_date.isoformat(),
                "time": event_time.strftime("%H:%M"),
                "place": clean_place,
                "address": clean_address,
                "capacity": int(capacity),
                "host": clean_host,
                "participants": [clean_host],
                "lat": st.session_state.pick_lat,
                "lng": st.session_state.pick_lng,
            }
            try:
                if URL:
                    with st.spinner("正在建立活動並寫入雲端試算表..."):
                        gas_post(payload)
                        fetch_events.clear()
                else:
                    event_id = f"D{len(st.session_state.demo_events) + 1:03}"
                    st.session_state.demo_events.append({**payload, "id": event_id, "joined": 1})
                    st.session_state.demo_joins.append({"eventId": event_id, "name": clean_host})
                st.session_state.picked = False
                st.session_state.handled_click = None
                st.session_state.pending_reset_place_fields = True
                st.session_state.map_key_id += 1
                st.session_state.success_message = "面交活動已建立。若要再開一團，請重新在地圖上點選位置。"
                st.rerun()
            except Exception as exc:
                st.error(f"建立失敗：{exc}")

st.divider()
st.caption("距離是球面直線距離，不是開車/步行路程。地圖與地標反查資料來源：© OpenStreetMap contributors（Nominatim）；目前位置不存入試算表。")