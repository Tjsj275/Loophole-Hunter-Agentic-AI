"""The HTTP API: start a run, follow it, and make the human decisions it pauses for.

A run takes minutes (the attacker and the gates execute hundreds of scenarios), so it runs in the
background, one at a time: POST returns at once and GET shows the progress. Decisions (signing off
the business rules, approving a package) are checked before they are accepted; a refused decision
changes nothing. If LH_API_KEY is set, every request except /health must carry it as X-API-Key.

    uvicorn lh.api.app:app --port 8000
"""

import hmac
import logging
import shutil
from concurrent.futures import ThreadPoolExecutor
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from lh.core.settings import get_settings
from lh.llm.client import make_llm
from lh.workflow.engine import Workflow

log = logging.getLogger(__name__)


class NewRun(BaseModel):
    request: str = Field(min_length=3, max_length=2000)


class Decision(BaseModel):
    """At the rules pause: `approve` lists the rules signed off. At the approval pause: `verdict`."""

    model_config = ConfigDict(extra="forbid")

    by: str = Field(pattern=r"^EMP-\d+$")
    approve: list[str] | None = None
    verdict: Literal["approve", "reject", "modify"] | None = None
    reason: str = Field("", max_length=2000)
    request: str = Field("", max_length=2000)  # the modification wanted, with verdict "modify"


def create_app(flow: Workflow | None = None, api_key: str | None = None) -> FastAPI:
    settings = get_settings()
    if flow is None:
        flow = Workflow(make_llm(), production=_production(), fuzz_scenarios=settings.gate_fuzz_scenarios)
    if api_key is None and settings.api_key:
        api_key = settings.api_key.get_secret_value()
    worker = ThreadPoolExecutor(max_workers=1)  # one run at a time: one sandbox, free model tiers
    app = FastAPI(title="Loophole Hunter", version="0.1.0", description=__doc__)
    app.state.flow, app.state.worker = flow, worker

    def guard(x_api_key: str | None = Header(default=None)) -> None:
        if api_key and not (x_api_key and hmac.compare_digest(x_api_key.encode(), api_key.encode())):
            raise HTTPException(401, "missing or wrong X-API-Key")

    def advance(run_id: str) -> None:
        try:
            flow.resume(run_id)
        except Exception as exc:  # never leave a run looking RUNNING forever
            log.exception("run %s crashed", run_id)
            flow.fail(run_id, f"{type(exc).__name__}: {exc}")

    def found(run_id: str) -> dict:
        try:
            return flow.view(run_id)
        except LookupError:
            raise HTTPException(404, f"no run {run_id}") from None

    @app.get("/health")
    def health() -> dict:
        live = settings.llm_replay is None and settings.llm_provider != "mock"
        return {"status": "ok", "model": settings.llm_model, "demo": settings.demo, "live": live}

    @app.post("/runs", status_code=202, dependencies=[Depends(guard)])
    def start(body: NewRun) -> dict:
        if settings.demo:  # replayed answers fit only the company they were recorded in
            _restore(flow.production)
        run = flow.create(body.request)
        worker.submit(advance, run.run_id)
        return flow.view(run.run_id)

    @app.get("/runs", dependencies=[Depends(guard)])
    def runs() -> list[dict]:
        return flow.runs()

    @app.get("/runs/{run_id}", dependencies=[Depends(guard)])
    def run(run_id: str) -> dict:
        return found(run_id)

    @app.post("/runs/{run_id}/decision", status_code=202, dependencies=[Depends(guard)])
    def decide(run_id: str, body: Decision) -> dict:
        found(run_id)
        try:
            flow.decide(run_id, body.model_dump(exclude_none=True))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        worker.submit(advance, run_id)
        return flow.view(run_id)

    @app.get("/runs/{run_id}/audit", dependencies=[Depends(guard)])
    def audit(run_id: str) -> list[dict]:
        found(run_id)
        return [e for e in flow.audit.entries() if e["details"].get("run") == run_id]

    @app.get("/audit/verify", dependencies=[Depends(guard)])
    def verify() -> dict:
        problem = flow.audit.verify()
        return {"intact": problem is None, "problem": problem}

    return app


def _restore(production) -> None:
    """Demo mode: undo every approved change, so each visitor starts from the same company."""
    shutil.rmtree(production)
    shutil.copytree(get_settings().world_dir / "configs", production)


def _production():
    """In demo mode approved changes go to a copy, so the shipped company stays as it was."""
    settings = get_settings()
    if not settings.demo:
        return None
    copy = settings.runs_dir / "production"
    if not copy.exists():
        shutil.copytree(settings.world_dir / "configs", copy)
    return copy


_app: FastAPI | None = None


def __getattr__(name: str):  # `uvicorn lh.api.app:app` builds the app on first use, not on import
    global _app
    if name != "app":
        raise AttributeError(name)
    if _app is None:
        _app = create_app()
    return _app
