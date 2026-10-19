"""Geospatial tools: distances, zone membership, clustering, interpolation and
exposure of surface assets (villages, rail, schools) to a subsidence hotspot."""
from __future__ import annotations

import math

from pydantic import BaseModel, ConfigDict, Field

EARTH_RADIUS_M = 6_371_008.8


class GeoPoint(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(max_length=64)
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    value: float = 0.0


class ClusterInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    points: list[GeoPoint] = Field(max_length=5000)
    eps_m: float = Field(400.0, gt=0, le=50_000)
    min_points: int = Field(2, ge=1, le=100)


class IdwInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    points: list[GeoPoint] = Field(min_length=1, max_length=5000)
    min_lat: float = Field(ge=-90, le=90)
    max_lat: float = Field(ge=-90, le=90)
    min_lon: float = Field(ge=-180, le=180)
    max_lon: float = Field(ge=-180, le=180)
    cells: int = Field(20, ge=2, le=200)
    power: float = Field(2.0, gt=0, le=5)


class AssetsWithinInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    radius_m: float = Field(gt=0, le=50_000)
    assets: list[dict] = Field(max_length=5000)


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(math.sqrt(a))


def point_in_polygon(lat: float, lon: float, polygon: list[tuple[float, float]]) -> bool:
    """Ray-casting test; polygon vertices are (lat, lon)."""
    inside = False
    n = len(polygon)
    for i in range(n):
        y1, x1 = polygon[i]
        y2, x2 = polygon[(i + 1) % n]
        if (y1 > lat) != (y2 > lat):
            x_cross = x1 + (lat - y1) * (x2 - x1) / (y2 - y1)
            if lon < x_cross:
                inside = not inside
    return inside


def cluster_points(p: ClusterInput) -> dict:
    """DBSCAN on great-circle distance. Noise points get cluster -1."""
    pts = p.points
    n = len(pts)
    labels = [None] * n
    neigh = [[j for j in range(n) if haversine_m(pts[i].lat, pts[i].lon, pts[j].lat, pts[j].lon) <= p.eps_m]
             for i in range(n)]
    cid = 0
    for i in range(n):
        if labels[i] is not None:
            continue
        if len(neigh[i]) < p.min_points:
            labels[i] = -1
            continue
        labels[i] = cid
        frontier = list(neigh[i])
        while frontier:
            j = frontier.pop()
            if labels[j] == -1:
                labels[j] = cid
            if labels[j] is not None:
                continue
            labels[j] = cid
            if len(neigh[j]) >= p.min_points:
                frontier.extend(neigh[j])
        cid += 1
    clusters = []
    for c in range(cid):
        members = [pts[i] for i in range(n) if labels[i] == c]
        w = [max(m.value, 1e-9) for m in members]
        clusters.append({
            "cluster_id": c,
            "ids": [m.id for m in members],
            "centroid_lat": sum(m.lat * wi for m, wi in zip(members, w)) / sum(w),
            "centroid_lon": sum(m.lon * wi for m, wi in zip(members, w)) / sum(w),
        })
    return {"clusters": clusters, "noise": [pts[i].id for i in range(n) if labels[i] == -1]}


def idw_surface(p: IdwInput) -> dict:
    """Inverse-distance-weighted risk surface over a bounding box; returns the grid and the hotspot."""
    if p.max_lat <= p.min_lat or p.max_lon <= p.min_lon:
        raise ValueError("bounding box is empty")
    grid = []
    best = None
    for i in range(p.cells):
        lat = p.min_lat + (p.max_lat - p.min_lat) * (i + 0.5) / p.cells
        row = []
        for j in range(p.cells):
            lon = p.min_lon + (p.max_lon - p.min_lon) * (j + 0.5) / p.cells
            num = den = 0.0
            exact = None
            for pt in p.points:
                d = haversine_m(lat, lon, pt.lat, pt.lon)
                if d < 1.0:
                    exact = pt.value
                    break
                w = 1.0 / d ** p.power
                num += w * pt.value
                den += w
            val = exact if exact is not None else num / den
            row.append(round(val, 4))
            if best is None or val > best[0]:
                best = (val, lat, lon)
        grid.append(row)
    return {"grid": grid, "hotspot": {"value": best[0], "lat": best[1], "lon": best[2]}}


def assets_within(p: AssetsWithinInput) -> dict:
    hits = []
    for a in p.assets:
        d = haversine_m(p.lat, p.lon, float(a["lat"]), float(a["lon"]))
        if d <= p.radius_m:
            hits.append({**a, "distance_m": round(d, 1)})
    hits.sort(key=lambda a: a["distance_m"])
    return {"assets": hits, "population_exposed": sum(int(a.get("population", 0)) for a in hits)}
