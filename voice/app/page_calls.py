"""What the pages' own routes share (/knows and /jobs): who gets in, how an answer or a refusal is worded, and how dates
go out. Refusals are JSON {code, message}. What the owner wrote is never logged.
"""

import logging
from datetime import date, time
from uuid import UUID

from fastapi import HTTPException, Request, Response
from fastapi.responses import JSONResponse

from app import routes
from app.auth_routes import NOT_SAVED
from app.memory.live import Memory, MemoryOff
from app.runtime import get_runtime
from app.voice.identity import bearer_token

logger = logging.getLogger(__name__)

NOT_FOUND = "That isn't there anymore."
MEMORY_OFF = "Wren's memory is off right now. Try again later."
UNAVAILABLE = "I can't reach Wren's memory right now. Try again in a minute."


def when(day: date | None, at: time | None) -> dict:
    return {"next_date": day.isoformat() if day else None, "next_time": at.strftime("%H:%M") if at else None}


def refuse(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"code": code, "message": message})


async def admit(request: Request) -> tuple[UUID, Memory] | JSONResponse:
    """The caller and their memory, or the refusal to send. The same admission as POST /turn."""
    runtime = get_runtime(request.app)
    origin = request.headers.get("origin")
    if origin is not None and origin not in runtime.voice.allowed_origins:
        raise HTTPException(status_code=403, detail="origin not allowed")
    admitted = await routes.admit(
        runtime, bearer_token(request.headers.get("authorization")), request.client.host if request.client else None,
    )
    if isinstance(admitted, routes.Refusal):
        logger.info("refusing a page's call: %s", admitted.code)
        return refuse(routes.HTTP_STATUS[admitted.code], admitted.code, admitted.message("Try again in a minute."))
    return admitted.user_id, await runtime.memory.for_user(admitted.user_id)


async def answer(request: Request, name: str, work, *, write: bool = True) -> Response:
    """Admit the caller, then run work(user_id, memory). It returns the item to send (200), True for done
    with nothing to send (204), or None or False when the user has no such current row (404)."""
    caller = await admit(request)
    if isinstance(caller, JSONResponse):
        return caller
    user_id, memory = caller
    try:
        result = await work(user_id, memory)
    except MemoryOff:
        return refuse(503, "memory_off", MEMORY_OFF)
    except Exception as e:  # the route and the error's type only: a database error can quote the row it refused
        logger.warning("%s failed: %s", name, type(e).__name__)
        return refuse(503, "not_saved", NOT_SAVED) if write else refuse(503, "unavailable", UNAVAILABLE)
    if result is None or result is False:
        return refuse(404, "not_found", NOT_FOUND)
    if result is True:
        return Response(status_code=204)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})  # what Wren knows stays off the browser's disk
