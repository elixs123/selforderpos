import cv2
import numpy as np

# px na slici sa dužom stranicom 1000 px; za veće slike raste sa kvadratom. Kamera A (dalji ugao) i zumirana A3 vide
# deklaraciju sitnije od A2: sa 1500 nijedna nije našla nijednu, sa 300 A2 vidi lažne (drugi zeleni artikli).
MIN_FIELD_AREA = 600
MIN_FIELD_FILL = 0.55
MAX_FIELD_RATIO = 4.0
LABEL_REACH = 1.3  # bijelo polje i crvena traka su do 1,3 dužine zelenog polja od njega
MIN_RED_SHARE = 0.08
MIN_WHITE_SHARE = 0.5
GROUP_DISTANCE = 2.5


def find_declarations(image: np.ndarray | None) -> list[tuple[float, float, float]]:
    """Deklaracije sa vage na slici (x, y, dužina): zeleno polje sa znakom, uz njega bijelo polje sa barkodom i crvena traka.

    Broji se po zelenom polju jer ga svaka deklaracija ima tačno jedno i veliko je; crvenu traku odsjaj sa prozirnog
    poklopca presiječe (jedna deklaracija se brojala dvaput) ili skrati (deklaracija se nije brojala)."""
    if image is None or not image.size:
        return []
    hsv = cv2.cvtColor(image, cv2.COLOR_BGR2HSV)
    red = cv2.inRange(hsv, (0, 110, 70), (10, 255, 255)) | cv2.inRange(hsv, (170, 110, 70), (180, 255, 255))
    green = cv2.inRange(hsv, (35, 90, 60), (85, 255, 255))
    white = cv2.inRange(hsv, (0, 0, 150), (180, 60, 255))
    scale = max(image.shape[:2]) / 1000.0
    close = max(3, int(9 * scale)) | 1
    green = cv2.morphologyEx(green, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    # Slova PENNY i odsjaj prave rupe u zelenom polju; zatvaranje ga spoji u jedno.
    green = cv2.morphologyEx(green, cv2.MORPH_CLOSE, np.ones((close, close), np.uint8))
    count, labels, stats, _ = cv2.connectedComponentsWithStats(green)
    found = []
    for index in range(1, count):
        area = int(stats[index, cv2.CC_STAT_AREA])
        if area < MIN_FIELD_AREA * scale * scale:
            continue
        x, y, w, h = stats[index, :4]
        ys, xs = np.nonzero(labels[y:y + h, x:x + w] == index)
        (center_x, center_y), (first, second), _ = cv2.minAreaRect(np.column_stack((xs + x, ys + y)).astype(np.float32))
        length, width = max(first, second), min(first, second)
        if width <= 0 or area / (first * second) < MIN_FIELD_FILL or length / width > MAX_FIELD_RATIO:
            continue
        reach = int(LABEL_REACH * length)
        left, top = max(0, x - reach), max(0, y - reach)
        right, bottom = min(image.shape[1], x + w + reach), min(image.shape[0], y + h + reach)
        field = (labels[top:bottom, left:right] == index).astype(np.uint8)
        around = ((cv2.distanceTransform(1 - field, cv2.DIST_L2, 3) <= reach) & (field == 0)).astype(np.uint8) * 255
        red_near = cv2.countNonZero(red[top:bottom, left:right] & around)
        white_near = cv2.countNonZero(white[top:bottom, left:right] & around)
        if red_near >= MIN_RED_SHARE * area and white_near >= MIN_WHITE_SHARE * area:
            found.append((float(center_x), float(center_y), float(length)))
    return found


def count_declarations(image: np.ndarray | None) -> int:
    return len(find_declarations(image))


def near(label: tuple[float, float, float], others: list[tuple[float, float, float]]) -> bool:
    return any(np.hypot(label[0] - other[0], label[1] - other[1]) < max(label[2], other[2]) for other in others)


def group_declarations(found: list[tuple[float, float, float]]) -> list[list[tuple[float, float, float]]]:
    """Deklaracije koje su blizu jedna drugoj su na istoj kutiji."""
    groups: list[list[tuple[float, float, float]]] = []
    for label in found:
        joined = [group for group in groups if any(
            np.hypot(label[0] - other[0], label[1] - other[1]) <= GROUP_DISTANCE * max(label[2], other[2]) for other in group)]
        groups = [group for group in groups if group not in joined]
        groups.append([label] + [other for group in joined for other in group])
    return groups
