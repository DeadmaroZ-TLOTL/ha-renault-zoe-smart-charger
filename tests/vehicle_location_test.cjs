"use strict";
const assert = require("node:assert/strict");
const vm = require("node:vm");
const fs = require("node:fs");
const path = require("node:path");
const root = path.join(__dirname, "../renault_trips/www/renault_trips");
const context = { window: {} };
vm.runInNewContext(fs.readFileSync(path.join(root, "vehicle-location.js"), "utf8"), context);
const { describe, trackerId, activityId } = context.window.RenaultLocation;
const now = Date.parse("2026-01-03T08:30:00Z");
const states = {
  [trackerId]: {
    state: "not_home",
    attributes: { latitude: 56.123456, longitude: "24.1" },
    last_updated: new Date(now).toISOString(),
  },
  [activityId]: { state: "2026-01-03T08:15:00Z" },
};
const vehicle = (language = "en") => describe(states, language, now);
assert.equal(vehicle().label, "56.12346, 24.10000");
assert.equal(vehicle().recent, true);
assert.match(vehicle().note, /10:15/);
states[trackerId].state = "home";
assert.equal(vehicle("lv").label, "Mājās");
states[trackerId].state = "Test_zone";
assert.equal(vehicle().label, "Test zone");
states[activityId].state = "2026-01-03T08:14:59Z";
assert.equal(vehicle().title, "Last known location");
assert.equal(vehicle("lv").title, "Pēdējā zināmā vieta");
for (const state of [undefined, "unknown", "unavailable", "2026-01-03T08:31:00Z"]) {
  states[activityId].state = state;
  assert.equal(vehicle().recent, false);
  assert.equal(vehicle().note, "GPS time unknown");
}
for (const state of ["unavailable", "unknown", ""]) {
  states[trackerId].state = state;
  assert.equal(vehicle(), null);
}
states[trackerId].state = "not_home";
for (const [latitude, longitude] of [[null, 24], [0, 0], ["", 24], [91, 24],
  [56, -181], [56, undefined], [true, 1], ["unknown", 1], [1, Infinity]]) {
  states[trackerId].attributes = { latitude, longitude };
  assert.equal(vehicle(), null);
}
assert.equal(describe({}, "lv"), null);
console.log("Vehicle location, GPS timestamps, zones and missing states passed.");
