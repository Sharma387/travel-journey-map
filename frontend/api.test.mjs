// Focused test for centralized 401 handling in src/api.js.
//
// Run:  node api.test.mjs   (from the frontend/ directory — no framework needed)
//
// Verifies:
//   - a 401 from any endpoint invokes the registered unauthorized handler
//   - the login endpoint's own 401s do NOT invoke it (login errors stay local)
//   - successful requests and 204s are unaffected
//   - parallel 401s re-invoke the handler safely (idempotent by contract)

import assert from "node:assert/strict";

// Mock fetch BEFORE importing api.js (it only uses fetch at call time).
const jsonResponse = (body, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

let nextResponse = null;
globalThis.fetch = async () => nextResponse;

const api = await import("./src/api.js");

let unauthorizedCalls = 0;
api.setUnauthorizedHandler(() => {
  unauthorizedCalls += 1;
});

// 1. 401 from an authenticated endpoint -> handler fires, error still thrown.
nextResponse = jsonResponse({ detail: "Invalid or expired token." }, 401);
await assert.rejects(
  api.fetchJourneys("some-expired-token"),
  /Invalid or expired token/,
);
assert.equal(unauthorizedCalls, 1, "handler should fire on 401");

// 2. 401 from the login endpoint -> handler must NOT fire (login shows its
//    own error message via LoginPage's catch).
nextResponse = jsonResponse({ detail: "Invalid username or password." }, 401);
await assert.rejects(api.login("admin", "wrong"), /Invalid username or password/);
assert.equal(unauthorizedCalls, 1, "login 401 must not trigger the handler");

// 3. Successful requests pass through untouched.
nextResponse = jsonResponse({ id: 1, username: "admin" });
const me = await api.fetchMe("valid-token");
assert.equal(me.username, "admin");
assert.equal(unauthorizedCalls, 1);

// 4. 204 responses still resolve to null (existing contract).
nextResponse = new Response(null, { status: 204 });
assert.equal(await api.deleteJourney(7, "valid-token"), null);

// 5. Parallel 401s re-invoke the handler (App's handler is idempotent).
nextResponse = jsonResponse({ detail: "Invalid or expired token." }, 401);
await Promise.allSettled([
  api.fetchJourneys("expired"),
  api.fetchJourney(3, "expired"),
  api.fetchFamilyJourneys("expired"),
]);
assert.equal(unauthorizedCalls, 4, "each parallel 401 re-fires the handler");

// 6. Unregistering stops interception.
api.setUnauthorizedHandler(null);
nextResponse = jsonResponse({ detail: "Invalid or expired token." }, 401);
await assert.rejects(api.fetchJourneys("expired"), /Invalid or expired token/);
assert.equal(unauthorizedCalls, 4, "unregistered handler must not fire");

console.log("ALL FRONTEND API 401 TESTS PASSED");
