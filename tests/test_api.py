import pytest
from fastapi.testclient import TestClient
from market_pipeline.api import app

client = TestClient(app)

API_KEY = {"X-API-KEY": "dev-key"}

def test_health_and_crud():
    # create
    payload = {
        "ticker": "TEST",
        "timestamp": "2025-01-01T10:00:00",
        "open": 10.0,
        "high": 11.0,
        "low": 9.5,
        "close": 10.5,
        "volume": 1000
    }
    r = client.post("/prices/", json=payload, headers=API_KEY)
    assert r.status_code == 200
    data = r.json()
    assert data["ticker"] == "TEST"
    pid = data["id"]

    # get
    r = client.get(f"/prices/{pid}")
    assert r.status_code == 200

    # list
    r = client.get("/prices/?ticker=TEST")
    assert r.status_code == 200
    arr = r.json()
    assert len(arr) >= 1

    # update
    payload["close"] = 12.0
    r = client.put(f"/prices/{pid}", json=payload, headers=API_KEY)
    assert r.status_code == 200
    assert r.json()["close"] == 12.0

    # delete
    r = client.delete(f"/prices/{pid}", headers=API_KEY)
    assert r.status_code == 200
    assert r.json()["deleted"] is True
