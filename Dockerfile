# Loophole Hunter: the API and the web app in one container (Render's free tier runs one service).
#
# Stage 1 builds Voltaro's database from the seed. The generator and the answer key
# (tools/, eval/, docs/WORLD_SPEC.md) stay in that stage: the final image never contains them.
FROM python:3.13-slim AS world
WORKDIR /build
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir -e . faker==40.63.0
COPY world ./world
COPY tools ./tools
COPY eval ./eval
COPY docs ./docs
RUN python tools/generate_world.py

# Stage 2: only what the agents may see, plus the app.
FROM python:3.13-slim
ENV PYTHONUNBUFFERED=1 \
    LH_DEMO=true \
    LH_LLM_REPLAY=demo/recording.jsonl \
    LH_LOG_JSON=true
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir -e . && useradd --create-home app
COPY world/configs ./world/configs
COPY world/documents ./world/documents
COPY world/enterprise_repo ./world/enterprise_repo
COPY world/glossary.yaml world/manifest.yaml ./world/
COPY --from=world /build/world/data/enterprise.db ./world/data/enterprise.db
COPY demo ./demo
COPY start.sh ./
RUN mkdir -p runs && chown -R app:app /app
USER app
EXPOSE 8501
CMD ["sh", "start.sh"]
