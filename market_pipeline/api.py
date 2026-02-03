import asyncio
from typing import List, Optional  # List used by FastAPI/type hints (e.g. List[str] for request bodies)
from fastapi import FastAPI, HTTPException, BackgroundTasks, Depends, Security
from fastapi.security.api_key import APIKeyHeader, APIKey
from prometheus_client import Counter, generate_latest, CONTENT_TYPE_LATEST
from starlette.responses import Response  # Starlette Response: return raw Prometheus metrics bytes with proper content-type
import os
from pydantic import BaseModel
from datetime import datetime
from sqlalchemy.orm import Session  # SQLAlchemy Session: used for DB transactions/queries
from sqlalchemy.exc import IntegrityError  # DB exceptions (e.g. unique constraint violations)
from contextlib import asynccontextmanager  # async context manager used for FastAPI lifespan startup/shutdown

from .db import SessionLocal, engine, Base
from .models import Price
from . import etl

Base.metadata.create_all(bind=engine)

# lifespan to replace deprecated on_event startup
@asynccontextmanager
async def lifespan(app: FastAPI):
    # start poller for default tickers
    tickers = ["AAPL", "MSFT"]
    poller_task = asyncio.create_task(etl_poller(tickers, interval_seconds=300))  # poller sleeps 300s between iterations (~5 minutes)
    try:
        # yield: hands control to the running FastAPI app; code after yield runs on shutdown for cleanup
        yield
    finally:
        poller_task.cancel()
        try:
            await poller_task
        except Exception:
            pass

app = FastAPI(title="Market Data Pipeline", lifespan=lifespan)

API_KEY_NAME = "X-API-KEY"
API_KEY = os.getenv("API_KEY", "dev-key")
api_key_header = APIKeyHeader(name=API_KEY_NAME, auto_error=False)

REQUEST_COUNTER = Counter('api_requests_total', 'Total HTTP requests', ['path', 'method', 'status'])


async def get_api_key(api_key_header: str = Security(api_key_header)) -> APIKey:
    # simple API-key header check (X-API-KEY); used as a dependency to protect write endpoints
    if api_key_header == API_KEY:
        return api_key_header
    raise HTTPException(status_code=403, detail="Could not validate credentials")


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# Wrap endpoints to increment counter
from fastapi.routing import APIRoute

# Custom route wrapper: increments Prometheus counter for each request
class MetricsRoute(APIRoute):
    def get_route_handler(self):
        original = super().get_route_handler()
        async def custom(request):
            resp = await original(request)
            try:
                REQUEST_COUNTER.labels(path=request.url.path, method=request.method, status=str(resp.status_code)).inc()
            except Exception:
                pass
            return resp
        return custom

app.router.route_class = MetricsRoute


# Dependency
# get_db is provided via Depends(get_db) to give a per-request DB session and handle cleanup
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


class PriceIn(BaseModel):
    ticker: str
    timestamp: datetime
    open: Optional[float]
    high: Optional[float]
    low: Optional[float]
    close: Optional[float]
    volume: Optional[float]


class PriceOut(PriceIn):
    id: int


@app.post("/etl/run")
def run_etl(tickers: List[str], api_key: APIKey = Depends(get_api_key)) -> dict:
    count = etl.fetch_and_store(tickers)
    return {"inserted": count}


@app.post("/prices/", response_model=PriceOut)
def create_price(price_in: PriceIn, db: Session = Depends(get_db), api_key: APIKey = Depends(get_api_key)):
    # model_dump() (pydantic v2) returns a dict of validated fields; ** unpacks into the SQLAlchemy Price constructor
    price = Price(**price_in.model_dump())
    db.add(price)
    try:
        db.commit()
        db.refresh(price)
    except IntegrityError:
        db.rollback()
        # If unique constraint violated, return the existing row to make create idempotent
        existing = db.query(Price).filter(Price.ticker == price_in.ticker, Price.timestamp == price_in.timestamp).first()
        if existing:
            return existing
        # If no existing row found, raise a generic HTTP 400
        raise HTTPException(status_code=400, detail="Unique constraint violated and existing row not found")
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    return price


@app.get("/prices/{price_id}", response_model=PriceOut)
def get_price(price_id: int, db: Session = Depends(get_db)):
    price = db.query(Price).filter(Price.id == price_id).first()
    if not price:
        raise HTTPException(status_code=404, detail="Not found")
    return price


@app.get("/prices/", response_model=List[PriceOut])
def list_prices(ticker: Optional[str] = None, start: Optional[datetime] = None, end: Optional[datetime] = None, db: Session = Depends(get_db)):
    q = db.query(Price)
    if ticker:
        q = q.filter(Price.ticker == ticker)
    if start:
        q = q.filter(Price.timestamp >= start)
    if end:
        q = q.filter(Price.timestamp <= end)
    return q.order_by(Price.timestamp).all()


@app.put("/prices/{price_id}", response_model=PriceOut)
def update_price(price_id: int, price_in: PriceIn, db: Session = Depends(get_db), api_key: APIKey = Depends(get_api_key)):
    price = db.query(Price).filter(Price.id == price_id).first()
    if not price:
        raise HTTPException(status_code=404, detail="Not found")
    # Enforce immutability of the unique key (ticker, timestamp) to avoid accidental unique-constraint conflicts
    incoming = price_in.model_dump()
    if incoming.get('ticker') != price.ticker or incoming.get('timestamp') != price.timestamp:
        raise HTTPException(status_code=409, detail="ticker and timestamp are immutable. To change them, create a new resource and delete the old one")
    for k, v in incoming.items():
        setattr(price, k, v)
    try:
        db.commit()
        db.refresh(price)
    except IntegrityError:
        db.rollback()
        # Translate DB unique constraint violation to HTTP 409
        raise HTTPException(status_code=409, detail="Unique constraint violated")
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    return price


@app.delete("/prices/{price_id}")
def delete_price(price_id: int, db: Session = Depends(get_db), api_key: APIKey = Depends(get_api_key)):
    price = db.query(Price).filter(Price.id == price_id).first()
    if not price:
        raise HTTPException(status_code=404, detail="Not found")
    db.delete(price)
    db.commit()
    return {"deleted": True}


# Background poller to simulate real-time ingestion
async def etl_poller(tickers: List[str], interval_seconds: int = 60):
    loop = asyncio.get_event_loop()
    while True:
        # run blocking ETL in thread to avoid blocking event loop
        inserted = await asyncio.to_thread(etl.fetch_and_store, tickers, "1d", "1m")
        print(f"Background poller inserted {inserted} rows")
        await asyncio.sleep(interval_seconds)
