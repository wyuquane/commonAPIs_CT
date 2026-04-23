"""
Chương trình hiển thị thông tin thành phố:
  - Tọa độ (lat, lon) từ OpenStreetMap Nominatim
  - Thời tiết hiện tại từ Open-Meteo (không cần API key)
  - Các công viên gần đó từ Overpass API
  - Hiển thị kết quả ra console
  - Vẽ bản đồ với folium (icon thời tiết + khoảng cách đến công viên)

Cài đặt thư viện cần thiết:
    pip install requests folium
"""

import math
import sys
import webbrowser
import os
import urllib.parse

import requests
import folium


# ─────────────────────────────────────────────
# Bước 1 – Lấy tọa độ từ Nominatim
# ─────────────────────────────────────────────
def get_coordinates(city_name: str) -> tuple[float, float, str]:
    """Trả về (lat, lon, display_name) của thành phố."""
    url = "https://nominatim.openstreetmap.org/search"
    params = {
        "q": city_name,
        "format": "json",
        "limit": 1,
    }
    headers = {"User-Agent": "CityInfoApp/1.0"}
    resp = requests.get(url, params=params, headers=headers, timeout=10)
    resp.raise_for_status()
    results = resp.json()
    if not results:
        raise ValueError(f"Không tìm thấy thành phố: '{city_name}'")
    r = results[0]
    return float(r["lat"]), float(r["lon"]), r["display_name"]


# ─────────────────────────────────────────────
# Bước 2 – Lấy thời tiết từ Open-Meteo (miễn phí, không cần API key)
# ─────────────────────────────────────────────
# Bảng mã WMO weather code → mô tả tiếng Anh + emoji icon
WMO_CODES: dict[int, tuple[str, str]] = {
    0:  ("Clear sky",            "☀️"),
    1:  ("Mainly clear",         "🌤️"),
    2:  ("Partly cloudy",        "⛅"),
    3:  ("Overcast",             "☁️"),
    45: ("Fog",                  "🌫️"),
    48: ("Icy fog",              "🌫️"),
    51: ("Light drizzle",        "🌦️"),
    53: ("Moderate drizzle",     "🌦️"),
    55: ("Dense drizzle",        "🌧️"),
    61: ("Slight rain",          "🌧️"),
    63: ("Moderate rain",        "🌧️"),
    65: ("Heavy rain",           "🌧️"),
    71: ("Slight snow",          "🌨️"),
    73: ("Moderate snow",        "🌨️"),
    75: ("Heavy snow",           "❄️"),
    80: ("Slight showers",       "🌦️"),
    81: ("Moderate showers",     "🌧️"),
    82: ("Violent showers",      "⛈️"),
    95: ("Thunderstorm",         "⛈️"),
    96: ("Thunderstorm w/ hail", "⛈️"),
    99: ("Thunderstorm w/ hail", "⛈️"),
}


def get_weather(lat: float, lon: float) -> dict:
    """Trả về dict với temperature_c, condition, icon."""
    url = "https://api.open-meteo.com/v1/forecast"
    params = {
        "latitude": lat,
        "longitude": lon,
        "current": "temperature_2m,weathercode",
        "timezone": "auto",
    }
    resp = requests.get(url, params=params, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    current = data["current"]
    temp = current["temperature_2m"]
    code = int(current["weathercode"])
    condition, icon = WMO_CODES.get(code, ("Unknown", "🌡️"))
    return {"temperature_c": temp, "condition": condition, "icon": icon, "code": code}


# ─────────────────────────────────────────────
# Bước 3 – Tìm công viên gần đó qua Overpass API
# ─────────────────────────────────────────────
# Thử lần lượt các mirror nếu mirror trước lỗi
OVERPASS_MIRRORS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
]


def _overpass_request(query: str) -> dict:
    """Gửi Overpass query, thử lần lượt các mirror cho đến khi thành công."""
    body = urllib.parse.urlencode({"data": query})
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Accept":       "application/json",
        "User-Agent":   "CityInfoApp/1.0",
    }
    last_err = None
    for mirror in OVERPASS_MIRRORS:
        try:
            resp = requests.post(mirror, data=body, headers=headers, timeout=30)
            if resp.status_code == 200:
                return resp.json()
            last_err = f"HTTP {resp.status_code} ({mirror})"
        except requests.RequestException as e:
            last_err = f"{e} ({mirror})"
    raise RuntimeError(f"Tất cả Overpass mirrors đều thất bại. Lỗi cuối: {last_err}")


def get_nearby_parks(lat: float, lon: float, radius_m: int = 1500) -> list[dict]:
    """
    Trả về danh sách công viên trong bán kính radius_m mét.
    Mỗi phần tử: {name, lat, lon}
    """
    query = (
        f"[out:json][timeout:25];"
        f"("
        f'node["leisure"="park"](around:{radius_m},{lat},{lon});'
        f'way["leisure"="park"](around:{radius_m},{lat},{lon});'
        f'relation["leisure"="park"](around:{radius_m},{lat},{lon});'
        f");"
        f"out center;"
    )
    data = _overpass_request(query)
    elements = data.get("elements", [])

    parks = []
    for el in elements:
        # node có lat/lon trực tiếp; way/relation có center
        if el["type"] == "node":
            plat, plon = el["lat"], el["lon"]
        else:
            center = el.get("center", {})
            plat = center.get("lat")
            plon = center.get("lon")
        if plat is None or plon is None:
            continue
        name = el.get("tags", {}).get("name", "Unnamed park")
        parks.append({"name": name, "lat": plat, "lon": plon})

    # Loại bỏ trùng lặp theo tên
    seen = set()
    unique = []
    for p in parks:
        if p["name"] not in seen:
            seen.add(p["name"])
            unique.append(p)
    return unique


# ─────────────────────────────────────────────
# Tiện ích: tính khoảng cách Haversine (km)
# ─────────────────────────────────────────────
def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    R = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return R * 2 * math.asin(math.sqrt(a))


# ─────────────────────────────────────────────
# Bước 4 – In kết quả ra console
# ─────────────────────────────────────────────
def print_results(city: str, lat: float, lon: float,
                  weather: dict, parks: list[dict]) -> None:
    print(f"\nCity: {city}")
    print(f"Coordinates: ({lat:.4f}, {lon:.4f})")
    print(f"\nWeather:")
    print(f"  Temperature: {weather['temperature_c']}°C")
    print(f"  Condition: {weather['icon']} {weather['condition']}")
    print(f"\nNearby places:")
    if parks:
        for i, p in enumerate(parks, 1):
            dist = haversine_km(lat, lon, p["lat"], p["lon"])
            print(f"  {i}. {p['name']}  ({dist:.2f} km)")
    else:
        print("  (Không tìm thấy công viên nào)")


# ─────────────────────────────────────────────
# Bước 5 – Vẽ bản đồ với Folium
# ─────────────────────────────────────────────
def build_map(city: str, lat: float, lon: float,
              weather: dict, parks: list[dict],
              output_file: str = "map.html") -> str:
    m = folium.Map(location=[lat, lon], zoom_start=14, tiles="OpenStreetMap")

    # Popup trung tâm thành phố với icon thời tiết
    center_popup = (
        f"<b>{city}</b><br>"
        f"{weather['icon']} {weather['condition']}<br>"
        f"🌡️ {weather['temperature_c']}°C<br>"
        f"({lat:.4f}, {lon:.4f})"
    )
    folium.Marker(
        location=[lat, lon],
        popup=folium.Popup(center_popup, max_width=200),
        tooltip=f"{city} – {weather['icon']} {weather['temperature_c']}°C",
        icon=folium.Icon(color="blue", icon="info-sign"),
    ).add_to(m)

    # Vẽ các công viên
    for p in parks:
        dist_km = haversine_km(lat, lon, p["lat"], p["lon"])
        popup_text = (
            f"<b>{p['name']}</b><br>"
            f"📍 ({p['lat']:.4f}, {p['lon']:.4f})<br>"
            f"📏 Cách trung tâm: {dist_km:.2f} km"
        )
        folium.Marker(
            location=[p["lat"], p["lon"]],
            popup=folium.Popup(popup_text, max_width=220),
            tooltip=f"🌳 {p['name']} – {dist_km:.2f} km",
            icon=folium.Icon(color="green", icon="tree-deciduous", prefix="glyphicon"),
        ).add_to(m)

        # Đường thẳng từ trung tâm đến công viên
        folium.PolyLine(
            locations=[[lat, lon], [p["lat"], p["lon"]]],
            color="#2ecc71",
            weight=1.5,
            opacity=0.6,
            tooltip=f"{dist_km:.2f} km",
        ).add_to(m)

    m.save(output_file)
    return os.path.abspath(output_file)


# ─────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────
def main() -> None:
    if len(sys.argv) > 1:
        city_input = " ".join(sys.argv[1:])
    else:
        city_input = input("Nhập tên thành phố: ").strip()

    if not city_input:
        print("Lỗi: Tên thành phố không được để trống.")
        sys.exit(1)

    print(f"\n⏳ Đang tra cứu thông tin cho '{city_input}'...")

    # Bước 1: tọa độ
    print("  [1/3] Lấy tọa độ...")
    lat, lon, display_name = get_coordinates(city_input)

    # Bước 2: thời tiết
    print("  [2/3] Lấy thời tiết...")
    weather = get_weather(lat, lon)

    # Bước 3: công viên
    print("  [3/3] Tìm công viên gần đó...")
    try:
        parks = get_nearby_parks(lat, lon, radius_m=1500)
    except RuntimeError as e:
        print(f"  ⚠️  {e}")
        parks = []

    # Bước 4: in console
    print_results(city_input, lat, lon, weather, parks)

    # Bước 5: vẽ bản đồ
    map_file = "map.html"
    path = build_map(city_input, lat, lon, weather, parks, map_file)
    print(f"\n🗺️  Bản đồ đã được lưu tại: {path}")

    # Tự động mở trong trình duyệt
    try:
        webbrowser.open(f"file://{path}")
    except Exception:
        pass


if __name__ == "__main__":
    main()
