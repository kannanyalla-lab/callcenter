import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import admin, dev, webhooks
from app.db import create_all

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(_: FastAPI):
    create_all()  # replaced by Alembic migrations before the first production deploy
    yield


app = FastAPI(title="callcenter", version="0.1.0", lifespan=lifespan)
app.include_router(webhooks.router)
app.include_router(admin.router)
app.include_router(dev.router)


@app.get("/health")
def health() -> dict:
    return {"ok": True}
