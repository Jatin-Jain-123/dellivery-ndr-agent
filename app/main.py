"""FastAPI entry point: routes, static pages, background loops."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import agent, db, nlu_llm, poller
from .config import settings
from .pii import mask_for_log
from .routes import chat, eval as eval_routes, ops
from .tms import client_for


class PIIFilter(logging.Filter):
    """Masks phones, emails and digits in the message and in any exception traceback."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        if record.exc_info:
            rendered += "\n" + logging.Formatter().formatException(record.exc_info)
            record.exc_info = None
            record.exc_text = None
        if record.stack_info:
            rendered += "\n" + record.stack_info
            record.stack_info = None
        record.msg = mask_for_log(rendered)
        record.args = None
        return True


SECRET_PATH_RX = re.compile(r"(/c/|/api/chat/)[^/?\s\"]+")
SECRET_QUERY_RX = re.compile(r"((?:^|[?&])(?:token|key|api_key|tms_api_key)=)[^&\s\"]*", re.I)


def redact_path(path: str) -> str:
    return SECRET_QUERY_RX.sub(r"\1[REDACTED]", SECRET_PATH_RX.sub(r"\1[TOKEN]", path))


class AccessLogFilter(logging.Filter):
    """uvicorn's access log has its own handler: strip customer chat tokens and token query strings from paths."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) >= 3:
            args = list(record.args)
            args[2] = redact_path(str(args[2]))
            record.args = tuple(args)
        return True


def _setup_logging() -> None:
    handler = logging.StreamHandler()
    handler.addFilter(PIIFilter())
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(os.getenv("LOG_LEVEL", "INFO"))
    for noisy in ("httpx", "httpcore", "anthropic"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, AccessLogFilter) for f in access.filters):
        access.addFilter(AccessLogFilter())
    err = logging.getLogger("uvicorn.error")
    if not any(isinstance(f, PIIFilter) for f in err.filters):
        err.addFilter(PIIFilter())


log = logging.getLogger("app")
STATIC = os.path.join(os.path.dirname(__file__), "static")


async def _loop(name: str, interval: float, fn) -> None:
    while True:
        try:
            await fn()
        except Exception:
            log.exception("%s loop failed", name)
        await asyncio.sleep(interval)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    _setup_logging()
    db.connect()
    tasks = [asyncio.create_task(_loop("tick", settings.tick_interval_s, agent.tick))]
    if settings.poll_enabled and settings.tms_api_key:
        tasks.append(asyncio.create_task(_loop("poll", settings.poll_interval_s, poller.poll_once)))
    if settings.register_webhook and settings.public_base_url and settings.tms_api_key:
        with contextlib.suppress(Exception):
            await client_for(settings.tms_api_key).register_webhook(f"{settings.public_base_url}/api/webhooks/tms")
    log.info("started: eval_hooks=%s poll=%s llm=%s model=%s opt_out_scope=%s ops_locked=%s", settings.eval_hooks_enabled,
             settings.poll_enabled, nlu_llm.enabled(), settings.llm_model, settings.opt_out_scope,
             not settings.ops_token and not settings.ops_allow_open)
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="Dellivery NDR rescue agent", lifespan=lifespan)
app.include_router(eval_routes.router)
app.include_router(chat.router)
app.include_router(ops.router)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


@app.post("/api/webhooks/tms")
async def tms_webhook(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"accepted": False}, status_code=400)
    return await poller.handle_webhook(body)


@app.get("/")
async def root():
    return RedirectResponse("/ops")


@app.get("/ops")
async def ops_page():
    return FileResponse(os.path.join(STATIC, "ops.html"))


@app.get("/c/{token}")
async def chat_page(token: str):
    return FileResponse(os.path.join(STATIC, "chat.html"))


@app.get("/healthz")
async def health():
    return {"ok": True, "llm": nlu_llm.enabled(), "llm_last_call_failed": nlu_llm.last_error is not None,
            "eval_hooks": settings.eval_hooks_enabled, "opt_out_scope": settings.opt_out_scope,
            "ops_auth": bool(settings.ops_token)}
