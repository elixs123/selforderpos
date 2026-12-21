import json
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from urllib.parse import quote

POLL_SECONDS = 0.15
NEW_SALE_QUIET_SECONDS = 1.0
POLL_TIMEOUT = 1.5
ACTION_TIMEOUT = 8.0
CLIP_TIMEOUT = 20.0
OFFLINE_AFTER = 3


class RemoteError(Exception):
    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Outcome:
    number: int
    kind: str
    verdict: str
    barcode: str
    product_code: str | None
    message: str


def normalize_url(url: str) -> str:
    url = url.strip().rstrip("/")
    return url if url.startswith(("http://", "https://")) else f"http://{url}"


class RemoteGuard:
    remote = True

    def __init__(self, url: str, token: str) -> None:
        self.url = normalize_url(url)
        self.token = token
        self.state = "learning"
        self.message = "Spajam se na server kamera…"
        self.busy = False
        self.unscanned = 0
        self.zone_a_left = 0
        self.alert = False
        self.held_message = ""
        self.holding = False
        self.checking = False
        self.labels_required = 0
        self.outcome: Outcome | None = None
        self.online = False
        self.camera_statuses: dict[str, str] = {}
        self.unscanned_guess = ""
        self.counter_problem = ""
        self.tamper_problems: dict[str, str] = {}
        self._boot: str | None = None
        self._offset = 0
        self._number = 0
        self._failures = 0
        self._barcode = ""
        self._product_code: str | None = None
        self._running = False
        self._held_quiet_until = 0.0
        self._lock = threading.Lock()

    def start(self) -> None:
        self._running = True
        threading.Thread(target=self._poll, daemon=True).start()

    def stop(self) -> None:
        self._running = False

    def scan(self, barcode: str, product_code: str | None, product_name: str | None, weighed: bool = False) -> bool:
        self._barcode, self._product_code = barcode, product_code
        try:
            data = self._request("POST", "/scan", {"barcode": barcode, "product_code": product_code, "product_name": product_name, "weighed": weighed}, ACTION_TIMEOUT)
        except RemoteError as error:
            self._fail(error, immediately=True)
            return False
        self._apply(data)
        return bool(data.get("ok"))

    def ping(self) -> str:
        try:
            data = self._request("GET", "/state", None, POLL_TIMEOUT * 2)
        except RemoteError as error:
            if error.status == 401:
                return "server odgovara, ali CAM_SERVER_TOKEN nije isti kao na serveru."
            return f"server nije dostupan ({error})."
        cameras = data.get("cameras") or {}
        names = ", ".join(f"{name} {info.get('status')}" for name, info in cameras.items()) or "nema podataka o kamerama"
        zone = "zona A spremna" if data.get("zone_a_ready", True) else f"zona A nije spremna ({data.get('zone_a_reason')})"
        return f"server radi, stanje: {data.get('state')}. Kamere: {names}. {zone}."

    def cancel(self) -> None:
        threading.Thread(target=self._send_quietly, args=("/cancel",), daemon=True).start()

    def new_sale(self) -> None:
        # Odgovor na upit poslan prije /new_sale još nosi staru poruku 'artikal u ruci'; ne prikazuj je kratko vrijeme.
        with self._lock:
            self.held_message = ""
            self._held_quiet_until = time.monotonic() + NEW_SALE_QUIET_SECONDS
        threading.Thread(target=self._send_quietly, args=("/new_sale",), daemon=True).start()

    def approve(self, learn: bool = False) -> None:
        try:
            self._apply(self._request("POST", "/approve", {"learn": learn}, ACTION_TIMEOUT))
        except RemoteError:
            with self._lock:
                self._number += 1
                self._offset += 1
                self.outcome = Outcome(self._number, "accepted", "staff", self._barcode, self._product_code, "Osoblje je odobrilo artikal.")

    def forgive_unscanned(self) -> None:
        try:
            self._apply(self._request("POST", "/forgive", {}, ACTION_TIMEOUT))
        except RemoteError as error:
            self._fail(error)

    def record_clip(self, reason: str) -> None:
        def send() -> None:
            try:
                self._request("POST", "/clip", {"reason": reason}, ACTION_TIMEOUT)
            except RemoteError:
                pass

        threading.Thread(target=send, daemon=True).start()

    def latest(self, name: str, width: int | None = None):
        """Trenutna slika kamere sa servera (za ekran prema kupcu); None ako je nema. width: manja slika, brži prenos."""
        import cv2
        import numpy as np

        query = f"?w={width}" if width else ""
        request = urllib.request.Request(self.url + f"/frame/{name}{query}", headers={"X-Token": self.token})
        try:
            with urllib.request.urlopen(request, timeout=POLL_TIMEOUT) as response:
                data = response.read()
        except (urllib.error.URLError, OSError, ValueError):
            return None
        return cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)

    def record_event(self, kind: str) -> None:
        def send() -> None:
            try:
                self._request("POST", "/event", {"kind": kind}, ACTION_TIMEOUT)
            except RemoteError:
                pass

        threading.Thread(target=send, daemon=True).start()

    def report(self, day: str) -> dict[str, int]:
        return dict(self._request("GET", f"/report/{day}", None, ACTION_TIMEOUT).get("events") or {})

    def reference_products(self) -> list[dict]:
        return list(self._request("GET", "/references", None, ACTION_TIMEOUT).get("products") or [])

    def reference_images(self, product_code: str) -> list[dict]:
        return list(self._request("GET", f"/references/{quote(product_code, safe='')}", None, ACTION_TIMEOUT).get("images") or [])

    def reference_crop(self, sample_id: int) -> bytes | None:
        request = urllib.request.Request(self.url + f"/sample/{int(sample_id)}", headers={"X-Token": self.token})
        try:
            with urllib.request.urlopen(request, timeout=ACTION_TIMEOUT) as response:
                return response.read()
        except (urllib.error.URLError, OSError, ValueError):
            return None

    def delete_reference(self, sample_id: int) -> bool:
        return bool(self._request("POST", "/references/delete", {"id": int(sample_id)}, ACTION_TIMEOUT).get("ok"))

    def start_capture(self, barcode: str, product_code: str | None, product_name: str | None) -> dict:
        body = {"barcode": barcode, "product_code": product_code, "product_name": product_name}
        return dict(self._request("POST", "/capture/start", body, ACTION_TIMEOUT))

    def capture_status(self) -> dict:
        return dict(self._request("GET", "/capture", None, ACTION_TIMEOUT))

    def stop_capture(self) -> dict:
        return dict(self._request("POST", "/capture/stop", {}, ACTION_TIMEOUT))

    def capture_preview(self) -> bytes | None:
        request = urllib.request.Request(self.url + "/capture/preview", headers={"X-Token": self.token})
        try:
            with urllib.request.urlopen(request, timeout=POLL_TIMEOUT) as response:
                return response.read()
        except (urllib.error.URLError, OSError, ValueError):
            return None

    def problem_report(self, days: int = 7) -> str:
        request = urllib.request.Request(self.url + f"/problem_report/{int(days)}", headers={"X-Token": self.token})
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.read().decode("utf-8")

    def archive_products(self) -> list[dict]:
        return list(self._request("GET", "/archive", None, ACTION_TIMEOUT).get("products") or [])

    def archive_images(self, product_code: str) -> list[dict]:
        return list(self._request("GET", f"/archive/{quote(product_code, safe='')}", None, ACTION_TIMEOUT).get("images") or [])

    def archive_crop(self, image_id: int) -> bytes | None:
        request = urllib.request.Request(self.url + f"/archive_image/{int(image_id)}", headers={"X-Token": self.token})
        try:
            with urllib.request.urlopen(request, timeout=ACTION_TIMEOUT) as response:
                return response.read()
        except (urllib.error.URLError, OSError, ValueError):
            return None

    def clip_list(self) -> list[dict]:
        return list(self._request("GET", "/clips", None, ACTION_TIMEOUT).get("clips") or [])

    def clip_file(self, name: str) -> bytes | None:
        request = urllib.request.Request(self.url + f"/clip_file/{quote(name)}", headers={"X-Token": self.token})
        try:
            with urllib.request.urlopen(request, timeout=CLIP_TIMEOUT) as response:
                return response.read()
        except (urllib.error.URLError, OSError, ValueError):
            return None

    def delete_archive_image(self, image_id: int) -> bool:
        return bool(self._request("POST", "/archive_delete", {"id": int(image_id)}, ACTION_TIMEOUT).get("ok"))

    def _send_quietly(self, path: str) -> None:
        try:
            self._apply(self._request("POST", path, {}, ACTION_TIMEOUT))
        except RemoteError:
            pass

    def _poll(self) -> None:
        while self._running:
            started = time.monotonic()
            try:
                self._apply(self._request("GET", "/state", None, POLL_TIMEOUT))
            except RemoteError as error:
                self._fail(error)
            time.sleep(max(0.0, POLL_SECONDS - (time.monotonic() - started)))

    def _request(self, method: str, path: str, body: dict | None, timeout: float) -> dict:
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            self.url + path, data=data, method=method,
            headers={"X-Token": self.token, "Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            raise RemoteError(str(error), error.code) from error
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise RemoteError(str(error)) from error

    def _apply(self, data: dict) -> None:
        with self._lock:
            boot = data.get("boot")
            if self._boot is not None and boot != self._boot:
                self._offset = self._number
            self._boot = boot
            self.state = str(data.get("state", "ready"))
            self.message = str(data.get("message", ""))
            self.busy = bool(data.get("busy"))
            self.unscanned = int(data.get("unscanned") or 0)
            self.zone_a_left = int(data.get("zone_a_left") or 0)
            self.alert = bool(data.get("alert"))
            self.held_message = "" if time.monotonic() < self._held_quiet_until else str(data.get("held") or "")
            self.holding = bool(data.get("holding"))
            self.checking = bool(data.get("checking"))
            self.labels_required = int(data.get("labels_required") or 0)
            self.unscanned_guess = str(data.get("guess") or "")
            self.counter_problem = str(data.get("counter_problem") or "")
            self.tamper_problems = {str(name): str(problem) for name, problem in (data.get("tamper") or {}).items()}
            if "cameras" in data:
                self.camera_statuses = {str(name): str((info or {}).get("status", "")) for name, info in (data.get("cameras") or {}).items()}
            raw = data.get("outcome")
            if raw:
                total = self._offset + int(raw["number"])
                if total > self._number:
                    self._number = total
                    self.outcome = Outcome(
                        total, str(raw["kind"]), str(raw["verdict"]), str(raw["barcode"]),
                        raw.get("product_code"), str(raw["message"]),
                    )
            self._failures = 0
            self.online = True

    def _fail(self, error: RemoteError, immediately: bool = False) -> None:
        with self._lock:
            self._failures = OFFLINE_AFTER if immediately else self._failures + 1
            if self._failures < OFFLINE_AFTER:
                return
            self.online = False
            self.busy = False
            self.unscanned = 0
            self.zone_a_left = 0
            self.alert = False
            self.held_message = ""
            self.holding = False
            self.checking = False
            self.state = "offline"
            self.message = "Pogrešan CAM_SERVER_TOKEN." if error.status == 401 else "Server kamera nije dostupan. Pozovite osoblje."
