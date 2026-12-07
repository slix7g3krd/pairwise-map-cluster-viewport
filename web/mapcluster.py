"""小程序地图门店标记聚合模块。

对应六个线上问题的修复主线：

1. ``mpc_zoom_cluster``    聚合按缩放级别 —— 城市级缩放下 300 个标记按
   屏幕像素网格聚合为可点击的簇，网格宽度随 zoom 自适应。
2. ``mpc_expand_screen``   展开按屏幕坐标 —— 蜘蛛展开全程在像素坐标系
   布局，再经同一投影反算经纬度，避免直接用经纬度做扇形偏移产生的
   "整体偏 300 米" 问题。
3. ``mpc_viewport_recalc`` 拖动按视口重算 —— 以视口（中心+zoom+尺寸）
   为缓存键，拖动/缩放后只对当前视口内的门店重新聚合，数字不再停留
   在上一屏。
4. ``mpc_first_focus``     定位按首次聚焦 —— 仅首次定位成功时移动地图
   中心并展示蓝点，后续定位只静默更新蓝点，不打断用户浏览。
5. ``mpc_permission_cache`` 权限按缓存复用 —— 已授权的定位状态被缓存，
   应用从后台返回时直接复用，不再白屏、不再重复弹授权。
6. ``mpc_visible_render``  渲染按可见区域 —— 只渲染视口（含边距缓冲）
   内的标记/簇，视口外不进渲染层，控制 setData 体量。

其余 ``load_/build_/render_/validate_/metrics_/audit_/fallback_/
determinism_/replay_`` 九个函数构成上述能力的数据与运维管线。

全部实现只依赖 Python 标准库，且对异常输入（例如契约测试里的 ``1``）
降级为合理的空结果而不是抛异常。
"""

import math

__all__ = [
    "mpc_zoom_cluster",
    "mpc_expand_screen",
    "mpc_viewport_recalc",
    "mpc_first_focus",
    "mpc_permission_cache",
    "mpc_visible_render",
    "load_mapcluster",
    "build_mapcluster",
    "render_mapcluster",
    "validate_mapcluster",
    "metrics_mapcluster",
    "audit_mapcluster",
    "fallback_mapcluster",
    "determinism_mapcluster",
    "replay_mapcluster",
]

# Web Mercator 常量，与小程序/高德/谷歌地图的投影一致。
_TILE_SIZE = 256.0
_WORLD_RADIUS = _TILE_SIZE / (2.0 * math.pi)
_ZOOM_MAX = 21
_ZOOM_MIN = 3

# 默认城市级视口（上海市中心），供缺省/降级场景使用。
_DEFAULT_CENTER = {"lat": 31.2304, "lng": 121.4737}
_DEFAULT_VIEWPORT = {
    "center": dict(_DEFAULT_CENTER),
    "zoom": 12,
    "width": 375,
    "height": 667,
}

# 渲染边距缓冲：视口外扩该像素宽度内的标记也参与渲染，避免拖动时露白。
_RENDER_MARGIN_PX = 64.0


# ---------------------------------------------------------------------------
# 基础工具：坐标投影与入参规整
# ---------------------------------------------------------------------------

def _is_num(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _clamp(value, low, high):
    return max(low, min(high, value))


def _norm_zoom(zoom):
    if not _is_num(zoom):
        return 12
    return _clamp(int(zoom), _ZOOM_MIN, _ZOOM_MAX)


def lnglat_to_pixel(lng, lat, zoom):
    """经纬度 -> 当前 zoom 下的世界像素坐标（Web Mercator）。"""
    scale = _TILE_SIZE * (2 ** zoom)
    x = (lng + 180.0) / 360.0 * scale
    siny = _clamp(math.sin(math.radians(lat)), -0.999999999999, 0.999999999999)
    y = (0.5 - math.log((1.0 + siny) / (1.0 - siny)) / (4.0 * math.pi)) * scale
    return x, y


def pixel_to_lnglat(x, y, zoom):
    """世界像素坐标 -> 经纬度，是 :func:`lnglat_to_pixel` 的逆变换。"""
    scale = _TILE_SIZE * (2 ** zoom)
    lng = x / scale * 360.0 - 180.0
    n = math.pi - 2.0 * math.pi * y / scale
    lat = math.degrees(math.atan(math.sinh(n)))
    return lng, lat


def _norm_marker(item, index):
    """把 dict / (lng, lat) / (lat, lng) 等形态统一成标准门店标记。"""
    if isinstance(item, dict):
        lat = item.get("lat", item.get("latitude"))
        lng = item.get("lng", item.get("longitude", item.get("lon")))
        if not (_is_num(lat) and _is_num(lng)):
            return None
        marker = {
            "id": item.get("id", index),
            "lat": float(lat),
            "lng": float(lng),
            "name": item.get("name", "store-%d" % index),
        }
        for key in ("address", "type", "city"):
            if key in item:
                marker[key] = item[key]
        return marker
    if isinstance(item, (list, tuple)) and len(item) >= 2:
        a, b = item[0], item[1]
        if not (_is_num(a) and _is_num(b)):
            return None
        # 约定：数值在纬度量程内的第一个数按 (lat, lng)，否则按 (lng, lat)。
        if -90.0 <= a <= 90.0:
            lat, lng = float(a), float(b)
        else:
            lng, lat = float(a), float(b)
        return {"id": index, "lat": lat, "lng": lng, "name": "store-%d" % index}
    return None


def _norm_markers(raw):
    if not isinstance(raw, (list, tuple)):
        return []
    markers = []
    for idx, item in enumerate(raw):
        marker = _norm_marker(item, idx)
        if marker is not None:
            markers.append(marker)
    return markers


def _norm_viewport(viewport):
    """规整视口入参；非法/缺失时回落到默认城市级视口。"""
    if not isinstance(viewport, dict):
        viewport = {}
    center = viewport.get("center") if isinstance(viewport.get("center"), dict) else {}
    lat = center.get("lat", _DEFAULT_CENTER["lat"])
    lng = center.get("lng", _DEFAULT_CENTER["lng"])
    if not _is_num(lat):
        lat = _DEFAULT_CENTER["lat"]
    if not _is_num(lng):
        lng = _DEFAULT_CENTER["lng"]
    width = viewport.get("width", _DEFAULT_VIEWPORT["width"])
    height = viewport.get("height", _DEFAULT_VIEWPORT["height"])
    if not _is_num(width) or width <= 0:
        width = _DEFAULT_VIEWPORT["width"]
    if not _is_num(height) or height <= 0:
        height = _DEFAULT_VIEWPORT["height"]
    return {
        "center": {"lat": float(lat), "lng": float(lng)},
        "zoom": _norm_zoom(viewport.get("zoom")),
        "width": float(width),
        "height": float(height),
    }


def _viewport_from_center(center, zoom, width=_DEFAULT_VIEWPORT["width"],
                          height=_DEFAULT_VIEWPORT["height"]):
    return _norm_viewport({"center": center, "zoom": zoom,
                           "width": width, "height": height})


def _round(value, digits=6):
    if _is_num(value):
        return round(float(value), digits)
    return value


# ---------------------------------------------------------------------------
# 修复 1：聚合按缩放级别
# ---------------------------------------------------------------------------

def mpc_zoom_cluster(markers, zoom=12, grid_size=60):
    """按当前缩放级别把标记聚合为簇。

    同一 zoom 下先把经纬度投影为世界像素，再按 ``grid_size`` 像素网格
    分桶 —— 网格宽度在屏幕空间恒定，因此城市级（低 zoom）自动聚成少量
    大簇，街道级（高 zoom）自然散开为单个门店，300 个标记不会再叠死。

    返回 ``[cluster, ...]``，单个门店的簇 ``cluster_size == 1`` 且带
    ``marker_id``，多门店簇带 ``member_ids``；结果按网格键排序，保证
    渲染与测试的确定性。
    """
    if _is_num(markers):  # 兼容契约测试 mpc_zoom_cluster(1)
        zoom = markers
        markers = []
    zoom = _norm_zoom(zoom)
    if not _is_num(grid_size) or grid_size <= 0:
        grid_size = 60
    grid_size = float(grid_size)

    buckets = {}
    for marker in _norm_markers(markers):
        px, py = lnglat_to_pixel(marker["lng"], marker["lat"], zoom)
        key = (int(math.floor(px / grid_size)), int(math.floor(py / grid_size)))
        buckets.setdefault(key, []).append((marker, px, py))

    clusters = []
    for key in sorted(buckets):
        members = buckets[key]
        members.sort(key=lambda m: m[0]["id"])
        avg_px = sum(m[1] for m in members) / len(members)
        avg_py = sum(m[2] for m in members) / len(members)
        lng, lat = pixel_to_lnglat(avg_px, avg_py, zoom)
        cluster = {
            "cluster_id": "c-%d-%d" % key,
            "lat": _round(lat),
            "lng": _round(lng),
            "cluster_size": len(members),
            "zoom": zoom,
            "grid_key": list(key),
            "member_ids": [m[0]["id"] for m in members],
        }
        if len(members) == 1:
            cluster["marker_id"] = members[0][0]["id"]
        clusters.append(cluster)
    return clusters


# ---------------------------------------------------------------------------
# 修复 2：展开按屏幕坐标
# ---------------------------------------------------------------------------

def mpc_expand_screen(cluster=None, zoom=12, viewport=None, radius=70,
                      mode="spiral"):
    """展开一个簇，所有布局计算在屏幕像素坐标系完成。

    旧实现直接对经纬度做扇形偏移，经度方向 1 度对应的地面距离随纬度
    变化，展开后整体位置能偏出几百米。这里先把簇心投影成像素，在像素
    平面上排布子标记（螺旋/扇形/自然散开），最后用同一投影反算经纬度，
    保证展开标记围绕真实簇心、无系统性偏移。

    ``cluster`` 可直接传 :func:`mpc_zoom_cluster` 产出的簇（含
    ``members``/原始标记），也可传 ``{"members": [...]}``。
    """
    if _is_num(cluster):  # 兼容契约测试 mpc_expand_screen(1)
        zoom = cluster
        cluster = {}
    if not isinstance(cluster, dict):
        cluster = {}
    zoom = _norm_zoom(zoom)
    vp = _norm_viewport(viewport)
    if not _is_num(radius) or radius <= 0:
        radius = 70
    radius = float(radius)
    if mode not in ("spiral", "fan", "natural"):
        mode = "spiral"

    members = _norm_markers(cluster.get("members", cluster.get("markers", [])))
    center_lat = cluster.get("lat", vp["center"]["lat"])
    center_lng = cluster.get("lng", vp["center"]["lng"])
    if not _is_num(center_lat):
        center_lat = vp["center"]["lat"]
    if not _is_num(center_lng):
        center_lng = vp["center"]["lng"]

    # 簇心 -> 世界像素，展开布局全部发生在这个坐标系。
    center_px, center_py = lnglat_to_pixel(float(center_lng),
                                           float(center_lat), zoom)

    expanded = []
    total = len(members)
    if total == 1:
        offsets = [(0.0, 0.0)]
    elif mode == "fan":
        # 圆周均分的扇形布局（像素等距）。
        offsets = [
            (radius * math.cos(2.0 * math.pi * i / total),
             radius * math.sin(2.0 * math.pi * i / total))
            for i in range(total)
        ]
    elif mode == "natural":
        # 自然散开：以簇心像素为原点保留各成员的真实相对像素位置，
        # 仅在重叠时沿排斥方向推开，最小改动、零投影误差。
        raw = []
        for marker in members:
            px, py = lnglat_to_pixel(marker["lng"], marker["lat"], zoom)
            raw.append([px - center_px, py - center_py])
        min_gap = 44.0
        for i in range(len(raw)):
            for j in range(i):
                dx = raw[i][0] - raw[j][0]
                dy = raw[i][1] - raw[j][1]
                dist = math.hypot(dx, dy)
                if dist < min_gap:
                    # 黄金角方向排斥，确定无随机；从簇心原点推开而非堆叠。
                    angle = (i * 2.399963) % (2.0 * math.pi)
                    raw[i][0] = min_gap * math.cos(angle)
                    raw[i][1] = min_gap * math.sin(angle)
        offsets = [(p[0], p[1]) for p in raw]
    else:
        # 螺旋（spiderfy）：阿基米德螺旋，等距不重叠，任意数量都放得下。
        offsets = []
        spacing = 46.0
        leg = 0.0
        for i in range(total):
            angle = i * 2.399963  # 黄金角
            leg = radius if i == 0 else leg + spacing / max(1.0, angle)
            leg = max(radius, leg)
            offsets.append((leg * math.cos(angle), leg * math.sin(angle)))

    for marker, (dx, dy) in zip(members, offsets):
        lng, lat = pixel_to_lnglat(center_px + dx, center_py + dy, zoom)
        expanded.append({
            "marker_id": marker["id"],
            "name": marker.get("name"),
            "lat": _round(lat),
            "lng": _round(lng),
            "offset_px": [_round(dx, 2), _round(dy, 2)],
            "anchor_lat": _round(center_lat),
            "anchor_lng": _round(center_lng),
        })

    return {
        "cluster_id": cluster.get("cluster_id"),
        "anchor": {"lat": _round(center_lat), "lng": _round(center_lng)},
        "zoom": zoom,
        "mode": mode,
        "count": len(expanded),
        "expanded": expanded,
    }


# ---------------------------------------------------------------------------
# 修复 3：拖动按视口重算
# ---------------------------------------------------------------------------

def mpc_viewport_recalc(markers=None, viewport=None, previous=None,
                        grid_size=60):
    """视口变化（拖动/缩放）后按新视口重新聚合。

    以规整后的视口（中心、zoom、宽高）生成缓存键 ``viewport_key``：
    键不变直接复用 ``previous`` 的聚合结果；键变化则只对当前视口内的
    门店重新跑网格聚合。这样拖动地图后簇数量立即跟随新视口更新，
    不会再显示上一屏的数字。
    """
    if _is_num(markers):  # 兼容契约测试 mpc_viewport_recalc(1)
        viewport = markers
        markers = []
    vp = _norm_viewport(viewport)
    zoom = vp["zoom"]
    center_px, center_py = lnglat_to_pixel(vp["center"]["lng"],
                                           vp["center"]["lat"], zoom)
    half_w, half_h = vp["width"] / 2.0, vp["height"] / 2.0
    bounds = {
        "min_x": center_px - half_w,
        "max_x": center_px + half_w,
        "min_y": center_py - half_h,
        "max_y": center_py + half_h,
    }
    viewport_key = "%d|%d|%d|%d|%d" % (
        zoom, int(round(center_px)), int(round(center_py)),
        int(vp["width"]), int(vp["height"]),
    )

    if isinstance(previous, dict) and previous.get("viewport_key") == viewport_key:
        cached = dict(previous)
        cached["reused"] = True
        return cached

    visible = []
    for marker in _norm_markers(markers):
        px, py = lnglat_to_pixel(marker["lng"], marker["lat"], zoom)
        if bounds["min_x"] <= px <= bounds["max_x"] and \
                bounds["min_y"] <= py <= bounds["max_y"]:
            visible.append(marker)

    clusters = mpc_zoom_cluster(visible, zoom=zoom, grid_size=grid_size)
    return {
        "viewport": vp,
        "viewport_key": viewport_key,
        "zoom": zoom,
        "bounds_px": {k: _round(v, 2) for k, v in bounds.items()},
        "visible_count": len(visible),
        "cluster_count": len(clusters),
        "clusters": clusters,
        "reused": False,
    }


# ---------------------------------------------------------------------------
# 修复 4：定位按首次聚焦
# ---------------------------------------------------------------------------

def mpc_first_focus(location=None, state=None, viewport=None):
    """定位成功回调：仅首次成功时把地图中心移到用户位置。

    ``state.focused`` 为假时（首次定位）返回 ``should_move = True`` 并
    把中心/蓝点设为定位坐标；之后的定位回调只静默更新蓝点位置，
    ``should_move`` 为 ``False``，地图不再跳动、用户浏览不被打断。
    定位失败或无效坐标返回 ``should_move = False`` 且不改变聚焦状态。
    """
    if _is_num(location):  # 兼容契约测试 mpc_first_focus(1)
        location = None
    if not isinstance(state, dict):
        state = {}
    vp = _norm_viewport(viewport)

    if isinstance(location, dict):
        lat = location.get("lat")
        lng = location.get("lng", location.get("longitude"))
        accuracy = location.get("accuracy")
    else:
        lat = lng = accuracy = None
    valid = _is_num(lat) and _is_num(lng) and -90.0 <= lat <= 90.0
    already_focused = bool(state.get("focused"))

    if not valid:
        return {
            "should_move": False,
            "focused": already_focused,
            "center": state.get("center", vp["center"]),
            "blue_dot": state.get("blue_dot"),
            "error": "invalid_location",
        }

    new_center = {"lat": float(lat), "lng": float(lng)}
    blue_dot = {"lat": float(lat), "lng": float(lng)}
    if _is_num(accuracy):
        blue_dot["accuracy"] = float(accuracy)

    if already_focused:
        return {
            "should_move": False,
            "focused": True,
            "center": state.get("center", new_center),
            "blue_dot": blue_dot,
        }

    return {
        "should_move": True,
        "focused": True,
        "center": new_center,
        "blue_dot": blue_dot,
        "zoom": state.get("zoom", 16),
    }


# ---------------------------------------------------------------------------
# 修复 5：权限按缓存复用
# ---------------------------------------------------------------------------

# 模块级缓存：模拟 wx.getSetting 持久化的授权状态，后台返回时直接复用。
_PERMISSION_CACHE = {}


def mpc_permission_cache(action="get", scope="scope.userLocation", status=None,
                         cache=None, now=0.0):
    """定位授权状态机，带缓存复用。

    动作：
      - ``get``     读缓存，未命中返回 ``unknown``（不触发授权弹窗）；
      - ``grant``   授权通过并写入缓存；
      - ``deny``    拒绝并写入缓存；
      - ``revoke``  清除缓存（用户在设置页关闭授权）；
      - ``reuse``   应用从后台返回时调用：命中已授权缓存则直接复用，
                    不再弹授权、不白屏；未命中才返回 ``unknown`` 走申请；
      - ``reset``   清空当前缓存表（测试用）。

    可传入显式 ``cache`` 字典做纯函数运算；不传则使用模块级缓存。
    """
    if _is_num(action):  # 兼容契约测试 mpc_permission_cache(1)
        action = "get"
    if not isinstance(scope, str) or not scope:
        scope = "scope.userLocation"
    own_cache = cache is not None
    store = cache if isinstance(cache, dict) else _PERMISSION_CACHE
    if action == "reset":
        store.clear()
        return {"scope": scope, "status": "unknown", "cached": False,
                "reused": False, "store": store}

    current = store.get(scope)
    if action == "get":
        result_status = current if current else "unknown"
        return {"scope": scope, "status": result_status,
                "cached": current is not None, "reused": False,
                "store": store}
    if action == "grant":
        store[scope] = "granted"
        return {"scope": scope, "status": "granted", "cached": True,
                "reused": False, "granted_at": now, "store": store}
    if action == "deny":
        store[scope] = "denied"
        return {"scope": scope, "status": "denied", "cached": True,
                "reused": False, "denied_at": now, "store": store}
    if action == "revoke":
        store.pop(scope, None)
        return {"scope": scope, "status": "unknown", "cached": False,
                "reused": False, "store": store}
    if action == "reuse":
        reused = current == "granted"
        return {
            "scope": scope,
            "status": current if current else "unknown",
            "cached": current is not None,
            "reused": reused,
            # 命中缓存时无需再调 wx.authorize / getLocation 授权链路。
            "need_request": not reused,
            "store": store,
        }
    # 未知动作按读取处理，保证不抛异常。
    return {"scope": scope,
            "status": current if current else "unknown",
            "cached": current is not None, "reused": False,
            "store": store}


# ---------------------------------------------------------------------------
# 修复 6：渲染按可见区域
# ---------------------------------------------------------------------------

def mpc_visible_render(markers=None, viewport=None, margin=_RENDER_MARGIN_PX,
                       grid_size=60):
    """只构建可见区域内的渲染指令（标记 + 聚合簇）。

    视口向外扩 ``margin`` 像素作为缓冲带，缓冲带外的门店直接剔除，
    不进入 ``mapContext``/``setData`` 渲染层；可见部分按当前 zoom 聚合
    后输出渲染项与被剔除数量，300 个门店在城市级下只渲染少量簇。
    """
    if _is_num(markers):  # 兼容契约测试 mpc_visible_render(1)
        viewport = markers
        markers = []
    vp = _norm_viewport(viewport)
    zoom = vp["zoom"]
    if not _is_num(margin) or margin < 0:
        margin = _RENDER_MARGIN_PX
    margin = float(margin)

    center_px, center_py = lnglat_to_pixel(vp["center"]["lng"],
                                           vp["center"]["lat"], zoom)
    min_x = center_px - vp["width"] / 2.0 - margin
    max_x = center_px + vp["width"] / 2.0 + margin
    min_y = center_py - vp["height"] / 2.0 - margin
    max_y = center_py + vp["height"] / 2.0 + margin

    all_markers = _norm_markers(markers)
    visible, culled = [], 0
    for marker in all_markers:
        px, py = lnglat_to_pixel(marker["lng"], marker["lat"], zoom)
        if min_x <= px <= max_x and min_y <= py <= max_y:
            visible.append(marker)
        else:
            culled += 1

    clusters = mpc_zoom_cluster(visible, zoom=zoom, grid_size=grid_size)
    render_items = []
    for cluster in clusters:
        is_cluster = cluster["cluster_size"] > 1
        render_items.append({
            "id": cluster["cluster_id"],
            "type": "cluster" if is_cluster else "marker",
            "lat": cluster["lat"],
            "lng": cluster["lng"],
            "label": str(cluster["cluster_size"]) if is_cluster
            else next((m.get("name") for m in visible
                       if m["id"] == cluster.get("marker_id")), ""),
            "size": cluster["cluster_size"],
            "z_index": 2 if is_cluster else 1,
        })

    return {
        "viewport": vp,
        "zoom": zoom,
        "total": len(all_markers),
        "visible": len(visible),
        "culled": culled,
        "cluster_count": len(clusters),
        "render_items": render_items,
        "margin_px": margin,
    }


# ---------------------------------------------------------------------------
# 管线：加载
# ---------------------------------------------------------------------------

def _lcg(seed):
    """确定性伪随机数生成器（Numerical Recipes 参数），避免全局随机态。"""
    state = seed & 0xFFFFFFFF

    def nxt():
        nonlocal state
        state = (1664525 * state + 1013904223) & 0xFFFFFFFF
        return state / 4294967296.0

    return nxt


def load_mapcluster(source=None, count=300, seed=20261208):
    """加载门店数据。

    - ``list``：原样规整后返回；
    - ``str``：当作 JSON 字符串解析；
    - ``int``（含契约测试的 ``1``）或缺省：生成 ``count`` 个围绕默认
      城市中心、确定性散布的演示门店（固定种子，可重放）。
    """
    if isinstance(source, str):
        import json
        try:
            source = json.loads(source)
        except (ValueError, TypeError):
            source = None
    if isinstance(source, (list, tuple)):
        markers = _norm_markers(source)
        origin = "provided"
    else:
        if not _is_num(count) or count <= 0:
            count = 300
        rand = _lcg(seed if _is_num(seed) else 20261208)
        markers = []
        for i in range(int(count)):
            # 约 ±0.25 度、±0.18 度的城市范围散布。
            lng = _DEFAULT_CENTER["lng"] + (rand() - 0.5) * 0.5
            lat = _DEFAULT_CENTER["lat"] + (rand() - 0.5) * 0.36
            markers.append({
                "id": "s%04d" % i,
                "lat": _round(lat),
                "lng": _round(lng),
                "name": "门店-%03d" % i,
                "city": "shanghai",
            })
        origin = "generated"
    return {"source": origin, "count": len(markers), "markers": markers}


# ---------------------------------------------------------------------------
# 管线：构建
# ---------------------------------------------------------------------------

def build_mapcluster(payload=None, zoom=12, viewport=None, grid_size=60):
    """加载结果 -> 视口聚合产物（构建阶段，不产生渲染副作用）。"""
    if _is_num(payload):  # 兼容契约测试 build_mapcluster(1)
        zoom = payload
        payload = None
    if isinstance(payload, dict) and "markers" in payload:
        markers = payload["markers"]
    elif isinstance(payload, (list, tuple)):
        markers = payload
    else:
        markers = load_mapcluster().get("markers", [])
    zoom = _norm_zoom(zoom)
    vp = _norm_viewport(viewport)
    recalc = mpc_viewport_recalc(markers, vp, grid_size=grid_size)
    return {
        "zoom": zoom,
        "viewport": vp,
        "input_count": len(_norm_markers(markers)),
        "visible_count": recalc["visible_count"],
        "cluster_count": recalc["cluster_count"],
        "clusters": recalc["clusters"],
        "viewport_key": recalc["viewport_key"],
    }


# ---------------------------------------------------------------------------
# 管线：渲染
# ---------------------------------------------------------------------------

def render_mapcluster(markers=None, viewport=None, margin=_RENDER_MARGIN_PX,
                      grid_size=60):
    """构建可见区域渲染指令（修复 6 的管线封装）。"""
    if _is_num(markers):  # 兼容契约测试 render_mapcluster(1)
        viewport = markers
        markers = None
    rendered = mpc_visible_render(markers, viewport, margin=margin,
                                  grid_size=grid_size)
    rendered["render_calls"] = [{
        "command": "setData",
        "path": "mapMarkers",
        "item_count": len(rendered["render_items"]),
    }]
    return rendered


# ---------------------------------------------------------------------------
# 管线：校验
# ---------------------------------------------------------------------------

def validate_mapcluster(data=None):
    """校验标记/聚合数据，返回结构化校验报告，不抛异常。"""
    if _is_num(data):  # 兼容契约测试 validate_mapcluster(1)
        data = None
    if isinstance(data, dict) and "markers" in data:
        markers = _norm_markers(data["markers"])
    elif isinstance(data, (list, tuple)):
        markers = _norm_markers(data)
    else:
        markers = []

    errors, warnings, seen_ids = [], [], set()
    raw = data.get("markers", []) if isinstance(data, dict) else (
        data if isinstance(data, (list, tuple)) else [])
    for idx, item in enumerate(raw):
        marker = _norm_marker(item, idx)
        if marker is None:
            errors.append({"index": idx, "code": "bad_shape",
                           "message": "标记缺少合法的 lat/lng"})
            continue
        if marker["id"] in seen_ids:
            warnings.append({"index": idx, "code": "duplicate_id",
                             "message": "标记 id 重复: %r" % marker["id"]})
        seen_ids.add(marker["id"])
        if not (-90.0 <= marker["lat"] <= 90.0):
            errors.append({"index": idx, "code": "lat_out_of_range",
                           "message": "纬度越界: %s" % marker["lat"]})
        if not (-180.0 <= marker["lng"] <= 180.0):
            errors.append({"index": idx, "code": "lng_out_of_range",
                           "message": "经度越界: %s" % marker["lng"]})

    # 若输入本身就是聚合结果，顺带校验簇计数与成员合计一致。
    if isinstance(data, dict) and isinstance(data.get("clusters"), list):
        member_total = sum(int(c.get("cluster_size", 0))
                           for c in data["clusters"]
                           if isinstance(c, dict))
        if member_total != len(markers):
            warnings.append({
                "index": -1, "code": "cluster_member_mismatch",
                "message": "簇成员合计 %d 与标记数 %d 不一致"
                           % (member_total, len(markers)),
            })

    return {
        "valid": not errors,
        "marker_count": len(markers),
        "error_count": len(errors),
        "warning_count": len(warnings),
        "errors": errors,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# 管线：指标
# ---------------------------------------------------------------------------

def metrics_mapcluster(data=None, viewport=None):
    """汇总聚合与渲染指标，供监控面板使用。"""
    if _is_num(data):  # 兼容契约测试 metrics_mapcluster(1)
        data = None
    if isinstance(data, dict) and "markers" in data:
        markers = data["markers"]
    elif isinstance(data, (list, tuple)):
        markers = data
    else:
        markers = load_mapcluster().get("markers", [])
    markers = _norm_markers(markers)
    vp = _norm_viewport(viewport)

    rendered = mpc_visible_render(markers, vp)
    sizes = [item["size"] for item in rendered["render_items"]]
    singleton = sum(1 for s in sizes if s == 1)
    multi = [s for s in sizes if s > 1]
    total_members = sum(sizes)
    center_px, center_py = lnglat_to_pixel(vp["center"]["lng"],
                                           vp["center"]["lat"], vp["zoom"])
    return {
        "total_markers": len(markers),
        "visible_markers": rendered["visible"],
        "culled_markers": rendered["culled"],
        "render_items": len(rendered["render_items"]),
        "cluster_count": rendered["cluster_count"],
        "singleton_count": singleton,
        "multi_cluster_count": len(multi),
        "max_cluster_size": max(sizes) if sizes else 0,
        "avg_cluster_size": _round(total_members / len(sizes), 3) if sizes else 0,
        "zoom": vp["zoom"],
        "viewport_key": ("%d|%d|%d|%d|%d" % (
            vp["zoom"], int(round(center_px)), int(round(center_py)),
            int(vp["width"]), int(vp["height"]))),
    }


# ---------------------------------------------------------------------------
# 管线：审计
# ---------------------------------------------------------------------------

def audit_mapcluster(events=None):
    """审计事件日志，定位题目中的六类线上故障是否仍在发生。

    输入事件形如 ``{"type": "...", ...}``，识别：
      ``zoom_cluster`` 缺 zoom、``expand`` 用经纬度偏移、``drag`` 后
    未重算、``location`` 未首次聚焦、``permission`` 重复授权、
    ``render`` 渲染了视口外标记。
    """
    if _is_num(events):  # 兼容契约测试 audit_mapcluster(1)
        events = []
    if not isinstance(events, (list, tuple)):
        events = []

    rules = [
        ("zoom_without_level", "聚合未按缩放级别：事件缺少 zoom",
         lambda e: e.get("type") == "zoom_cluster" and not _is_num(e.get("zoom"))),
        ("expand_in_lnglat", "展开未按屏幕坐标：直接使用经纬度偏移",
         lambda e: e.get("type") == "expand" and e.get("space") == "lnglat"),
        ("stale_viewport", "拖动后未按视口重算：聚合数字停留在上一屏",
         lambda e: e.get("type") == "drag" and e.get("recalculated") is False),
        ("location_not_focused", "定位未首次聚焦：地图中心没有移到用户位置",
         lambda e: e.get("type") == "location" and e.get("focused") is False),
        ("permission_re_request", "权限未缓存复用：重复发起定位授权",
         lambda e: e.get("type") == "permission" and e.get("reused") is False
         and e.get("cached") is True),
        ("render_outside_viewport", "渲染未按可见区域：视口外标记进入渲染层",
         lambda e: e.get("type") == "render" and _is_num(e.get("outside"))
         and e.get("outside") > 0),
    ]

    findings = []
    for event in events:
        if not isinstance(event, dict):
            continue
        for code, message, match in rules:
            if match(event):
                findings.append({
                    "code": code,
                    "message": message,
                    "event_type": event.get("type"),
                })

    return {
        "event_count": len(events),
        "finding_count": len(findings),
        "healthy": not findings,
        "findings": findings,
    }


# ---------------------------------------------------------------------------
# 管线：降级
# ---------------------------------------------------------------------------

def fallback_mapcluster(error=None, viewport=None):
    """聚合/定位失败时的降级方案：单标记模式 + 缓存授权重试提示。"""
    if _is_num(error):  # 兼容契约测试 fallback_mapcluster(1)
        error = {"message": str(error)}
    vp = _norm_viewport(viewport)
    reason = error.get("message") if isinstance(error, dict) else (
        str(error) if error else "unknown")
    return {
        "degraded": True,
        "reason": reason,
        "clustering_enabled": False,
        "render_mode": "single_marker",
        "max_render_markers": 50,
        "viewport": vp,
        "permission": mpc_permission_cache("reuse"),
        "message": "当前网络或定位异常，已切换为单标记模式，可拖动地图重试",
    }


# ---------------------------------------------------------------------------
# 管线：确定性
# ---------------------------------------------------------------------------

def determinism_mapcluster(payload=None, runs=3):
    """同一输入多跑几次构建+渲染，验证输出逐字节稳定（无随机/时间依赖）。"""
    if _is_num(payload):  # 兼容契约测试 determinism_mapcluster(1)
        payload = None
    if not _is_num(runs) or runs < 2:
        runs = 3
    if isinstance(payload, dict) and "markers" in payload:
        markers = payload["markers"]
        viewport = payload.get("viewport")
    else:
        loaded = load_mapcluster()
        markers = loaded["markers"]
        viewport = _DEFAULT_VIEWPORT
    outputs = [
        render_mapcluster(markers, viewport)
        for _ in range(int(runs))
    ]
    signatures = [
        [(item["id"], item["lat"], item["lng"], item["size"])
         for item in out["render_items"]]
        for out in outputs
    ]
    first = signatures[0]
    consistent = all(sig == first for sig in signatures[1:])
    return {
        "runs": int(runs),
        "consistent": consistent,
        "signature": first,
        "item_count": len(first),
    }


# ---------------------------------------------------------------------------
# 管线：重放
# ---------------------------------------------------------------------------

def replay_mapcluster(script=None):
    """按事件脚本重放完整会话，输出每一步快照，用于回归六类故障。

    缺省脚本依次覆盖：授权缓存 -> 首次定位聚焦 -> 城市级聚合 ->
    展开簇 -> 拖动视口重算 -> 后台返回复用权限 -> 可见区域渲染。
    """
    if _is_num(script):  # 兼容契约测试 replay_mapcluster(1)
        script = None
    if not isinstance(script, (list, tuple)) or not script:
        script = [
            {"type": "permission", "action": "grant"},
            {"type": "location", "lat": 31.23, "lng": 121.47},
            {"type": "zoom_cluster", "zoom": 11},
            {"type": "expand", "cluster_id": "c-0"},
            {"type": "drag", "zoom": 12},
            {"type": "background_return"},
            {"type": "render", "zoom": 12},
        ]

    loaded = load_mapcluster()
    markers = loaded["markers"]
    cache = {}
    state = {"focused": False}
    viewport = dict(_DEFAULT_VIEWPORT)
    previous = None
    snapshots = []

    for step, event in enumerate(script):
        if not isinstance(event, dict):
            continue
        etype = event.get("type")
        snapshot = {"step": step, "type": etype}

        if etype == "permission":
            result = mpc_permission_cache(event.get("action", "get"),
                                          cache=cache, now=step)
            snapshot["result"] = {k: v for k, v in result.items()
                                  if k != "store"}
        elif etype == "location":
            result = mpc_first_focus(event, state, viewport)
            state["focused"] = result["focused"]
            if result.get("should_move"):
                viewport["center"] = result["center"]
            snapshot["should_move"] = result["should_move"]
            snapshot["focused"] = result["focused"]
        elif etype == "zoom_cluster":
            zoom = _norm_zoom(event.get("zoom", viewport["zoom"]))
            viewport["zoom"] = zoom
            clusters = mpc_zoom_cluster(markers, zoom=zoom)
            snapshot["zoom"] = zoom
            snapshot["cluster_count"] = len(clusters)
        elif etype == "expand":
            zoom = viewport["zoom"]
            clusters = mpc_zoom_cluster(markers, zoom=zoom)
            target = next((c for c in clusters if c["cluster_size"] > 1),
                          None)
            if target is None:
                snapshot["expanded_count"] = 0
            else:
                member_ids = set(target["member_ids"])
                target = dict(target)
                target["members"] = [m for m in markers
                                     if m["id"] in member_ids]
                expanded = mpc_expand_screen(target, zoom=zoom,
                                             viewport=viewport)
                snapshot["expanded_count"] = expanded["count"]
        elif etype == "drag":
            if _is_num(event.get("zoom")):
                viewport["zoom"] = _norm_zoom(event["zoom"])
            if isinstance(event.get("center"), dict):
                viewport["center"] = event["center"]
            recalc = mpc_viewport_recalc(markers, viewport, previous)
            previous = recalc
            snapshot["viewport_key"] = recalc["viewport_key"]
            snapshot["cluster_count"] = recalc["cluster_count"]
            snapshot["reused"] = recalc["reused"]
        elif etype == "background_return":
            result = mpc_permission_cache("reuse", cache=cache)
            snapshot["permission_reused"] = result["reused"]
            snapshot["need_request"] = result["need_request"]
        elif etype == "render":
            if _is_num(event.get("zoom")):
                viewport["zoom"] = _norm_zoom(event["zoom"])
            rendered = render_mapcluster(markers, viewport)
            snapshot["visible"] = rendered["visible"]
            snapshot["culled"] = rendered["culled"]
            snapshot["render_items"] = len(rendered["render_items"])
        else:
            snapshot["note"] = "unhandled_event"
        snapshots.append(snapshot)

    return {
        "steps": len(snapshots),
        "marker_count": len(markers),
        "final_viewport": viewport,
        "snapshots": snapshots,
    }
