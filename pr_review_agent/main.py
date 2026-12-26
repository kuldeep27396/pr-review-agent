from __future__ import annotations

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from pr_review_agent.app_context import AppContext
from pr_review_agent.webhook_handler import WebhookHandler

app = FastAPI(title="GitHub PR Review Agent", version="2.0.0")
context = AppContext()
handler = WebhookHandler(context)


@app.on_event("startup")
async def on_startup() -> None:
    context.logger.info("Starting Python PR review agent")
    context.logger.info("Environment: %s", context.settings.environment)
    context.logger.info("LLM provider: %s", context.settings.llm_provider)
    context.logger.info("Review model: %s", context.settings.review_model)
    missing = context.settings.missing_runtime_variables()
    if missing:
        context.logger.warning("Runtime configuration incomplete: %s", ", ".join(missing))


@app.on_event("shutdown")
async def on_shutdown() -> None:
    await context.close()


@app.get("/")
async def root() -> JSONResponse:
    return handler.root_response()


@app.get("/health")
async def health() -> JSONResponse:
    return handler.health_response()


@app.get("/ready")
async def ready() -> JSONResponse:
    db_ok = await context.job_store.check_ready()
    missing = context.settings.missing_runtime_variables()
    is_ready = db_ok and not missing
    return JSONResponse(
        {
            "status": "ready" if is_ready else "not_ready",
            "database_ready": db_ok,
            "durable_queue": context.durable_queue_enabled,
            "missing_configuration": list(missing),
        },
        status_code=200 if is_ready else 503,
    )


@app.post("/webhook")
async def webhook(request: Request) -> JSONResponse:
    return await handler.handle_webhook(request)


def run() -> None:
    uvicorn.run("pr_review_agent.main:app", host="0.0.0.0", port=context.settings.port)


if __name__ == "__main__":
    run()
