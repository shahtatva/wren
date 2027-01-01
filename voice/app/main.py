import asyncio
import logging
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import allowed_origins
from app.auth_routes import router as auth_router
from app.jobs_routes import router as jobs_router
from app.knows_routes import router as knows_router
from app.memory.session_end import sweep_forever
from app.routes import router

# The app's own INFO lines (one per turn, one per retrieval) next to uvicorn's.
_app_log = logging.getLogger("app")
if not _app_log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    _app_log.addHandler(_handler)
    _app_log.setLevel(logging.INFO)



@asynccontextmanager
async def lifespan(app: FastAPI):
    """Session-end extraction sweeps in the background for as long as the server runs."""
    sweeping = asyncio.create_task(sweep_forever(app))
    try:
        yield
    finally:
        sweeping.cancel()
        with suppress(asyncio.CancelledError):
            await sweeping


app = FastAPI(title="Wren voice", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)  # no public map
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(allowed_origins()),
    allow_methods=["GET", "POST", "PATCH", "DELETE"],  # the "What Wren knows" and Practice pages read, correct and delete
    allow_headers=["content-type", "authorization"],
)
app.include_router(router)
app.include_router(auth_router)
app.include_router(knows_router)
app.include_router(jobs_router)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}
