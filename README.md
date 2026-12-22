# Attend Vision - Windows Camera Client

The client directory contains the camera-only Tkinter application. It does not
contain the database or face-recognition implementation.

## Windows setup
1. Install Python 3.11 and enable "Add Python to PATH".
2. Run `setup_windows.bat` once.
3. Copy `.env.example` to `.env`.
4. Set `SERVER_URL=http://<server-ip>:8000`.
5. Set a unique `CLIENT_CODE`, such as `CAM-001`.
6. Set a unique `CLIENT_TOKEN` of at least 16 characters.
7. Set `CAMERA_INDEX=0`.
8. Run `run_windows.bat`, then press Start.
