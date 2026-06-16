"""
map_generator.py
負責：
  1. 計算夜間安全指數
  2. 使用 Folium 建立互動式 Leaflet 地圖
     - 多條路線分色顯示，點擊顯示時間／距離／安全分數
     - 設施 Marker + Popup
"""

import math
import folium
from folium.plugins import MarkerCluster

from api_handler import SAFE_AMENITIES

FACILITY_SCORES = {k: v["score"] for k, v in SAFE_AMENITIES.items()}

TIME_TIERS = [
    (3,  1.0),
    (5,  0.7),
    (8,  0.4),
    (15, 0.2),
]

MARKER_COLORS = {
    "convenience":  "blue",
    "police":       "red",
    "hospital":     "pink",
    "pharmacy":     "purple",
    "fire_station": "orange",
}

# 多條路線的分色方案（index 0 = 最短時間，優先推薦）
ROUTE_COLORS = ["#2980b9", "#e67e22", "#27ae60"]
ROUTE_LABELS = ["推薦路線", "替代路線 2", "替代路線 3"]


def _score_label(score: int) -> tuple[str, str]:
    if score >= 80:
        return "非常安全 🟢", "#27ae60"
    elif score >= 60:
        return "安全 🟡", "#f1c40f"
    elif score >= 40:
        return "普通 🟠", "#e67e22"
    else:
        return "待加強 🔴", "#e74c3c"


# ── 夜間安全指數計算 ───────────────────────────────────────────────────────────
def calculate_safety_score(enriched_pois: list[dict], risks: list[dict] = None) -> dict:
    """
    計算夜間安全指數（0–100）。
    加分：安全設施依步行時間折扣加總。
    扣分：風險場所依步行時間折扣扣分（越近扣越多）。
    """
    total     = 0
    breakdown = []

    for poi in enriched_pois:
        route = poi.get("route")
        if route is None:
            continue

        walk_min   = route["duration_min"]
        base_score = FACILITY_SCORES.get(poi["type"], 5)

        multiplier = 0.0
        for threshold, mult in TIME_TIERS:
            if walk_min <= threshold:
                multiplier = mult
                break

        gained = round(base_score * multiplier)
        if gained > 0:
            total += gained
            breakdown.append({
                "name":     poi["name"],
                "type":     poi["label"],
                "walk_min": walk_min,
                "score":    gained,
                "is_risk":  False,
            })

    # ── 扣分：風險場所 ──────────────────────────────────────────────────────
    for risk in (risks or []):
        route = risk.get("route")
        # 風險場所沒有 OSRM 路線，用直線距離估算（已在 search 時記錄 lat/lon）
        # 若有 route 用步行時間，否則略過（太遠的不影響）
        if route is None:
            continue

        walk_min = route["duration_min"]
        base_penalty = risk.get("penalty", 10)

        multiplier = 0.0
        for threshold, mult in TIME_TIERS:
            if walk_min <= threshold:
                multiplier = mult
                break

        deducted = round(base_penalty * multiplier)
        if deducted > 0:
            total -= deducted
            breakdown.append({
                "name":     risk["name"],
                "type":     risk["label"],
                "walk_min": walk_min,
                "score":    -deducted,
                "is_risk":  True,
            })

    final_score = max(0, min(total, 100))
    label, color = _score_label(final_score)

    return {
        "score":     final_score,
        "label":     label,
        "color":     color,
        "breakdown": sorted(breakdown, key=lambda x: -x["score"]),
    }


# ── 路線安全分數：計算路線沿途最近設施步行時間 ───────────────────────────────────
def route_safety_bonus(route: dict, enriched_pois: list[dict]) -> int:
    """
    對路線 geometry 均勻取採樣點，算每個 POI 到最近採樣點的直線距離，
    換算成步行時間（80 m/min），套用時間折扣後加總。
    與起點無關，不同路線結果不同。
    """
    if not route or not route.get("geometry"):
        return 0

    geom = route["geometry"]  # [[lat, lon], ...]
    # 每隔約 50m 取一個採樣點（避免過密浪費計算）
    dist_m    = route.get("distance_m", 0)
    step      = max(1, int(len(geom) / max(1, dist_m / 50)))
    samples   = geom[::step]

    WALK_SPEED = 80.0  # 公尺/分鐘

    def _haversine_m(lat1, lon1, lat2, lon2) -> float:
        R  = 6_371_000
        φ1, φ2 = math.radians(lat1), math.radians(lat2)
        dφ = math.radians(lat2 - lat1)
        dλ = math.radians(lon2 - lon1)
        a  = math.sin(dφ/2)**2 + math.cos(φ1)*math.cos(φ2)*math.sin(dλ/2)**2
        return R * 2 * math.asin(math.sqrt(a))

    bonus = 0
    for poi in enriched_pois:
        # 找路線上最近的採樣點
        min_dist = min(
            _haversine_m(poi["lat"], poi["lon"], s[0], s[1])
            for s in samples
        )
        walk_min = min_dist / WALK_SPEED

        multiplier = 0.0
        for threshold, mult in TIME_TIERS:
            if walk_min <= threshold:
                multiplier = mult
                break

        bonus += round(FACILITY_SCORES.get(poi["type"], 0) * multiplier)

    return min(bonus, 30)


# ── Folium 地圖建立 ────────────────────────────────────────────────────────────
def build_map(
    origin:          dict,
    destination:     dict,
    routes:          list[dict],
    enriched_pois:   list[dict],
    safety:          dict,
    best_route_idx:  int = 0,
    risks:           list[dict] = None,
) -> folium.Map:
    """
    建立 Folium（Leaflet）地圖：
    - 多條路線分色 Polyline，點擊彈出時間／距離資訊
    - index=0（最短時間）設為推薦，線條較粗、不透明
    - 起點 / 終點 Marker
    - 安全設施 MarkerCluster
    - 右下角安全指數浮動框
    """
    center_lat = (origin["lat"] + destination["lat"]) / 2
    center_lon = (origin["lon"] + destination["lon"]) / 2

    m = folium.Map(
        location=[center_lat, center_lon],
        zoom_start=15,
        tiles="CartoDB positron",
    )

    main_route = routes[0] if routes else None

    # ── 多條路線 Polyline ──────────────────────────────────────────────────
    # 先畫非最佳路線，讓最佳路線覆蓋在最上層
    for route in reversed(routes):
        idx      = route["index"]
        color    = ROUTE_COLORS[idx] if idx < len(ROUTE_COLORS) else "#888"
        label    = ROUTE_LABELS[idx] if idx < len(ROUTE_LABELS) else f"路線 {idx+1}"
        is_best  = (idx == best_route_idx)

        popup_html = f"""
        <div style="font-family:sans-serif;min-width:180px">
          <b style="font-size:14px">{label}</b><br>
          <span style="color:#555">🚶 步行時間：</span>
          <b>{route['duration_min']} 分鐘</b><br>
          <span style="color:#555">📏 距離：</span>
          <b>{route['distance_m']} 公尺</b>
          {'<br><span style="color:#27ae60;font-size:12px">✅ 綜合推薦（時間＋安全）</span>' if is_best else ''}
        </div>
        """

        folium.PolyLine(
            locations=route["geometry"],
            color=color,
            weight=7 if is_best else 4,
            opacity=0.85 if is_best else 0.55,
            tooltip=f"{label}｜{route['duration_min']} 分鐘｜{route['distance_m']} 公尺",
            popup=folium.Popup(popup_html, max_width=240),
        ).add_to(m)

    # ── 起點 Marker ────────────────────────────────────────────────────────
    folium.Marker(
        location=[origin["lat"], origin["lon"]],
        tooltip="🏠 起點",
        popup=folium.Popup(
            f"<b>🏠 起點</b><br>{origin['display_name']}",
            max_width=300,
        ),
        icon=folium.Icon(color="green", icon="home", prefix="fa"),
    ).add_to(m)

    # ── 終點 Marker ────────────────────────────────────────────────────────
    dest_extra = ""
    if main_route:
        dest_extra = (
            f"<br>🚶 步行時間：<b>{main_route['duration_min']} 分鐘</b>"
            f"<br>📏 距離：<b>{main_route['distance_m']} 公尺</b>"
        )
    folium.Marker(
        location=[destination["lat"], destination["lon"]],
        tooltip="🎯 終點",
        popup=folium.Popup(
            f"<b>🎯 終點</b><br>{destination['display_name']}{dest_extra}",
            max_width=300,
        ),
        icon=folium.Icon(color="darkred", icon="flag", prefix="fa"),
    ).add_to(m)

    # ── 安全設施 Marker ────────────────────────────────────────────────────
    cluster = MarkerCluster(name="安全設施").add_to(m)

    for poi in enriched_pois:
        route  = poi.get("route")
        color  = MARKER_COLORS.get(poi["type"], "gray")

        if route:
            dist_text = f"{route['duration_min']} 分鐘步行（{route['distance_m']} 公尺）"
        else:
            dist_text = "無法計算"

        popup_html = (
            f"<b>{poi['label']}</b><br>"
            f"{poi['name']}<br>"
            f"🚶 {dist_text}"
        )

        folium.Marker(
            location=[poi["lat"], poi["lon"]],
            tooltip=f"{poi['label']} {poi['name']}",
            popup=folium.Popup(popup_html, max_width=240),
            icon=folium.Icon(color=color, icon="shield", prefix="fa"),
        ).add_to(cluster)

        # 淡虛線：起點 → 設施
        if route and route.get("geometry"):
            folium.PolyLine(
                locations=route["geometry"],
                color=MARKER_COLORS.get(poi["type"], "gray"),
                weight=2,
                opacity=0.35,
                dash_array="5 5",
            ).add_to(m)

    # ── 風險場所 Marker（紅色圓點，不 cluster 避免顏色被蓋掉）─────────────
    if risks:
        risk_group = folium.FeatureGroup(name="⚠️ 風險場所", show=True).add_to(m)
        for risk in risks:
            penalty_text = f"扣 {risk.get('penalty', 0)} 分"
            route = risk.get("route")
            dist_text = (f"{route['duration_min']} 分鐘步行（{route['distance_m']} 公尺）"
                         if route else "無法計算")
            popup_html = (
                f"<div style='font-family:sans-serif;min-width:160px'>"
                f"<b style='color:#e74c3c'>{risk['label']}</b><br>"
                f"{risk['name']}<br>"
                f"🚶 {dist_text}<br>"
                f"<span style='color:#e74c3c;font-weight:700'>⚠️ {penalty_text}</span>"
                f"</div>"
            )
            # 外圈大圓（半透明）+ 內圈實心
            folium.CircleMarker(
                location=[risk["lat"], risk["lon"]],
                radius=14,
                color="#e74c3c",
                weight=2,
                fill=True,
                fill_color="#e74c3c",
                fill_opacity=0.15,
            ).add_to(risk_group)
            folium.CircleMarker(
                location=[risk["lat"], risk["lon"]],
                radius=7,
                color="#e74c3c",
                weight=2,
                fill=True,
                fill_color="#c0392b",
                fill_opacity=0.9,
                tooltip=f"⚠️ {risk['label']}｜{risk['name']}｜{penalty_text}",
                popup=folium.Popup(popup_html, max_width=240),
            ).add_to(risk_group)

    folium.LayerControl().add_to(m)

    # ── postMessage listener：父頁面可發 {type:'flyTo', lat, lon} 控制地圖 ──
    postmsg_js = """
    <script>
    window.addEventListener('message', function(e) {
        if (!e.data || e.data.type !== 'flyTo') return;
        var lat = e.data.lat, lon = e.data.lon;
        if (typeof lat !== 'number' || typeof lon !== 'number') return;
        var map = Object.values(window).find(function(v) {
            return v && typeof v === 'object' && typeof v.flyTo === 'function' && v._container;
        });
        if (map) { map.flyTo([lat, lon], 17, {animate: true, duration: 0.8}); }
    });
    </script>
    """
    m.get_root().html.add_child(folium.Element(postmsg_js))

    # ── 右下角路線圖例 + 安全指數 ─────────────────────────────────────────
    legend_rows = ""
    for route in routes:
        idx   = route["index"]
        color = ROUTE_COLORS[idx] if idx < len(ROUTE_COLORS) else "#888"
        label = ROUTE_LABELS[idx] if idx < len(ROUTE_LABELS) else f"路線 {idx+1}"
        star  = " ⭐" if idx == best_route_idx else ""
        legend_rows += (
            f'<div style="display:flex;align-items:center;gap:8px;margin:4px 0">'
            f'<div style="width:28px;height:4px;background:{color};border-radius:2px"></div>'
            f'<span style="font-size:12px">{label}{star} &nbsp;'
            f'{route["duration_min"]} 分 / {route["distance_m"]} 公尺</span>'
            f'</div>'
        )

    overlay_html = f"""
    <div style="
        position:fixed; bottom:40px; right:15px;
        min-width:220px;
        background:rgba(255,255,255,0.96);
        border-radius:12px;
        box-shadow:0 4px 16px rgba(0,0,0,0.18);
        padding:14px 16px;
        font-family:sans-serif;
        z-index:1000;
    ">
      <div style="font-size:11px;color:#999;text-transform:uppercase;
                  letter-spacing:.06em;margin-bottom:6px">夜間安全指數</div>
      <div style="font-size:34px;font-weight:800;color:{safety['color']};line-height:1">
        {safety['score']}
      </div>
      <div style="font-size:13px;color:{safety['color']};margin-bottom:12px">
        {safety['label']}
      </div>
      <hr style="border:none;border-top:1px solid #eee;margin:8px 0"/>
      <div style="font-size:11px;color:#999;text-transform:uppercase;
                  letter-spacing:.06em;margin-bottom:6px">路線選項</div>
      {legend_rows if legend_rows else '<span style="font-size:12px;color:#aaa">無路線資料</span>'}
    </div>
    """
    m.get_root().html.add_child(folium.Element(overlay_html))

    return m


def save_map(folium_map: folium.Map, path: str) -> None:
    """存為獨立 HTML（含完整 Leaflet JS/CSS），由 Flask /map 路由 serve。"""
    folium_map.save(path)
