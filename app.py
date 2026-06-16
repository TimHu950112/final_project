"""
app.py
Flask 主程式。兩階段回應策略：
  Phase 1 /analyze  — geocode + OSRM 路線（~1s），立即回頁面 + 地圖
  Phase 2 /api/pois — POI 搜尋 + walking times（~4s），前端 AJAX 非同步取回
"""

import os
import uuid
import threading
from urllib.parse import urlencode
from dotenv import load_dotenv
from flask import Flask, render_template, request, send_from_directory, jsonify

import api_handler  as ah
import map_generator as mg

load_dotenv()

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "dev-fallback-key")

def _build_gmaps_url(route: dict | None, origin: dict, dest: dict) -> str:
    """
    用 OSRM geometry 座標組 Google Maps 步行導航 URL。
    起點 / 終點用精確 GPS 座標，從 geometry 均勻取最多 8 個中間 waypoints，
    讓 Google Maps 路線盡量貼近 OSRM 規劃路徑。
    若無 geometry 則 fallback 到起終點座標。
    """
    o_coord = f"{origin['lat']},{origin['lon']}"
    d_coord = f"{dest['lat']},{dest['lon']}"

    waypoints_str = ""
    if route and route.get("geometry") and len(route["geometry"]) > 2:
        geom    = route["geometry"]          # [[lat, lon], ...]
        inner   = geom[1:-1]                 # 去掉起終點
        max_wp  = 8
        step    = max(1, len(inner) // max_wp)
        sampled = inner[::step][:max_wp]
        waypoints_str = "|".join(f"{p[0]},{p[1]}" for p in sampled)

    params = {
        "api":         1,
        "origin":      o_coord,
        "destination": d_coord,
        "travelmode":  "walking",
    }
    if waypoints_str:
        params["waypoints"] = waypoints_str

    return "https://www.google.com/maps/dir/?" + urlencode(params)


# ── Phase 2 暫存：以 job_id 存放 POI 計算進度 ─────────────────────────────────
# 格式: { job_id: {"status": "pending"|"done"|"error", "data": {...}} }
_poi_jobs: dict[str, dict] = {}
_jobs_lock = threading.Lock()



# ══════════════════════════════════════════════════════════════════════════════
# Phase 1：/analyze — 快速回頁面（只含路線地圖）
# ══════════════════════════════════════════════════════════════════════════════
@app.route("/", methods=["GET"])
def index():
    return render_template("index.html")


@app.route("/analyze", methods=["POST"])
def analyze():
    origin_input = request.form.get("origin", "").strip()
    dest_input   = request.form.get("destination", "").strip()
    radius       = int(request.form.get("radius", 500))

    if not origin_input or not dest_input:
        return render_template("result.html", error="請輸入起點與終點地址。")

    # ── geocode（兩個地址平行）──────────────────────────────────────────────
    origin_ref = [None]
    dest_ref   = [None]
    err_ref    = [None]

    def _geocode_origin():
        try:
            origin_ref[0] = ah.geocode(origin_input)
        except RuntimeError as e:
            err_ref[0] = str(e)

    def _geocode_dest():
        try:
            dest_ref[0] = ah.geocode(dest_input)
        except RuntimeError as e:
            err_ref[0] = str(e)

    t1 = threading.Thread(target=_geocode_origin)
    t2 = threading.Thread(target=_geocode_dest)
    t1.start(); t2.start()
    t1.join();  t2.join()

    if err_ref[0]:
        return render_template("result.html", error=f"地址查詢失敗：{err_ref[0]}")
    if origin_ref[0] is None:
        return render_template("result.html", error=f"找不到起點地址：「{origin_input}」")
    if dest_ref[0] is None:
        return render_template("result.html", error=f"找不到終點地址：「{dest_input}」")

    origin = origin_ref[0]
    dest   = dest_ref[0]

    # ── 天氣（以起點座標查詢，與 OSRM 平行）────────────────────────────────
    weather_ref = [None]

    def _fetch_weather():
        weather_ref[0] = ah.get_weather(origin["lat"], origin["lon"])

    t_weather = threading.Thread(target=_fetch_weather)
    t_weather.start()

    # ── OSRM 路線 ───────────────────────────────────────────────────────────
    try:
        routes = ah.get_osrm_routes(
            origin["lat"], origin["lon"],
            dest["lat"],   dest["lon"],
            max_routes=3,
        )
    except RuntimeError:
        routes = []

    t_weather.join()
    weather = weather_ref[0]

    main_route = routes[0] if routes else None

    # ── Phase 1 地圖（無 POI，先畫路線）────────────────────────────────────
    empty_safety = {"score": "—", "label": "計算中…", "color": "#888", "breakdown": []}
    folium_map   = mg.build_map(origin, dest, routes, [], empty_safety, best_route_idx=0)
    map_path     = os.path.join(app.static_folder, "map.html")
    mg.save_map(folium_map, map_path)

    # ── 每條路線預先產生 Google Maps URL ────────────────────────────────────
    routes_gmaps = [_build_gmaps_url(r, origin, dest) for r in routes]

    # ── 建立 Phase 2 job，背景執行 POI 計算 ─────────────────────────────────
    job_id = str(uuid.uuid4())
    with _jobs_lock:
        _poi_jobs[job_id] = {"status": "pending"}

    def _run_poi_job():
        try:
            pois     = ah.search_nearby_pois(origin["lat"], origin["lon"], radius_m=radius)
            enriched = ah.get_walking_times_to_pois(origin["lat"], origin["lon"], pois)
            risks         = ah.search_nearby_risks(origin["lat"], origin["lon"], radius_m=min(radius, 300))
            enriched_risks = ah.get_walking_times_to_pois(origin["lat"], origin["lon"], risks)
            safety        = mg.calculate_safety_score(enriched, enriched_risks)

            # 計算各路線綜合分數（步行時間越短越好 + 安全加成）
            route_scores = []
            for r in routes:
                bonus      = mg.route_safety_bonus(r, enriched)
                time_score = max(0, 60 - r["duration_min"])  # 60 分鐘內，越短越高
                total      = time_score + bonus
                route_scores.append({
                    "index":       r["index"],
                    "time_score":  time_score,
                    "safety_bonus": bonus,
                    "total":       total,
                })

            best_idx = max(route_scores, key=lambda x: x["total"])["index"] if route_scores else 0

            # 更新地圖（加入 POI + 風險標記，標記最佳路線）
            folium_map2 = mg.build_map(origin, dest, routes, enriched, safety,
                                       best_route_idx=best_idx, risks=enriched_risks)
            mg.save_map(folium_map2, map_path)

            with _jobs_lock:
                _poi_jobs[job_id] = {
                    "status":        "done",
                    "safety":        safety,
                    "poi_count":     len(enriched),
                    "risk_count":    len(enriched_risks),
                    "best_route_idx": best_idx,
                    "route_scores":  route_scores,
                    "enriched": [
                        {
                            "name":     p["name"],
                            "label":    p["label"],
                            "lat":      p["lat"],
                            "lon":      p["lon"],
                            "walk_min": p["route"]["duration_min"] if p.get("route") else None,
                            "distance": p["route"]["distance_m"]   if p.get("route") else None,
                        }
                        for p in enriched
                    ],
                }
        except Exception as e:
            with _jobs_lock:
                _poi_jobs[job_id] = {"status": "error", "message": str(e)}

    threading.Thread(target=_run_poi_job, daemon=True).start()

    route_info = None
    if main_route:
        route_info = {
            "duration_min": main_route["duration_min"],
            "distance_m":   main_route["distance_m"],
        }

    return render_template(
        "result.html",
        error          = None,
        job_id         = job_id,
        route_info     = route_info,
        routes         = routes,
        routes_gmaps   = routes_gmaps,
        weather        = weather,
        origin_name    = origin["display_name"],
        dest_name      = dest["display_name"],
        origin_input   = origin_input,
        dest_input     = dest_input,
        radius         = radius,
    )


# ══════════════════════════════════════════════════════════════════════════════
# Phase 2：/api/pois/<job_id> — 前端輪詢取 POI 結果
# ══════════════════════════════════════════════════════════════════════════════
@app.route("/api/pois/<job_id>")
def api_pois(job_id: str):
    with _jobs_lock:
        job = _poi_jobs.get(job_id)

    if job is None:
        return jsonify({"status": "error", "message": "job not found"}), 404

    # 完成後清除，避免記憶體累積
    if job["status"] == "done":
        with _jobs_lock:
            _poi_jobs.pop(job_id, None)

    return jsonify(job)


# ══════════════════════════════════════════════════════════════════════════════
# 其他路由
# ══════════════════════════════════════════════════════════════════════════════
@app.route("/reverse-geocode")
def reverse_geocode():
    try:
        lat = float(request.args["lat"])
        lon = float(request.args["lon"])
    except (KeyError, ValueError):
        return jsonify({"error": "需要 lat, lon 參數"}), 400
    return jsonify({"address": ah.reverse_geocode(lat, lon)})


@app.route("/map")
def serve_map():
    return send_from_directory(app.static_folder, "map.html")


if __name__ == "__main__":
    import socket
    hostname = socket.gethostname()
    local_ip = socket.gethostbyname(hostname)
    print(f"\n  本地網路：http://{local_ip}:5000\n")
    app.run(debug=True, host="0.0.0.0", port=5500)
