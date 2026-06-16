"""
api_handler.py
負責所有對外 API 的請求：
  - Nominatim: 地址轉經緯度、周邊 POI 搜尋（中文關鍵字）
  - OSRM: 步行路線規劃
"""

import os
import re
import math
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed

NOMINATIM_BASE   = "https://nominatim.openstreetmap.org"
OSRM_BASE        = "http://router.project-osrm.org/route/v1/foot"
OWM_BASE         = "https://api.openweathermap.org/data/2.5/weather"
WEATHER_API_KEY  = os.getenv("WEATHER_API_KEY", "")

HEADERS = {
    "User-Agent":      "SafeNavApp/1.0 (final-project)",
    "Accept-Language": "zh-TW,zh;q=0.9",
}

# 每個安全設施類型：中文搜尋關鍵字清單 + 允許的 (class, type) 組合 + 中文標籤
# Nominatim 台灣資料的 class/type 分佈：
#   便利商店 → class=shop,       type=convenience
#   警察/派出所 → class=amenity,  type=police
#   醫院 →  class=amenity,        type=hospital
#   診所 →  class=amenity,        type=clinic / doctors / dentist
#   藥局 →  class=amenity,        type=pharmacy
#   消防 →  class=amenity,        type=fire_station  (或 class=office)
SAFE_AMENITIES = {
    "convenience": {
        "label":    "🏪 便利商店",
        "keywords": ["便利商店", "7-ELEVEN", "FamilyMart", "全家", "萊爾富", "OK超商"],
        "allowed":  {("shop", "convenience")},
        "score":    15,
    },
    "police": {
        "label":    "🚔 警察／派出所",
        "keywords": ["派出所", "警察局", "分局"],
        "allowed":  {("amenity", "police"), ("office", "government")},
        "score":    30,
    },
    "hospital": {
        "label":    "🏥 醫院／診所",
        "keywords": ["診所", "醫院附設", "衛生所"],
        "allowed":  {("amenity", "hospital"), ("amenity", "clinic"),
                     ("amenity", "doctors"), ("amenity", "dentist")},
        "score":    25,
    },
    "pharmacy": {
        "label":    "💊 藥局",
        "keywords": ["藥局", "藥房", "藥妝"],
        "allowed":  {("amenity", "pharmacy")},
        "score":    10,
    },
    "fire_station": {
        "label":    "🚒 消防局／分隊",
        "keywords": ["消防局", "消防隊", "消防分隊"],
        "allowed":  {("amenity", "fire_station"), ("office", "government")},
        "score":    20,
    },
}

# 扣分設施：夜間治安風險場所
RISK_AMENITIES = {
    "bar": {
        "label":    "🍺 酒吧／夜店",
        "keywords": ["酒吧", "Pub", "pub", "夜店", "Bar", "bar"],
        "allowed":  {("amenity", "bar"), ("amenity", "nightclub"), ("amenity", "pub")},
        "penalty":  20,
    },
    "ktv": {
        "label":    "🎤 KTV／歌廳",
        "keywords": ["KTV", "卡拉OK", "歌廳", "錢櫃", "好樂迪"],
        "allowed":  {("amenity", "karaoke"), ("amenity", "entertainment_centre")},
        "penalty":  15,
    },
    "betel_nut": {
        "label":    "🌿 檳榔攤",
        "keywords": ["檳榔攤", "檳榔"],
        "allowed":  {("shop", "tobacco"), ("shop", "kiosk")},
        "penalty":  10,
    },
    "pawnshop": {
        "label":    "🏦 當鋪",
        "keywords": ["當舖", "當鋪"],
        "allowed":  {("shop", "pawnbroker")},
        "penalty":  10,
    },
    "casino": {
        "label":    "🎰 電子遊藝場",
        "keywords": ["電子遊藝場", "賭場", "電玩"],
        "allowed":  {("amenity", "casino"), ("leisure", "amusement_arcade")},
        "penalty":  15,
    },
    "adult": {
        "label":    "🚫 成人場所",
        "keywords": ["三溫暖", "汽車旅館", "情趣"],
        "allowed":  {("amenity", "brothel"), ("amenity", "stripclub"),
                     ("tourism", "motel"), ("leisure", "adult_gaming_centre")},
        "penalty":  10,
    },
}


# ── Nominatim 反向地理編碼（座標 → 地址）─────────────────────────────────────
def reverse_geocode(lat: float, lon: float) -> str | None:
    """
    將 GPS 座標轉為短版中文地址。
    先用 zoom=18（街道級）查詢，若結果為空或無路名，
    再用 zoom=16（區級）兜底，確保至少回傳縣市+區名。
    回傳地址字串，完全失敗時回傳 None。
    """
    def _query(zoom: int) -> str | None:
        try:
            resp = requests.get(
                f"{NOMINATIM_BASE}/reverse",
                params={
                    "lat": lat, "lon": lon,
                    "format": "json",
                    "zoom": zoom,
                    "addressdetails": 1,
                },
                headers=HEADERS,
                timeout=10,
            )
            resp.raise_for_status()
            data = resp.json()
            if "error" in data:
                return None
            return _short_display(data.get("address", {}), data.get("display_name", ""))
        except requests.RequestException:
            return None

    result = _query(zoom=18)

    # 若結果只有縣市（無路名、地標），用較低 zoom 補充區級地址
    if result and len(result) <= 6:
        coarse = _query(zoom=14)
        if coarse:
            result = coarse

    return result


# ── 台灣地址解析 ───────────────────────────────────────────────────────────────
def _parse_tw_address(address: str) -> tuple[str, str]:
    """
    解析台灣中文地址，回傳 (street, city) 供 Nominatim structured search。
    格式：新竹市東區光復路二段101號 → street='101 光復路二段', city='新竹市'
    解析失敗時 street='' city=''，讓呼叫方 fallback 到 q= 搜尋。
    """
    addr = address.strip()

    # 縣市（2–3 字 + 縣/市）
    city_m = re.match(r"^([^\s]{2,4}(?:縣|市))", addr)
    city   = city_m.group(1) if city_m else ""

    # 門號（數字 + 號，允許在字串末尾或後面跟樓層）
    house_m = re.search(r"(\d+)\s*號", addr)
    house   = house_m.group(1) if house_m else ""

    # 路名：抓最後一個 路/街/巷/弄/道 詞（含「X段」後綴）
    # 排除「縣市區」前綴干擾，從道路關鍵字往前抓
    road_m = re.search(
        r"([^\s縣市鄉鎮區村里]+(?:路|街|大道|道)(?:[一二三四五六七八九十]段)?)",
        addr,
    )
    road = road_m.group(1) if road_m else ""

    street = f"{house} {road}".strip() if house else road
    return street, city


# ── 地址顯示名稱（短版）──────────────────────────────────────────────────────
def _short_display(addr_detail: dict, fallback: str) -> str:
    """
    從 Nominatim addressdetails 組短版中文地址。
    優先：縣市 + 區 + 路名 + 號。
    路名缺失時補 neighbourhood / amenity / building 等地標名。
    都沒有時取 display_name 第一段（逗號前），最後才回 fallback。
    """
    a = addr_detail

    city     = a.get("city") or a.get("county") or a.get("state") or ""
    district = (a.get("city_district") or a.get("suburb")
                or a.get("town") or a.get("village") or "")
    road     = (a.get("road") or a.get("pedestrian")
                or a.get("footway") or a.get("path") or "")
    house    = a.get("house_number") or ""

    # 路名空時用附近地標填充（neighbourhood / amenity / building / shop）
    landmark = ""
    if not road:
        landmark = (a.get("neighbourhood") or a.get("quarter")
                    or a.get("amenity") or a.get("building")
                    or a.get("shop") or a.get("leisure") or "")

    parts = [p for p in [city, district, road or landmark, house] if p]
    if parts:
        return "".join(parts)

    # 最後 fallback：取 display_name 第一個逗號前的部分
    if fallback:
        first_seg = fallback.split(",")[0].strip()
        if first_seg:
            return first_seg

    return fallback


# ── Nominatim 地址轉經緯度 ─────────────────────────────────────────────────────
def geocode(address: str) -> dict | None:
    """
    將地址字串轉換為經緯度。
    支援：
      1. 台灣中文地址（structured search + q= fallback）
      2. "lat,lon" 純座標字串（定位 fallback 用）
    回傳: {"lat": float, "lon": float, "display_name": str}
    找不到時回傳 None。
    """
    # 支援 "lat,lon" 字串（定位功能 fallback 填入的格式）
    coord_m = re.match(r"^\s*(-?\d+\.?\d*)\s*,\s*(-?\d+\.?\d*)\s*$", address)
    if coord_m:
        lat, lon = float(coord_m.group(1)), float(coord_m.group(2))
        display  = reverse_geocode(lat, lon) or address
        return {"lat": lat, "lon": lon, "display_name": display}

    street, city = _parse_tw_address(address)

    def _do_search(params: dict) -> list:
        resp = requests.get(
            f"{NOMINATIM_BASE}/search",
            params={**params, "format": "json", "limit": 1,
                    "addressdetails": 1, "countrycodes": "tw"},
            headers=HEADERS,
            timeout=10,
        )
        resp.raise_for_status()
        return resp.json()

    try:
        # 第一優先：structured search
        data = []
        if street and city:
            data = _do_search({"street": street, "city": city, "country": "Taiwan"})

        # Fallback：q= 全文搜尋
        if not data:
            data = _do_search({"q": address})

        if not data:
            return None

        result      = data[0]
        addr_detail = result.get("address", {})
        return {
            "lat":          float(result["lat"]),
            "lon":          float(result["lon"]),
            "display_name": _short_display(addr_detail, address),
        }
    except requests.RequestException as e:
        raise RuntimeError(f"Nominatim geocode 失敗: {e}")


# ── Nominatim 串行搜尋核心（嚴格遵守 1 req/s）────────────────────────────────
# ── Overpass API ──────────────────────────────────────────────────────────────
OVERPASS_BASE = "https://overpass-api.de/api/interpreter"

# 安全設施的 Overpass tag 條件
_SAFE_TAGS = [
    ('fkey', 'convenience',  '[shop=convenience]'),
    ('fkey', 'police',       '[amenity=police]'),
    ('fkey', 'hospital',     '[amenity=hospital]'),
    ('fkey', 'hospital',     '[amenity=clinic]'),
    ('fkey', 'hospital',     '[amenity=doctors]'),
    ('fkey', 'hospital',     '[amenity=dentist]'),
    ('fkey', 'pharmacy',     '[amenity=pharmacy]'),
    ('fkey', 'fire_station', '[amenity=fire_station]'),
]

# 風險場所的 Overpass tag 條件
_RISK_TAGS = [
    ('fkey', 'bar',       '[amenity=bar]'),
    ('fkey', 'bar',       '[amenity=nightclub]'),
    ('fkey', 'bar',       '[amenity=pub]'),
    ('fkey', 'ktv',       '[amenity=karaoke]'),
    ('fkey', 'betel_nut', '[shop=tobacco]'),
    ('fkey', 'pawnshop',  '[shop=pawnbroker]'),
    ('fkey', 'casino',    '[amenity=casino]'),
    ('fkey', 'casino',    '[leisure=amusement_arcade]'),
    ('fkey', 'adult',     '[amenity=brothel]'),
    ('fkey', 'adult',     '[amenity=stripclub]'),
]


def _overpass_query(lat: float, lon: float, radius_m: int, tag_rows: list) -> dict:
    """
    發一個 Overpass QL 請求，查詢所有指定 tag 的 node/way。
    回傳 {fkey: [element, ...]} 分類結果。
    """
    lines = []
    for _, fkey, tag in tag_rows:
        lines.append(f'node{tag}(around:{radius_m},{lat},{lon});')
        lines.append(f'way{tag}(around:{radius_m},{lat},{lon});')

    ql = f"""
[out:json][timeout:30];
(
{''.join(lines)}
);
out center;
"""
    try:
        resp = requests.post(OVERPASS_BASE, data={"data": ql},
                             headers=HEADERS, timeout=35)
        resp.raise_for_status()
        elements = resp.json().get("elements", [])
    except requests.RequestException:
        return {}

    # 依 tag 分類
    result: dict[str, list] = {}
    for elem in elements:
        tags = elem.get("tags", {})
        for _, fkey, _ in tag_rows:
            # 找到此 element 對應的 fkey
            matched = _match_fkey(tags, fkey, tag_rows)
            if matched:
                result.setdefault(matched, []).append(elem)
                break
    return result


def _match_fkey(tags: dict, candidate: str, tag_rows: list) -> str | None:
    """給定 element tags，找出第一個符合的 fkey。"""
    for _, fkey, tag_cond in tag_rows:
        # tag_cond 格式: [amenity=police] → key=amenity value=police
        inner = tag_cond.strip("[]")
        if "=" in inner:
            k, v = inner.split("=", 1)
            if tags.get(k) == v:
                return fkey
    return None


def _elem_latlon(elem: dict) -> tuple[float, float] | None:
    if elem.get("type") == "node":
        return float(elem["lat"]), float(elem["lon"])
    center = elem.get("center")
    if center:
        return float(center["lat"]), float(center["lon"])
    return None


def _elem_name(elem: dict, fallback: str) -> str:
    tags = elem.get("tags", {})
    name = tags.get("name:zh") or tags.get("name") or ""
    name = name.split(",")[0].strip()
    return name if name else fallback


# ── 周邊安全設施搜尋（Overpass，單次請求）────────────────────────────────────
def search_nearby_pois(lat: float, lon: float, radius_m: int = 500) -> list[dict]:
    """Overpass API 查詢周邊安全設施，一次請求撈所有類型。"""
    by_fkey = _overpass_query(lat, lon, radius_m, _SAFE_TAGS)

    pois: list[dict] = []
    seen: set = set()
    for fkey, elems in by_fkey.items():
        cfg = SAFE_AMENITIES.get(fkey)
        if not cfg:
            continue
        for elem in elems:
            ll = _elem_latlon(elem)
            if not ll:
                continue
            key = (round(ll[0], 5), round(ll[1], 5))
            if key in seen:
                continue
            seen.add(key)
            pois.append({
                "name":  _elem_name(elem, cfg["label"]),
                "type":  fkey,
                "label": cfg["label"],
                "lat":   ll[0],
                "lon":   ll[1],
            })
    return pois


# ── 周邊風險場所搜尋（Overpass，單次請求）────────────────────────────────────
def search_nearby_risks(lat: float, lon: float, radius_m: int = 300) -> list[dict]:
    """Overpass API 查詢周邊風險場所，一次請求撈所有類型。"""
    by_fkey = _overpass_query(lat, lon, radius_m, _RISK_TAGS)

    risks: list[dict] = []
    seen: set = set()
    for fkey, elems in by_fkey.items():
        cfg = RISK_AMENITIES.get(fkey)
        if not cfg:
            continue
        for elem in elems:
            ll = _elem_latlon(elem)
            if not ll:
                continue
            key = (round(ll[0], 5), round(ll[1], 5))
            if key in seen:
                continue
            seen.add(key)
            risks.append({
                "name":    _elem_name(elem, cfg["label"]),
                "type":    fkey,
                "label":   cfg["label"],
                "lat":     ll[0],
                "lon":     ll[1],
                "penalty": cfg["penalty"],
            })
    return risks


# ── OSRM 步行路線規劃 ──────────────────────────────────────────────────────────
def get_osrm_routes(
    origin_lat: float, origin_lon: float,
    dest_lat:   float, dest_lon:   float,
    max_routes: int = 3,
) -> list[dict]:
    """
    呼叫 OSRM foot profile，取最多 max_routes 條替代路線。
    每條路線格式:
        {
            "index":        int,     # 0 = 最短時間路線
            "duration_sec": float,
            "duration_min": float,
            "distance_m":   float,
            "geometry":     [[lat, lon], ...],
        }
    無法規劃時回傳空 list。
    """
    coords = f"{origin_lon},{origin_lat};{dest_lon},{dest_lat}"
    params = {
        "overview":     "full",
        "geometries":   "geojson",
        "steps":        "false",
        "alternatives": "true",   # 請求替代路線（有則回傳，無則只有 1 條）
    }
    try:
        resp = requests.get(f"{OSRM_BASE}/{coords}", params=params, timeout=15)
        resp.raise_for_status()
        data = resp.json()
    except requests.RequestException as e:
        raise RuntimeError(f"OSRM API 失敗: {e}")

    if data.get("code") != "Ok" or not data.get("routes"):
        return []

    result = []
    for i, route in enumerate(data["routes"][:max_routes]):
        geometry = [[c[1], c[0]] for c in route["geometry"]["coordinates"]]
        result.append({
            "index":        i,
            "duration_sec": route["duration"],
            "duration_min": round(route["duration"] / 60, 1),
            "distance_m":   round(route["distance"], 1),
            "geometry":     geometry,
        })
    return result


def get_osrm_route(
    origin_lat: float, origin_lon: float,
    dest_lat:   float, dest_lon:   float,
) -> dict | None:
    """單條路線（向下相容用），回傳第一條或 None。"""
    routes = get_osrm_routes(origin_lat, origin_lon, dest_lat, dest_lon, max_routes=1)
    return routes[0] if routes else None


def get_weather(lat: float, lon: float) -> dict | None:
    """
    呼叫 OpenWeatherMap current weather API。
    回傳:
        {
            "desc":        str,   # 天氣描述（中文）
            "temp":        float, # 攝氏溫度
            "humidity":    int,   # 濕度 %
            "wind_speed":  float, # 風速 m/s
            "visibility":  int,   # 能見度 km（最大 10）
            "icon":        str,   # OWM icon code
            "safety_note": str,   # 夜間安全提示
            "warn":        bool,  # 是否為惡劣天氣
        }
    失敗時回傳 None。
    """
    if not WEATHER_API_KEY:
        return None
    try:
        resp = requests.get(
            OWM_BASE,
            params={
                "lat":   lat,
                "lon":   lon,
                "appid": WEATHER_API_KEY,
                "units": "metric",
                "lang":  "zh_tw",
            },
            timeout=8,
        )
        resp.raise_for_status()
        d = resp.json()
    except requests.RequestException:
        return None

    temp       = round(d["main"]["temp"], 1)
    humidity   = d["main"]["humidity"]
    wind_speed = round(d["wind"]["speed"], 1)
    vis_m      = d.get("visibility", 10000)
    vis_km     = min(round(vis_m / 1000, 1), 10)
    desc       = d["weather"][0].get("description", "")
    icon       = d["weather"][0].get("icon", "")
    weather_id = d["weather"][0].get("id", 800)

    # 惡劣天氣：2xx(雷暴) 3xx(毛毛雨) 5xx(雨) 6xx(雪) 7xx(霧/霾)
    warn = (weather_id < 800) and (weather_id // 100 != 8)

    if warn:
        if weather_id // 100 == 2:
            note = "⚡ 雷暴，建議避免外出"
        elif weather_id // 100 in (3, 5):
            note = "🌧 降雨，能見度降低，請注意安全"
        elif weather_id // 100 == 6:
            note = "❄️ 降雪，路面濕滑，請小心"
        else:
            note = "🌫 能見度不佳，夜間外出請謹慎"
    else:
        if vis_km >= 7:
            note = "💡 天氣良好，適合夜間外出"
        elif vis_km >= 3:
            note = "🌙 能見度普通，留意周遭環境"
        else:
            note = "🌫 能見度偏低，請提高警覺"

    return {
        "desc":       desc,
        "temp":       temp,
        "humidity":   humidity,
        "wind_speed": wind_speed,
        "visibility": vis_km,
        "icon":       icon,
        "safety_note": note,
        "warn":       warn,
    }


def get_walking_times_to_pois(
    origin_lat: float, origin_lon: float,
    pois: list[dict],
    max_workers: int = 8,
) -> list[dict]:
    """
    平行計算從 origin 到各 POI 的 OSRM 步行時間。
    OSRM 公共伺服器無嚴格 rate limit，用 ThreadPoolExecutor 平行打。
    實測：串行 ~8s（7 pois）→ 平行 ~1s。
    """
    if not pois:
        return []

    def _fetch_one(poi: dict) -> dict:
        route = get_osrm_route(origin_lat, origin_lon, poi["lat"], poi["lon"])
        return {**poi, "route": route}

    enriched = [None] * len(pois)
    with ThreadPoolExecutor(max_workers=min(max_workers, len(pois))) as ex:
        future_to_idx = {ex.submit(_fetch_one, poi): i for i, poi in enumerate(pois)}
        for future in as_completed(future_to_idx):
            idx = future_to_idx[future]
            try:
                enriched[idx] = future.result()
            except Exception:
                enriched[idx] = {**pois[idx], "route": None}

    return enriched
