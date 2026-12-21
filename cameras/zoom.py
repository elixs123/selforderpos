"""Zumiranje Hikvision kamere sa motornim objektivom (ISAPI) i slika sa ucrtanom zonom.
Upotreba (na serveru): .venv/bin/python cameras/zoom.py A3 snimi | A3 zoom 700 | A3 odzum 700 | A3 fokus [bez-slike]
Viewer kamera na Macu (kamere.py) ga poziva preko SSH-a za tipke + i - (zum) i F (fokus).
Korisnik i lozinka se čitaju iz .env samo u memoriju."""
import os
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path.home() / "Desktop/selforderpos"
sys.path.insert(0, str(ROOT / "cameras"))
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)
os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")

import cv2
from dotenv import load_dotenv

from config import build_rtsp_url
from disable_osd import opener
from zones import load_zones, outline

load_dotenv(ROOT / ".env")
NAME, ACTION = sys.argv[1], sys.argv[2]
HOST = os.environ[f"CAM_{NAME}_HOST"]
USER, PASSWORD = os.environ["CAM_USER"], os.environ["CAM_PASSWORD"]
client = opener(HOST, USER, PASSWORD)


def put(path: str, body: str) -> None:
    request = urllib.request.Request(f"http://{HOST}{path}", data=body.encode(), method="PUT")
    request.add_header("Content-Type", "application/xml")
    client.open(request, timeout=10).read()


def zoom(speed: int, milliseconds: int) -> None:
    put("/ISAPI/PTZCtrl/channels/1/continuous", f"<PTZData><pan>0</pan><tilt>0</tilt><zoom>{speed}</zoom></PTZData>")
    time.sleep(milliseconds / 1000)
    put("/ISAPI/PTZCtrl/channels/1/continuous", "<PTZData><pan>0</pan><tilt>0</tilt><zoom>0</zoom></PTZData>")


def focus() -> None:
    for path in ("/ISAPI/PTZCtrl/channels/1/onepushfoucs/start", "/ISAPI/PTZCtrl/channels/1/onepushfocus/start"):
        try:
            put(path, "")
            return
        except urllib.error.HTTPError:
            continue


def snapshot() -> None:
    capture = cv2.VideoCapture(build_rtsp_url(HOST, USER, PASSWORD, "101"), cv2.CAP_FFMPEG)
    frame = None
    for _ in range(8):
        ok, image = capture.read()
        if ok:
            frame = image
    if frame is None:
        print("nema slike")
        return
    height, width = frame.shape[:2]
    zone = load_zones().get(NAME)
    if zone is not None:
        cv2.polylines(frame, [outline(zone, width, height)], True, (0, 255, 0), 4)
    cv2.imwrite(f"/tmp/zoom_{NAME}.jpg", cv2.resize(frame, (1280, round(1280 * height / width))))
    print(f"slika /tmp/zoom_{NAME}.jpg ({width}x{height})")


if ACTION == "zoom":
    zoom(60, int(sys.argv[3]))
    time.sleep(0.5)
    focus()
elif ACTION == "odzum":
    zoom(-60, int(sys.argv[3]))
    time.sleep(0.5)
    focus()
elif ACTION == "fokus":
    focus()
if "bez-slike" not in sys.argv:
    snapshot()
