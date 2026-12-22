import os
import json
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
    try:
        camera_index = int(os.getenv("CAMERA_INDEX", "0"))
    except ValueError as exc:
        raise ValueError("CAMERA_INDEX must be an integer from 0 to 20.") from exc
    if not 0 <= camera_index <= 20:
        raise ValueError("CAMERA_INDEX must be between 0 and 20.")
    return {
        "server_url": os.getenv("SERVER_URL", "http://127.0.0.1:8000").rstrip("/"),
        "client_code": os.getenv("CLIENT_CODE", code).strip(),
        "client_token": os.getenv("CLIENT_TOKEN", token).strip(),
        "camera_index": camera_index,
    }


class CameraClient:
    def __init__(self, config, status_callback, preview_callback):
        self.config = config
        self.status_callback = status_callback
        self.preview_callback = preview_callback
        self.running = threading.Event()
        self.stop_event = threading.Event()
        self.stop_event.set()
        self.capture = None
        self.websocket = None
        self.frame_queue = Queue(maxsize=2)
        self.lock = threading.Lock()
        self.reconnect_attempt = 0

    def set_status(self, connection=None, camera=None, streaming=None, detection=None):
        self.status_callback(connection, camera, streaming, detection)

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
        if self.running.is_set():
            return
        self.running.set()
        self.stop_event.clear()
        self.set_status(connection="Connecting", camera="Starting", streaming="Waiting")
        threading.Thread(target=self.capture_loop, daemon=True).start()
        threading.Thread(target=self.websocket_loop, daemon=True).start()

    def stop(self):
        self.running.clear()
        self.stop_event.set()
        self.set_status(connection="Disconnected", camera="Stopped", streaming="Stopped")

    def _retry_delay(self):
        delay = min(20, 2 ** min(self.reconnect_attempt, 4))
        self.reconnect_attempt += 1
        return delay

    def capture_loop(self):
        capture = None
        try:
            try:
                capture = cv2.VideoCapture(self.config["camera_index"], cv2.CAP_DSHOW)
            except cv2.error:
                capture = cv2.VideoCapture(self.config["camera_index"])
            if not capture.isOpened():
                capture.release()
                capture = cv2.VideoCapture(self.config["camera_index"])
            if not capture.isOpened():
                capture.release()
                self.set_status(
                    camera=(
                        "Unavailable - check Settings > Privacy & security > Camera, "
                        "allow desktop apps, and verify CAMERA_INDEX"
                    )
                )
                return

            with self.lock:
                self.capture = capture
            self.set_status(camera="Running")
            while self.running.is_set():
                ok, frame = capture.read()
                if not ok:
                    self.set_status(camera="No frame - check camera connection/permissions")
                    if not self.stop_event.wait(0.5):
                        continue
                    break

                preview = cv2.resize(frame, (640, 360))
                preview_rgb = cv2.cvtColor(preview, cv2.COLOR_BGR2RGB)
                self.preview_callback(Image.fromarray(preview_rgb))

                encoded_ok, jpeg = cv2.imencode(
                    ".jpg", preview, [cv2.IMWRITE_JPEG_QUALITY, 65]
                )
                if encoded_ok:
                    try:
                        self.frame_queue.put_nowait(jpeg.tobytes())
                    except Full:
                        try:
                            self.frame_queue.get_nowait()
                        except Empty:
                            pass
                        try:
                            self.frame_queue.put_nowait(jpeg.tobytes())
                        except Full:
                            pass
                self.stop_event.wait(0.5)
        except Exception as exc:
            self.set_status(camera=f"Camera error: {exc}")
        finally:
            if capture is not None:
                try:
                    capture.release()
                finally:
                    with self.lock:
                        if self.capture is capture:
                            self.capture = None
            if not self.running.is_set():
                self.set_status(camera="Stopped")

    def websocket_loop(self):
        while self.running.is_set():
            connection = None
            base_url = self.config["server_url"]
            ws_url = base_url.replace("https://", "wss://").replace("http://", "ws://")
            ws_url += (
                f"/ws/cameras/{self.config['client_code']}?"
                f"token={requests.utils.quote(self.config['client_token'], safe='')}"
            )
            try:
                if not self.register():
                    if not self.stop_event.wait(self._retry_delay()):
                        continue
                    break
                connection = websocket.create_connection(ws_url, timeout=8)
                connection.settimeout(0.1)
                with self.lock:
                    self.websocket = connection
                self.reconnect_attempt = 0
                self.set_status(connection="Connected", streaming="Streaming")
                while self.running.is_set():
                    try:
                        frame = self.frame_queue.get(timeout=0.5)
                        connection.send_binary(frame)
                    except Empty:
                        pass
                    self.send_heartbeat(connection)
                    try:
                        message = connection.recv()
                        if isinstance(message, str):
                            self._handle_server_message(message)
                    except websocket.WebSocketTimeoutException:
                        pass
            except Exception as exc:
                if self.running.is_set():
                    self.set_status(
                        connection=f"Reconnecting: {str(exc)[:160]}",
                        streaming="Reconnecting",
                    )
            finally:
                with self.lock:
                    if self.websocket is connection:
                        self.websocket = None
                try:
                    if connection is not None:
                        connection.close()
                except Exception:
                    pass
            if self.running.is_set():
                self.stop_event.wait(self._retry_delay())
        self.set_status(connection="Disconnected", streaming="Stopped")

    def _handle_server_message(self, message):
        try:
            payload = json.loads(message)
        except ValueError:
            return
        if payload.get("type") == "detection":
            candidate = payload.get("candidate") or {}
            name = candidate.get("name", "Possible match")
            score = candidate.get("similarity")
            details = f"Potential match: {name}"
            if score is not None:
                details += f" ({float(score):.3f})"
            self.set_status(detection=details)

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
        self.root.geometry("800x700")
        self.root.minsize(640, 500)
        self.status_updates = Queue()
        self.preview_updates = Queue(maxsize=1)
        self.config = None

        try:
            self.config = ensure_camera_config()
        except (OSError, ValueError) as exc:
            self.config_error = str(exc)
            self.config = {
                "server_url": "Not configured",
                "client_code": "Not configured",
                "client_token": "",
                "camera_index": 0,
            }

        tk.Label(self.root, text="Attend Vision Camera Client",
                 font=("Segoe UI", 16, "bold")).pack(pady=(10, 4))
        tk.Label(self.root, text=f"Client Code: {self.config['client_code']}").pack()
        self.server_label = tk.Label(self.root, text=f"Server: {self.config['server_url']}")
        self.server_label.pack()

        status_frame = tk.LabelFrame(self.root, text="Status", padx=10, pady=8)
        status_frame.pack(fill="x", padx=20, pady=10)
        self.connection_label = tk.Label(status_frame, text="Server connection: Not connected")
        self.connection_label.pack(anchor="w")
        self.camera_label = tk.Label(status_frame, text="Camera: Stopped")
        self.camera_label.pack(anchor="w")
        self.streaming_label = tk.Label(status_frame, text="Streaming indicator: Stopped")
        self.streaming_label.pack(anchor="w")
        self.detection_label = tk.Label(status_frame, text="Detection status: Waiting")
        self.detection_label.pack(anchor="w")

        button_frame = tk.Frame(self.root)
        button_frame.pack(fill="x", padx=20, pady=(0, 8))
        self.start_button = tk.Button(
            button_frame,
            text="Start camera and streaming",
            command=self.start,
            width=24,
            height=2,
            bg="#176b3a",
            fg="white",
            activebackground="#218c4e",
        )
        self.start_button.pack(side="left", padx=(0, 10))
        self.stop_button = tk.Button(
            button_frame,
            text="Stop",
            command=self.stop,
            width=12,
            height=2,
            state="disabled",
            bg="#8b2525",
            fg="white",
            activebackground="#ad3333",
        )
        self.stop_button.pack(side="left")

        preview_frame = tk.Frame(
            self.root,
            width=640,
            height=360,
            bg="#111111",
            highlightthickness=1,
            highlightbackground="#39434d",
        )
        preview_frame.pack(fill="both", expand=True, padx=20, pady=(0, 12))
        preview_frame.pack_propagate(False)
        self.preview_label = tk.Label(
            preview_frame,
            text="Camera preview will appear here",
            bg="#111111",
            fg="#dddddd",
            font=("Segoe UI", 12),
        )
        self.preview_label.pack(fill="both", expand=True)

        self.client = None
        if not hasattr(self, "config_error"):
            self.client = CameraClient(
                self.config,
                status_callback=self.update_status,
                preview_callback=self.update_preview,
            )
        else:
            self.connection_label.config(text=f"Configuration error: {self.config_error}")
            self.start_button.config(state="disabled")

        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.after(50, self.poll_updates)

    def update_status(self, connection=None, camera=None, streaming=None, detection=None):
        self.status_updates.put({
            "connection": connection,
            "camera": camera,
            "streaming": streaming,
            "detection": detection,
        })

    def update_preview(self, image):
        try:
            self.preview_updates.put_nowait(image)
        except Full:
            try:
                self.preview_updates.get_nowait()
            except Empty:
                pass
            try:
                self.preview_updates.put_nowait(image)
            except Full:
                pass

    def poll_updates(self):
        while True:
            try:
                status = self.status_updates.get_nowait()
            except Empty:
                break
            if status["connection"] is not None:
                self.connection_label.config(
                    text=f"Server connection: {status['connection']}"
                )
            if status["camera"] is not None:
                self.camera_label.config(text=f"Camera: {status['camera']}")
            if status["streaming"] is not None:
                self.streaming_label.config(
                    text=f"Streaming indicator: {status['streaming']}"
                )
            if status["detection"] is not None:
                self.detection_label.config(
                    text=f"Detection status: {status['detection']}"
                )

        try:
            image = self.preview_updates.get_nowait()
        except Empty:
            image = None
        if image is not None:
            photo = ImageTk.PhotoImage(image)
            self.preview_label.config(image=photo, text="")
            self.preview_label.image = photo

        if self.root.winfo_exists():
            self.root.after(50, self.poll_updates)

    def start(self):
        if self.client is None:
            return
        self.start_button.config(state="disabled")
        self.stop_button.config(state="normal")
        self.client.start()

    def stop(self):
        if self.client is not None:
            self.client.stop()
        self.start_button.config(state="normal")
        self.stop_button.config(state="disabled")

    def close(self):
        if self.client is not None:
            self.client.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    CameraWindow().run()
