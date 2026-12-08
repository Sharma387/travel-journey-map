import { useEffect, useMemo, useState } from "react";
import {
  MapContainer,
  Marker,
  Pane,
  Polygon,
  Polyline,
  Popup,
  TileLayer,
  Tooltip,
  useMap,
} from "react-leaflet";
import L from "leaflet";
import "leaflet/dist/leaflet.css";
import {
  START_CENTER,
  START_ZOOM,
  areaColors,
  countryColors,
  worldColors,
  countryMatches,
  loadWorldData,
  geoToLatLngs,
  geoBounds,
  canvasRenderer,
  splitRing,
  chronologicalSort,
} from "../mapShared";

function numberedIcon(order, ambiguous) {
  const color = ambiguous ? "#d97706" : "#2563eb";
  const svg = `<svg width="34" height="42" viewBox="0 0 34 42" xmlns="http://www.w3.org/2000/svg">
  <path d="M17 1C8.2 1 1 8.2 1 17c0 12.2 16 24 16 24s16-11.8 16-24C33 8.2 25.8 1 17 1z" fill="${color}" stroke="#ffffff" stroke-width="2"/>
  <circle cx="17" cy="16.5" r="9" fill="#ffffff"/>
  <text x="17" y="20.5" text-anchor="middle" font-family="system-ui, sans-serif" font-size="11" font-weight="700" fill="${color}">${order}</text>
  </svg>`;
  return L.divIcon({
    className: "tj-pin",
    html: svg,
    iconSize: [34, 42],
    iconAnchor: [17, 42], // tip of the pin
    popupAnchor: [0, -44],
  });
}

// "Zoom to state" button inside a pin popup.
function ZoomToState({ stop }) {
  const map = useMap();
  const onClick = () => {
    const bounds = geoBounds(stop.state_geojson || stop.geojson);
    if (bounds) {
      map.fitBounds(bounds, { padding: [40, 40] });
    } else {
      map.flyTo([stop.lat, stop.lng], Math.max(map.getZoom(), 11), { duration: 0.8 });
    }
  };
  return (
    <button
      type="button"
      onClick={onClick}
      className="mt-1.5 rounded bg-blue-600 px-2 py-0.5 text-[10px] font-medium text-white hover:bg-blue-700"
    >
      🔍 Zoom to state
    </button>
  );
}

function MapController({ positioned, flySignal, focus }) {
  const map = useMap();

  useEffect(() => {
    if (!positioned.length) {
      // Nothing on the map (e.g. after "Clear map") — return to the world view.
      map.setView(START_CENTER, START_ZOOM);
      return;
    }
    const latlngs = positioned.map((s) => [s.lat, s.lng]);
    if (latlngs.length === 1) {
      map.setView(latlngs[0], 12);
    } else {
      map.fitBounds(latlngs, { padding: [40, 40] });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [flySignal, positioned.length]);

  useEffect(() => {
    if (!focus.stamp) return;
    const s = positioned.find((p) => p.order === focus.order);
    if (!s) return;
    // Zoom to the visited STATE (or city polygon as fallback) so the whole
    // region fits on screen; if no polygon exists, just fly to the point.
    const bounds = geoBounds(s.state_geojson || s.geojson);
    if (bounds) {
      map.fitBounds(bounds, { padding: [40, 40] });
    } else {
      map.flyTo([s.lat, s.lng], Math.max(map.getZoom(), 11), { duration: 0.8 });
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [focus.stamp]);

  return null;
}

export default function MapView({
  stops,
  showLines,
  flySignal,
  focus,
  showStates = true,
  showCountries = true,
}) {
  const positioned = useMemo(
    () => chronologicalSort(stops.filter((s) => s.lat != null && s.lng != null)),
    [stops],
  );
  const countries = useMemo(() => {
    const map = new Map();
    for (const s of positioned) {
      const name = s.country_name;
      const geo = s.country_geojson;
      if (!name || !geo || map.has(name)) continue;
      map.set(name, geo);
    }
    return [...map.entries()];
  }, [positioned]);
  const areas = useMemo(() => {
    const map = new Map();
    for (const s of positioned) {
      const geo = s.state_geojson || s.geojson;
      if (!geo) continue;
      // Dedupe by state when a state polygon exists (one fill per state),
      // otherwise fall back to per-city polygons (state fetch may have
      // failed, e.g. small countries without admin boundary data).
      const key = s.state_geojson
        ? s.state_name || s.exact_location || s.location
        : s.exact_location || s.location;
      if (map.has(key)) continue;
      map.set(key, geo);
    }
    return [...map.entries()];
  }, [positioned]);
  const line = positioned.map((s) => [s.lat, s.lng]);
  const [legendOpen, setLegendOpen] = useState(true);
  const [worldData, setWorldData] = useState(null);

  useEffect(() => {
    let cancelled = false;
    loadWorldData()
      .then((data) => {
        if (!cancelled) setWorldData(data);
      })
      .catch(() => {
        /* world shading is optional — states/markers still render */
      });
    return () => {
      cancelled = true;
    };
  }, []);

  // Country names actually visited (for the deeper tint + legend).
  const visitedCountries = useMemo(() => {
    const set = new Set();
    for (const s of positioned) {
      if (s.country_name) set.add(s.country_name);
    }
    return set;
  }, [positioned]);

  // All ~177 world countries as [name, rings] pairs (drawn beneath everything).
  // Rings are split at the antimeridian so Russia/Antarctica/Fiji don't draw a
  // straight line across the map; Antarctica is skipped (bottom blob noise).
  const worldCountries = useMemo(() => {
    if (!worldData || !Array.isArray(worldData.features)) return [];
    return worldData.features.flatMap((f) => {
      const name = (f.properties || {}).name || (f.properties || {}).NAME || "";
      if (!name || name === "Antarctica") return [];
      const rings = geoToLatLngs(f.geometry).flatMap(splitRing);
      if (!rings.length) return [];
      const visited = [...visitedCountries].some((c) => countryMatches(name, c));
      return [{ name, visited, rings }];
    });
  }, [worldData, visitedCountries]);

  return (
    <div className="relative h-full w-full">
      <MapContainer center={START_CENTER} zoom={START_ZOOM} scrollWheelZoom className="h-full w-full">
        <TileLayer
          attribution='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors &copy; <a href="https://carto.com/attributions">CARTO</a>'
          url="https://{s}.basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}{r}.png"
          subdomains="abcd"
        />

        {/* Whole-world country shading — every country gets a light colour,
            visited ones slightly deeper. Drawn in a low z-index pane so it
            always sits beneath the state fills regardless of load order. */}
        <Pane name="world" style={{ zIndex: 250 }}>
          {showCountries &&
            worldCountries.flatMap(({ name, visited, rings }) => {
              const { fill, stroke } = worldColors(name, visited);
              return rings.map((latlngs, i) => (
                <Polygon
                  key={`world-${name}-${i}`}
                  positions={latlngs}
                  pathOptions={{
                    color: stroke,
                    fillColor: fill,
                    fillOpacity: 0.55,
                    weight: visited ? 1.6 : 0.7,
                    opacity: 0.9,
                    renderer: canvasRenderer,
                  }}
                />
              ));
            })}
        </Pane>

        {/* Country-level light fills — drawn beneath the state fills. */}
        {showCountries &&
          countries.flatMap(([name, geo]) => {
            const rings = geoToLatLngs(geo);
            if (!rings.length) return [];
            const { fill, stroke } = countryColors(name);
            return rings.map((latlngs, i) => (
              <Polygon
                key={`country-${name}-${i}`}
                positions={latlngs}
                pathOptions={{
                  color: stroke,
                  fillColor: fill,
                  fillOpacity: 0.65,
                  weight: 1.5,
                  opacity: 0.9,
                  renderer: canvasRenderer,
                }}
              />
            ));
          })}

        {/* State/region boundary fills — override the country colour where the
            traveller actually visited, so visited states clearly pop. */}
        {showStates &&
          areas.flatMap(([key, geo]) => {
            const rings = geoToLatLngs(geo);
            if (!rings.length) return [];
            const { fill, stroke } = areaColors(key);
            return rings.map((latlngs, i) => (
              <Polygon
                key={`area-${key}-${i}`}
                positions={latlngs}
                pathOptions={{
                  color: stroke,
                  fillColor: fill,
                  fillOpacity: 0.9,
                  weight: 2.5,
                  opacity: 0.95,
                  renderer: canvasRenderer,
                }}
              />
            ));
          })}

        {showLines && line.length > 1 && (
          <>
            <Polyline positions={line} pathOptions={{ color: "#ffffff", weight: 6, opacity: 0.9 }} />
            <Polyline positions={line} pathOptions={{ color: "#2563eb", weight: 3, opacity: 0.9 }} />
          </>
        )}

        {positioned.map((s) => (
          <Marker
            key={`${s.order}-${s.lat}-${s.lng}-${s.is_ambiguous ? "amb" : "ok"}`}
            position={[s.lat, s.lng]}
            icon={numberedIcon(s.order, s.is_ambiguous)}
          >
            <Tooltip direction="top" offset={[0, -34]} opacity={0.95} className="tj-tip">
              <span className="text-xs font-medium">
                {s.order}. {s.location}
              </span>
            </Tooltip>
            <Popup>
              <div className="min-w-[150px] text-xs">
                <div className="font-bold">
                  {s.order}. {s.location}
                </div>
                {s.exact_location && s.exact_location !== s.location && (
                  <div className="mt-0.5 text-[10px] text-slate-400">{s.exact_location}</div>
                )}
                {(s.start_date || s.end_date) && (
                  <div className="mt-0.5 text-slate-600">
                    {s.start_date || "?"}
                    {s.end_date && s.end_date !== s.start_date ? ` → ${s.end_date}` : ""}
                  </div>
                )}
                {s.category && (
                  <span className="mt-0.5 inline-block rounded-full bg-slate-100 px-1.5 py-0.5 text-[10px] font-medium text-slate-600">
                    {s.category}
                  </span>
                )}
                {s.notes && <div className="mt-0.5 text-slate-500">{s.notes}</div>}
                {s.lat != null && s.lng != null && (
                  <div
                    className="mt-0.5 font-mono text-[10px] text-slate-400"
                    title="Coordinates of this stop"
                  >
                    lat {s.lat.toFixed(4)}, lng {s.lng.toFixed(4)}
                  </div>
                )}
                {s.is_ambiguous && (
                  <div className="mt-1 rounded bg-amber-50 px-1.5 py-1 text-[10px] text-amber-700">
                    ⚠ {s.warning || "Ambiguous location — verify the region."}
                  </div>
                )}
                <ZoomToState stop={s} />
              </div>
            </Popup>
          </Marker>
        ))}

        <MapController positioned={positioned} flySignal={flySignal} focus={focus} />
      </MapContainer>

      {/* Collapsible color legend for the visited country/state fills. */}
      {(showStates && areas.length > 0) || (showCountries && countries.length > 0) ? (
        <div className="absolute bottom-3 right-3 z-[1000] w-48 overflow-hidden rounded-lg border border-slate-200 bg-white/95 shadow-lg">
          <button
            onClick={() => setLegendOpen((v) => !v)}
            className="flex w-full items-center justify-between px-2.5 py-1.5 text-[11px] font-semibold text-slate-600 hover:bg-slate-50"
          >
            <span>🗺️ Visited areas</span>
            <span className="text-slate-400">{legendOpen ? "▾" : "▸"}</span>
          </button>
          {legendOpen && (
            <div className="max-h-52 overflow-y-auto border-t border-slate-100 px-2 py-1.5">
              {showCountries && worldCountries.length > 0 && (
                <p className="pb-1 text-[10px] text-slate-400">
                  🌍 All countries shaded · deeper = visited
                </p>
              )}
              {showCountries &&
                worldCountries
                  .filter((c) => c.visited)
                  .map(({ name }) => (
                    <div key={name} className="flex items-center gap-1.5 py-[3px] text-[11px] text-slate-600">
                      <span
                        className="h-2.5 w-2.5 shrink-0 rounded-[3px] border border-white shadow-sm"
                        style={{ background: worldColors(name, true).fill }}
                      />
                      <span className="truncate">{name}</span>
                    </div>
                  ))}
              {showStates && areas.length > 0 && (
                <div className="my-1 border-t border-slate-100" />
              )}
              {showStates &&
                areas.map(([key]) => (
                  <div key={key} className="flex items-center gap-1.5 py-[3px] text-[11px] text-slate-600">
                    <span
                      className="h-2.5 w-2.5 shrink-0 rounded-[3px] border border-white shadow-sm"
                      style={{ background: areaColors(key).fill }}
                    />
                    <span className="truncate">{key}</span>
                  </div>
                ))}
            </div>
          )}
        </div>
      ) : null}

      {!positioned.length && (
        <div className="pointer-events-none absolute inset-0 flex items-center justify-center">
          <div className="rounded-xl bg-white/90 px-5 py-4 text-center shadow">
            <div className="text-2xl">🧭</div>
            <p className="mt-1 text-sm font-medium text-slate-600">Your journey will appear here</p>
            <p className="text-xs text-slate-400">Upload an itinerary to plot your stops</p>
          </div>
        </div>
      )}
    </div>
  );
}
