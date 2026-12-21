import json
from datetime import datetime
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

from locations import zones_file

ZONES_PATH = zones_file()

OUTSIDE_VALUE = 127


class Zone(tuple):
    """Okvir zone (lijevo, gore, širina, visina) u razmjeru 0-1; polygon je neobavezan slobodno nacrtan oblik unutar okvira.

    exclude su dijelovi zone koje kamera ne gleda (npr. ljestve, pločice): popune se neutralnom sivom kao i ono van zone.
    reflect su dijelovi zone sa odsjajem (sjajna ploča pored stola): kamera ih gleda, ali predmet koji je cijeli
    unutar njih je odsjaj i ne broji se; visok artikal koji stoji na stolu, a vrh mu pada u taj dio, se broji.
    """

    polygon: tuple[tuple[float, float], ...] = ()
    exclude: tuple[tuple[tuple[float, float], ...], ...] = ()
    reflect: tuple[tuple[tuple[float, float], ...], ...] = ()

    def __new__(cls, box, polygon=(), exclude=(), reflect=()):
        zone = super().__new__(cls, (float(value) for value in box))
        zone.polygon = tuple((float(x), float(y)) for x, y in polygon)
        zone.exclude = tuple(tuple((float(x), float(y)) for x, y in area) for area in exclude)
        zone.reflect = tuple(tuple((float(x), float(y)) for x, y in area) for area in reflect)
        return zone


def _decode(value) -> Zone:
    if isinstance(value, dict):
        return Zone(value["box"], value.get("polygon", ()), value.get("exclude", ()), value.get("reflect", ()))
    return Zone(value)


def _encode(zone: Zone):
    polygon, exclude = getattr(zone, "polygon", ()), getattr(zone, "exclude", ())
    reflect = getattr(zone, "reflect", ())
    if not polygon and not exclude and not reflect:
        return list(zone)
    data = {"box": list(zone), "polygon": [list(point) for point in polygon]}
    if exclude:
        data["exclude"] = [[list(point) for point in area] for area in exclude]
    if reflect:
        data["reflect"] = [[list(point) for point in area] for area in reflect]
    return data


def in_reflection(zone: Zone | None, width: int, height: int, offset: tuple[int, int], box) -> bool:
    """Okvir predmeta (x1, y1, x2, y2 na izrezu zone) je cijeli unutar odsjaja: uglovi i sredina su u istom dijelu."""
    areas = getattr(zone, "reflect", ())
    if not areas:
        return False
    x1, y1, x2, y2 = (float(value) for value in box[:4])
    points = [(x1, y1), (x2, y1), (x2, y2), (x1, y2), ((x1 + x2) / 2, (y1 + y2) / 2)]
    for area in areas:
        polygon = np.array([[px * width - offset[0], py * height - offset[1]] for px, py in area], np.float32)
        if all(cv2.pointPolygonTest(polygon, (x, y), False) >= 0 for x, y in points):
            return True
    return False


def load_zones() -> dict[str, Zone]:
    if not ZONES_PATH.exists():
        return {}
    data = json.loads(ZONES_PATH.read_text(encoding="utf-8"))
    return {name: _decode(value) for name, value in data.items()}


def zones_changed_at() -> str:
    if not ZONES_PATH.exists():
        return ""
    return datetime.fromtimestamp(ZONES_PATH.stat().st_mtime).isoformat(timespec="seconds")


def save_zone(name: str, zone: Zone) -> None:
    zones = load_zones()
    zones[name] = zone
    ZONES_PATH.write_text(json.dumps({key: _encode(value) for key, value in zones.items()}, indent=2), encoding="utf-8")


def to_pixels(zone: Zone | None, width: int, height: int) -> tuple[int, int, int, int]:
    if zone is None:
        return 0, 0, width, height
    left, top, zone_width, zone_height = zone
    return round(left * width), round(top * height), round(zone_width * width), round(zone_height * height)


def outline(zone: Zone | None, width: int, height: int) -> np.ndarray:
    polygon = getattr(zone, "polygon", ())
    if polygon:
        points = [(round(px * width), round(py * height)) for px, py in polygon]
    else:
        x, y, w, h = to_pixels(zone, width, height)
        points = [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
    return np.array(points, np.int32).reshape(-1, 1, 2)


@lru_cache(maxsize=32)
def _inside_mask(polygon: tuple, width: int, height: int, x: int, y: int, w: int, h: int) -> np.ndarray:
    points = np.array([[round(px * width) - x, round(py * height) - y] for px, py in polygon], np.int32)
    mask = np.zeros((h, w), np.uint8)
    cv2.fillPoly(mask, [points], 255)
    return mask == 0


@lru_cache(maxsize=32)
def _inside_u8(polygon: tuple, width: int, height: int, x: int, y: int, w: int, h: int) -> np.ndarray:
    return (~_inside_mask(polygon, width, height, x, y, w, h)).astype(np.uint8) * 255


def crop(frame: np.ndarray, zone: Zone | None) -> tuple[np.ndarray, tuple[int, int]]:
    height, width = frame.shape[:2]
    x, y, w, h = to_pixels(zone, width, height)
    region = frame[y:y + h, x:x + w]
    polygon = getattr(zone, "polygon", ())
    if polygon and region.size:
        # Puna rezolucija (2560x1440): cv2.copyTo je ~15x brži od numpy maske i ne drži GIL.
        inside = _inside_u8(polygon, width, height, x, y, region.shape[1], region.shape[0])
        filled = np.full(region.shape, OUTSIDE_VALUE, np.uint8)
        cv2.copyTo(region, inside, filled)
        region = filled
    exclude = getattr(zone, "exclude", ())
    if exclude and region.size:
        if not polygon:
            region = region.copy()
        areas = [np.array([[round(px * width) - x, round(py * height) - y] for px, py in area], np.int32) for area in exclude]
        cv2.fillPoly(region, areas, (OUTSIDE_VALUE,) * (region.shape[2] if region.ndim == 3 else 1))
    return region, (x, y)
