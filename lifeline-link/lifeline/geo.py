"""Small geometry helpers (no external libraries).

Network location is an uncertainty REGION (circle or polygon), never a point, so the
useful questions are "how big is it?" and "how much of it overlaps the scene?".
Accuracy is fine for areas of a few km across.
"""
from __future__ import annotations

import math
from typing import Sequence

from .models import LatLon, LocationArea

EARTH_R = 6_371_000.0


def haversine_m(a: LatLon, b: LatLon) -> float:
    p1, p2 = math.radians(a.lat), math.radians(b.lat)
    dp, dl = p2 - p1, math.radians(b.lon - a.lon)
    h = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_R * math.asin(math.sqrt(h))


def _to_xy(origin: LatLon, p: LatLon) -> tuple[float, float]:
    """Local equirectangular projection in metres around origin."""
    x = math.radians(p.lon - origin.lon) * EARTH_R * math.cos(math.radians(origin.lat))
    y = math.radians(p.lat - origin.lat) * EARTH_R
    return x, y


def _from_xy(origin: LatLon, x: float, y: float) -> LatLon:
    lat = origin.lat + math.degrees(y / EARTH_R)
    lon = origin.lon + math.degrees(x / (EARTH_R * math.cos(math.radians(origin.lat))))
    return LatLon(lat, lon)


def circle_area_m2(radius_m: float) -> float:
    return math.pi * radius_m ** 2


def polygon_centroid(pts: Sequence[LatLon]) -> LatLon:
    return LatLon(sum(p.lat for p in pts) / len(pts), sum(p.lon for p in pts) / len(pts))


def polygon_area_m2(pts: Sequence[LatLon]) -> float:
    if len(pts) < 3:
        return 0.0
    o = polygon_centroid(pts)
    xy = [_to_xy(o, p) for p in pts]
    s = 0.0
    for (x1, y1), (x2, y2) in zip(xy, xy[1:] + xy[:1]):
        s += x1 * y2 - x2 * y1
    return abs(s) / 2.0


def point_in_polygon(p: LatLon, pts: Sequence[LatLon]) -> bool:
    o = polygon_centroid(pts)
    x, y = _to_xy(o, p)
    poly = [_to_xy(o, q) for q in pts]
    inside = False
    for (x1, y1), (x2, y2) in zip(poly, poly[1:] + poly[:1]):
        if (y1 > y) != (y2 > y):
            if x < (x2 - x1) * (y - y1) / (y2 - y1) + x1:
                inside = not inside
    return inside


def point_in_area(p: LatLon, area: LocationArea) -> bool:
    if area.area_type == "CIRCLE":
        assert area.center is not None and area.radius_m is not None
        return haversine_m(p, area.center) <= area.radius_m
    return point_in_polygon(p, area.boundary)


def overlap_fraction(region: LocationArea, target_center: LatLon, target_radius_m: float, n: int = 40) -> float:
    """Fraction of the uncertainty region that lies inside a target circle (grid sampling)."""
    c = region.centroid
    r = region.worst_case_radius_m or 1.0
    inside_region = inside_both = 0
    for i in range(n):
        for j in range(n):
            x = -r + (2 * r) * (i + 0.5) / n
            y = -r + (2 * r) * (j + 0.5) / n
            p = _from_xy(c, x, y)
            if not point_in_area(p, region):
                continue
            inside_region += 1
            if haversine_m(p, target_center) <= target_radius_m:
                inside_both += 1
    return inside_both / inside_region if inside_region else 0.0


def offset(p: LatLon, east_m: float, north_m: float) -> LatLon:
    return _from_xy(p, east_m, north_m)
