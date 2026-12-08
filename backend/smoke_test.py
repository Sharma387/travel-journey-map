"""Quick smoke test for the backend (run: .venv/bin/python smoke_test.py).

Exercises every endpoint without requiring the network. Text parsing needs the
local AI (Omniroute/Ollama): the test passes whether it's up (stops come back)
or down (a clear 422 "start your model server" error — the old silent
heuristic fallback was removed). Tabular uploads prefer the AI too; sections
3–4 stub the AI offline to test the deterministic structured fallback
(the AI-first path is covered by test_fixes.py). Geocoding is tested via the
SQLite cache + a stub geolocator.
"""
import io
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from fastapi.testclient import TestClient  # noqa: E402
import main  # noqa: E402
from geocoder import Geocoder, _normalize  # noqa: E402

client = TestClient(main.app)

# 1. health
r = client.get("/api/health")
assert r.status_code == 200 and r.json()["status"] == "ok", r.text
print("health OK ->", r.json()["llm"])

# 2. parse raw text — AI-only: 200 with stops when Omniroute/Ollama is up,
#    otherwise a clear 422 asking the user to start their model server.
itinerary = """Day 1 - June 3: Landed in Lisbon, walked Alfama.
June 4: Sintra, Pena Palace all morning.
Day 5 - June 7: Flew to Barcelona, Sagrada Familia at 3pm."""
r = client.post("/api/parse-itinerary", data={"text": itinerary})
if r.status_code == 200:
    body = r.json()
    assert body["stops"], body
    assert body["llm_used"] is True, body  # no heuristic fallback anymore
    print("parse text OK ->", len(body["stops"]), "stops, llm_used =", body["llm_used"])
else:
    assert r.status_code == 422, r.text
    assert "ollama" in r.json()["detail"].lower(), r.text
    print("parse text OK -> AI down, clear 422:", r.json()["detail"])

# 3+4. parse CSV / XLSX — deterministic structured fallback. The AI is stubbed
#      offline so these stay deterministic regardless of whether Omniroute /
#      Ollama is running (with a live AI the table text routes through the model
#      instead — covered in test_fixes.py + the live check).
async def _ai_down_omniroute(prompt):
    return None


async def _ai_down_models():
    return []


_ai_orig = (main.query_omniroute_text, main._fetch_models)
main.query_omniroute_text, main._fetch_models = _ai_down_omniroute, _ai_down_models
try:
    csv_bytes = b'Location,Date,Notes\n"Paris, France",2024-09-10,Eiffel Tower\n"Rome, Italy",2024-09-12,Colosseum\n'
    r = client.post("/api/parse-itinerary", files={"file": ("trip.csv", csv_bytes, "text/csv")})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source_type"] == "csv" and body["engine"] == "structured"
    assert body["llm_used"] is False and len(body["stops"]) == 2
    first = body["stops"][0]
    assert first["location"] == "Paris, France"
    assert first["exact_location"] == "Paris, France"
    assert first["start_date"] == "2024-09-10"
    assert first["end_date"] == "2024-09-10"
    assert first["category"] == "Past"  # 2024-09-10 < today
    print("parse csv OK (structured fallback) ->", first)

    # 4. parse XLSX (structured fallback via pandas)
    import pandas as pd  # noqa: E402
    buf = io.BytesIO()
    pd.DataFrame({"Location": ["Kyoto, Japan"], "Date": ["2024-11-01"], "Notes": ["Temples"]}).to_excel(buf, index=False)
    r = client.post(
        "/api/parse-itinerary",
        files={"file": ("trip.xlsx", buf.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
    )
    assert r.status_code == 200, r.text
    assert r.json()["engine"] == "structured"
    assert r.json()["stops"][0]["location"] == "Kyoto, Japan"
    print("parse xlsx OK (structured fallback)")
finally:
    main.query_omniroute_text, main._fetch_models = _ai_orig

# 5. unsupported file type -> 400
r = client.post("/api/parse-itinerary", files={"file": ("archive.zip", b"PK\x03\x04", "application/zip")})
assert r.status_code == 400, r.text
print("unsupported type OK -> 400")

# 6. geocode: cached hit (no network)
tmp = tempfile.mktemp(suffix=".db")
g = Geocoder(delay=0, db_path=tmp)
# Seed a modern-shaped cache row (state/country fields present) — rows
# without state_query are treated as legacy and re-geocoded to backfill.
g._store(
    _normalize("Testville"), "Testville", 1.5, 2.5, "Testville, Testland", True,
    state_name="Testland Region", state_query="Testland Region, Testland",
    country_name="Testland", country_query="Testland",
)
res = g.geocode_many(["Testville"])
assert res[0]["found"] and res[0]["cached"] and res[0]["lat"] == 1.5
print("geocode cached OK ->", res[0])

# 7. geocode: not-found path (stub geolocator, no network)
class NotFoundGeolocator:
    def geocode(self, *a, **k):
        return None

g2 = Geocoder(delay=0, db_path=tmp)
g2._geolocator = NotFoundGeolocator()
res = g2.geocode_many(["ZZZ-no-such-place-98765"])
assert not res[0]["found"] and res[0]["error"]
print("geocode not-found OK ->", res[0]["error"])

# 8. geocode endpoint (stub geolocator injected into app instance)
main.geocoder._geolocator = NotFoundGeolocator()
r = client.post("/api/geocode", json={"locations": ["Atlantis"]})
assert r.status_code == 200
assert r.json()["results"][0]["found"] is False
r = client.post("/api/geocode", json={"location": "Atlantis"})
assert r.status_code == 200 and len(r.json()["results"]) == 1
print("geocode endpoint OK")

# 9. geocode endpoint: bad request
r = client.post("/api/geocode", json={})
assert r.status_code == 400, r.text
print("geocode empty OK -> 400")

# 10. geocode stops path: feasibility/velocity check flags a same-day jump
#     Auckland (-36.85, 174.76) -> Hamilton OH (39.4, -84.56) = ~13 400 km
#     13 400 / max(0, 8) ≈ 1675 km/h > 900  --> is_ambiguous: True.
#     Uses a temp DB + stub geolocator so the real cache is not polluted.
orig_geocoder = main.geocoder
main.geocoder = Geocoder(delay=0, db_path=tempfile.mktemp(suffix=".db"))
# Seed modern-shaped cache rows (state/country data present) so the supplied
# coordinates are used as-is and feasibility is checked — fully offline.
for _name, _lat, _lng in (
    ("Auckland, New Zealand", -36.85, 174.76),
    ("Hamilton, Ohio, USA", 39.4, -84.56),
):
    main.geocoder._store(
        _normalize(_name), _name, _lat, _lng, _name, True,
        state_name="Region", state_query=f"Region, {_name}",
        country_name="Country", country_query="Country",
    )
main.geocoder._geolocator = NotFoundGeolocator()
try:
    r = client.post(
        "/api/geocode",
        json={
            "stops": [
                {
                    "order": 1,
                    "location": "Auckland",
                    "exact_location": "Auckland, New Zealand",
                    "start_date": "2024-01-01",
                    "end_date": "2024-01-01",
                    "lat": -36.85,
                    "lng": 174.76,
                },
                {
                    "order": 2,
                    "location": "Hamilton",
                    "exact_location": "Hamilton, Ohio, USA",
                    "start_date": "2024-01-01",
                    "end_date": "2024-01-01",
                    "lat": 39.4,
                    "lng": -84.56,
                },
            ]
        },
    )
finally:
    main.geocoder = orig_geocoder
assert r.status_code == 200, r.text
body = r.json()
feas = body["feasibility"]
assert len(feas) == 2
assert feas[0]["is_ambiguous"] is False
assert feas[1]["is_ambiguous"] is True, feas
assert feas[1]["warning"], feas
assert feas[1]["candidates"] == ["Hamilton"], feas[1]["candidates"]
# results preserved the supplied coordinates without network calls
assert body["results"][1]["lat"] == 39.4 and body["results"][1]["lng"] == -84.56
print("geocode stops + feasibility OK ->", feas[1]["warning"][:90], "…")

print("\nALL BACKEND SMOKE TESTS PASSED")
