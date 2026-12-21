import hmac
import json
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

DEFAULT_PORT = 8765
MAX_BODY = 4096


def outcome_data(outcome) -> dict | None:
    if outcome is None:
        return None
    return {
        "number": outcome.number, "kind": outcome.kind, "verdict": outcome.verdict,
        "barcode": outcome.barcode, "product_code": outcome.product_code, "message": outcome.message,
    }


FRAME_WIDTH = 640


def frame_jpeg(guard, name: str, target: int = FRAME_WIDTH) -> bytes | None:
    """Trenutna slika kamere (smanjena) za ekran prema kupcu na kasi; oznaka 'Snimate se' traži manju (?w=320)."""
    import cv2

    frame = guard.latest(name) if hasattr(guard, "latest") else None
    if frame is None or not frame.size:
        return None
    height, width = frame.shape[:2]
    target = max(80, min(FRAME_WIDTH, target))
    if width > target:
        frame = cv2.resize(frame, (target, round(height * target / width)), interpolation=cv2.INTER_AREA)
    ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 75])
    return encoded.tobytes() if ok else None


def cameras_data(guard) -> dict:
    readers = getattr(guard, "readers", {})
    return {name: {"status": reader.status, "fps": round(reader.fps, 1)} for name, reader in readers.items()}


def snapshot(guard, boot: str) -> dict:
    return {
        "boot": boot, "state": guard.state, "message": guard.message, "busy": bool(guard.busy),
        "outcome": outcome_data(guard.outcome), "cameras": cameras_data(guard),
        "zone_a_ready": bool(getattr(guard, "zone_a_ready", True)),
        "unscanned": int(getattr(guard, "unscanned", 0)),
        "zone_a_left": int(getattr(guard, "zone_a_left", 0)),
        "alert": bool(getattr(guard, "alert", False)),
        "held": str(getattr(guard, "held_message", "")),
        "holding": bool(getattr(guard, "holding", False)),
        "guess": str(getattr(guard, "unscanned_guess", "")),
        "counter_problem": str(getattr(guard, "counter_problem", "")),
        "tamper": {str(name): str(problem) for name, problem in dict(getattr(guard, "tamper_problems", {})).items()},
        "checking": bool(getattr(guard, "checking", False)),
        "labels_required": int(getattr(guard, "labels_required", 0)),
        "zone_a_reason": guard.zone_a_waiting_reason() if hasattr(guard, "zone_a_waiting_reason") else "-",
        "count_status": guard.count_status() if hasattr(guard, "count_status") else {},
    }


class VisionHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        return

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        given = self.headers.get("X-Token", "").encode("utf-8")
        return hmac.compare_digest(given, self.server.token.encode("utf-8"))

    def _body(self) -> dict:
        try:
            length = min(int(self.headers.get("Content-Length") or 0), MAX_BODY)
            data = json.loads(self.rfile.read(length)) if length > 0 else {}
        except (ValueError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _send_jpeg(self, data: bytes, content_type: str = "image/jpeg") -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if not self._authorized():
            self._send(401, {"error": "token"})
        elif self.path == "/state":
            self._send(200, snapshot(self.server.guard, self.server.boot))
        elif self.path == "/references":
            self._send(200, {"products": self.server.guard.reference_products()})
        elif self.path.startswith("/references/"):
            code = unquote(self.path[len("/references/"):])
            self._send(200, {"images": self.server.guard.reference_images(code)})
        elif self.path == "/archive":
            self._send(200, {"products": self.server.guard.archive_products()})
        elif self.path.startswith("/archive/"):
            code = unquote(self.path[len("/archive/"):])
            self._send(200, {"images": self.server.guard.archive_images(code)})
        elif self.path.startswith("/archive_image/"):
            try:
                data = self.server.guard.archive_crop(int(self.path[len("/archive_image/"):]))
            except ValueError:
                data = None
            if data is None:
                self._send(404, {"error": "nema slike"})
            else:
                self._send_jpeg(data)
        elif self.path == "/clips":
            self._send(200, {"clips": self.server.guard.clip_list() if hasattr(self.server.guard, "clip_list") else []})
        elif self.path.startswith("/clip_file/"):
            data = (self.server.guard.clip_file(unquote(self.path[len("/clip_file/"):]))
                    if hasattr(self.server.guard, "clip_file") else None)
            if data is None:
                self._send(404, {"error": "nema snimka"})
            else:
                self._send_jpeg(data, "video/mp4")
        elif self.path == "/capture":
            self._send(200, self.server.guard.capture_status())
        elif self.path == "/capture/preview":
            data = self.server.guard.capture_preview()
            if data is None:
                self._send(404, {"error": "kamere zone B nemaju sliku"})
            else:
                self._send_jpeg(data)
        elif self.path.startswith("/problem_report/"):
            try:
                days = max(1, min(90, int(self.path[len("/problem_report/"):])))
            except ValueError:
                days = 7
            data = self.server.guard.problem_report(days).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif self.path.startswith("/sample/"):
            try:
                data = self.server.guard.reference_crop(int(self.path[len("/sample/"):]))
            except ValueError:
                data = None
            if data is None:
                self._send(404, {"error": "nema slike"})
            else:
                self._send_jpeg(data)
        elif self.path.startswith("/report/"):
            self._send(200, {"events": self.server.guard.report(self.path[len("/report/"):])})
        elif self.path.startswith("/frame/"):
            name, _, query = self.path[len("/frame/"):].partition("?")
            width = query[len("w="):] if query.startswith("w=") else ""
            data = frame_jpeg(self.server.guard, name, int(width) if width.isdigit() else FRAME_WIDTH)
            if data is None:
                self._send(404, {"error": "kamera nema sliku"})
            else:
                self._send_jpeg(data)
        else:
            self._send(404, {"error": "nepoznata adresa"})

    def do_POST(self) -> None:
        if not self._authorized():
            self._send(401, {"error": "token"})
            return
        guard = self.server.guard
        try:
            if self.path == "/scan":
                body = self._body()
                barcode = str(body.get("barcode") or "")
                if not barcode:
                    self._send(400, {"error": "nema barkoda"})
                    return
                code, name = body.get("product_code"), body.get("product_name")
                accepted = guard.scan(barcode, str(code) if code else None, str(name) if name else None, bool(body.get("weighed")))
                self._send(200, {**snapshot(guard, self.server.boot), "ok": bool(accepted)})
            elif self.path == "/cancel":
                guard.cancel()
                self._send(200, {**snapshot(guard, self.server.boot), "ok": True})
            elif self.path == "/approve":
                guard.approve(learn=bool(self._body().get("learn")))
                self._send(200, {**snapshot(guard, self.server.boot), "ok": True})
            elif self.path == "/new_sale":
                guard.new_sale()
                self._send(200, {**snapshot(guard, self.server.boot), "ok": True})
            elif self.path == "/forgive":
                guard.forgive_unscanned()
                self._send(200, {**snapshot(guard, self.server.boot), "ok": True})
            elif self.path == "/references/delete":
                try:
                    deleted = guard.delete_reference(int(self._body().get("id")))
                except (TypeError, ValueError):
                    deleted = False
                self._send(200, {"ok": deleted})
            elif self.path == "/capture/start":
                body = self._body()
                code, name = body.get("product_code"), body.get("product_name")
                self._send(200, guard.start_capture(str(body.get("barcode") or ""), str(code) if code else None,
                                                    str(name) if name else None))
            elif self.path == "/capture/stop":
                self._send(200, guard.stop_capture())
            elif self.path == "/archive_delete":
                try:
                    deleted = guard.delete_archive_image(int(self._body().get("id")))
                except (TypeError, ValueError):
                    deleted = False
                self._send(200, {"ok": deleted})
            elif self.path == "/event":
                guard.record_event(str(self._body().get("kind") or "dogadjaj"))
                self._send(200, {"ok": True})
            elif self.path == "/clip":
                if hasattr(guard, "record_clip"):
                    guard.record_clip(str(self._body().get("reason") or "alarm"))
                self._send(200, {"ok": True})
            else:
                self._send(404, {"error": "nepoznata adresa"})
        except Exception as error:
            self._send(500, {"error": str(error)})


class VisionServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], guard, token: str) -> None:
        super().__init__(address, VisionHandler)
        self.guard = guard
        self.token = token
        self.boot = uuid.uuid4().hex


def make_server(guard, token: str, host: str = "0.0.0.0", port: int = DEFAULT_PORT) -> VisionServer:
    if not token:
        raise ValueError("Upišite CAM_SERVER_TOKEN u .env.")
    return VisionServer((host, port), guard, token)
