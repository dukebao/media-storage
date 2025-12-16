# Media Storage

A tiny FastAPI web app to upload photos/videos from iPhone/Android to a Windows PC over Wi-Fi.


I am using python 3.11.9
## Run (Windows)
```powershell
py -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
uvicorn main:app --host 0.0.0.0 --port 8000
