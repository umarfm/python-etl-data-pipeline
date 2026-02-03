import datetime
from typing import List
import yfinance as yf
from sqlalchemy.exc import IntegrityError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy import Table, MetaData
from sqlalchemy import select
import logging
import pandas as pd
from .db import SessionLocal, engine, Base
from .models import Price

Base.metadata.create_all(bind=engine)

logger = logging.getLogger(__name__)


def _safe_float(val) -> float:
    """Safely convert various pandas/NumPy/pipeline values to float.
    Returns 0.0 for None, NaN or non-convertible types. If a Series/iterable
    is provided, try to take the first element.
    """
    try:
        if val is None:
            return 0.0
        if pd.isna(val):
            return 0.0
        # If val is a pandas Series or other sequence-like (but not string/bytes), try first item
        if hasattr(val, '__len__') and not isinstance(val, (str, bytes)) and not isinstance(val, (int, float)):
            try:
                # handle pandas Series/DataFrame-like
                if hasattr(val, 'iloc'):
                    candidate = val.iloc[0]
                else:
                    candidate = val[0]
                if pd.isna(candidate):
                    return 0.0
                return float(candidate)
            except Exception:
                return 0.0
        return float(val)
    except Exception:
        return 0.0


def bulk_upsert_prices(session, price_dicts):
    """Perform efficient bulk upsert depending on the backend. Expects a DB session and list of dicts."""
    if session.bind.dialect.name == 'postgresql':
        prices_table = Price.__table__
        stmt = pg_insert(prices_table).values(price_dicts)
        update_cols = {c.name: stmt.excluded[c.name] for c in prices_table.columns if c.name not in ('id',)}
        stmt = stmt.on_conflict_do_update(index_elements=['ticker', 'timestamp'], set_=update_cols)
        session.execute(stmt)
        session.commit()
        return len(price_dicts)
    else:
        # Fallback naive approach: try bulk save with handling IntegrityError
        inserted = 0
        for p in price_dicts:
            obj = Price(**p)
            session.add(obj)
            try:
                session.commit()
                inserted += 1
            except IntegrityError:
                session.rollback()
        return inserted


def fetch_and_store(tickers: List[str], period: str = "1d", interval: str = "1m") -> int:
    """Fetch recent price data for tickers and store into DB. Uses bulk upsert when possible."""
    session = SessionLocal()
    rows = 0
    try:
        all_price_dicts = []
        for ticker in tickers:
            data = yf.download(ticker, period=period, interval=interval, progress=False, threads=False)
            if data is None or getattr(data, 'empty', False):
                continue
            for idx, row in data.iterrows():
                ts = idx.to_pydatetime()
                all_price_dicts.append({
                    'ticker': ticker,
                    'timestamp': ts,
                    'open': _safe_float(row.get('Open', 0)),
                    'high': _safe_float(row.get('High', 0)),
                    'low': _safe_float(row.get('Low', 0)),
                    'close': _safe_float(row.get('Close', 0)),
                    'volume': _safe_float(row.get('Volume', 0)),
                })
        if not all_price_dicts:
            return 0
        count = bulk_upsert_prices(session, all_price_dicts)
        logger.info(f"Upserted {count} rows")
        return count
    finally:
        session.close()
