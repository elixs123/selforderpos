import json
import os
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

from hands import load_hand_detector
from holding import HeldItemDetector, HoldResult
from reader import CameraReader
from archive import ImageArchive, enabled as archive_enabled
from capture import CaptureSession, preview
from samples import SampleStore
from similarity import Signature, compare, get_embedder, match_threshold, method_name, signature
import counter as counter_module
from declarations import find_declarations, group_declarations, near
import labels
from counter import ZoneALedger, ZoneBLedger, counting_cameras, get_counter, unmatched
from watcher import BasketTracker, ZoneWatcher, looks_like_item, main_box, removed_items, separate_items
from zones import crop, in_reflection, load_zones, to_pixels, zones_changed_at
from clips import ClipRecorder
from tamper import TamperCheck

TIMEOUT_SECONDS = 30
TAKEN_MAX_AGE = 60
TAKEN_WAIT = 12
TAKE_MERGE_SECONDS = 2.5
LOOP_SECONDS = 0.04
HAND_PASS_SECONDS = 0.2
HAND_MAX_AGE = 1.5
CROP_PADDING = 10
MULTIPLE_PROBLEM = "odloženo je više artikala"
MULTIPLE_MESSAGE = "Odložili ste više artikala. Višak vratite u zonu A, a u zoni B ostavite samo skenirani artikal."
UNSCANNED_MESSAGE = "Uzeli ste više od jednog artikla iz zone A. Vratite višak u zonu A i uzimajte artikle jedan po jedan."
NOT_TAKEN_MESSAGE = "Taj artikal nije uzet iz zone A. Ako ste ga već skenirali, ne skenirajte ga ponovo."
PLACED_UNSCANNED_MESSAGE = "U zonu B je odložen artikal koji nije skeniran. Uklonite ga iz zone B pa ga skenirajte."
HELD_UNSCANNED_MESSAGE = "Imate artikal u ruci koji nije skeniran. Stavite ga u zonu A, pa ga skenirajte. Do tada ne možete nastaviti."
IDENTIFY_REFERENCES = 400
TAMPER_SECONDS = 1.0
# Klip za problem sa kamerom najviše jednom u ovoliko po kameri (problem koji se pali i gasi ne puni folder klipova).
TAMPER_CLIP_SECONDS = 600.0
CARRY_STATES = ("waiting_take", "judging", "learning", "offline")
HELD_UNPLACED_MESSAGE = "Artikal je skeniran. Odložite ga u zonu B."
# Artikal uzet iz zone A, a kupac ga drži i ne skenira: blaža poruka (kamera je vidjela da je uzet iz korpe).
HELD_TAKEN_MESSAGE = "Artikal je u ruci. Molimo skenirajte ga."
ARRIVED_MIN_CHANGE = 0.2
HOLD_PASS_SECONDS = 0.5
HOLD_SCAN_SECONDS = 5.0
HOLD_TAKEN_SECONDS = 8.0
EXTRA_BLOB_SHARE = 0.25
HOLD_PLACE_SECONDS = 10.0
HOLD_GRACE_SECONDS = 2.5
# Plati (i početak plaćanja na kasi) se zaključa čim kamere C toliko vide artikal u ruci; poruka kupcu ide tek poslije
# HOLD_SCAN_SECONDS. Ranije je kupac stigao platiti i odštampati račun dok drži artikal (prvih 5 s ništa nije blokiralo).
HOLD_BLOCK_SECONDS = 1.0
# Zona A je prazna tek kad YOLOX ovoliko dugo ne vidi artikal u njoj: jedna-dvije slike bez artikla (zaklonjen, odsjaj)
# su otključavale Plati iako su u zoni A ostali neskenirani artikli.
ZONE_A_CLEAR_SECONDS = 6.0
# Deklaracije na kutiji u zoni B se broje na ovoliko zadnjih slika (svake LABEL_LOOK_SECONDS), ne samo na jednoj.
LABEL_B_READS = 12
ZONE_B_QUIET_SECONDS = 3.0
MAX_TAKES = 30
TAKE_CLUSTER_SECONDS = 4.0
COUNT_SECONDS = 0.7
CHECK_WAIT_SECONDS = 5.0
# YOLOX kese i pakovanja u zoni A vidi slabo (kesa kafe kao "zmaj" 0,33), a sa obje strane ga provjerava i sto;
# razlika od praznog stola nije upotrebljiva jer sjena kupca na inox stolu mijenja sliku isto kao artikal.
ZONE_A_MIN_CONFIDENCE = 0.25
LEARNED_MIN = 3
PRODUCT_MIN_SCORE = float(os.environ.get("CAM_PRODUCT_THRESHOLD", "0.8"))
RIVAL_MARGIN = float(os.environ.get("CAM_RIVAL_MARGIN", "0.02"))
# Odložen artikal veći od naučenog (npr. skenirana flaša 0,5 l, a odložena 1 l); etiketa ovo ne poništava, ista je na obje flaše.
SIZE_PROBLEM = "veći je od skeniranog artikla"
SIZE_FACTOR = float(os.environ.get("CAM_SIZE_FACTOR", "1.4"))
SIZE_MIN_SAMPLES = 5
SIZE_PERCENTILE = 90
# Artikal bez naučenih slika: slične boce (zeleno staklo odozgo) lako pređu 0.8, pa se "liči na drugi" javlja tek iznad ovoga.
LOOKALIKE_MIN_SCORE = float(os.environ.get("CAM_LOOKALIKE_THRESHOLD", "0.85"))
# Koliko artikal u zoni B mora mirovati prije provjere (zadano u ZoneWatcher je 0.8 s, kupcu je to predugo).
B_STABLE_SECONDS = float(os.environ.get("CAM_B_STABLE_SECONDS", "0.6"))
LABEL_LOOK_SECONDS = 0.5
LABEL_MEMORY_SECONDS = 30.0
PRIMARY_CAMERAS = {name.strip() for name in os.environ.get("CAM_PRIMARY", "A2,B2").split(",") if name.strip()}
# Bočne kamere daju drugi ugao za prepoznavanje; ne broje artikle (iz ugla se artikli preklapaju).
SIDE_CAMERAS = {name.strip() for name in os.environ.get("CAM_SIDE_CAMERAS", "A3,B3").split(",") if name.strip()}
LEARNED_FACTOR = 1.7
EXTRA_MARK = "*"



CLIP_STATES = ("mismatch", "timeout")
CLIP_MESSAGES = (UNSCANNED_MESSAGE, PLACED_UNSCANNED_MESSAGE)


PERSON_CLASS = 0
# Problemi po izgledu; kad etiketa potvrdi skenirani artikal, oni ne odlučuju (npr. dvije slične zelene boce).
TAKEN_PROBLEM = "nije isto što je uzeto iz zone A"
APPEARANCE_PROBLEMS = ("ne liči na skenirani", "više liči na drugi", "liči na drugi")
BAD_REFERENCE = "bad_reference"
# Odbijanja zbog stanja kase (kamera uči, nema slike, prazna zona), ne zbog artikla: ne idu u izvještaj po artiklu.
SYSTEM_REJECTIONS = {"not_ready", "zone_a_empty", "camera_b"}


def camera_of(path: str) -> str:
    """Kamera iz imena slike (…-B2-placed-crop.jpg)."""
    parts = Path(path).name.split("-")
    return parts[-3] if len(parts) >= 3 else ""


def references_per_camera() -> int:
    """Koliko najboljih slika artikla kasa čuva po kameri (Postavke > Kamere, CAM_REFERENCES)."""
    try:
        return max(1, int(os.environ.get("CAM_REFERENCES", "3")))
    except ValueError:
        return 3


def reference_min_score() -> float:
    """Koliko slika iz zone B mora ličiti na artikal (ili na uzeto iz zone A) da bi se spremila za učenje (Postavke > Kamere)."""
    try:
        return float(os.environ.get("CAM_REFERENCE_MIN", "75")) / 100
    except ValueError:
        return 0.75


FIRST_REFERENCE_SIDE = 100


def first_reference_min() -> float:
    """Prag za prve slike novog artikla (CAM_FIRST_REFERENCE_MIN, zadano 60)."""
    try:
        return float(os.environ.get("CAM_FIRST_REFERENCE_MIN", "60")) / 100
    except ValueError:
        return 0.6


def event_log_enabled() -> bool:
    """Zapis događaja u data/logs; uključuje se u Postavke > Kamere (CAM_EVENT_LOG). Monitor ih prikazuje i bez toga."""
    return os.environ.get("CAM_EVENT_LOG", "ne").lower() not in ("", "off", "0", "ne")


def clips_enabled() -> bool:
    """Snimci alarma; uključuju se u Postavke > Kamere (upisuje se u CAM_CLIPS pri pokretanju kamera)."""
    return os.environ.get("CAM_CLIPS", "da").lower() not in ("", "off", "0", "ne")


def size_check_blocks() -> bool:
    """Prevelik artikal se odbija tek kad je CAM_SIZE_CHECK uključen; inače se veličina samo mjeri i zapisuje u log."""
    return os.environ.get("CAM_SIZE_CHECK", "ne").lower() not in ("", "off", "0", "ne")


# Artikal bez naučenih slika se prihvata i uči iz onoga što je odloženo: skeniran jeftin, a odložen skup artikal bi
# se tako "naučio" kao jeftini. Skuplji (i 18+) novi artikal zato prvi put potvrđuje osoblje (Nauči artikal).
NEW_PRODUCT_PROBLEM = "novi artikal, prvi put ga potvrđuje osoblje"
NEW_PRODUCT_MESSAGE = "Kasa ovaj artikal još ne poznaje. Pozovite osoblje da ga potvrdi."
NEW_PRODUCT_STAFF_KM = 10.0


def new_product_staff_limit() -> float | None:
    """CAM_NEW_PRODUCT_STAFF_KM: novi artikal od ove cijene (KM) prvi put potvrđuje osoblje; 0 = svaki, ne = nikad."""
    value = os.environ.get("CAM_NEW_PRODUCT_STAFF_KM", str(NEW_PRODUCT_STAFF_KM)).strip().lower()
    if value in ("", "off", "ne", "no"):
        return None
    try:
        return max(0.0, float(value.replace(",", ".")))
    except ValueError:
        return NEW_PRODUCT_STAFF_KM

@dataclass(frozen=True)
class Outcome:
    number: int
    kind: str
    verdict: str
    barcode: str
    product_code: str | None
    message: str


def _archive_embed(image: np.ndarray) -> np.ndarray | None:
    embedder = get_embedder()
    return embedder.embed(image) if embedder is not None else None


def zone_of(camera: str) -> str:
    return camera[0]


def steady(counts: list[int]) -> int:
    """Najveći broj koji se ponovio bar na dvije slike (ruka dok pomjera kutiju sakrije deklaracije, pa manji brojevi
    ne smiju prevagnuti; jedna slika sa odsjajem ne smije dodati deklaraciju). Sa samo jednom slikom: njen broj."""
    repeated = [value for value in set(counts) if counts.count(value) >= 2]
    return max(repeated) if repeated else max(counts, default=0)


def item_from(frame: np.ndarray, offset: tuple[int, int], box: tuple[int, int, int, int]) -> np.ndarray:
    x, y, w, h = box
    offset_x, offset_y = offset
    left, top = max(0, offset_x + x - CROP_PADDING), max(0, offset_y + y - CROP_PADDING)
    return frame[top:offset_y + y + h + CROP_PADDING, left:offset_x + x + w + CROP_PADDING].copy()


class CheckoutGuard:
    def __init__(self, readers: dict[str, CameraReader]) -> None:
        self.readers = readers
        self.cameras_a = sorted(name for name in readers if zone_of(name) == "A")
        self.cameras_b = sorted(name for name in readers if zone_of(name) == "B")
        self.cameras_c = sorted(name for name in readers if zone_of(name) == "C")
        self.zones = load_zones()
        self.references_since = zones_changed_at()
        self.trackers = {name: BasketTracker() for name in self.cameras_a}
        self.watchers = {name: ZoneWatcher(stable_seconds=B_STABLE_SECONDS) for name in self.cameras_b}
        self.idle_b = {name: BasketTracker() for name in self.cameras_b}
        self._placed_unscanned: dict[str, int] = {}
        self._b_active_at = -1000.0
        self.store = SampleStore()
        self.archive = ImageArchive(self.store.folder / "archive", _archive_embed, method_name) if archive_enabled() else None
        self.capture: CaptureSession | None = None
        self._capture_last: dict | None = None
        self._capture_product: tuple[str, str | None, str | None] = ("", None, None)
        threading.Thread(target=self._tidy_samples, daemon=True).start()
        self._load_backgrounds()
        self.hands = load_hand_detector()
        self.hand_shapes: dict[str, list[np.ndarray]] = {name: [] for name in readers}
        self.holder = HeldItemDetector() if self.cameras_c else None
        self.hold_results: dict[str, HoldResult] = {}
        self.held_message = ""
        self.unscanned_guess = ""
        self.tamper = TamperCheck(self.store.folder / "camera_reference", zones_changed_at())
        self.tamper_problems: dict[str, str] = {}
        self._tamper_clip_at: dict[str, float] = {}
        self.clips = ClipRecorder(self.store.folder / "clips") if clips_enabled() else None
        self._guessed_take = None
        self._guessing = False
        self._held_since: float | None = None
        self._held_seen = -1000.0
        self._held_state = ""
        self._zone_a_seen_at = -1000.0
        self._label_b_seen: list[int] = []
        self.state = "learning"
        self.message = "Zona A mora biti prazna dok kamera uči pozadinu..."
        self.basket_status = "učim praznu zonu"
        self.last_event_a = "-"
        self.scores = "-"
        self.barcode = ""
        self.product_code: str | None = None
        self.product_name: str | None = None
        self._weighed = False
        self._label_barcodes: list[str] = []
        self.labels_required = 0
        self._label_seen: deque = deque()
        self._label_now: dict[str, list] = {}
        self.outcome: Outcome | None = None
        self.debug: dict | None = None
        self.debug_number = 0
        self.debug_folder: Path | None = None
        self._dump_writer = ThreadPoolExecutor(max_workers=1)
        self._outcome_number = 0
        self._dump_number = 0
        self._takes: list[tuple[np.ndarray, np.ndarray | None, float, str]] = []
        self._scan_takes: list[tuple[np.ndarray, np.ndarray | None, float, str]] = []
        self.last_taken_index = 0
        self._forgot_at = -1000.0
        self._item_like_cache: dict[int, tuple] = {}
        self._b_before: dict[str, np.ndarray] = {}
        # Zona B u trenutku skeniranja; iz nje se mjeri odlaganje, jer kupac često odloži artikal prije nego kamera A potvrdi uzimanje.
        self._b_scan_before: dict[str, np.ndarray] = {}
        self._b_after_counts: dict[str, int] = {}
        self._waive_taken = False
        self._taken_sample_ids: dict[int, int] = {}
        self._placed_sample_ids: list[int] = []
        self.a_ledgers = {name: ZoneALedger() for name in self.cameras_a if name in counting_cameras()}
        self.b_ledgers = {name: ZoneBLedger() for name in self.cameras_b if name in counting_cameras()}
        self._counting = False
        self._zone_a_ignored = 0
        self._a_baseline: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        self._scanned_since_baseline = 0
        self._check_pending_since: float | None = None
        self._last_accepted_code: str | None = None
        self._sizes_path = self.store.folder / "zone_a_sizes.json"
        self._sizes = self._load_sizes()
        self._taken_items: list[np.ndarray] = []
        self._taken_befores: list[np.ndarray | None] = []
        self._taken_at = 0.0
        self._pending_until: float | None = None
        self._armed_at = 0.0
        self._reference_cache: dict[str, Signature] = {}
        self._missing_references: set[str] = set()
        self._lock = threading.RLock()
        self._running = False
        self.events: deque[tuple[int, str, str, str]] = deque(maxlen=300)
        self.event_number = 0
        self.last_problems: list[str] = []
        self.armed_seconds = 0.0
        self.step_ms = 0.0
        self.hands_ms = 0.0
        self.judge_ms = 0.0
        self.zone_a_ms = 0.0
        self.zone_b_ms = 0.0
        self._judging = False
        self._job_id = 0
        self._reference_lock = threading.Lock()
        self._taken_signatures: dict[int, tuple[np.ndarray, Signature]] = {}
        self._seen: dict[str, int] = {}
        self._frames_b: dict[str, tuple[np.ndarray, tuple[int, int]]] = {}
        self._hand_cache: dict[str, tuple[np.ndarray, list[np.ndarray], float]] = {}
        self._hand_lock = threading.Lock()
        self._hands_run_lock = threading.Lock()
        self._label_reader = ThreadPoolExecutor(max_workers=1)
        self.crop_scores: list[float | None] = []
        self._placed_problems: list[str] = []
        self._placed_sizes: dict[str, float | None] = {}
        self._measured_sizes: dict[str, float | None] = {}
        # Katalog artikala (Pantheon, objekat sa names() -> [(šifra, naziv)]); kasa ili server kamera ga postave.
        self.catalog = None
        self._catalog_index: labels.CatalogIndex | None = None

    def log(self, kind: str, text: str) -> None:
        self.event_number += 1
        moment = datetime.now()
        self.events.append((self.event_number, moment.strftime("%H:%M:%S"), kind, text))
        if not event_log_enabled():
            return
        try:
            folder = self.store.folder.parent / "logs"
            folder.mkdir(parents=True, exist_ok=True)
            with open(folder / f"events-{moment:%Y%m%d}.log", "a", encoding="utf-8") as file:
                file.write(f"{moment:%H:%M:%S.%f}"[:-3] + f" {kind}: {text}\n")
        except (OSError, AttributeError):
            pass

    @property
    def tracker(self) -> BasketTracker:
        return self.trackers[self.cameras_a[0]]

    @property
    def watcher(self) -> ZoneWatcher:
        return self.watchers[self.cameras_b[0]]

    def _is_live(self, name: str) -> bool:
        reader = self.readers.get(name)
        return reader is not None and reader.status == "uživo"

    @property
    def zone_a_ready(self) -> bool:
        return any(tracker.ready for name, tracker in self.trackers.items() if self._is_live(name))

    def zone_a_waiting_reason(self) -> str:
        parts = []
        for name, tracker in self.trackers.items():
            if not self._is_live(name):
                parts.append(f"{name}: kamera nema sliku ({self.readers[name].status})")
            elif not tracker.ready:
                parts.append(f"{name}: {tracker.learning_note}")
        return "; ".join(parts) or "-"

    @property
    def zone_a_occupied(self) -> bool:
        return any(tracker.occupied for tracker in self.trackers.values())

    @property
    def zone_a_motion(self) -> float:
        return max((tracker.motion_ratio for tracker in self.trackers.values()), default=0.0)

    @property
    def zone_b_armed(self) -> bool:
        return any(watcher.armed for watcher in self.watchers.values())

    @property
    def counter_problem(self) -> str:
        """Zašto YOLOX ne može brojati artikle (prazno = broji, ili ga je administrator isključio u postavkama)."""
        if not counter_module.enabled():
            return ""
        if counter_module.failed():
            return "Brojač artikala (YOLOX) se nije učitao."
        if not self.a_ledgers:
            return "Nijedna kamera ne broji zonu A (CAM_COUNT_CAMERAS)."
        if not self.b_ledgers:
            return "Nijedna kamera ne broji zonu B (CAM_COUNT_CAMERAS)."
        return ""

    @property
    def unscanned(self) -> int:
        return self.unscanned_taken + self.unscanned_placed

    @staticmethod
    def _clusters(takes: list) -> list[list]:
        clusters: list[list] = []
        for take in sorted(takes, key=lambda item: item[2]):
            if clusters and take[2] - clusters[-1][-1][2] <= TAKE_CLUSTER_SECONDS:
                clusters[-1].append(take)
            else:
                clusters.append([take])
        return clusters

    @staticmethod
    def _last_take(takes: list) -> list:
        """Samo zadnje uzimanje (najnovije sa svake kamere unutar TAKE_MERGE_SECONDS): kad kupac premeće korpu,
        ranija uzimanja (vraćena, a kamera to nije vidjela) bi inače ušla u poređenje i olakšala prolaz."""
        if not takes:
            return []
        latest = max(take[2] for take in takes)
        per_camera: dict[str, tuple] = {}
        for take in sorted(takes, key=lambda item: item[2]):
            if take[2] >= latest - TAKE_MERGE_SECONDS:
                per_camera[take[3]] = take
        return sorted(per_camera.values(), key=lambda item: item[2])

    @property
    def counting_a(self) -> bool:
        return self._counting and bool(self.a_ledgers)

    @property
    def counting_b(self) -> bool:
        return self._counting and bool(self.b_ledgers)

    @property
    def unscanned_taken(self) -> int:
        if self.counting_a:
            return max(ledger.missing for ledger in self.a_ledgers.values())
        return len(self._clusters([take for take in self._takes if self._item_like(take[0])]))

    @property
    def zone_a_count(self) -> int:
        if not self.counting_a:
            return 0
        return max((ledger.count or 0 for ledger in self.a_ledgers.values()), default=0)

    def count_status(self) -> dict:
        """Zašto brojač zone A (ne) broji; za /state kad je Plati zaključano."""
        result = {}
        for name, ledger in self.a_ledgers.items():
            tracker = self.trackers[name]
            result[name] = {
                "count": ledger.count, "pending": ledger.pending, "expected": ledger.expected,
                "live": self._is_live(name), "ready": tracker.ready, "moved": tracker.moved,
                "motion": round(tracker.motion_ratio, 4), "hand": bool(self.hand_shapes.get(name)),
                "occupancy": round(tracker.occupancy, 4),
            }
        return {"counting": self.counting_a, "ignored": self._zone_a_ignored, "cameras": result}

    @property
    def zone_a_left(self) -> int:
        return max(0, self.zone_a_count - self._zone_a_ignored)

    @property
    def alert(self) -> bool:
        if self.counting_a:
            return (self.unscanned_placed > 0 or self.unscanned_taken > 1
                    or any(ledger.extra_after_accept and ledger.missing for ledger in self.a_ledgers.values()))
        return (self.unscanned_taken > 1 or self.unscanned_placed > 0
                or any(take[3].endswith(EXTRA_MARK) for take in self._takes))

    @property
    def holding(self) -> bool:
        """Kamere C vide artikal u ruci dok kupac ne nosi skenirani artikal: kasa odmah zaključa Plati i plaćanje."""
        if self._held_since is None or self.state in CARRY_STATES or self.state == "waiting_place":
            return False
        return time.monotonic() - self._held_since >= HOLD_BLOCK_SECONDS

    @property
    def checking(self) -> bool:
        """Kasa ne pušta Plati dok je ovo True ('Kasa još provjerava'): kupac ne smije platiti prije nego kamere potvrde
        da iz zone A nije uzet neskeniran artikal."""
        if self._check_pending_since is not None and time.monotonic() - self._check_pending_since < CHECK_WAIT_SECONDS:
            return True
        if self.counting_a and time.monotonic() - self._zone_a_seen_at < ZONE_A_CLEAR_SECONDS:
            return True
        # Brojač vidi manje artikala u zoni A, a to još nije potvrdio (~1,5 s): kupac koji uzme artikal i odmah
        # pritisne Plati čeka dok se ne potvrdi da je uzet neskeniran artikal.
        return any(ledger.pending is not None and ledger.count is not None and ledger.pending < ledger.count
                   for ledger in self.a_ledgers.values())

    def _load_sizes(self) -> dict:
        try:
            return json.loads(self._sizes_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def _learn_size(self, product_code: str | None, camera: str, share: float) -> None:
        if not product_code:
            return
        values = self._sizes.setdefault(product_code, {}).setdefault(camera, [])
        values.append(round(share, 5))
        del values[:-15]
        try:
            self._sizes_path.write_text(json.dumps(self._sizes), encoding="utf-8")
        except OSError:
            pass

    def _learned_size(self, product_code: str | None, camera: str) -> float | None:
        values = self._sizes.get(product_code or "", {}).get(camera, [])
        return float(np.median(values)) if len(values) >= LEARNED_MIN else None

    def _placed_size(self, name: str) -> float | None:
        """Površina odloženog artikla kao dio cijele slike kamere (ostaje tačna i kad se zona ponovo nacrta)."""
        watcher = self.watchers[name]
        if not watcher.items or watcher.last_mask is None:
            return None
        zone = self.zones.get(name)
        return watcher.items[0][0] / watcher.last_mask.size * (zone[2] * zone[3] if zone is not None else 1.0)

    def _size_limit(self, product_code: str | None, camera: str) -> float | None:
        values = self._sizes.get(product_code or "", {}).get(camera, [])
        return float(np.percentile(values, SIZE_PERCENTILE)) * SIZE_FACTOR if len(values) >= SIZE_MIN_SAMPLES else None

    def _too_big(self, product_code: str | None, sizes: dict[str, float | None]) -> bool:
        """Prevelik je tek ako je veći na svim kamerama koje znaju artikal: sjena ili ruka zavara samo jednu kameru."""
        known = [(name, size, limit) for name, size, limit in
                 ((name, size, self._size_limit(product_code, name)) for name, size in sizes.items())
                 if size is not None and limit is not None]
        self.log("velicina", "izmjereno " + (", ".join(f"{name} {size:.3%}" for name, size in sizes.items() if size is not None) or "-")
                 + "   granica " + (", ".join(f"{name} {limit:.3%}" for name, _, limit in known) or "još nema dovoljno mjerenja"))
        return bool(known) and all(size > limit for _, size, limit in known)

    def _remember_sizes(self, product_code: str | None, sizes: dict[str, float | None]) -> None:
        for name, size in sizes.items():
            if size is not None:
                self._learn_size(product_code, name, size)

    def _quiet(self, name: str) -> bool:
        tracker = self.trackers[name]
        return (not tracker.moved and tracker.motion_ratio <= tracker.motion_max
                and not self.hand_shapes.get(name) and tracker._stable_gray is not None)

    def _yolo_change(self, name: str, before: np.ndarray | None, after: np.ndarray | None):
        if name not in counting_cameras() or before is None or after is None:
            return None
        counter = get_counter()
        if counter is None:
            return None
        try:
            before_boxes, after_boxes = self._detect_items(counter, name, before), self._detect_items(counter, name, after)
        except Exception as error:
            self.log(f"zona-{name}", f"YOLOX greška: {error}")
            return None
        return len(before_boxes), len(after_boxes), unmatched(before_boxes, after_boxes)

    def _detect_items(self, counter, name: str, image: np.ndarray) -> list:
        """YOLOX okviri na izrezu zone, bez predmeta koji su cijeli u odsjaju (zone.reflect)."""
        boxes = counter.detect(image, min_confidence=ZONE_A_MIN_CONFIDENCE if zone_of(name) == "A" else None)
        zone = self.zones.get(name)
        frame = self.latest(name) if getattr(zone, "reflect", ()) else None
        if frame is None:
            return boxes
        height, width = frame.shape[:2]
        x, y, _, _ = to_pixels(zone, width, height)
        return [box for box in boxes if not in_reflection(zone, width, height, (x, y), box)]

    def _arrived_in_change(self, name: str, shape: tuple, arrived: list) -> list:
        """Novi artikal mora imati promjenu na slici u odnosu na stanje prije odlaganja; artikal koji je već bio u zoni B (a YOLOX ga je prije promašio) se ne računa."""
        mask = self.watchers[name].last_mask
        if mask is None or not arrived:
            return arrived
        height, width = shape[:2]
        changed = cv2.resize(mask, (width, height), interpolation=cv2.INTER_NEAREST) > 0
        kept = []
        for box in arrived:
            left, top = max(0, int(box[0])), max(0, int(box[1]))
            right, bottom = min(width, int(box[2])), min(height, int(box[3]))
            region = changed[top:bottom, left:right]
            if region.size and float(region.mean()) >= ARRIVED_MIN_CHANGE:
                kept.append(box)
        return kept

    def _count_loop(self) -> None:
        while self._running:
            started = time.monotonic()
            try:
                self.count_once()
                self._update_guess()
            except Exception as error:
                print(f"Brojanje artikala: {error}")
            time.sleep(max(0.05, COUNT_SECONDS - (time.monotonic() - started)))

    def _hold_loop(self) -> None:
        while self._running:
            started = time.monotonic()
            try:
                self.hold_once()
            except Exception as error:
                print(f"Artikal u ruci: {error}")
            time.sleep(max(0.05, HOLD_PASS_SECONDS - (time.monotonic() - started)))

    def hold_once(self) -> None:
        """Kamere C: artikal u ruci koji nije skeniran (i poslije prihvatanja drugog artikla) ili nije odložen u B (waiting_place)."""
        held = False
        for name in self.cameras_c:
            zone = self.zones.get(name)
            frame = self.latest(name)
            if frame is None or zone is None:
                continue
            result = self.holder.check(name, frame, zone)
            self.hold_results[name] = result
            held = held or result.held
        now, state = time.monotonic(), self.state
        phase = "place" if state == "waiting_place" else "carry" if state in CARRY_STATES else "free"
        # Brojač kreće ispočetka kad kupac pređe u nošenje skeniranog artikla ili iz njega (i kad se tada artikal
        # ne vidi); obične promjene poruka kase (ready/taken/accepted) ga ne resetuju.
        if phase != self._held_state:
            self._held_since, self._held_state = (now if held else None), phase
        if held:
            self._held_seen = now
            if self._held_since is None:
                self._held_since = now
        elif now - self._held_seen > HOLD_GRACE_SECONDS:
            self._held_since = None
        message = ""
        if self._held_since is not None:
            held_for = now - self._held_since
            if state == "waiting_place":
                if held_for >= HOLD_PLACE_SECONDS:
                    message = HELD_UNPLACED_MESSAGE
            elif state == "taken":
                if held_for >= HOLD_TAKEN_SECONDS:
                    message = HELD_TAKEN_MESSAGE
            elif state not in CARRY_STATES and held_for >= HOLD_SCAN_SECONDS:
                message = HELD_UNSCANNED_MESSAGE
        if message != self.held_message:
            self.log("ruka", message or "artikal više nije u ruci")
            if message == HELD_UNSCANNED_MESSAGE:
                self.record_clip("artikal u ruci nije skeniran")
            self.held_message = message

    def count_once(self) -> None:
        counter = get_counter()
        if counter is None:
            self._counting = False
            return
        self._counting = True
        jobs = []
        with self._lock:
            if self.busy:
                return
            now = time.monotonic()
            for name in self.a_ledgers:
                if self._is_live(name) and self.trackers[name].ready and self._quiet(name):
                    frame = self.latest(name)
                    if frame is not None:
                        jobs.append(("A", name, crop(frame, self.zones.get(name))[0].copy()))
            holding = now - self._held_seen < HOLD_GRACE_SECONDS
            for name in self.b_ledgers:
                idle = self.idle_b[name]
                # Artikal u ruci (kamere C) iznad zone B nije odložen: brojanje zone B čeka da ga kupac spusti.
                if (self._is_live(name) and now - self._b_active_at >= ZONE_B_QUIET_SECONDS and not holding
                        and idle.motion_ratio <= idle.motion_max and not self.hand_shapes.get(name)):
                    frame = self.latest(name)
                    if frame is not None:
                        jobs.append(("B", name, crop(frame, self.zones.get(name))[0].copy()))
            epoch = self._job_id
        results = [(zone, name, len(self._detect_items(counter, name, image))) for zone, name, image in jobs]
        with self._lock:
            if self.busy or epoch != self._job_id:
                return
            changed = False
            for zone, name, count in results:
                if zone == "A" and count > self._zone_a_ignored:
                    self._zone_a_seen_at = time.monotonic()
                ledger = self.a_ledgers[name] if zone == "A" else self.b_ledgers[name]
                if ledger.observe(count):
                    changed = True
                    if zone == "A":
                        self.log(f"zona-{name}", f"YOLOX zona A: očekujem {ledger.expected}, vidim {count}, nedostaje {ledger.missing}")
                    else:
                        self.log(f"zona-{name}", f"YOLOX zona B: poznato {ledger.known}, vidim {count}, neskenirano {ledger.extra}")
            # Zanemareni artikli (osoblje) se smanjuju tek kad brojač ponovo zna broj; poslije reseta je count None,
            # a to nije "zona A je prazna".
            if any(ledger.count is not None for ledger in self.a_ledgers.values()):
                self._zone_a_ignored = min(self._zone_a_ignored, self.zone_a_count)
            if changed:
                self._after_count_change()

    def _after_count_change(self) -> None:
        if self.busy:
            return
        if self.alert:
            self._set("taken", self._unscanned_message())
        elif self.state == "taken" and self.message in (UNSCANNED_MESSAGE, PLACED_UNSCANNED_MESSAGE):
            if self.unscanned:
                self._set("taken", "Artikal uzet iz zone A. Skenirajte ga.")
            else:
                self._set("ready", "Uzmite artikal i skenirajte ga.")

    def _note_accepted(self) -> None:
        for ledger in self.a_ledgers.values():
            ledger.accepted()
        for name, ledger in self.b_ledgers.items():
            ledger.accepted(self._b_after_counts.get(name))
        self._scanned_since_baseline += 1
        self._last_accepted_code = self.product_code
        self._check_pending_since = time.monotonic()

    def _check_zone_a(self, now: float) -> None:
        if self.counting_a:
            self._check_pending_since = None
            self._a_baseline = {}
            return
        if self._check_pending_since is None or self.busy:
            return
        cameras = [name for name, tracker in self.trackers.items()
                   if self._is_live(name) and tracker.ready and name in self._a_baseline]
        cameras = [name for name in cameras if name not in SIDE_CAMERAS] or cameras
        if not cameras:
            self._check_pending_since = None
            self._scanned_since_baseline = 0
            return
        if not cameras or not all(self._quiet(name) for name in cameras):
            return
        scanned, waiting = self._scanned_since_baseline, self.unscanned_taken
        best_camera, best_count, best_parts = None, 0, []
        for name in cameras:
            tracker = self.trackers[name]
            before_gray, _ = self._a_baseline[name]
            parts = removed_items(before_gray, tracker._stable_gray, tracker._background)
            count = len(parts)
            learned = self._learned_size(self._last_accepted_code, name) if scanned == 1 else None
            total = sum(area for area, _ in parts) / tracker._stable_gray.shape[0] / tracker._stable_gray.shape[1]
            if learned and total >= LEARNED_FACTOR * learned:
                count = max(count, int(round(total / learned)))
            self.log(f"zona-{name}", f"provjera zone A: nestalo {count} artikala (površina {total:.1%}), skenirano {scanned}")
            yolo = self._yolo_change(name, self._a_baseline[name][1], tracker._stable_image)
            if yolo is not None:
                before_count, after_count, gone = yolo
                self.log(f"zona-{name}", f"YOLOX zona A: prije {before_count}, sada {after_count}, nestalo {len(gone)}")
                if len(gone) > count:
                    count = len(gone)
                    scale = tracker._stable_gray.shape[1] / tracker._stable_image.shape[1]
                    parts = [(int((x2 - x1) * (y2 - y1) * scale * scale),
                              (int(x1 * scale), int(y1 * scale), int((x2 - x1) * scale), int((y2 - y1) * scale)))
                             for x1, y1, x2, y2 in gone]
            if count == 1 and scanned == 1 and parts:
                self._learn_size(self._last_accepted_code, name, parts[0][0] / (tracker._stable_gray.shape[0] * tracker._stable_gray.shape[1]))
            if count > best_count:
                best_camera, best_count, best_parts = name, count, parts
        extra = best_count - scanned - waiting
        if extra > 0 and best_camera is not None:
            _, before_image = self._a_baseline[best_camera]
            gray = self.trackers[best_camera]._stable_gray
            scale = before_image.shape[1] / gray.shape[1]
            boxes = [box for _, box in sorted(best_parts, key=lambda part: part[0])][:extra] or [None] * extra
            for position, box in enumerate(boxes):
                crop_image = before_image
                if box is not None:
                    x, y, w, h = box
                    crop_image = before_image[max(0, round((y - 6) * scale)):round((y + h + 6) * scale),
                                              max(0, round((x - 6) * scale)):round((x + w + 6) * scale)].copy()
                at = now - (position + 1) * (TAKE_CLUSTER_SECONDS + 1) - 1000
                self._takes.append((crop_image, None, at, best_camera + EXTRA_MARK))
            self.log(f"zona-{best_camera}", f"iz zone A je uzeto {extra} artikala više nego što je skenirano")
            self._set("taken", UNSCANNED_MESSAGE)
        self._check_pending_since = None
        self._scanned_since_baseline = 0
        self._a_baseline = {}

    def _expire_takes(self, now: float) -> None:
        self._takes = [take for take in self._takes if now - take[2] <= TAKEN_MAX_AGE or self._item_like(take[0])]

    def _zone_a_active(self) -> bool:
        for name, tracker in self.trackers.items():
            if not self._is_live(name):
                continue
            if tracker.moved or tracker.motion_ratio > tracker.motion_max or self.hand_shapes.get(name):
                return True
        return False

    def _item_like(self, image) -> bool:
        key = id(image)
        cached = self._item_like_cache.get(key)
        if cached is None or cached[0] is not image:
            cached = (image, looks_like_item(image))
            self._item_like_cache[key] = cached
            if len(self._item_like_cache) > 200:
                self._item_like_cache.clear()
        return cached[1]

    @property
    def unscanned_placed(self) -> int:
        if self.counting_b:
            return max(ledger.extra for ledger in self.b_ledgers.values())
        return max(self._placed_unscanned.values(), default=0)

    def _unscanned_message(self) -> str:
        return PLACED_UNSCANNED_MESSAGE if self.unscanned_placed else UNSCANNED_MESSAGE

    def forgive_unscanned(self) -> None:
        with self._lock:
            if not self.unscanned and not self.zone_a_left:
                return
            self.record_clip("osoblje ponistilo neskenirano")
            self.count_event("forgive")
            self.log("osoblje", f"osoblje je poništilo {self.unscanned} neskeniranih artikala"
                                f"{f', zanemarujem {self.zone_a_count} artikala u zoni A' if self.zone_a_left else ''}")
            self._zone_a_ignored = self.zone_a_count
            self._zone_a_seen_at = -1000.0
            self.unscanned_guess, self._guessed_take = "", None
            self._takes = []
            self._placed_unscanned = {}
            self._check_pending_since = None
            self._scanned_since_baseline = 0
            self._a_baseline = {}
            for ledger in list(self.a_ledgers.values()) + list(self.b_ledgers.values()):
                ledger.reset()
            if not self.busy:
                self._set("ready", "Uzmite artikal i skenirajte ga.")

    def new_sale(self) -> None:
        """Novi kupac. Brojanje zona se ne briše: artikal uzet iz zone A ili odložen u zonu B prije dodira 'Započni'
        (kupac prvo stavi dio korpe u torbu, pa tek onda dodirne ekran) ostaje neskeniran. Prošla kupovina se ionako
        završava praznom zonom A (inače se ne može platiti) ili poništavanjem (forgive_unscanned)."""
        with self._lock:
            self._label_seen.clear()
            if self.busy:
                return
            self.log("kupovina", "nova kupovina" + (f", neskenirano od prije početka: {self.unscanned}" if self.unscanned else ""))
            # Artikli koje je osoblje zanemarilo u prošloj kupovini novi kupac mora skenirati ili izvaditi iz zone A.
            self._zone_a_ignored = 0
            if self.counting_a:
                # Neskenirano vodi brojač (YOLOX); stare slike uzimanja bi se inače poredile sa sljedećim skeniranim artiklom.
                now = time.monotonic()
                self._takes = [take for take in self._takes if now - take[2] <= TAKEN_MAX_AGE]
            # Kupac često drži artikal već dok dodiruje 'Započni': vrijeme za skeniranje počinje tek sada,
            # ne od trenutka kad je kamera C (dok kasa miruje) prvi put vidjela artikal u ruci.
            self._held_since, self._held_seen, self._held_state = None, -1000.0, ""
            self.held_message = ""
            if self.unscanned:
                self._set("taken", self._unscanned_message())
            else:
                self._set("ready", "Uzmite artikal i skenirajte ga.")

    def _leftover_takes(self, takes: list, index: int) -> list:
        if not takes:
            return []
        best = takes[min(max(index, 0), len(takes) - 1)]
        rest = []
        for cluster in self._clusters(takes):
            if not any(take is best for take in cluster):
                rest.extend(cluster)
        return rest

    def identify(self, image: np.ndarray) -> tuple[str, float] | None:
        """Koji je ovo artikal: najsličnija spremljena slika iz zone B (naziv artikla, sličnost) ili None ako nije dovoljno slično."""
        query = signature(image, rotations=True)
        best: dict[str, float] = {}
        with self._reference_lock:
            paths = self.store.other_reference_paths(None, limit=IDENTIFY_REFERENCES, since=self.references_since)
        for _, name, path in paths:
            with self._reference_lock:
                if path in self._missing_references:
                    continue
                if path not in self._reference_cache:
                    reference = self.store.load_image(path)
                    if reference is None:
                        self._missing_references.add(path)
                        continue
                    self._reference_cache[path] = signature(reference, rotations=False)
                cached = self._reference_cache[path]
            best[name] = max(best.get(name, 0.0), compare(query, cached))
        if not best:
            return None
        name, score = max(best.items(), key=lambda item: item[1])
        return (name, score) if score >= match_threshold() else None

    def _update_guess(self) -> None:
        """Kad postoji neskeniran artikal, u pozadini pokušaj prepoznati koji je (za poruku 'Niste sve platili')."""
        if not self.unscanned:
            self.unscanned_guess, self._guessed_take = "", None
            return
        takes = [take for take in self._takes if take[0] is not None]
        if not takes or self._guessing or takes[-1] is self._guessed_take:
            return
        take = takes[-1]
        self._guessed_take, self._guessing = take, True

        def work() -> None:
            try:
                found = self.identify(take[0])
            except Exception as error:
                found = None
                self.log("zona-A", f"prepoznavanje neskeniranog artikla nije uspjelo: {error}")
            finally:
                self._guessing = False
            if found is not None and self._guessed_take is take:
                self.unscanned_guess = found[0]
                self.log("zona-A", f"neskeniran artikal liči na: {found[0]} ({found[1]:.2f})")

        threading.Thread(target=work, daemon=True).start()

    def _return_unscanned(self, takes: list) -> None:
        takes = [take for take in takes if self._item_like(take[0])]
        self._takes = (takes + self._takes)[-MAX_TAKES:]
        if self.unscanned:
            self.log("zona-A", f"neskeniranih artikala: {self.unscanned}")
            self._set("taken", self._unscanned_message())

    @property
    def busy(self) -> bool:
        return self.zone_b_armed or self._pending_until is not None or self._judging

    def latest(self, name: str) -> np.ndarray | None:
        reader = self.readers.get(name)
        return reader.latest() if reader else None

    def start(self) -> None:
        for reader in self.readers.values():
            reader.start()
        self._running = True
        threading.Thread(target=self._loop, daemon=True).start()
        threading.Thread(target=self._label_loop, daemon=True).start()
        # OCR model se inače učita tek kod prvog odloženog artikla (+1-2 s na kasi).
        self._label_reader.submit(labels.read_words, np.full((labels.MIN_SIDE * 2, labels.MIN_SIDE * 2, 3), 127, np.uint8))
        if self.hands is not None:
            threading.Thread(target=self._hand_loop, daemon=True).start()
        if self.a_ledgers or self.b_ledgers:
            threading.Thread(target=self._count_loop, daemon=True).start()
        if self.holder is not None:
            threading.Thread(target=self._hold_loop, daemon=True).start()
        threading.Thread(target=self._watch_cameras_loop, daemon=True).start()

    def _watch_cameras_loop(self) -> None:
        last_tamper = 0.0
        while self._running:
            try:
                frames = {name: self.latest(name) for name in self.readers}
                if self.clips is not None:
                    self.clips.add(frames)
                now = time.monotonic()
                if now - last_tamper >= TAMPER_SECONDS:
                    last_tamper = now
                    self.watch_tamper(frames, now)
            except Exception as error:
                print(f"Provjera kamera: {error}")
            time.sleep(0.25)

    def watch_tamper(self, frames: dict, now: float | None = None) -> None:
        """Prekrivena, mutna ili pomjerena kamera (samo kamere koje šalju sliku; bez slike javlja camera_check)."""
        now = time.monotonic() if now is None else now
        problems = {}
        for name, frame in frames.items():
            if self._is_live(name):
                problem = self.tamper.check(name, frame, now)
                if problem:
                    problems[name] = problem
        for name, problem in problems.items():
            if self.tamper_problems.get(name) != problem:
                self.log(f"kamera-{name}", f"PROBLEM: {problem}")
                if now - self._tamper_clip_at.get(name, -TAMPER_CLIP_SECONDS) >= TAMPER_CLIP_SECONDS:
                    self._tamper_clip_at[name] = now
                    self.record_clip(f"kamera {name} {problem}")
        for name in set(self.tamper_problems) - set(problems):
            self.log(f"kamera-{name}", "kamera je ponovo ispravna")
        self.tamper_problems = problems

    def clip_list(self) -> list[dict]:
        return self.clips.clips() if self.clips is not None else []

    def clip_file(self, name: str) -> bytes | None:
        path = self.clips.clip_path(name) if self.clips is not None else None
        return path.read_bytes() if path is not None else None

    def record_clip(self, reason: str) -> None:
        if not reason.startswith("osoblje"):
            self.count_event("alarm")
        clips = getattr(self, "clips", None)
        if clips is not None:
            clips.record(reason)

    def stop(self) -> None:
        self._running = False
        for reader in self.readers.values():
            reader.stop()

    def _loop(self) -> None:
        while self._running:
            started = time.monotonic()
            try:
                self.step()
                self.step_ms = self.step_ms * 0.9 + (time.monotonic() - started) * 100
            except Exception as error:
                print(f"Kamere: {error}")
            time.sleep(max(0.0, LOOP_SECONDS - (time.monotonic() - started)))

    def _hand_loop(self) -> None:
        while self._running:
            started = time.monotonic()
            names = list(self.cameras_a) + (list(self.cameras_b) if self.zone_b_armed else [])
            for name in names:
                frame = self.latest(name)
                if frame is None:
                    continue
                roi, offset = crop(frame, self.zones.get(name))
                try:
                    with self._hands_run_lock:
                        mask, hulls = self.hands.mask(roi)
                except Exception as error:
                    print(f"Ruke: {error}")
                    continue
                shifted = [hull + np.array(offset, dtype=np.int32) for hull in hulls]
                with self._hand_lock:
                    self._hand_cache[name] = (mask, shifted, time.monotonic())
            elapsed = time.monotonic() - started
            self.hands_ms = self.hands_ms * 0.8 + elapsed * 200
            time.sleep(max(0.02, HAND_PASS_SECONDS - elapsed))

    def enable_debug(self, folder: Path) -> None:
        self.debug_folder = folder
        folder.mkdir(parents=True, exist_ok=True)
        print(f"Dijagnostika: slike se spremaju u {folder}")

    def _dump(self, event: str, extra: dict | None = None) -> None:
        if self.debug_folder is None:
            return
        self._dump_number += 1
        prefix = self.debug_folder / f"{self._dump_number:03d}-{event}"
        images: dict[str, np.ndarray | None] = {}
        for name in self.readers:
            frame = self.latest(name)
            images[f"{name}-full"] = frame
            if frame is not None:
                images[f"{name}-zone"], _ = crop(frame, self.zones.get(name))
        for name, tracker in self.trackers.items():
            images[f"{name}-mask"] = tracker.last_mask
        for name, watcher in self.watchers.items():
            images[f"{name}-mask"] = watcher.last_mask
        extra = extra or {}
        for key, value in extra.items():
            if isinstance(value, np.ndarray):
                images[key] = value
            elif isinstance(value, list):
                for index, image in enumerate(value):
                    if isinstance(image, np.ndarray):
                        images[f"{key}-{index + 1}"] = image
        images = {name: image.copy() for name, image in images.items() if image is not None and getattr(image, "size", 0)}
        info = {
            "time": datetime.now().isoformat(timespec="seconds"),
            "event": event, "state": self.state, "message": self.message,
            "barcode": self.barcode, "product": self.product_name,
            "zone_a": self.basket_status, "last_event_a": self.last_event_a,
            "a": {name: {"occupancy": round(t.occupancy, 4), "motion": round(t.motion_ratio, 4), "note": t.last_note}
                  for name, t in self.trackers.items()},
            "b": {name: {"change": round(w.change_ratio, 4), "motion": round(w.motion_ratio, 4), "armed": w.armed}
                  for name, w in self.watchers.items()},
            "scores": self.scores, "zones": self.zones, "hands": self.hands is not None,
        }
        info.update({key: value for key, value in extra.items() if not isinstance(value, (np.ndarray, list))})
        self._dump_writer.submit(self._write_dump, self.debug_folder, prefix, images, json.dumps(info, ensure_ascii=False))

    @staticmethod
    def _write_dump(folder: Path, prefix: Path, images: dict[str, np.ndarray], line: str) -> None:
        """Snimanje slika ide u pozadini, da skeniranje na kasi ne čeka disk (u zaključanom dijelu guarda)."""
        try:
            for name, image in images.items():
                cv2.imwrite(f"{prefix}-{name}.jpg", image)
            with open(folder / "log.jsonl", "a", encoding="utf-8") as log:
                log.write(line + "\n")
        except Exception as error:
            print(f"Debug zapis: {error}")

    def _set(self, state: str, message: str) -> None:
        if state != self.state or message != self.message:
            self.log(state, message)
            if state in CLIP_STATES or message in CLIP_MESSAGES:
                self.record_clip(message or state)
        self.state = state
        self.message = message

    def _finish(self, kind: str, verdict: str, message: str) -> None:
        self._outcome_number += 1
        # Deklaracije se zaborave tek kad je prihvaćena kutija sa deklaracijama; poslije odbijanja kupac istu kutiju
        # (često već u ruci) skenira ponovo, a dok se skeniraju drugi artikli kutija u korpi ostaje ista.
        if kind == "accepted" and self._weighed:
            self._label_seen.clear()
        self.outcome = Outcome(self._outcome_number, kind, verdict, self.barcode, self.product_code, message)
        self.count_event(f"{kind}:{verdict}")
        if verdict not in SYSTEM_REJECTIONS:
            self._count_product(f"{kind}:{verdict}")
        self._set(kind, message)
        self._dump(f"{kind}-{verdict}")

    @property
    def labels_missing(self) -> int:
        return max(0, self.labels_required - len(self._label_barcodes)) if self._weighed else 0

    @property
    def _mixed_box(self) -> bool:
        """Kutija sa više deklaracija nije jedan artikal: ne poredi se sa slikama artikala i ne uči se."""
        return self._weighed and max(self.labels_required, len(self._label_barcodes)) > 1

    @property
    def labels_scanned(self) -> int:
        return len(self._label_barcodes)

    def _start_labels(self, barcode: str, weighed: bool) -> None:
        self._weighed = weighed
        self._label_barcodes = [barcode] if weighed else []
        self.labels_required = 0
        if weighed:
            self._need_labels(self._labels_taken_from_a(time.monotonic()), "zona A")

    def _need_labels(self, counted: int, source: str) -> None:
        if counted > self.labels_required:
            self.log("deklaracije", f"{source}: vidim {counted}, skenirano {len(self._label_barcodes)}")
            self.labels_required = counted
        if self._mixed_box:
            self.product_code, self.product_name = None, "kutija sa više deklaracija"
        if self.labels_missing and self.state in ("waiting_take", "waiting_place"):
            # Broj stigne i poslije skeniranja: kasa tek tada otvori ekran za ostale deklaracije.
            self._show_labels()

    def _label_loop(self) -> None:
        # Sve kamere zone A (A, A2, A3): kutiju u korpi svaka vidi iz drugog ugla, pa deklaraciju koju jedna ne vidi
        # (pokrivena, odsjaj) vidi druga. Broj se ne sabira, uzima se najveći ponovljeni (_labels_taken_from_a).
        cameras = list(self.cameras_a)
        while self._running:
            for name in cameras:
                frame = self.latest(name)
                if frame is not None:
                    roi, _ = crop(frame, self.zones.get(name))
                    self._note_labels(name, find_declarations(roi), time.monotonic())
            if self._weighed and (self.zone_b_armed or self._judging):
                # Kutija sa vage u zoni B: deklaracije se broje na više slika svih kamera zone B. Iz zone A ih kamere
                # često ne vide sve (kutija na rubu zone A), a jedna slika pri odlaganju zna promašiti.
                frames = {name: (frame, None) for name in self.cameras_b if (frame := self.latest(name)) is not None}
                counted = self._labels_new_in_b(frames)
                with self._lock:
                    self._label_b_seen = (self._label_b_seen + [counted])[-LABEL_B_READS:]
            time.sleep(LABEL_LOOK_SECONDS)

    def _note_labels(self, camera: str, found: list, now: float) -> None:
        with self._lock:
            self._label_now[camera] = found
            if found:
                self._label_seen.append((now, camera, found))
            while self._label_seen and now - self._label_seen[0][0] > LABEL_MEMORY_SECONDS:
                self._label_seen.popleft()

    def _labels_taken_from_a(self, now: float) -> int:
        """Koliko deklaracija ima kutija: prvo kutija koja je upravo otišla iz zone A, inače najveća koja je još u zoni.

        Uzima se najveći broj koji se ponovio (steady): jedna slika sa odsjajem može pokazati deklaraciju više."""
        gone, present = [], []
        for moment, camera, found in self._label_seen:
            if now - moment > LABEL_MEMORY_SECONDS:
                continue
            groups = group_declarations(found)
            present.append(max(len(group) for group in groups))
            left = [len(group) for group in groups
                    if not any(near(label, self._label_now.get(camera, [])) for label in group)]
            if left:
                gone.append(max(left))
        return steady(gone) or steady(present)

    def _labels_new_in_b(self, frames: dict) -> int:
        counted = 0
        for name, (frame, _) in frames.items():
            roi, _ = crop(frame, self.zones.get(name))
            before = find_declarations(self._b_before.get(name))
            new = [label for label in find_declarations(roi) if not near(label, before)]
            counted = max([counted] + [len(group) for group in group_declarations(new)])
        return counted

    def _labels_message(self) -> str:
        return (f"Na kutiji je više deklaracija. Skenirano {len(self._label_barcodes)} od {self.labels_required}. "
                "Skenirajte i ostale.")

    def _show_labels(self) -> None:
        if self.labels_missing:
            self._set("waiting_labels", self._labels_message())
        elif self.state == "waiting_labels":
            if self._pending_until is not None:
                self._set("waiting_take", "Čekam da kamera vidi koji je artikal uzet iz zone A...")
            else:
                self._set("waiting_place", "Odložite kutiju u zonu B.")

    def _scan_label(self, barcode: str) -> bool:
        if barcode in self._label_barcodes:
            self.log("deklaracije", f"{barcode} je već skenirana")
            if self.labels_missing:
                self._set("waiting_labels", "Ova deklaracija je već skenirana. Skenirajte drugu.")
            else:
                # Skener zna očitati dvaput: kutija je već gotova, stanje se ne mijenja.
                self.message = "Ova deklaracija je već skenirana. Odložite kutiju."
            return False
        self._label_barcodes.append(barcode)
        self.labels_required = max(self.labels_required, len(self._label_barcodes))
        self.barcode = barcode
        self.log("deklaracije", f"skenirana {barcode}, ukupno {len(self._label_barcodes)} od {self.labels_required}")
        self._need_labels(0, "skener")
        self._armed_at = time.monotonic()
        if self._pending_until is not None:
            self._pending_until = self._armed_at + TAKEN_WAIT
        self._show_labels()
        return True

    def scan(self, barcode: str, product_code: str | None, product_name: str | None, weighed: bool = False) -> bool:
        with self._lock:
            if weighed and self._weighed and (self.zone_b_armed or self._pending_until is not None):
                return self._scan_label(barcode)
            self.log("scan", f"Skenirano {barcode} ({product_name or 'nepoznat artikal'}), šifra {product_code or '-'}")
            if self.busy:
                self.message = "Prvo odložite prethodni artikal u zonu B."
                return False
            self.barcode, self.product_code, self.product_name = barcode, product_code, product_name
            self._start_labels(barcode, weighed)
            now = time.monotonic()
            was_active = self._zone_a_active()
            self._force_takes(now)
            self._expire_takes(now)
            recent_take = bool(self._takes)
            if not self.zone_a_ready:
                self.log("zona-A", f"nije spremna: {self.zone_a_waiting_reason()}")
                self._finish("rejected", "not_ready", "Kamera još uči praznu zonu A. Sačekajte trenutak.")
                return False
            if not self.zone_a_occupied and not recent_take:
                self._finish("rejected", "zone_a_empty", "Stavite korpu ili artikle u zonu A.")
                return False
            if not recent_take and not was_active and not self._zone_a_active():
                self.log("zona-A", "skenirano bez uzimanja iz zone A (ništa se ne dešava u zoni A)")
                self._finish("rejected", "not_taken", NOT_TAKEN_MESSAGE)
                return False
            if not any(self.latest(name) is not None for name in self.cameras_b):
                self._finish("rejected", "camera_b", "Kamera zone B nema sliku. Pozovite osoblje.")
                return False
            if self.unscanned_taken > 1:
                # Iz zone A se uzima jedan po jedan: dok kupac drži više neskeniranih, ne zna se koji je skenirao.
                self.log("zona-A", f"sken odbijen: iz zone A je uzeto {self.unscanned_taken} artikala odjednom")
                self._finish("rejected", "multiple_taken", UNSCANNED_MESSAGE)
                self._set("taken", UNSCANNED_MESSAGE)
                return False
            self.scores = "-"
            self._warm_references(product_code)
            self._b_scan_before = self._zone_b_rois()
            if recent_take:
                takes, self._takes = self._last_take(self._takes), self._takes
                if len(takes) < len(self._takes):
                    self.log("zona-A", f"uz skenirani artikal poredim samo zadnje uzimanje ({len(takes)} slika), "
                                       f"{len(self._takes) - len(takes)} ranijih se ne računa")
                self._takes = []
                self._wait_for_zone_b(takes)
                return True
            self._pending_until = now + TAKEN_WAIT
            self._set("waiting_take", "Čekam da kamera vidi koji je artikal uzet iz zone A...")
            self._show_labels()
            self._dump("scan-waiting-take")
            return True

    def cancel(self) -> None:
        with self._lock:
            # Deklaracije se ne zaborave: kupac poslije prekida istu kutiju iz ruke skenira ponovo.
            for watcher in self.watchers.values():
                watcher.disarm()
            self._pending_until = None
            self._job_id += 1
            self._judging = False
            self._set("ready", "Prekinuto.")
            self._return_unscanned(self._scan_takes)
            self._scan_takes = []

    def approve(self, learn: bool = False) -> None:
        with self._lock:
            if not self.busy and self.state != "mismatch":
                return
            self._archive_approved("verified" if learn else "staff")
            if learn and self.state == "mismatch":
                self._learn_verified()
            for watcher in self.watchers.values():
                watcher.disarm()
            self._pending_until = None
            self._job_id += 1
            self._judging = False
            self.record_clip("osoblje naucilo artikal" if learn else "osoblje odobrilo artikal")
            self._finish("accepted", "verified" if learn else "staff",
                         "Osoblje je potvrdilo artikal, slike su zapamćene." if learn else "Osoblje je odobrilo artikal.")
            self._note_accepted()
            self._return_unscanned(self._leftover_takes(self._scan_takes, self.last_taken_index))
            self._scan_takes = []

    def _archive(self, sample_ids: list[int | None], verdict: str) -> None:
        """Dobre slike prihvaćenog artikla idu u arhivu izgleda artikla (prije nego ih prune obriše)."""
        if self.archive is None:
            return
        try:
            for row in self.store.rows(sample_ids):
                if row["crop_path"]:
                    self.archive.add(self.store.folder / row["crop_path"], row["product_code"], row["barcode"],
                                     row["product_name"], row["camera"], row["event"], verdict, row["quality"],
                                     row["created_at"])
        except Exception as error:
            print(f"Arhiva izgleda artikla: {error!r}")

    def _archive_approved(self, verdict: str) -> None:
        if self.archive is None or MULTIPLE_PROBLEM in self.last_problems:
            return
        problems = self._placed_problems + [""] * len(self._placed_sample_ids)
        ids = [sample_id for sample_id, problem in zip(self._placed_sample_ids, problems) if not problem]
        if not self._waive_taken and self.last_taken_index < len(self._taken_items):
            if not self._reference_problem(self._taken_items[self.last_taken_index]):
                ids.append(self._taken_sample_ids.get(self.last_taken_index))
        self._archive(ids, verdict)

    def _learn_verified(self) -> None:
        ids = [] if MULTIPLE_PROBLEM in self.last_problems else [
            sample_id for sample_id, problem in zip(self._placed_sample_ids, self._placed_problems + [""] * len(self._placed_sample_ids))
            if not problem.startswith(("ruka", "osoba"))]
        if not self._waive_taken:
            taken = self._taken_items[self.last_taken_index] if self.last_taken_index < len(self._taken_items) else None
            if not self._reference_problem(taken):
                ids.append(self._taken_sample_ids.get(self.last_taken_index))
        self.store.mark_verified(ids)
        self._remember_sizes(self.product_code, self._measured_sizes)
        self.store.prune(self.product_code, references_per_camera())
        self.log("poredjenje", f"osoblje potvrdilo artikal {self.product_name or self.barcode}: {len([i for i in ids if i is not None])} slika zapamćeno kao tačno")

    def _wait_for_zone_b(self, takes: list) -> None:
        self._pending_until = None
        self._scan_takes = list(takes)
        self.last_taken_index = 0
        items = [take[0] for take in takes]
        self._taken_items = list(items)
        self._taken_befores = [take[1] for take in takes]
        self._taken_at = takes[-1][2] if takes else time.monotonic()
        self._waive_taken = not takes
        self._taken_signatures = {}
        self._warm_taken(self._taken_items)
        self._taken_sample_ids = {}
        self._placed_sample_ids = []
        for index, item in enumerate(items):
            self._taken_sample_ids[index] = self.store.save(
                "taken", self.barcode, self.product_code, self.product_name, f"A{index + 1}", crop_image=item)
        before, self._b_scan_before = self._b_scan_before or self._zone_b_rois(), {}
        self._b_before = {}
        self._label_b_seen = []
        for name, watcher in self.watchers.items():
            roi = before.get(name)
            if roi is None:
                continue
            watcher.arm(roi)
            self._b_before[name] = roi
        self._armed_at = time.monotonic()
        self._set("waiting_place", f"Odložite artikal u zonu B: {self.product_name or self.barcode}")
        self._show_labels()
        self._dump("scan-armed-b", {"taken-item": items})

    def _zone_b_rois(self) -> dict[str, np.ndarray]:
        rois = {}
        for name in self.watchers:
            frame = self.latest(name)
            if frame is not None:
                rois[name] = crop(frame, self.zones.get(name))[0].copy()
        return rois

    def _warm_references(self, product_code: str | None) -> None:
        threading.Thread(target=self._reference_signatures, args=(product_code,), daemon=True).start()

    def _warm_taken(self, items: list[np.ndarray]) -> None:
        def work() -> None:
            for item in items:
                self._taken_signature(item)

        threading.Thread(target=work, daemon=True).start()

    def _taken_signature(self, item: np.ndarray) -> Signature:
        with self._reference_lock:
            cached = self._taken_signatures.get(id(item))
            if cached is not None and cached[0] is item:
                return cached[1]
            result = signature(item, rotations=False)
            self._taken_signatures[id(item)] = (item, result)
            return result

    def _judge(
        self, items: list[np.ndarray], change_ratio: float, taken_items: list[np.ndarray],
        taken_befores: list, product_code: str | None, placed_count: int = 1, cameras: list[str] | None = None,
    ) -> tuple[str, list[str], float | None, float | None]:
        primary = [index for index, camera in enumerate(cameras or []) if camera in PRIMARY_CAMERAS]
        threshold = match_threshold()
        product_threshold = max(threshold, PRODUCT_MIN_SCORE)
        taken = [(index, self._taken_signature(item)) for index, item in enumerate(taken_items)
                 if item is not None and item.size]
        references = self._reference_signatures(product_code)
        taken_references = self._taken_reference_signatures(product_code)
        same_view = max(((compare(other, reference), index) for index, other in taken for reference in taken_references),
                        default=None)

        def score(rotations: bool):
            queries = [signature(item, rotations=rotations) for item in items]
            best_taken = max(((compare(query, other), index) for query in queries for index, other in taken), default=None)
            main = [queries[index] for index in primary] or queries
            best = max(((compare(query, reference), reference) for query in main for reference in references),
                       key=lambda pair: pair[0], default=None)
            if len(main) < len(queries) and (best is None or best[0] < product_threshold):
                # Glavna (bočna) kamera ne vidi dobro (npr. artikal je zaklonjen drugim): pomoćna kamera potvrđuje.
                best = max(((compare(query, reference), reference) for query in queries for reference in references),
                           key=lambda pair: pair[0], default=None)
            return queries, best_taken, best

        queries, best_taken, best = score(False)
        score_taken = best_taken[0] if best_taken else None
        score_product = best[0] if best else None
        failing = score_taken is None or score_taken < threshold or (score_product is not None and score_product < product_threshold)
        rotated = False
        if failing and any(query.vectors for query in queries):
            queries, best_taken, best = score(True)
            score_taken = best_taken[0] if best_taken else None
            score_product = best[0] if best else None
            rotated = True
        taken_index = best_taken[1] if best_taken else 0
        if same_view is not None and (score_taken is None or same_view[0] > score_taken):
            self.log("poredjenje", f"uzeto iz zone A liči na ranija uzimanja ovog artikla: {same_view[0]:.2f} "
                                   f"({len(taken_references)} slika iz zone A), umjesto {'-' if score_taken is None else f'{score_taken:.2f}'}")
            score_taken, taken_index = same_view
        self.last_taken_index = taken_index
        sizes = sorted(self.store.reference_sizes(product_code, since=self.references_since))
        old_references = self.store.old_reference_count(product_code, self.references_since)
        old_note = f", {old_references} starih ne računam" if old_references else ""
        middle = sizes[len(sizes) // 2] if sizes else 0
        size = f"{change_ratio / middle:.1f}x" if middle > 0 else "-"
        self.scores = (
            f"uzeto->odlozeno: {'-' if score_taken is None else f'{score_taken:.2f}'}   "
            f"skenirano->odlozeno: {'-' if score_product is None else f'{score_product:.2f}'} ({len(references)} ref{old_note})   "
            f"velicina: {size}   prag {threshold} ({method_name()}{', sa rotacijama' if rotated else ''})   "
            f"kamera A: {len(taken)}, B: {len(queries)}   artikala u zoni B: {placed_count}"
            f"   artikal se poredi sa: {', '.join(cameras[index] for index in primary) if primary else 'sve kamere'}"
        )
        self.debug_number += 1
        self.debug = {
            "taken": taken_items[taken_index] if taken_items else None,
            "before": taken_befores[taken_index] if taken_index < len(taken_befores) else None,
            "placed": items[0] if items else None,
            "reference": best[1].image if best else None,
            "score_taken": score_taken,
            "score_product": score_product,
            "threshold": threshold,
        }
        problems = []
        lookalike = None
        rival = None
        if placed_count <= 1 and not self._mixed_box:
            others = self._other_signatures(product_code)
            main = [queries[index] for index in primary] or queries
            if score_product is not None and score_product >= product_threshold and len(main) < len(queries):
                main_best = max((compare(query, reference) for query in main for reference in references), default=0.0)
                if main_best < product_threshold:
                    main = queries
            closest = max(((compare(query, other), name) for query in main for name, other in others),
                          key=lambda pair: pair[0], default=None)
            same_view = self._same_view_rival(queries, cameras or [], product_code)
            if same_view is not None:
                # Poredi istu kameru s istom kamerom: slika odozgo (B2) liči na drugi artikal odozgo više nego na
                # skenirani artikal sa strane, pa bi poređenje sa svim slikama lažno javljalo "više liči na drugi".
                scanned_same, closest = same_view
                score_product = max(score_product or 0.0, scanned_same) if score_product is not None else None
            if score_product is None:
                lookalike = closest if closest is not None and closest[0] >= max(product_threshold, LOOKALIKE_MIN_SCORE) else None
            elif closest is not None:
                self.scores += f"   najbliži drugi: {closest[1]} {closest[0]:.2f}"
                if RIVAL_MARGIN > 0 and closest[0] >= score_product + RIVAL_MARGIN:
                    rival = closest
        if placed_count > 1:
            problems.append(MULTIPLE_PROBLEM)
            self._waive_taken = True
        waived = self._waive_taken and placed_count <= 1 and score_product is not None and score_product >= product_threshold
        if waived:
            self.log("poredjenje", "uzeto iz zone A se ne poredi (više artikala uzeto zajedno), artikal liči na skenirani")
        elif score_taken is None:
            problems.append("nije viđeno šta je uzeto iz zone A")
        elif score_taken < threshold:
            problems.append(TAKEN_PROBLEM)
        if score_product is not None and score_product < product_threshold:
            problems.append("ne liči na skenirani artikal")
        if rival is not None:
            self.log("poredjenje", f"artikal više liči na drugi artikal: {rival[1]} ({rival[0]:.2f}) nego na skenirani ({score_product:.2f})")
            problems.append(f"više liči na drugi artikal ({rival[1]})")
        if lookalike is not None:
            self.log("poredjenje", f"artikal bez slika liči na drugi poznati artikal: {lookalike[1]} ({lookalike[0]:.2f})")
            problems.append(f"liči na drugi artikal ({lookalike[1]})")
        basis = references or [other for _, other in taken]
        self.crop_scores = [max((compare(query, other) for other in basis), default=None) for query in queries]
        self.last_problems = problems
        self.log("poredjenje", self.scores + ("   PROBLEM: " + ", ".join(problems) if problems else "   OK"))
        if problems:
            return "mismatch", problems, score_taken, score_product
        if score_product is None:
            return "learned", [], score_taken, score_product
        return "ok", [], score_taken, score_product

    def _tidy_samples(self) -> None:
        try:
            removed = self.store.prune_all(references_per_camera()) + self.store.cleanup()
            if removed:
                self.log("slike", f"obrisano {removed} viška slika (čuva se {references_per_camera()} najboljih po artiklu i kameri)")
        except Exception as error:
            print(f"Čišćenje slika: {error}")

    def _catalog_other(self, read: set[str]) -> tuple[str, str] | None:
        catalog = self.catalog
        if catalog is None:
            return None
        try:
            names = catalog.names()
        except Exception as error:
            print(f"Katalog artikala: {error}")
            return None
        if self._catalog_index is None or self._catalog_index.size != len(names):
            self._catalog_index = labels.CatalogIndex(names)
        return self._catalog_index.other_product(read, self.product_name)

    def _new_product_needs_staff(self, product_code: str | None) -> bool:
        """Novi artikal (bez slika) od CAM_NEW_PRODUCT_STAFF_KM i 18+ prvi put potvrđuje osoblje; kutija sa više
        deklaracija se nikad ne uči, pa ne treba."""
        limit = new_product_staff_limit()
        lookup = getattr(self.catalog, "by_code", None)
        if limit is None or not product_code or self._mixed_box or lookup is None:
            return False
        try:
            product = lookup(product_code)
        except Exception as error:
            print(f"Katalog artikala: {error}")
            product = None
        # Artikal kojeg nema u kopiji kataloga (cijena nepoznata) ide osoblju: sigurnije nego naučiti nepoznato.
        return product is None or product.age_restricted or product.price >= limit

    def _count_product(self, kind: str) -> None:
        if not self.product_code:
            return
        try:
            self.store.count_product_event(kind, self.product_code, self.product_name, self.barcode)
        except Exception as error:
            print(f"Izvještaj po artiklu: {error}")

    def problem_report(self, days: int = 7) -> str:
        from problem_report import report_html

        return report_html(self.store, self.archive, days)

    def count_event(self, kind: str) -> None:
        try:
            self.store.count_event(kind)
        except Exception as error:
            print(f"Izvještaj: {error}")

    def record_event(self, kind: str) -> None:
        """Događaj sa kase (poziv osoblja, 'Niste sve platili') za dnevni izvještaj."""
        self.count_event(kind)

    def report(self, day: str) -> dict[str, int]:
        return self.store.events_on(day)

    def reference_products(self) -> list[dict]:
        return self.store.reference_products(self.references_since)

    def reference_images(self, product_code: str) -> list[dict]:
        return self.store.reference_images(product_code, self.references_since)

    def reference_crop(self, sample_id: int) -> bytes | None:
        return self.store.crop_bytes(sample_id)

    def delete_reference(self, sample_id: int) -> bool:
        deleted = self.store.delete_sample(sample_id)
        if deleted:
            self.log("osoblje", f"osoblje je obrisalo sliku artikla {sample_id}")
        return deleted

    def start_capture(self, barcode: str, product_code: str | None, product_name: str | None) -> dict:
        """Osoblje snima artikal sa svih strana (Postavke > Snimanje artikla)."""
        with self._lock:
            if not product_code:
                return {"active": False, "message": "Artikal nije pronađen u katalogu."}
            if self.busy:
                return {"active": False, "message": "Kasa čeka odlaganje artikla. Završite kupovinu pa snimajte."}
            self._capture_product = (barcode, product_code, product_name)
            self.capture = CaptureSession(self._capture_rois, self._capture_hand, _archive_embed, self._save_capture,
                                          product_name or product_code)
            self.log("osoblje", f"snimanje artikla {product_name or product_code} ({barcode})")
            return self.capture.status()

    def capture_status(self) -> dict:
        with self._lock:
            if self.capture is not None:
                return self.capture.status()
            # Završna poruka ("Gotovo...") se pokaže jednom, poslije toga kasa radi normalno.
            last, self._capture_last = self._capture_last, None
            return last or {"active": False, "message": ""}

    def stop_capture(self) -> dict:
        with self._lock:
            if self.capture is None:
                return {"active": False, "views": 0, "message": ""}
            self._end_capture()
            last, self._capture_last = self._capture_last, None
            return last

    def _end_capture(self) -> None:
        status = {**self.capture.status(), "active": False}
        self.log("osoblje", f"snimanje završeno: {status['views']} strana")
        self.capture = None
        self._capture_last = status
        self.store.prune(self._capture_product[1], references_per_camera())

    def capture_preview(self) -> bytes | None:
        """Kamere zone B uživo sa označenom zonom (Postavke > Snimanje artikla), JPEG."""
        image = preview([(self.latest(name), self.zones.get(name)) for name in self.cameras_b])
        if image is None:
            return None
        ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 80])
        return encoded.tobytes() if ok else None

    def _capture_rois(self) -> dict[str, np.ndarray]:
        rois = {}
        for name in self.cameras_b:
            frame = self.latest(name)
            if frame is not None:
                rois[name] = crop(frame, self.zones.get(name))[0]
        return rois

    def _capture_hand(self, image: np.ndarray) -> bool:
        if self.hands is None:
            return False
        try:
            with self._hands_run_lock:
                return bool(self.hands.find(image))
        except Exception as error:
            print(f"Ruke: {error}")
            return False

    def _save_capture(self, camera: str, image: np.ndarray) -> None:
        barcode, product_code, product_name = self._capture_product
        sample_id = self.store.save("placed", barcode, product_code, product_name, camera,
                                    crop_image=image, verdict="verified")
        self._archive([sample_id], "verified")

    def archive_products(self) -> list[dict]:
        return self.archive.products() if self.archive is not None else []

    def archive_images(self, product_code: str) -> list[dict]:
        return self.archive.images(product_code) if self.archive is not None else []

    def archive_crop(self, image_id: int) -> bytes | None:
        return self.archive.crop_bytes(image_id) if self.archive is not None else None

    def delete_archive_image(self, image_id: int) -> bool:
        """Briše samo kopiju u arhivi; slike za prepoznavanje (reference) ostaju."""
        deleted = self.archive is not None and self.archive.delete(image_id)
        if deleted:
            self.log("osoblje", f"osoblje je obrisalo sliku iz arhive {image_id}")
        return deleted

    def _apply_label(
        self, verdict: str, problems: list[str], score_product: float | None, reads: list[set[str]], product_code: str | None,
        taken_items: list | None = None,
    ) -> tuple[str, list[str], list[bool]]:
        """Tekst sa etikete: potvrdi skenirani artikal (izgled tada ne odlučuje) ili otkrij drugi artikal."""
        hits = [False] * len(reads)
        read = set().union(*reads)
        if not read:
            return verdict, problems, hits
        known = self.store.product_labels(self.references_since)
        products = {code: labels.name_words(name) | words for code, (name, words) in known.items()}
        scanned = product_code or ""
        products[scanned] = products.get(scanned, set()) | labels.name_words(self.product_name)
        status, word, other = labels.check(read, scanned, products)
        hits = [labels.check(words, scanned, products)[0] == "match" for words in reads]
        self.log("etiketa", f"pročitano: {', '.join(sorted(read))} -> " + {
            "match": f"piše {word}, to je skenirani artikal",
            "other": f"piše {word}, to je drugi artikal ({known.get(other, ('', set()))[0] or other})",
        }.get(status, "ne pomaže"))
        if status == "unknown" and score_product is None:
            # Novi artikal (kasa ga još ne zna): etiketa se poredi i sa svim artiklima iz kataloga, da se ne nauči
            # pogrešan artikal (skeniran Sensation, a odložena Jamnica).
            other_name = self._catalog_other(read)
            if other_name is not None:
                status, word = "catalog", other_name[0]
                self.log("etiketa", f"novi artikal: piše {word}, to je drugi artikal iz kataloga ({other_name[1]})")
                problems = problems + [f"na etiketi piše {word} ({other_name[1]})"]
        if status == "match":
            problems = [problem for problem in problems if not problem.startswith(APPEARANCE_PROBLEMS)]
            if TAKEN_PROBLEM in problems and taken_items and all(
                    self._reference_problem(item).startswith(("ruka", "osoba", "nema")) for item in taken_items):
                # Iz zone A se vidjela samo ruka/osoba, pa poređenje sa uzetim ne vrijedi; etiketa potvrđuje artikal.
                self.log("etiketa", "uzeto iz zone A je samo ruka/osoba na slici, ne poredim sa uzetim")
                problems = [problem for problem in problems if problem != TAKEN_PROBLEM]
        elif status == "other":
            problems = problems + [f"na etiketi piše {word} ({known.get(other, ('', set()))[0] or other})"]
        self.last_problems = problems
        if problems:
            return "mismatch", problems, hits
        if verdict == "mismatch":
            verdict = "learned" if score_product is None else "ok"
        return verdict, problems, hits

    def _label_crop_scores(self, crops: list[np.ndarray], scores: list[float | None], hits: list[bool]) -> list[float | None]:
        """Slika na kojoj se pročitao skenirani artikal je dobra; ostale moraju ličiti na nju."""
        if not any(hits):
            return scores
        confirmed = [signature(crop, rotations=False) for crop, hit in zip(crops, hits) if hit]
        result = []
        for index, crop in enumerate(crops):
            if hits[index]:
                result.append(1.0)
                continue
            query = signature(crop, rotations=False)
            best = max(compare(query, other) for other in confirmed)
            result.append(max(best, scores[index] or 0.0))
        return result

    def _reference_problem(self, image: np.ndarray | None, score: float | None = 1.0, minimum: float | None = None) -> str:
        """Zašto slika nije dobra za učenje (prazno = dobra): ruka ili osoba na slici, ili slabo liči na artikal."""
        if image is None or not image.size:
            return "nema slike"
        if self.hands is not None:
            try:
                with self._hands_run_lock:
                    if self.hands.find(image):
                        return "ruka na slici"
            except Exception as error:
                print(f"Ruke: {error}")
        counter = get_counter()
        if counter is not None:
            try:
                if any(kind == PERSON_CLASS for kind, _, _ in counter.detections(image)):
                    return "osoba na slici"
            except Exception as error:
                print(f"YOLOX: {error}")
        minimum = reference_min_score() if minimum is None else minimum
        if score is None or score < minimum:
            shown = "-" if score is None else f"{score:.0%}"
            return f"slabo liči na artikal ({shown}, treba {minimum:.0%})"
        return ""

    def _reference_signatures(self, product_code: str | None) -> list[Signature]:
        with self._reference_lock:
            result = []
            for path in self.store.reference_paths(product_code, limit=20, since=self.references_since):
                if path in self._missing_references:
                    continue
                if path not in self._reference_cache:
                    image = self.store.load_image(path)
                    if image is None:
                        self._missing_references.add(path)
                        continue
                    self._reference_cache[path] = signature(image, rotations=False)
                result.append(self._reference_cache[path])
            return result

    def _same_view_rival(self, queries: list, cameras: list[str], product_code: str | None):
        """(najbolje poklapanje sa skeniranim, najbliži drugi artikal) samo na kamerama gdje skenirani artikal ima svoje slike."""
        mine: dict[str, list[Signature]] = {}
        for path in self.store.reference_paths(product_code, limit=20, since=self.references_since):
            signature_ = self._cached_signature(path)
            if signature_ is not None:
                mine.setdefault(camera_of(path), []).append(signature_)
        views = [(query, camera) for query, camera in zip(queries, cameras) if camera in mine]
        if not views:
            return None
        scanned = max(compare(query, reference) for query, camera in views for reference in mine[camera])
        rivals = [(compare(query, self._cached_signature(path)), name)
                  for _, name, path in self.store.other_reference_paths(product_code, since=self.references_since)
                  for query, camera in views if camera_of(path) == camera and self._cached_signature(path) is not None]
        return scanned, max(rivals, key=lambda pair: pair[0], default=None)

    def _cached_signature(self, path: str) -> Signature | None:
        with self._reference_lock:
            if path in self._missing_references:
                return None
            if path not in self._reference_cache:
                image = self.store.load_image(path)
                if image is None:
                    self._missing_references.add(path)
                    return None
                self._reference_cache[path] = signature(image, rotations=False)
            return self._reference_cache[path]

    def _other_signatures(self, product_code: str | None) -> list[tuple[str, Signature]]:
        with self._reference_lock:
            result = []
            for _, name, path in self.store.other_reference_paths(product_code, since=self.references_since):
                if path in self._missing_references:
                    continue
                if path not in self._reference_cache:
                    image = self.store.load_image(path)
                    if image is None:
                        self._missing_references.add(path)
                        continue
                    self._reference_cache[path] = signature(image, rotations=False)
                result.append((name, self._reference_cache[path]))
            return result

    def _reference_take_index(self) -> int | None:
        takes = self._scan_takes
        if not takes or len(takes) != len(self._taken_items):
            return None
        newest = max(take[2] for take in takes)
        fresh = [index for index, take in enumerate(takes)
                 if newest - take[2] <= TAKE_CLUSTER_SECONDS and self._item_like(take[0])]
        if not fresh:
            return None
        return self.last_taken_index if self.last_taken_index in fresh else fresh[-1]

    def _taken_reference_signatures(self, product_code: str | None) -> list[Signature]:
        with self._reference_lock:
            result = []
            for path in self.store.taken_reference_paths(product_code, limit=20, since=self.references_since):
                if path in self._missing_references:
                    continue
                if path not in self._reference_cache:
                    image = self.store.load_image(path)
                    if image is None:
                        self._missing_references.add(path)
                        continue
                    self._reference_cache[path] = signature(image, rotations=False)
                result.append(self._reference_cache[path])
            return result

    def _hand_mask(self, name: str, roi: np.ndarray, offset: tuple[int, int]) -> np.ndarray | None:
        if self.hands is None:
            return None
        with self._hand_lock:
            cached = self._hand_cache.get(name)
        if cached is None or time.monotonic() - cached[2] > HAND_MAX_AGE or cached[0].shape[:2] != roi.shape[:2]:
            self.hand_shapes[name] = []
            return None
        self.hand_shapes[name] = cached[1]
        return cached[0]

    def _background_file(self, name: str) -> Path:
        return self.store.folder / "backgrounds" / f"zone_{name}.npz"

    def _zone_key(self, name: str) -> str:
        zone = self.zones.get(name)
        return json.dumps([list(zone), [list(point) for point in getattr(zone, "polygon", ())],
                           [[list(point) for point in area] for area in getattr(zone, "exclude", ())]]) if zone is not None else ""

    def _load_backgrounds(self) -> None:
        """Pozadina zone A se uči jednom i pamti na disku; ponovo se uči samo na zahtjev (relearn_background)."""
        for name, tracker in self.trackers.items():
            path = self._background_file(name)
            if not path.exists():
                continue
            try:
                with np.load(path) as data:
                    if str(data["zone"]) != self._zone_key(name):
                        print(f"Pozadina zone {name}: zona je promijenjena, učim ponovo.")
                        continue
                    tracker.load_saved(data["gray"], data["image"])
            except Exception as error:
                print(f"Pozadina zone {name} nije učitana ({error}), učim ponovo.")

    def _save_background(self, name: str) -> None:
        saved = self.trackers[name].saved_background()
        if saved is None:
            return
        path = self._background_file(name)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            np.savez_compressed(path, gray=saved[0], image=saved[1], zone=self._zone_key(name))
            self.log(f"zona-{name}", "pozadina naučena i spremljena (ostaje dok se ne pritisne Nauči pozadinu)")
        except Exception as error:
            print(f"Pozadina zone {name} nije spremljena: {error}")

    def relearn_background(self) -> None:
        """Briše spremljenu pozadinu zone A i uči novu (zona A mora biti prazna)."""
        with self._lock:
            for name, tracker in self.trackers.items():
                tracker.forget_background()
                self._background_file(name).unlink(missing_ok=True)
            self.basket_status = "učim praznu zonu"
            self._set("learning", "Zona A mora biti prazna dok kamera uči pozadinu...")
            self.log("zona-A", "osoblje je tražilo ponovno učenje pozadine")

    def _watch_zone_a(self) -> None:
        now = time.monotonic()
        for name, tracker in self.trackers.items():
            number = self.readers[name].frame_number
            if number == self._seen.get(name):
                continue
            frame = self.latest(name)
            if frame is None:
                continue
            self._seen[name] = number
            roi, offset = crop(frame, self.zones.get(name))
            event = tracker.update(roi, now, self._hand_mask(name, roi, offset))
            if event is not None:
                self._on_zone_a_event(name, event, now)

    def _force_takes(self, now: float, source: str | None = None, reason: str = "skeniranje") -> None:
        for name, tracker in self.trackers.items():
            if name == source or not tracker.moved or tracker.motion_ratio > tracker.motion_max * 3:
                continue
            frame = self.latest(name)
            if frame is None:
                continue
            roi, offset = crop(frame, self.zones.get(name))
            hands = self._hand_mask(name, roi, offset)
            if hands is not None and hands.any():
                self.log(f"zona-{name}", f"provjera na zahtjev preskočena: ruka je u zoni ({reason})")
                continue
            event = tracker.evaluate_now(roi, hands)
            if event is not None:
                self.log(f"zona-{name}", f"provjera na zahtjev ({reason}): {event.kind}")
                if event.kind != "taken":
                    # Provjera na zahtjev traži propušteno uzimanje; "vraćeno" u tom trenutku je obično ruka koja izlazi
                    # iz zone, a brisalo bi dobre slike uzetog artikla s drugih kamera.
                    continue
                self._on_zone_a_event(name, event, now, sync=False)

    def _on_zone_a_event(self, camera: str, event, now: float, sync: bool = True) -> None:
        self.last_event_a = f"{camera} {event.kind}: {self.trackers[camera].last_note}"
        self.log(f"zona-{camera}", self.last_event_a)
        before = self.trackers[camera].last_before.copy() if event.kind == "taken" and self.trackers[camera].last_before is not None else None
        self._dump(f"zone-{camera}-{event.kind}", {f"{camera}-item": event.item, f"{camera}-before": before})
        if event.kind == "taken" and event.item is not None:
            height, width = event.item.shape[:2]
            self.log(f"zona-{camera}", f"izrez uzetog artikla {width}x{height} px")
        occupancy = max(tracker.occupancy for tracker in self.trackers.values())
        if event.kind == "empty":
            if self.trackers[camera].fresh:
                self.trackers[camera].fresh = False
                self._save_background(camera)
            if self.zone_a_ready:
                self.basket_status = "prazna (pozadina naučena)"
                self._set("empty", "Stavite korpu ili artikle u zonu A.")
            return
        if event.kind == "added":
            self.basket_status = f"ima artikala ({occupancy:.0%})"
            if self._takes and not self.zone_b_armed and now - self._forgot_at > TAKE_MERGE_SECONDS:
                self._forgot_at = now
                self._forget_last_take(camera)
            if not self.busy and not self._takes:
                self._set("ready", "Uzmite artikal i skenirajte ga.")
            return
        primary = [name for name in self.cameras_a if name in PRIMARY_CAMERAS]
        if (primary and camera not in primary and not self.zone_b_armed and self._pending_until is None
                and not any(take[3] in primary and now - take[2] <= TAKE_MERGE_SECONDS for take in self._takes)):
            # A i A3 vide i prolaz pored stola: same ne javljaju uzimanje, samo uz glavnu kameru (A2) ili dok se čeka
            # skenirani artikal (tada daju drugi ugao za prepoznavanje).
            self.log(f"zona-{camera}", "uzimanje bez glavne kamere se ne računa")
            return
        self.basket_status = f"uzet artikal, ostalo {occupancy:.0%}"
        previous = self.trackers[camera].previous_stable
        if camera not in self._a_baseline and previous is not None and previous[0] is not None:
            self._a_baseline[camera] = (previous[0].copy(), previous[1].copy())
        extras = []
        if getattr(event, "extra", ()):
            self.log(f"zona-{camera}", f"možda uzeto {len(event.extra) + 1} artikala odjednom (samo zapis, ne računa se)")
        take = (event.item, before, now, camera)
        if self.zone_b_armed and now - self._taken_at <= TAKE_MERGE_SECONDS and not any(
                item[3] == camera for item in self._scan_takes):
            self._scan_takes.append(take)
            self._taken_items.append(event.item)
            self._taken_befores.append(before)
            self._warm_taken([event.item])
            self._takes.extend(extras)
            return
        if self._pending_until is not None:
            self._wait_for_zone_b([take])
            self._takes.extend(extras)
            if sync:
                self._force_takes(now, source=camera, reason=f"{camera} je vidjela uzimanje")
            return
        if self.labels_missing and self.zone_b_armed:
            self.log(f"zona-{camera}", "kutija se pomjera dok se skeniraju deklaracije, ne računam kao novi artikal")
            return
        if self.zone_b_armed or self._judging:
            self._takes.extend([take] + extras)
            self._takes = self._takes[-MAX_TAKES:]
            self.log(f"zona-{camera}", f"uzimanje dok se čeka zona B, neskeniranih: {self.unscanned}")
            return
        self._takes.extend([take] + extras)
        self._takes = self._takes[-MAX_TAKES:]
        if sync:
            self._force_takes(now, source=camera, reason=f"{camera} je vidjela uzimanje")
        if self.unscanned > 1:
            self.log(f"zona-{camera}", f"{self.unscanned} neskenirana artikla — svaki se mora skenirati")
            self._set("taken", UNSCANNED_MESSAGE)
        else:
            self._set("taken", "Artikal uzet iz zone A. Skenirajte ga.")

    def _forget_last_take(self, camera: str) -> None:
        clusters = self._clusters(self._takes)
        self._takes = [take for cluster in clusters[:-1] for take in cluster]
        self.log(f"zona-{camera}", f"artikal vraćen u zonu A, neskeniranih: {self.unscanned}")
        if self._takes:
            self._set("taken", UNSCANNED_MESSAGE if self.unscanned > 1 else "Artikal uzet iz zone A. Skenirajte ga.")

    def _watch_zone_b(self) -> None:
        now = time.monotonic()
        placements = {}
        for name, watcher in self.watchers.items():
            number = self.readers[name].frame_number
            if number == self._seen.get(name):
                continue
            frame = self.latest(name)
            if frame is None:
                continue
            self._seen[name] = number
            roi, offset = crop(frame, self.zones.get(name))
            self._frames_b[name] = (frame, offset)
            hands = self._hand_mask(name, roi, offset)
            placement = watcher.update(roi, now, hands)
            if placement is not None:
                placements[name] = placement
            if self.zone_b_armed or self._judging or placement is not None:
                self._b_active_at = now
            if now - self._b_active_at < ZONE_B_QUIET_SECONDS:
                self.idle_b[name].absorb()
            idle_event = self.idle_b[name].update(roi, now, hands)
            if idle_event is not None:
                self._on_idle_b_event(name, idle_event, now)
        frames = dict(self._frames_b)
        if placements:
            self._on_placed(placements, frames, now)
        elif self.zone_b_armed and now - self._armed_at > TIMEOUT_SECONDS:
            for watcher in self.watchers.values():
                watcher.disarm()
            for name, (frame, _) in frames.items():
                self.store.save("timeout", self.barcode, self.product_code, self.product_name, name, full_image=frame)
            self._finish("timeout", "timeout", "Artikal nije odložen. Pozovite osoblje.")
            self._return_unscanned(self._scan_takes)
            self._scan_takes = []

    def _on_idle_b_event(self, camera: str, event, now: float) -> None:
        if self.counting_b:
            return
        if event.kind == "empty":
            if self._placed_unscanned.pop(camera, 0):
                self.log(f"zona-{camera}", "zona B je prazna, neskenirani artikal je uklonjen")
                self._after_unscanned_change()
            return
        if self.zone_b_armed or self._judging or now - self._b_active_at < ZONE_B_QUIET_SECONDS:
            return
        if event.kind == "taken":
            if self._placed_unscanned.get(camera):
                self._placed_unscanned[camera] -= 1
                self.log(f"zona-{camera}", "neskenirani artikal uklonjen iz zone B")
                self._after_unscanned_change()
            return
        mask = self.idle_b[camera].last_mask
        if event.kind != "added" or mask is None or not separate_items(mask):
            return
        self._placed_unscanned[camera] = self._placed_unscanned.get(camera, 0) + 1
        self.log(f"zona-{camera}", f"artikal odložen u zonu B bez skeniranja ({self.idle_b[camera].last_note})")
        self._set("taken", PLACED_UNSCANNED_MESSAGE)

    def _after_unscanned_change(self) -> None:
        if self.busy:
            return
        if self.unscanned:
            self._set("taken", self._unscanned_message())
        else:
            self._set("ready", "Uzmite artikal i skenirajte ga.")

    def _on_placed(self, placements: dict, frames: dict, now: float) -> None:
        items, change_ratio = [], max(placement.change_ratio for placement in placements.values())
        for name, watcher in self.watchers.items():
            if name not in frames:
                continue
            frame, offset = frames[name]
            placement = placements.get(name)
            if placement is not None:
                items.append((name, item_from(frame, offset, placement.box), placement.change_ratio))
            elif watcher.change_ratio >= watcher.change_min and watcher.last_mask is not None:
                found, watcher.parts = main_box(watcher.last_mask)
                watcher.count_items_now()
                if found is not None:
                    roi, _ = crop(frame, self.zones.get(name))
                    factor = roi.shape[1] / watcher.last_mask.shape[1]
                    box = tuple(round(value * factor) for value in found)
                    watcher.last_box = box
                    items.append((name, item_from(frame, offset, box), watcher.change_ratio))
            watcher.disarm()
        crops = [item for _, item, _ in items]
        if self._weighed:
            self._need_labels(max(self._labels_new_in_b(frames), steady(self._label_b_seen)), "zona B")
        if self.labels_missing:
            # Kutija je odložena prije nego su skenirane sve deklaracije: ne provjerava se dok se ne skeniraju.
            for watcher in self.watchers.values():
                watcher.rearm()
            self._armed_at = time.monotonic()
            self._set("waiting_labels", self._labels_message())
            return
        first_change = min((watcher.changed_at for watcher in self.watchers.values() if watcher.changed_at is not None), default=None)
        self.log("trajanje", f"odlaganje: {now - self._armed_at:.1f} s od skeniranja"
                             + (f", artikal se smirivao {now - first_change:.1f} s" if first_change is not None else ""))
        counts = {name: len(self.watchers[name].items) for name, _, _ in items}
        counts = {name: count for name, count in counts.items() if name not in SIDE_CAMERAS} or counts
        self._placed_blobs = {name: list(self.watchers[name].items) for name, _, _ in items}
        self._placed_sizes = {name: self._placed_size(name) for name, _, _ in items}
        placed_count = max(counts.values(), default=1)
        for name, count in counts.items():
            watcher = self.watchers[name]
            if count > 1:
                areas = ", ".join(str(area) for area, _ in watcher.items)
                self.log(f"zona-{name}", f"{count} odvojena artikla u zoni B (površine {areas} px)")
            elif watcher.parts > 1:
                self.log(f"zona-{name}", f"{watcher.parts} promjene u zoni B (pomjereni drugi artikli/sjena) — uzimam najveću")
        self._job_id += 1
        self._judging = True
        self._set("judging", "Provjeravam artikal...")
        snapshot = (list(self._taken_items), list(self._taken_befores), self.product_code)
        threading.Thread(
            target=self._judge_job, args=(self._job_id, items, crops, change_ratio, frames, now, snapshot, placed_count), daemon=True,
        ).start()

    def _judge_job(
        self, job: int, items: list, crops: list, change_ratio: float, frames: dict, now: float, snapshot: tuple,
        placed_count: int = 1,
    ) -> None:
        taken_items, taken_befores, product_code = snapshot
        sizes = dict(self._placed_sizes)
        started = time.monotonic()
        self._b_after_counts = {}
        yolo_new = None
        for name, (frame, _) in frames.items():
            roi, _ = crop(frame, self.zones.get(name))
            yolo = self._yolo_change(name, roi, self._b_before.get(name))
            if yolo is not None:
                after_count, before_count, arrived = yolo
                self._b_after_counts[name] = after_count
                self.log(f"zona-{name}", f"YOLOX zona B: prije {before_count}, sada {after_count}, novih {len(arrived)}")
                kept = self._arrived_in_change(name, roi.shape, arrived)
                if len(kept) != len(arrived):
                    self.log(f"zona-{name}", f"YOLOX: {len(arrived) - len(kept)} 'novih' je bilo i prije odlaganja (nema promjene na slici), ne računam ih")
                arrived = kept
                ledger = self.b_ledgers.get(name)
                if len(arrived) > 1 and ledger is not None and ledger.known is not None and after_count <= ledger.known + 1:
                    # YOLOX sada vidi i artikal koji je ranije promašio (zaklonjen, u sjeni): ukupno ih nije više od
                    # dosadašnjih + 1, pa je odložen samo jedan.
                    self.log(f"zona-{name}", f"YOLOX: u zoni B je {after_count}, a prije odlaganja bilo je {ledger.known}; novi je samo jedan")
                    arrived = arrived[:1]
                yolo_new = max(yolo_new or 0, len(arrived))
        blobs = getattr(self, "_placed_blobs", {})
        if yolo_new is not None and yolo_new <= 1 and placed_count > 1:
            # Mrlje mnogo manje od artikla (sjena, odsjaj, pomjeren rub) se ne broje kad YOLOX vidi samo jedan novi artikal.
            large = max((sum(1 for area, _ in parts if area >= EXTRA_BLOB_SHARE * max(a for a, _ in parts)) for parts in blobs.values() if parts),
                        default=1)
            if large < placed_count:
                self.log("zona-B", f"male promjene uz artikal ne računam kao drugi artikal (YOLOX vidi {yolo_new} novi)")
                placed_count = large
        if self._weighed:
            # Deklaracije na prozirnoj kutiji izgledaju kao odvojeni predmeti; o više artikala odlučuje samo YOLOX.
            placed_count = 1
        placed_count = max(placed_count, yolo_new or 0)
        reading = (self._label_reader.submit(labels.read_crops, [item for _, item, _ in items])
                   if placed_count <= 1 and not self._mixed_box else None)
        try:
            verdict, problems, score_taken, score_product = self._judge(
                crops, change_ratio, taken_items, taken_befores, product_code, placed_count, [name for name, _, _ in items],
            )
        except Exception as error:
            print(f"Poređenje: {error}")
            verdict, problems, score_taken, score_product = "mismatch", [f"greška u poređenju ({error})"], None, None
        compared = time.monotonic()
        reads = reading.result() if reading is not None else [set() for _ in items]
        read_at = time.monotonic()
        verdict, problems, hits = self._apply_label(verdict, problems, score_product, reads, product_code, taken_items)
        # Artikli sa vage imaju svaki put drugu težinu, a kutija više deklaracija i više artikala nemaju stalnu veličinu.
        measured = placed_count <= 1 and not self._weighed and not self._mixed_box
        too_big = measured and self._too_big(product_code, sizes)
        if too_big:
            self.log("velicina", "artikal je veći od naučenog" + (", odbijam" if size_check_blocks() else " (samo mjerim, CAM_SIZE_CHECK je isključen)"))
            if size_check_blocks():
                verdict, problems = "mismatch", problems + [SIZE_PROBLEM]
                self.last_problems = problems
        if verdict == "learned" and self._new_product_needs_staff(product_code):
            self.log("poredjenje", f"novi artikal {self.product_name or product_code}: prvi put ga potvrđuje osoblje (Nauči artikal)")
            verdict, problems = "mismatch", problems + [NEW_PRODUCT_PROBLEM]
            self.last_problems = problems
        scores = self._label_crop_scores([item for _, item, _ in items], list(self.crop_scores) + [None] * len(items), hits)
        # Novi artikal (još bez slika) poredi se samo sa uzetim iz zone A, druga kamera i ugao: niži prag, inače se nikad ne nauči.
        first = score_product is None
        # Sitan izrez (npr. komadić sa kamere sa plafona) ne dobija niži prag: naučio bi se kao smeće.
        crop_problems = [self._reference_problem(item, scores[index],
                                                 first_reference_min() if first and min(item.shape[:2]) >= FIRST_REFERENCE_SIDE else None)
                         for index, (_, item, _) in enumerate(items)]
        if self._mixed_box:
            crop_problems = ["kutija sa više deklaracija"] * len(items)
        checked = time.monotonic()
        self.judge_ms = (checked - started) * 1000
        self.log("trajanje", f"YOLOX+poređenje {(compared - started) * 1000:.0f} ms, etiketa još {(read_at - compared) * 1000:.0f} ms, "
                             f"provjera slika za učenje {(checked - read_at) * 1000:.0f} ms")
        with self._lock:
            if job != self._job_id:
                return
            self._judging = False
            self._placed_sample_ids = []
            self._placed_problems = crop_problems
            self._measured_sizes = sizes if measured else {}
            for index, ((name, item, ratio), problem, read) in enumerate(zip(items, crop_problems, reads)):
                saved_verdict = verdict
                if problem and verdict != "mismatch":
                    saved_verdict = BAD_REFERENCE
                    self.log(f"zona-{name}", f"slika se ne pamti za učenje: {problem}")
                # Cijela slika kamere samo kad artikal nije prošao (za osoblje); za prepoznavanje treba samo izrez.
                sample_id = self.store.save(
                    "placed", self.barcode, self.product_code, self.product_name, name,
                    crop_image=item, full_image=frames[name][0] if verdict == "mismatch" else None, change_ratio=ratio,
                    verdict=saved_verdict, score_taken=score_taken, score_product=score_product,
                    label_text=" ".join(sorted(read)) or None, quality=scores[index],
                )
                self._placed_sample_ids.append(sample_id)
            self._dump(f"placed-{verdict}", {
                "B-item": crops, "taken-item": self._taken_items,
                "reference": self.debug["reference"] if self.debug else None,
                "problems": problems, "score_taken": score_taken, "score_product": score_product,
            })
            if verdict == "mismatch":
                for watcher in self.watchers.values():
                    watcher.rearm()
                self._armed_at = time.monotonic()
                self.count_event("mismatch")
                self._count_product("mismatch")
                if MULTIPLE_PROBLEM in problems:
                    self._set("mismatch", MULTIPLE_MESSAGE)
                elif problems == [NEW_PRODUCT_PROBLEM]:
                    self._set("mismatch", NEW_PRODUCT_MESSAGE)
                else:
                    self._set("mismatch", "Artikal ne odgovara: " + ", ".join(problems) + ". Uklonite ga i odložite skenirani artikal.")
                return
            if self._weighed:
                # Dok se kutija provjeravala, kamere zone B su je gledale još 1-3 s: ako sada vide više deklaracija
                # nego što je skenirano, kutija se ne prihvata dok se ne skeniraju sve (gastro sa 4 deklaracije).
                self._need_labels(steady(self._label_b_seen), "zona B, poslije provjere")
                if self.labels_missing:
                    for watcher in self.watchers.values():
                        watcher.rearm()
                    self._armed_at = time.monotonic()
                    self._set("waiting_labels", self._labels_message())
                    return
            message = "Artikal prvi put viđen, naučen." if verdict == "learned" else "Artikal odgovara."
            if self._mixed_box:
                message = "Kutija odgovara."
            elif verdict == "learned" and all(crop_problems):
                message = "Artikal prihvaćen; slike nisu dovoljno dobre za učenje, naučiće ga sljedeći put."
            good = [sample_id for sample_id, problem in zip(self._placed_sample_ids, crop_problems) if not problem]
            if not self._waive_taken and not self._mixed_box:
                index = self._reference_take_index()
                if index is not None and not self._reference_problem(self._taken_items[index]):
                    self.store.mark_taken_reference(self._taken_sample_ids.get(index))
                    good.append(self._taken_sample_ids.get(index))
            self._archive(good, verdict)
            self.store.prune(self.product_code, references_per_camera())
            if not too_big:
                # Prevelik artikal se ne uči: inače bi granica rasla sa svakom podmetnutom većom flašom.
                self._remember_sizes(product_code, self._measured_sizes)
            self._finish("accepted", verdict, message)
            self._note_accepted()
            self._return_unscanned(self._leftover_takes(self._scan_takes, self.last_taken_index))
            self._scan_takes = []

    def step(self) -> None:
        with self._lock:
            if self.capture is not None:
                # Osoblje snima artikal: obična prodaja (zona A, alarmi) stoji dok snimanje traje.
                self.capture.step(time.monotonic())
                if self.capture.state == "done":
                    self._end_capture()
                return
            started = time.monotonic()
            self._watch_zone_a()
            self._check_zone_a(time.monotonic())
            self.zone_a_ms = self.zone_a_ms * 0.9 + (time.monotonic() - started) * 100
            if self._pending_until is not None and time.monotonic() > self._pending_until and not self.labels_missing:
                self._pending_until = None
                self._finish("rejected", "not_taken", "Kamera nije vidjela da je artikal uzet iz zone A. Vratite ga i pokušajte ponovo.")
            started = time.monotonic()
            self._watch_zone_b()
            self.zone_b_ms = self.zone_b_ms * 0.9 + (time.monotonic() - started) * 100
