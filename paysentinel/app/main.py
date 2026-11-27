import math
import os
import random
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from prometheus_client import Counter, Histogram, generate_latest, CONTENT_TYPE_LATEST
from starlette.responses import Response
from pydantic import BaseModel, Field, field_validator

from logging_config import logger
from risk_model import score_transaction

# Every log line carries the running version so Splunk can blame a specific release.
APP_VERSION = os.getenv("APP_VERSION", "dev")
# Lets you ship a deliberately broken build to watch the rollback happen. Keep at 0 in real life.
FAULT_INJECTION_RATE = float(os.getenv("FAULT_INJECTION_RATE", "0"))
ALLOWED_ORIGINS = [o.strip() for o in os.getenv("ALLOWED_ORIGINS", "*").split(",") if o.strip()]
UI_FILE = Path(os.getenv("UI_FILE", Path(__file__).resolve().parent.parent / "ui" / "index.html"))


class TransactionRequest(BaseModel):
    transaction_id: str = Field(min_length=1, max_length=64)
    amount: float
    merchant_category: str = Field(min_length=1, max_length=32)
    country: str = Field(pattern=r"^[A-Za-z]{2}$")
    timestamp: str = Field(max_length=40)
    account_age_days: int = Field(ge=0, le=36500)
    account_id: str = Field(default="default", min_length=1, max_length=64)

    @field_validator("amount")
    @classmethod
    def amount_must_be_finite(cls, v):
        if not math.isfinite(v):
            raise ValueError("amount must be a finite number")
        return v


class ScoreResponse(BaseModel):
    transaction_id: str
    risk_score: int
    flagged: bool
    reasons: list[str]
    version: str


REQUESTS_TOTAL = Counter("paysentinel_requests_total", "Total score requests")
FLAGGED_TOTAL = Counter("paysentinel_flagged_total", "Total flagged transactions")
ERRORS_TOTAL = Counter("paysentinel_errors_total", "Scoring failures")
LATENCY = Histogram("paysentinel_request_latency_seconds", "Request latency")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("startup", extra={"version": APP_VERSION, "fault_injection_rate": FAULT_INJECTION_RATE})
    yield
    logger.info("shutdown", extra={"version": APP_VERSION})


app = FastAPI(title="PaySentinel", version=APP_VERSION, lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)


@app.post("/score", response_model=ScoreResponse)
async def score(req: TransactionRequest):
    start = time.perf_counter()
    REQUESTS_TOTAL.inc()
    try:
        # Chaos toggle, not security-sensitive randomness.
        if FAULT_INJECTION_RATE and random.random() < FAULT_INJECTION_RATE:  # nosec B311
            raise RuntimeError("injected fault")
        result = score_transaction(
            transaction_id=req.transaction_id,
            amount=req.amount,
            merchant_category=req.merchant_category,
            country=req.country,
            account_age_days=req.account_age_days,
            account_id=req.account_id,
        )
    except Exception as e:
        ERRORS_TOTAL.inc()
        logger.error(
            "scoring_error",
            extra={"transaction_id": req.transaction_id, "error": str(e), "version": APP_VERSION},
        )
        raise HTTPException(status_code=500, detail="scoring failed")

    elapsed = time.perf_counter() - start
    LATENCY.observe(elapsed)
    if result.flagged:
        FLAGGED_TOTAL.inc()

    logger.info(
        "transaction_scored",
        extra={
            "transaction_id": req.transaction_id,
            "risk_score": result.risk_score,
            "flagged": result.flagged,
            "latency_ms": round(elapsed * 1000, 2),
            "country": req.country.upper(),
            "merchant_category": req.merchant_category,
            "version": APP_VERSION,
        },
    )
    return ScoreResponse(
        transaction_id=req.transaction_id,
        risk_score=result.risk_score,
        flagged=result.flagged,
        reasons=result.reasons,
        version=APP_VERSION,
    )


@app.get("/health")
async def health():
    return {"status": "ok", "version": APP_VERSION}


@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    if not UI_FILE.is_file():
        raise HTTPException(status_code=404, detail="dashboard not bundled")
    return HTMLResponse(content=UI_FILE.read_text(encoding="utf-8"))
