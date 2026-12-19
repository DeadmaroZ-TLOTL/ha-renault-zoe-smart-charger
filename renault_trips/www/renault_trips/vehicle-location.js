"use strict";

window.RenaultLocation = (() => {
  const trackerId = "device_tracker.location";
  const activityId = "sensor.last_location_activity";
  const recentMs = 15 * 60 * 1000;

  function coordinate(value, limit) {
    if (typeof value !== "number" && (typeof value !== "string" || !value.trim())) return null;
    const number = Number(value);
    return Number.isFinite(number) && Math.abs(number) <= limit ? number : null;
  }

  function describe(states, language, now = Date.now()) {
    const tracker = states[trackerId];
    const zone = tracker?.state?.trim();
    if (!zone || ["unavailable", "unknown", "none"].includes(zone)) return null;
    const lat = coordinate(tracker.attributes?.latitude, 90);
    const lon = coordinate(tracker.attributes?.longitude, 180);
    if (lat === null || lon === null || (lat === 0 && lon === 0)) return null;

    // HA can refresh the tracker long after the vehicle's last GPS fix.
    const activity = states[activityId]?.state;
    const time = /^\d{4}-\d{2}-\d{2}T/.test(activity) ? Date.parse(activity) : NaN;
    const dated = Number.isFinite(time) && time > 0 && time <= now;
    const recent = dated && now - time <= recentMs;
    const lv = language === "lv";
    const title = recent
      ? (lv ? "Auto atrašanās vieta" : "Vehicle location")
      : (lv ? "Pēdējā zināmā vieta" : "Last known location");
    const coordinates = `${lat.toFixed(5)}, ${lon.toFixed(5)}`;
    const label = zone === "not_home" ? coordinates
      : zone === "home" ? (lv ? "Mājās" : "Home") : zone.replaceAll("_", " ");
    const note = dated
      ? "GPS · " + new Intl.DateTimeFormat(lv ? "lv-LV" : "en-GB", {
        timeZone: "Europe/Riga", day: "2-digit", month: "short", year: "numeric",
        hour: "2-digit", minute: "2-digit", hourCycle: "h23",
      }).format(time)
      : (lv ? "GPS laiks nav zināms" : "GPS time unknown");
    return { lat, lon, title, label, coordinates, note, recent };
  }

  return { trackerId, activityId, describe };
})();
