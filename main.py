import os
import secrets
import threading
import time
import tkinter as tk
from pathlib import Path
from queue import Empty, Full, Queue

import cv2
import requests
import websocket
from PIL import Image, ImageTk
from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"


def read_env_file():
    values = {}
    if ENV_PATH.exists():
        for raw_line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            if "=" in raw_line and not raw_line.strip().startswith("#"):
                key, value = raw_line.split("=", 1)
                values[key.strip()] = value.strip()
    return values


def write_env_value(key, value):
    values = read_env_file()
    values[key] = value
    lines = [f"{name}={item}" for name, item in values.items()]
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")


def ensure_camera_config():
    load_dotenv(ENV_PATH)
    code = os.getenv("CLIENT_CODE", "").strip()
    token = os.getenv("CLIENT_TOKEN", "").strip()
    if not code:
        code = f"CAM-{secrets.token_hex(4).upper()}"
        write_env_value("CLIENT_CODE", code)
    if not token:
        token = secrets.token_urlsafe(32)
        write_env_value("CLIENT_TOKEN", token)
    load_dotenv(ENV_PATH, override=False)
    return {
        "server_url": os.getenv("SERVER_URL", "http://127.0.0.1:8000").rstrip("/"),
        "client_code": os.getenv("CLIENT_CODE", code).strip(),
        "client_token": os.getenv("CLIENT_TOKEN", token).strip(),
        "camera_index": int(os.getenv("CAMERA_INDEX", "0")),
    }


class CameraClient:
    def __init__(self, config, status_callback, preview_callback):
        self.config = config
        self.status_callback = status_callback
        self.preview_callback = preview_callback
        self.running = False
        self.capture = None
        self.websocket = None
        self.frame_queue = Queue(maxsize=2)
        self.lock = threading.Lock()
        self.reconnect_attempt = 0

    def set_status(self, connection=None, camera=None, streaming=None):
        self.status_callback(connection, camera, streaming)

    def register(self):
        url = f"{self.config['server_url']}/cameras/register"
        try:
            response = requests.post(url, json={
                "client_code": self.config["client_code"],
                "client_token": self.config["client_token"],
                "camera_index": self.config["camera_index"],
            }, timeout=10)
            if response.ok:
                self.set_status(connection="Registered")
                return True
            self.set_status(connection=f"Rejected: {response.status_code}")
            return False
        except requests.RequestException as exc:
            self.set_status(connection=f"Server unavailable: {exc}")
            return False

    def start(self):
        if self.running:
            return
        self.running = True
        if not self.register():
            self.running = False
            return
        threading.Thread(target=self.capture_loop, daemon=True).start()
        threading.Thread(target=self.websocket_loop, daemon=True).start()

    def stop(self):
        self.running = False
        with self.lock:
            websocket_instance = self.websocket
            self.websocket = None
        if websocket_instance is not None:
            try:
                websocket_instance.close()
            except Exception:
                pass
        if self.capture is not None:
            self.capture.release()
            self.capture = None
        self.set_status(connection="Disconnected", camera="Stopped", streaming="Stopped")

    def capture_loop(self):
        self.capture = cv2.VideoCapture(self.config["camera_index"], cv2.CAP_DSHOW)
        if not self.capture.isOpened():
            self.set_status(camera="Unavailable")
            self.running = False
            return
        self.set_status(camera="Running")
        while self.running:
            ok, frame = self.capture.read()
            if not ok:
                self.set_status(camera="Frame unavailable")
                time.sleep(0.5)
                continue
            preview = cv2.resize(frame, (640, 360))
            preview_rgb = cv2.cvtColor(preview, cv2.COLOR_BGR2RGB)
            preview_image = Image.fromarray(preview_rgb)
            self.preview_callback(preview_image)
            encoded_ok, jpeg = cv2.imencode(".jpg", preview, [cv2.IMWRITE_JPEG_QUALITY, 65])
            if encoded_ok:
                try:
                    self.frame_queue.put_nowait(jpeg.tobytes())
                except Full:
                    try:
                        self.frame_queue.get_nowait()
                        self.frame_queue.put_nowait(jpeg.tobytes())
                    except Exception:
                        pass
            time.sleep(0.5)
        if self.capture is not None:
            self.capture.release()
            self.capture = None

    def websocket_loop(self):
        while self.running:
            base_url = self.config["server_url"]
            ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://")
            ws_url += (
                f"/ws/cameras/{self.config['client_code']}?"
                f"token={requests.utils.quote(self.config['client_token'], safe='')}"
            )
            try:
                connection = websocket.create_connection(ws_url, timeout=8)
                with self.lock:
                    self.websocket = connection
                self.reconnect_attempt = 0
                self.set_status(connection="Connected", streaming="Streaming")
                while self.running:
                    try:
                        frame = self.frame_queue.get(timeout=0.5)
                        connection.send_binary(frame)
                    except Full:
                        pass
                    except Empty:
                        pass
                    except Exception:
                        break
                    self.send_heartbeat(connection)
            except Exception as exc:
                self.set_status(connection=f"Reconnecting: {exc}", streaming="Reconnecting")
                delay = min(20, 2 ** min(self.reconnect_attempt, 4))
                self.reconnect_attempt += 1
                time.sleep(delay)
            finally:
                with self.lock:
                    self.websocket = None
                try:
                    if "connection" in locals():
                        connection.close()
                except Exception:
                    pass
        self.set_status(connection="Disconnected", streaming="Stopped")

    def send_heartbeat(self, connection):
        now = getattr(self, "_last_heartbeat", 0)
        if time.monotonic() - now < 10:
            return
        try:
            connection.send('{"type":"heartbeat"}')
            self._last_heartbeat = time.monotonic()
        except Exception:
            raise


class CameraWindow:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("Attend Vision Camera Client")
        self.root.geometry("760x650")
        self.config = ensure_camera_config()

        tk.Label(self.root, text="Attend Vision Camera Client",
                 font=("Segoe UI", 16, "bold")).pack(pady=(12, 4))
        tk.Label(self.root, text=f"Client Code: {self.config['client_code']}").pack()
        self.server_label = tk.Label(self.root, text=f"Server: {self.config['server_url']}")
        self.server_label.pack()

        status_frame = tk.LabelFrame(self.root, text="Status", padx=10, pady=8)
        status_frame.pack(fill="x", padx=20, pady=10)
        self.connection_label = tk.Label(status_frame, text="Server connection: Not connected")
        self.connection_label.pack(anchor="w")
        self.camera_label = tk.Label(status_frame, text="Camera: Stopped")
        self.camera_label.pack(anchor="w")
        self.detection_label = tk.Label(status_frame, text="Detection status: Not implemented")
        self.detection_label.pack(anchor="w")
        self.streaming_label = tk.Label(status_frame, text="Streaming indicator: Stopped")
        self.streaming_label.pack(anchor="w")

        self.preview_label = tk.Label(
            self.root, text="Camera preview", width=640, height=360,
            bg="#111111", fg="#dddddd"
        )
        self.preview_label.pack(padx=20, pady=8)

        button_frame = tk.Frame(self.root)
        button_frame.pack(pady=8)
        tk.Button(button_frame, text="Start", command=self.start, width=14).pack(side="left", padx=6)
        tk.Button(button_frame, text="Stop", command=self.stop, width=14).pack(side="left", padx=6)

        self.client = CameraClient(
            self.config,
            status_callback=self.update_status,
            preview_callback=self.update_preview,
        )
        self.root.protocol("WM_DELETE_WINDOW", self.close)

    def update_status(self, connection=None, camera=None, streaming=None):
        def apply():
            if connection is not None:
                self.connection_label.config(text=f"Server connection: {connection}")
            if camera is not None:
                self.camera_label.config(text=f"Camera: {camera}")
            if streaming is not None:
                self.streaming_label.config(text=f"Streaming indicator: {streaming}")
        self.root.after(0, apply)

    def update_preview(self, image):
        photo = ImageTk.PhotoImage(image)
        def apply():
            self.preview_label.config(image=photo, text="")
            self.preview_label.image = photo
        self.root.after(0, apply)

    def start(self):
        threading.Thread(target=self.client.start, daemon=True).start()

    def stop(self):
        self.client.stop()

    def close(self):
        self.client.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    CameraWindow().run()
