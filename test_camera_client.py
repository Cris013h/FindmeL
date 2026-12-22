import threading
import time
import unittest
from unittest.mock import Mock, patch

import cv2
import numpy as np
import requests
import websocket

import main


class FakeCapture:
    instances = []

    def __init__(self, *args):
        self.released = False
        self.instances.append(self)

    def isOpened(self):
        return True

    def read(self):
        return True, np.zeros((24, 32, 3), dtype=np.uint8)

    def release(self):
        self.released = True


def make_client(statuses=None, previews=None):
    return main.CameraClient(
        {
            "server_url": "http://127.0.0.1:8000",
            "client_code": "CAM-TEST",
            "client_token": "test-token-with-enough-length",
            "camera_index": 0,
        },
        status_callback=lambda *values: statuses.append(values) if statuses is not None else None,
        preview_callback=lambda image: previews.append(image) if previews is not None else None,
    )


class CameraClientTests(unittest.TestCase):
    def test_capture_updates_preview_and_releases_camera_on_stop(self):
        statuses, previews = [], []
        client = make_client(statuses, previews)
        client.running.set()
        client.stop_event.clear()

        with patch.object(main.cv2, "VideoCapture", FakeCapture):
            worker = threading.Thread(target=client.capture_loop)
            worker.start()
            deadline = time.monotonic() + 2
            while len(previews) < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
            client.stop()
            worker.join(timeout=2)

        self.assertFalse(worker.is_alive())
        self.assertGreaterEqual(len(previews), 2)
        self.assertIsInstance(previews[0], main.Image.Image)
        self.assertFalse(client.running.is_set())
        self.assertTrue(FakeCapture.instances[-1].released)
        self.assertIn("Stopped", [status[1] for status in statuses if status[1]])

    def test_registration_connection_error_is_reported(self):
        statuses = []
        client = make_client(statuses=statuses)
        with patch.object(main.requests, "post", side_effect=requests.ConnectionError("offline")):
            self.assertFalse(client.register())
        self.assertIn("Server unavailable", statuses[-1][0])

    def test_websocket_retries_after_connection_failure(self):
        statuses = []
        client = make_client(statuses=statuses)
        client.running.set()
        client.stop_event.clear()
        connected = threading.Event()

        class ConnectedSocket:
            def settimeout(self, _timeout):
                pass

            def recv(self):
                raise websocket.WebSocketTimeoutException()

            def close(self):
                pass

            def send(self, _message):
                pass

        response = Mock(ok=True)
        with patch.object(main.requests, "post", return_value=response), patch.object(
            main.websocket,
            "create_connection",
            side_effect=[OSError("server restarting"), ConnectedSocket()],
        ) as create_connection:
            original_set_status = client.set_status

            def track_status(**kwargs):
                original_set_status(**kwargs)
                if kwargs.get("connection") == "Connected":
                    connected.set()

            client.set_status = track_status
            worker = threading.Thread(target=client.websocket_loop)
            worker.start()
            self.assertTrue(connected.wait(timeout=4))
            client.stop()
            worker.join(timeout=2)

        self.assertFalse(worker.is_alive())
        self.assertGreaterEqual(create_connection.call_count, 2)


if __name__ == "__main__":
    unittest.main()
