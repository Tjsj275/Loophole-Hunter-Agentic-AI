#!/bin/sh
# The API listens only inside the container; the web app is the public face on $PORT.
set -e
uvicorn lh.api.app:app --host 127.0.0.1 --port 8000 &
python - <<'PY'
import time, httpx
for _ in range(120):
    try:
        httpx.get("http://127.0.0.1:8000/health", timeout=2)
        break
    except httpx.HTTPError:
        time.sleep(1)
PY
exec streamlit run src/lh/ui/app.py --server.port "${PORT:-8501}" --server.address 0.0.0.0 \
    --server.headless true --browser.gatherUsageStats false
