"""List the model ids a provider offers, using a settings file's base URL and key (never printed).

python tools/list_models.py .env.gemini
"""

import sys
from pathlib import Path

import httpx

from lh.core.settings import get_settings, use_env_file


def main() -> None:
    use_env_file(Path(sys.argv[1] if len(sys.argv) > 1 else ".env"))
    settings = get_settings()
    if not settings.llm_api_key:
        sys.exit("no LH_LLM_API_KEY in that file yet")
    key = settings.llm_api_key.get_secret_value()
    answer = httpx.get(f"{settings.llm_base_url.rstrip('/')}/models",
                       headers={"Authorization": f"Bearer {key}"}, timeout=30)  # fmt: skip
    if answer.status_code != 200:
        sys.exit(f"HTTP {answer.status_code}")  # the body may echo request details: not shown
    for model in sorted(m["id"] for m in answer.json()["data"]):
        print(model)


if __name__ == "__main__":
    main()
