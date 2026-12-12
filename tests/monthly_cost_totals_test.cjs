"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const source = fs.readFileSync("renault_trips/www/renault_trips/costs.js", "utf8");
const html = fs.readFileSync("renault_trips/www/renault_trips/costs.html", "utf8");
const context = {
  toNumber(value) {
    if (value === null || value === undefined || value === "") return null;
    const number = Number(value);
    return Number.isFinite(number) ? number : null;
  },
  monthlyRowsEl: { replaceChildren() { this.rows = []; }, appendChild(row) { this.rows.push(row); } },
  monthlyTotalsEl: { replaceChildren() { this.innerHTML = ""; } },
  monthlyEmptyEl: {},
  monthlySummaryEl: {},
  document: { createElement() { return {}; } },
  t: key => key,
  formatNumber: value => Number.isFinite(value) ? String(value) : "-",
  formatMonth: key => key,
};
vm.createContext(context);
const normalizeStart = source.indexOf("function normalizeCostDays(");
const normalizeEnd = source.indexOf("function mergeDailyCostRows(", normalizeStart);
const helpersStart = source.indexOf("function aggregateMonthly(");
const helpersEnd = source.indexOf("async function syncCostHistory(", helpersStart);
const renderStart = source.indexOf("function renderMonthlyHistory(");
const renderEnd = source.indexOf("function prepareCanvas(", renderStart);
assert.ok(normalizeStart >= 0 && normalizeEnd > normalizeStart);
assert.ok(helpersStart >= 0 && helpersEnd > helpersStart);
assert.ok(renderStart >= 0 && renderEnd > renderStart);
vm.runInContext(source.slice(normalizeStart, normalizeEnd)
  + source.slice(source.indexOf("function mergeDailyCostRows("), source.indexOf("function aggregateMonthly("))
  + source.slice(helpersStart, helpersEnd) + source.slice(renderStart, renderEnd)
  + "\nthis.helpers = { aggregateMonthly, summarizeMonthlyHistory, renderMonthlyHistory };", context);

const days = [
  { day: "2026-10-01", km: 100, energy_kwh: 20, cost_eur: 10, trips: 2 },
  { day: "2026-11-01", km: 900, energy_kwh: 90, cost_eur: 18, trips: 6 },
  { day: "2026-11-02", km: 50, energy_kwh: 10, cost_eur: 3.5, trips: 1 },
  { day: "bad", km: 9999, energy_kwh: 9999, cost_eur: 9999, trips: 99 },
  { day: "2026-12-01", km: 5, energy_kwh: null, cost_eur: null, trips: 1 },
];
const months = context.helpers.aggregateMonthly(days);
assert.equal(months.length, 2);
const total = context.helpers.summarizeMonthlyHistory(months);
assert.equal(total.trips, 9);
assert.equal(total.km, 1050);
assert.equal(total.energy, 120);
assert.equal(total.cost, 31.5);
assert.equal(total.costPer100, 3);
assert.equal(total.consumption, 120 / 1050 * 100);
assert.notEqual(total.costPer100, months.reduce((sum, m) => sum + m.costPer100, 0) / months.length);

context.helpers.renderMonthlyHistory(days);
assert.equal(context.monthlyRowsEl.rows.length, 2);
assert.equal(context.monthlyTotalsEl.hidden, false);
assert.match(context.monthlyTotalsEl.innerHTML, /allMonthsTotal/);
assert.match(context.monthlyTotalsEl.innerHTML, /31.5/);
assert.match(html, /<tfoot id="monthlyTotals" hidden><\/tfoot>/);
assert.match(source, /allMonthsTotal: "All months total"/);
assert.match(source, /allMonthsTotal: "Visi mēneši kopā"/);

const footerInitStart = source.indexOf("const monthlyTotalsEl =");
const footerInitEnd = source.indexOf("monthlyTotalsEl.hidden = true;", footerInitStart)
  + "monthlyTotalsEl.hidden = true;".length;
for (const cachedHtml of [true, false]) {
  let created = 0;
  const footer = {};
  const initContext = {
    document: { getElementById: () => cachedHtml ? null : footer },
    monthlyRowsEl: { closest: () => ({ createTFoot: () => { created += 1; return footer; } }) },
  };
  vm.createContext(initContext);
  vm.runInContext(source.slice(footerInitStart, footerInitEnd), initContext);
  assert.equal(footer.id, "monthlyTotals");
  assert.equal(footer.hidden, true);
  assert.equal(created, cachedHtml ? 1 : 0);
}

context.helpers.renderMonthlyHistory([]);
assert.equal(context.monthlyTotalsEl.hidden, true);
assert.equal(context.monthlyTotalsEl.innerHTML, "");
const stationary = context.helpers.summarizeMonthlyHistory([{ km: 0, energy: 2, cost: 0, trips: 0 }]);
assert.ok(Number.isNaN(stationary.costPer100));
assert.ok(Number.isNaN(stationary.consumption));
assert.equal(stationary.cost, 0);
console.log("Monthly cost totals tests passed");

const syncStart = source.indexOf("async function syncCostHistory(");
const syncEnd = source.indexOf("function formatNumber(", syncStart);
assert.ok(syncStart >= 0 && syncEnd > syncStart);
vm.runInContext(source.slice(syncStart, syncEnd) + "\nthis.sync = syncCostHistory;", context);
context.groupDaily = rows => rows.map(row => ({ ...row, key: row.key || row.day }));

async function testFailedSaveKeepsStoredMonths() {
  const saved = [
    { day: "2026-07-15", km: 100, energy_kwh: 20, cost_eur: 4, trips: 4 },
    { day: "2026-08-15", km: 400, energy_kwh: 60, cost_eur: 12, trips: 8 },
  ];
  let calls = 0;
  context.haFetch = async (path, options) => {
    calls += 1;
    if (options?.method === "POST") throw new Error("500 Internal Server Error");
    return { days: saved };
  };
  const live = [
    { day: "2026-08-15", km: 20, energy: 5, cost: 1, trips: 1 },
    { day: "2026-12-12", km: 50, energy: 10, cost: 3, trips: 2 },
  ];
  const result = await context.sync(live);
  assert.equal(calls, 2);
  assert.equal(result.length, 3);
  assert.equal(result[0].key, "2026-07-15");
  assert.equal(result[1].km, 400, "Failed saves must not replace retained totals with partial live data");
  const total = context.helpers.summarizeMonthlyHistory(context.helpers.aggregateMonthly(result));
  assert.equal(total.km, 550);
  assert.equal(total.cost, 19);

  let submitted;
  context.haFetch = async (path, options) => {
    if (!options) return { days: saved };
    submitted = options.body.days;
    return { days: [...saved, ...submitted] };
  };
  const successful = await context.sync(live);
  assert.equal(submitted.length, 1, "A partial older day must not be sent over a fuller retained day");
  assert.equal(submitted[0].day, "2026-12-12");
  assert.equal(successful.find(row => row.key === "2026-08-15").km, 400);

  const correction = [{ day: "2026-08-15", km: 400, energy: 60, cost: 14, trips: 8 }];
  const corrected = await context.sync(correction);
  assert.equal(submitted.length, 1, "A full day's corrected cost remains updatable");
  assert.equal(submitted[0].cost_eur, 14);
  assert.equal(corrected.find(row => row.key === "2026-08-15").cost, 14);

  context.haFetch = async () => { throw new Error("GET unavailable"); };
  const withoutArchive = await context.sync(live);
  assert.equal(withoutArchive.length, 2);
  console.log("Monthly history failed-save preservation tests passed");
}
testFailedSaveKeepsStoredMonths().catch(error => { console.error(error); process.exitCode = 1; });
