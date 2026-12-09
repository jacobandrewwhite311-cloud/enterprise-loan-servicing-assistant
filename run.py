"""Start the PoC:  python run.py  [--port 8000]  ->  http://localhost:8000"""

import argparse
import os
import sys

import uvicorn

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.getenv("PORT", "8000")))
    ap.add_argument("--host", default=os.getenv("HOST", "127.0.0.1"))
    ap.add_argument("--no-access-log", action="store_true", help="disable per-request logging (load tests)")
    a = ap.parse_args()
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "backend"))
    uvicorn.run("app.main:app", host=a.host, port=a.port, app_dir="backend", log_level="info", access_log=not a.no_access_log)
