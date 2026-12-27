"""Tests for the /year/* public (e2e) endpoints (client fixture from conftest, SQLite)."""


def test_get_today_quote(client):
    r = client.get("/api/v1/year/quotes/today")
    assert r.status_code == 200, f"Unexpected status {r.status_code}: {r.text[:200]}"
    data = r.json()
    assert data["ok"] is True
    assert "quote" in data
    assert isinstance(data["quote"], str)


def test_get_year_state(client):
    r = client.get("/api/v1/year/state")
    assert r.status_code == 200, f"Unexpected status {r.status_code}: {r.text[:200]}"
    data = r.json()
    assert data["ok"] is True
    assert "progress" in data
    assert "quote" in data
    assert "stats" in data
    # progress fields
    p = data["progress"]
    assert "year" in p and isinstance(p["year"], int)
    assert "percent" in p and isinstance(p["percent"], float)
    assert "days_left" in p and isinstance(p["days_left"], int)
    assert "date_str" in p


def test_get_stats(client):
    r = client.get("/api/v1/year/quotes/stats")
    assert r.status_code == 200, f"Unexpected status {r.status_code}: {r.text[:200]}"
    data = r.json()
    assert data["ok"] is True
    assert "total" in data["data"]
    assert "limit" in data["data"]
    assert "has_reached_limit" in data["data"]


def test_list_quotes(client):
    r = client.get("/api/v1/year/quotes")
    assert r.status_code == 200, f"Unexpected status {r.status_code}: {r.text[:200]}"
    data = r.json()
    assert data["ok"] is True
    assert "data" in data
    assert isinstance(data["data"], list)


def test_extra_flag(client):
    r = client.get("/api/v1/year/extra-flag/2026")
    assert r.status_code == 200, f"Unexpected status {r.status_code}: {r.text[:200]}"
    data = r.json()
    assert data["ok"] is True
    assert data["year"] == 2026
    assert "asked" in data
