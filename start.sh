#!/bin/sh
# The API listens only inside the container; the web app is the public face on $PORT.
#
# Demo mode (no key): the model's answers are replayed from demo/recording.jsonl, so only the recorded
# examples run. Live mode starts as soon as LH_LLM_API_KEY is set (a secret on the hosting service):
# any request goes to the real model, the recorded examples still answer for free from the recording,
# and a password (LH_UI_PASSWORD) is required, so strangers cannot use up the free daily quota.
set -e
if [ -n "$LH_LLM_API_KEY" ]; then
    if [ -z "$LH_UI_PASSWORD" ]; then
        echo "Live mode needs LH_UI_PASSWORD: without it anyone could spend the model quota." >&2
        exit 1
    fi
    unset LH_LLM_REPLAY
    mkdir -p runs
    [ -f runs/answers.jsonl ] || cp demo/recording.jsonl runs/answers.jsonl
    export LH_LLM_RECORD=runs/answers.jsonl LH_LLM_CACHE=true
    echo "Live mode: model $LH_LLM_MODEL"
fi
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
