"""Focused regression tests (run: .venv/bin/python test_fixes.py).

Also pytest-compatible (plain test_* functions + asserts). No network needed:
AI providers are stubbed for the parse-endpoint tests, and geocode tests use a
stub geolocator / never leave `_wait_rate_limit`.

Covers:
  1. ISO + DD/MM/YYYY date parsing in parsers._find_date (CSV notes column)
  2. Geocoder rate-limiter thread safety
  3. CORS origins (defaults, env override, preflight allow/deny)
  4. JWT secret loading (env precedence, persistence, 0600 perms) + the
     production admin-password startup guard
  5. (frontend 401 handling) — see frontend/api.test.mjs
  6. AI-only parsing: text needs Omniroute/Ollama (clear 422 when down — no
     heuristic fallback); tabular uploads prefer the AI so route-style cells
     split into one stop per place, with a time budget — the deterministic
     structured mapping is the fallback when the AI is slow/offline;
     regex-free _clean_iso
  7. Provider order: Omniroute primary, Ollama fallback — parse fallback,
     health reporting, and vision-model resolution all reflect it
"""

from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))


# ---------------------------------------------------------------------------
# Fix 1 — date parsing
# ---------------------------------------------------------------------------
def test_find_date_iso():
    from parsers import _find_date

    assert _find_date("2024-06-03 Lisbon walking tour") == "2024-06-03"
    assert _find_date("Trip 2024-6-3 loose ISO form") == "2024-06-03"
    assert _find_date("2024-06-03") == "2024-06-03"


def test_find_date_day_first_slash():
    from parsers import _find_date

    assert _find_date("03/06/2024 Lisbon") == "2024-06-03"
    assert _find_date("3.6.2024 Lisbon dotted") == "2024-06-03"


def test_find_date_ambiguous_slash_keeps_day_first_convention():
    # The app's existing convention for slash dates is DD/MM/YYYY — preserved.
    from parsers import _find_date

    assert _find_date("06/05/2024 Lisbon") == "2024-05-06"


def test_find_date_iso_embedded_in_notes():
    from parsers import _find_date

    assert (
        _find_date("Walked the Alfama on 2024-06-03, fado show at night")
        == "2024-06-03"
    )
    assert _find_date("Notes: arrived 2024-07-15 via TAP flight") == "2024-07-15"


# ---------------------------------------------------------------------------
# AI-only parsing — heuristic fallback removed, _clean_iso regex-free
# ---------------------------------------------------------------------------
def test_clean_iso_valid_and_tolerant():
    import main

    assert main._clean_iso("2024-06-03") == "2024-06-03"
    assert main._clean_iso(" 2024-06-03 ") == "2024-06-03"
    # LLM dates may carry time parts or trailing text.
    assert main._clean_iso("2024-06-03T12:00:00") == "2024-06-03"
    assert main._clean_iso("2024-06-03 (confirmed)") == "2024-06-03"


def test_clean_iso_rejects_garbage_and_impossible_dates():
    import main

    for bad in ("June 3", "2024/06/03", "not a date", "", None, 2024):
        assert main._clean_iso(bad) == "", bad
    # Non-zero-padded components were never accepted — still rejected.
    assert main._clean_iso("2024-6-3") == ""
    # Impossible dates are rejected outright (previously passed as 2024-13-45).
    assert main._clean_iso("2024-13-45") == ""
    # Typo years are dropped so they can't produce a nonsense "Upcoming".
    assert main._clean_iso("2918-01-01") == ""


def test_parse_text_returns_clear_error_without_ai():
    """No silent regex fallback: with every AI backend down, text parsing 422s."""
    from fastapi.testclient import TestClient

    import main

    async def _no_omniroute(prompt):
        return None

    async def _no_models():
        return []

    client = TestClient(main.app)
    orig = (main.query_omniroute_text, main._fetch_models)
    main.query_omniroute_text, main._fetch_models = _no_omniroute, _no_models
    try:
        r = client.post(
            "/api/parse-itinerary", data={"text": "June 3: Lisbon\nJune 4: Sintra"}
        )
    finally:
        main.query_omniroute_text, main._fetch_models = orig
    assert r.status_code == 422, r.text
    assert "ollama" in r.json()["detail"].lower(), r.text


def test_parse_csv_structured_works_without_ai():
    """Tabular files keep the deterministic structured path — no AI required."""
    from fastapi.testclient import TestClient

    import main

    async def _no_omniroute(prompt):
        return None

    async def _no_models():
        return []

    client = TestClient(main.app)
    orig = (main.query_omniroute_text, main._fetch_models)
    main.query_omniroute_text, main._fetch_models = _no_omniroute, _no_models
    try:
        csv_bytes = (
            b"Location,Date,Notes\n"
            b'"Paris, France",2024-09-10,Eiffel Tower\n'
            b'"Rome, Italy",2024-09-12,Colosseum\n'
        )
        r = client.post(
            "/api/parse-itinerary",
            files={"file": ("trip.csv", csv_bytes, "text/csv")},
        )
    finally:
        main.query_omniroute_text, main._fetch_models = orig
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["engine"] == "structured", body
    assert body["llm_used"] is False, body
    assert [s["location"] for s in body["stops"]] == ["Paris, France", "Rome, Italy"]
    assert body["stops"][0]["start_date"] == "2024-09-10"


def test_parse_csv_prefers_ai_and_splits_routes():
    """With a reachable AI, tabular uploads are parsed by the model — a
    route-style Location cell ("A to B via C") splits into one stop per place
    instead of being copied verbatim by the structured passthrough."""
    from fastapi.testclient import TestClient

    import main

    canned = json.dumps(
        [
            {
                "order": 1,
                "location": "Christchurch",
                "exact_location": "Christchurch, Canterbury, New Zealand",
                "start_date": "2026-08-25",
                "end_date": "2026-08-25",
                "category": "Past",
                "notes": "Campervan pickup",
                "confirmed": True,
            },
            {
                "order": 2,
                "location": "Picton",
                "exact_location": "Picton, Marlborough, New Zealand",
                "start_date": "2026-08-26",
                "end_date": "2026-08-26",
                "category": "Past",
                "notes": "Interislander ferry",
                "confirmed": True,
            },
            {
                "order": 3,
                "location": "Wellington",
                "exact_location": "Wellington, New Zealand",
                "start_date": "2026-08-26",
                "end_date": "2026-08-27",
                "category": "Past",
                "notes": "",
                "confirmed": True,
            },
            {
                "order": 4,
                "location": "Auckland",
                "exact_location": "Auckland, New Zealand",
                "start_date": "2026-08-27",
                "end_date": "2026-08-31",
                "category": "Past",
                "notes": "",
                "confirmed": True,
            },
        ]
    )

    async def _fake_omniroute(prompt):
        return canned

    client = TestClient(main.app)
    orig = main.query_omniroute_text
    main.query_omniroute_text = _fake_omniroute
    try:
        csv_bytes = (
            b"Date,Location,Country,Details\n"
            b"2026-08-25 to 2026-08-31,Christchurch to Auckland (via Picton & Wellington),New Zealand,Campervan relocation\n"
        )
        r = client.post(
            "/api/parse-itinerary",
            files={"file": ("trip.csv", csv_bytes, "text/csv")},
        )
    finally:
        main.query_omniroute_text = orig
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["engine"] == "ai" and body["llm_used"] is True, body
    assert body["provider"] == "omniroute", body
    assert [s["location"] for s in body["stops"]] == [
        "Christchurch",
        "Picton",
        "Wellington",
        "Auckland",
    ], body["stops"]
    assert body["stops"][0]["start_date"] == "2026-08-25"
    assert body["stops"][3]["end_date"] == "2026-08-31"


def test_parse_csv_ai_timeout_falls_back_to_structured():
    """A slow AI never stalls a tabular upload past the frontend's request
    timeout — the deterministic structured mapping answers instead."""
    import asyncio
    from fastapi.testclient import TestClient

    import main

    async def _slow_ai(text):
        await asyncio.sleep(30)
        raise AssertionError("should have been cancelled by the budget")

    client = TestClient(main.app)
    orig = (main._ai_extract_text, main.TABLE_AI_TIMEOUT)
    main._ai_extract_text, main.TABLE_AI_TIMEOUT = _slow_ai, 0.2
    try:
        csv_bytes = (
            b"Location,Date,Notes\n"
            b'"Paris, France",2024-09-10,Eiffel Tower\n'
        )
        r = client.post(
            "/api/parse-itinerary",
            files={"file": ("trip.csv", csv_bytes, "text/csv")},
        )
    finally:
        main._ai_extract_text, main.TABLE_AI_TIMEOUT = orig
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["engine"] == "structured" and body["llm_used"] is False, body
    assert body["stops"][0]["location"] == "Paris, France", body


# ---------------------------------------------------------------------------
# Fix 2 — rate-limiter thread safety
# ---------------------------------------------------------------------------
def test_rate_limiter_thread_safety():
    from geocoder import Geocoder

    delay = 0.05
    g = Geocoder(delay=delay, db_path=tempfile.mktemp(suffix=".db"))
    recorded: list[float] = []
    recorded_lock = threading.Lock()

    def worker():
        g._wait_rate_limit()
        with recorded_lock:
            recorded.append(time.monotonic())

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    recorded.sort()
    for earlier, later in zip(recorded, recorded[1:]):
        gap = later - earlier
        assert gap >= delay - 0.01, (
            f"two requests were scheduled only {gap * 1000:.1f} ms apart, "
            f"which violates the {delay * 1000:.0f} ms rate limit"
        )


# ---------------------------------------------------------------------------
# Fix 3 — CORS
# ---------------------------------------------------------------------------
def test_cors_default_origins():
    import main

    assert main.CORS_ORIGINS == [
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ]


def test_cors_env_override():
    import main

    os.environ["CORS_ORIGINS"] = "https://map.example.com"
    try:
        importlib.reload(main)
        assert main.CORS_ORIGINS == ["https://map.example.com"]
    finally:
        del os.environ["CORS_ORIGINS"]
        importlib.reload(main)  # restore defaults for subsequent tests


def test_cors_preflight_allows_local_frontend():
    from fastapi.testclient import TestClient

    import main

    client = TestClient(main.app)  # no context manager: lifespan not needed
    r = client.options(
        "/api/health",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert r.status_code == 200, r.text
    assert r.headers.get("access-control-allow-origin") == "http://localhost:5173"


def test_cors_rejects_other_origins():
    from fastapi.testclient import TestClient

    import main

    client = TestClient(main.app)
    # Preflight from a disallowed origin is rejected outright…
    r = client.options(
        "/api/health",
        headers={
            "Origin": "http://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert r.status_code == 400, r.text
    assert "access-control-allow-origin" not in r.headers
    # …and a plain GET never exposes an allow-origin header for it.
    r = client.get("/api/health", headers={"Origin": "http://evil.example"})
    assert r.status_code == 200
    assert "access-control-allow-origin" not in r.headers


# ---------------------------------------------------------------------------
# Fix 4 — JWT secret + production admin guard
# ---------------------------------------------------------------------------
def test_jwt_secret_env_precedence():
    import security

    os.environ["JWT_SECRET"] = "explicit-test-secret"
    try:
        importlib.reload(security)
        assert security.SECRET_KEY == "explicit-test-secret"
    finally:
        del os.environ["JWT_SECRET"]
        importlib.reload(security)  # falls back to the persisted file


def test_jwt_secret_persists_across_restarts():
    # Simulates an application restart via a module reload without JWT_SECRET.
    import security

    key1 = security.SECRET_KEY
    importlib.reload(security)
    key2 = security.SECRET_KEY
    assert key1 == key2, "generated secret did not persist across restart"
    assert security._SECRET_FILE.is_file()


def test_jwt_secret_generated_when_missing():
    import security

    original_path = security._SECRET_FILE
    tmp_dir = Path(tempfile.mkdtemp())
    security._SECRET_FILE = tmp_dir / ".jwt_secret"
    try:
        first = security._load_secret()
        assert first and (tmp_dir / ".jwt_secret").is_file()
        # A second load reuses the persisted value instead of regenerating.
        assert security._load_secret() == first
        # Explicit env var still wins over the persisted file.
        os.environ["JWT_SECRET"] = "env-beats-file"
        try:
            assert security._load_secret() == "env-beats-file"
        finally:
            del os.environ["JWT_SECRET"]
        # 0600 permissions where the platform supports it.
        if os.name == "posix":
            mode = os.stat(tmp_dir / ".jwt_secret").st_mode & 0o777
            assert mode == 0o600, oct(mode)
    finally:
        security._SECRET_FILE = original_path


def test_jwt_token_roundtrip():
    import jwt as pyjwt

    import security
    from models import User

    user = User(id=42, username="tester", role="member", display_name="Tester")
    token = security.create_token(user)
    payload = pyjwt.decode(token, security.SECRET_KEY, algorithms=["HS256"])
    assert payload["sub"] == "42"
    assert payload["username"] == "tester"
    assert payload["role"] == "member"
    # verify_password still works (unchanged code path).
    hashed = security.hash_password("s3cret!")
    assert security.verify_password("s3cret!", hashed)
    assert not security.verify_password("wrong", hashed)


def test_production_guard_refuses_default_admin_password():
    import main

    os.environ["APP_ENV"] = "production"
    try:
        try:
            main._check_deployment_safety()
            raise AssertionError("expected RuntimeError for default password")
        except RuntimeError:
            pass
        os.environ["ADMIN_PASSWORD"] = "a-much-better-password"
        try:
            main._check_deployment_safety()  # custom password: must not raise
        finally:
            del os.environ["ADMIN_PASSWORD"]
    finally:
        del os.environ["APP_ENV"]


def test_development_allows_default_admin_password():
    import main

    os.environ["APP_ENV"] = "development"
    try:
        main._check_deployment_safety()  # local default stays zero-config
    finally:
        del os.environ["APP_ENV"]


# ---------------------------------------------------------------------------
# App startup (lifespan) still works end-to-end
# ---------------------------------------------------------------------------
def test_app_starts_with_lifespan():
    from fastapi.testclient import TestClient

    import main

    with TestClient(main.app) as client:  # context manager runs lifespan
        r = client.get("/api/health")
        assert r.status_code == 200
        assert r.json()["status"] == "ok"


# ---------------------------------------------------------------------------
# Hardening round 2 — vision schema, LLM truncation, deferred boundaries,
# SQLite WAL, production gating, multi-place route splitting
# ---------------------------------------------------------------------------
def test_prompt_splits_multi_place_routes():
    """"Christchurch to Auckland (via Picton & Wellington)" must be spelled out
    as an example of the one-stop-per-place rule in the shared prompt."""
    import main

    assert "Christchurch" in main.LLM_PROMPT
    assert "via" in main.LLM_PROMPT
    assert '"location"' in main.LLM_PROMPT  # JSON schema is part of the rules
    # _build_prompt appends the itinerary text after the rules.
    p = main._build_prompt("Day 1: somewhere")
    assert p.endswith("Day 1: somewhere")


def test_vision_messages_carry_extraction_schema():
    """Vision requests must include the same rule/schema text as the text path
    — previously they said 'following the instructions' without sending any."""
    from extraction_provider import _image_messages

    import main

    msgs = _image_messages(b"fake-image", "image/png", main._vision_instructions())
    text_part = msgs[0]["content"][0]["text"]
    assert '"location"' in text_part and '"exact_location"' in text_part
    assert "Christchurch" in text_part  # multi-place rule travels too
    img_part = msgs[0]["content"][1]
    assert img_part["image_url"]["url"].startswith("data:image/png;base64,")


def test_truncated_llm_output_surfaces_422():
    """A model hitting its output-token limit must surface a clear error,
    not parse as a silently-shorter array."""
    from fastapi.testclient import TestClient

    import main

    async def _no_omniroute(prompt):
        return None

    async def _one_model():
        return ["llama3.2"]

    async def _truncated(text, model=None):
        raise main.LLMOutputTruncated("num_predict limit")

    client = TestClient(main.app)
    orig = (main.query_omniroute_text, main._fetch_models, main._query_llm)
    main.query_omniroute_text, main._fetch_models, main._query_llm = (
        _no_omniroute,
        _one_model,
        _truncated,
    )
    try:
        r = client.post(
            "/api/parse-itinerary", data={"text": "June 3: Lisbon\nJune 4: Sintra"}
        )
    finally:
        main.query_omniroute_text, main._fetch_models, main._query_llm = orig
    assert r.status_code == 422, r.text
    assert "cut off" in r.json()["detail"], r.text


def test_production_gates_heavy_endpoints():
    """In production, parse/geocode/search require a login (resource abuse);
    local development keeps them open for the anonymous parse flow."""
    from fastapi.testclient import TestClient

    import main

    os.environ["APP_ENV"] = "production"
    try:
        importlib.reload(main)  # _IS_PRODUCTION is read at import time
        client = TestClient(main.app)  # no context manager: lifespan skipped
        r = client.post(
            "/api/parse-itinerary", data={"text": "June 3: Lisbon"}
        )
        assert r.status_code == 401, r.text
        r = client.post("/api/geocode", json={"location": "Lisbon"})
        assert r.status_code == 401, r.text
        r = client.post("/api/search-location", json={"query": "Lisbon"})
        assert r.status_code == 401, r.text
    finally:
        del os.environ["APP_ENV"]
        importlib.reload(main)  # restore local (open) behaviour


def test_local_heavy_endpoints_stay_open():
    """APP_ENV unset (local-first default): heavy endpoints answer without a
    token — a 401 here would break the 'parse now, log in to save' flow."""
    from fastapi.testclient import TestClient

    import main

    client = TestClient(main.app)
    # /api/geocode with an empty location list must reach the endpoint body
    # (400 = validation ran, not 401 = auth gate).
    r = client.post("/api/geocode", json={})
    assert r.status_code == 400, r.text


def test_geocode_defers_boundaries_and_backfills():
    """Fresh geocode returns coordinates WITHOUT blocking on boundary lookups;
    cached_info() then resolves the still-missing polygons synchronously."""
    from types import SimpleNamespace

    from geocoder import Geocoder, _normalize

    g = Geocoder(delay=0, db_path=tempfile.mktemp(suffix=".db"))

    fake_place = SimpleNamespace(
        latitude=1.0,
        longitude=2.0,
        address="Christchurch, Canterbury",
        raw={
            "geojson": {"type": "Point", "coordinates": [2, 1]},
            "address": {"state": "Canterbury", "country": "New Zealand"},
        },
    )
    g._geolocator = SimpleNamespace(geocode=lambda *a, **k: fake_place)

    submitted: list[str] = []

    class FakePool:  # records prefetches without running them
        def submit(self, fn, *args):
            submitted.append(fn.__name__)

    real_pool = g._boundary_pool
    g._boundary_pool = FakePool()

    resolved: list[str] = []

    def fake_resolve(query):  # resolves AND caches, like the real path
        resolved.append(query)
        polygon = {"type": "Polygon", "coordinates": [[[0, 0], [1, 1], [0, 0]]]}
        g._store(_normalize(query), query, 0.0, 0.0, query, True, polygon)
        return polygon

    g._resolve_state = fake_resolve
    g._resolve_country = fake_resolve
    try:
        r = g.geocode("Christchurch")
        # 1. Marker coords come back immediately, boundaries are NOT resolved…
        assert r["lat"] == 1.0 and r["lng"] == 2.0
        assert resolved == []
        assert len(submitted) == 2  # state + country prefetched in background
        # 2. …and cached_info backfills the polygons synchronously.
        info = g.cached_info("Christchurch")
        assert info is not None and info["lat"] == 1.0
        assert info["state_geojson"] is not None
        assert info["country_geojson"] is not None
        assert len(resolved) == 2  # one state + one country, no duplicates
        # 3. A second pass is served entirely from cache (no re-resolution).
        g.cached_info("Christchurch")
        assert len(resolved) == 2
    finally:
        g._boundary_pool = real_pool


def test_db_wal_enabled():
    """app.db runs in WAL mode with a busy timeout — concurrent request
    threads wait instead of raising 'database is locked'."""
    from sqlalchemy import text

    import db

    db.init_db()
    with db.engine.connect() as conn:
        mode = conn.execute(text("PRAGMA journal_mode")).scalar()
        timeout_ms = conn.execute(text("PRAGMA busy_timeout")).scalar()
    assert str(mode).lower() == "wal", mode
    assert int(timeout_ms) >= 30000, timeout_ms


# ---------------------------------------------------------------------------
# Provider order — Omniroute primary, Ollama fallback
# ---------------------------------------------------------------------------
def test_omniroute_primary_ollama_fallback():
    """When Omniroute (primary) is down, the Ollama fallback serves the parse."""
    from fastapi.testclient import TestClient

    import main

    async def _omni_down(prompt):
        return None

    async def _models():
        return ["gemma4:e4b"]

    async def _fake_query(text, model=None):
        assert model == "gemma4:e4b", model
        return [
            {
                "location": "Lisbon",
                "exact_location": "Lisbon, Portugal",
                "start_date": "2024-06-03",
                "end_date": "2024-06-03",
                "category": "Past",
                "notes": "",
                "confirmed": True,
            }
        ]

    client = TestClient(main.app)
    orig = (main.query_omniroute_text, main._fetch_models, main._query_llm)
    main.query_omniroute_text, main._fetch_models, main._query_llm = (
        _omni_down,
        _models,
        _fake_query,
    )
    try:
        r = client.post("/api/parse-itinerary", data={"text": "June 3: Lisbon"})
    finally:
        main.query_omniroute_text, main._fetch_models, main._query_llm = orig
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["provider"] == "ollama", body
    assert body["llm_model"] == "gemma4:e4b", body
    assert body["llm_used"] is True and body["engine"] == "ai", body
    assert body["stops"][0]["location"] == "Lisbon"


def test_health_reports_primary_and_fallback():
    """"/api/health shows the real provider order: Omniroute primary + Ollama
    fallback, so the UI no longer looks Ollama-only."""
    from fastapi.testclient import TestClient

    import main

    async def _models():
        return ["gemma4:e4b"]

    async def _omni_up():
        return True

    client = TestClient(main.app)
    orig = (main._fetch_models, main.omniroute_reachable)
    main._fetch_models, main.omniroute_reachable = _models, _omni_up
    try:
        r = client.get("/api/health")
    finally:
        main._fetch_models, main.omniroute_reachable = orig
    assert r.status_code == 200, r.text
    llm = r.json()["llm"]
    assert llm["primary"] == "omniroute", llm
    assert llm["omniroute"]["reachable"] is True, llm
    assert llm["omniroute"]["model"] == main.EXTRACTION_MODEL, llm
    assert llm["fallback"]["provider"] == "ollama", llm
    assert llm["fallback"]["resolved_model"] == "gemma4:e4b", llm
    assert llm["reachable"] is True, llm

    async def _no_models():
        return []

    async def _omni_down():
        return False

    main._fetch_models, main.omniroute_reachable = _no_models, _omni_down
    try:
        r = client.get("/api/health")
    finally:
        main._fetch_models, main.omniroute_reachable = orig
    llm = r.json()["llm"]
    assert llm["reachable"] is False, llm
    assert llm["omniroute"]["reachable"] is False, llm


def test_resolve_vision_model_picks_installed():
    """The Ollama vision fallback uses the configured model only when it's
    installed — otherwise the smallest available model, never a missing name
    (a hard-coded missing model 404s the fallback every time)."""
    import main

    assert (
        main._resolve_vision_model(
            ["qwen2.5-coder:14b", "deepseek-coder-v2:16b", "gemma4:e4b"]
        )
        == "gemma4:e4b"
    )
    assert (
        main._resolve_vision_model([main.OLLAMA_VISION_MODEL, "qwen2.5-coder:14b"])
        == main.OLLAMA_VISION_MODEL
    )
    assert main._resolve_vision_model([]) == main.OLLAMA_VISION_MODEL


if __name__ == "__main__":
    tests = sorted(
        (name, fn) for name, fn in globals().items()
        if name.startswith("test_") and callable(fn)
    )
    failures = 0
    for name, fn in tests:
        try:
            fn()
            print(f"PASS {name}")
        except Exception as exc:  # noqa: BLE001 — report and keep going
            failures += 1
            print(f"FAIL {name}: {exc!r}")
    print(f"\n{len(tests) - failures}/{len(tests)} passed")
    sys.exit(1 if failures else 0)
