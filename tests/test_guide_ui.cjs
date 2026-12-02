const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {test} = require("node:test");
const vm = require("node:vm");

const app = fs.readFileSync(path.join(__dirname, "../gui/app.js"), "utf8").replace(/\nmain\(\);\s*$/, "");
const start = Date.parse("2026-12-01T12:00:00Z") / 1000;

function loadGuide(windowStart = start, globals = {}) {
  const context = vm.createContext({
    start: windowStart,
    document: {getElementById: () => ({value: "", open: false})},
    ...globals,
  });
  const run = script => vm.runInContext(script, context);
  run(app);
  run(`
    setZone("Australia/Melbourne");
    const range = {start, stop: start + windowSeconds};
    lineup = new Map([
      ["2", {channel: "2", name: "ABC TV"}],
      ["7", {channel: "7", name: "7 Melbourne"}],
      ["70", {channel: "70", name: "7 Melbourne"}],
    ]);
  `);
  return run;
}

test("XMLTV supplies current and future listings, with live data filling gaps", () => {
  const run = loadGuide();
  const rows = run(`
    guideChannels = new Map([
      ["live-2", {id: "live-2", number: "2"}],
      ["live-7", {id: "live-7", number: "7"}],
      ["live-70", {id: "live-70", number: "70"}],
      ["xml-2", {id: "xml-2", number: "2"}],
      ["xml-7", {id: "xml-7", number: "7"}],
      ["xml-70", {id: "xml-70", number: "70"}],
      ["unmapped", {id: "unmapped", name: "Unmapped station", number: null}],
    ]);
    const airing = (guide_channel, title, from, to) => ({
      guide_channel, title, start: start + from, stop: start + to,
    });
    programmes = [
      airing("xml-2", "Evening news", 0, 3600),
      airing("xml-2", "Midnight news", 3600, 7200),
      airing("xml-7", "Film at eleven", 0, 3600),
      airing("xml-7", "Film at eleven", 3600, 7200),
      airing("xml-70", "Late film", 3600, 10800),
      airing("unmapped", "Rural weather", 3600, 5400),
    ];
    guideWindow = {start, programmes: [
      airing("live-2", "Evening news", 60, 7200),
      airing("live-2", "Morning bulletin", 7200, 9000),
      airing("live-7", "Film at eleven", 60, 3660),
      airing("live-70", "Late updates", 0, 3600),
    ]};
    JSON.stringify(groupAirings(programmesInWindow(range, start + 1800), "")
      .map(row => [row.label, row.items.sort((a, b) => a.start - b.start).map(item => [item.title, item.start - start])]));
  `);
  assert.deepEqual(JSON.parse(rows), [
    ["2 · ABC TV", [["Evening news", 0], ["Midnight news", 3600], ["Morning bulletin", 7200]]],
    ["7 · 7 Melbourne", [["Film at eleven", 0], ["Film at eleven", 3600]]],
    ["70 · 7 Melbourne", [["Late updates", 0], ["Late film", 3600]]],
    ["Unmapped station", [["Rural weather", 3600]]],
  ]);
});

test("at 09:17 current listings survive an overlap with the XMLTV schedule starting at 11:00", () => {
  const run = loadGuide(Date.parse("2026-12-02T09:00:00+11:00") / 1000);
  const actual = run(`
    const now = start + 17 * 60;
    const channels = ["2", "7", "70"];
    for (const number of channels) {
      guideChannels.set("xml-" + number, {id: "xml-" + number, number});
      guideChannels.set("live-" + number, {id: "live-" + number, number});
    }
    programmes = channels.map(number => ({
      guide_channel: "xml-" + number, title: "Later", start: start + 7200, stop: start + 10800,
    }));
    guideWindow = {start, programmes: channels.map(number => ({
      guide_channel: "live-" + number, title: "On now", start: start - 600, stop: start + 7500,
    }))};
    const rows = groupAirings(programmesInWindow(range, now), "");
    JSON.stringify([timeLabel(now), ...rows.map(row =>
      row.items.sort((a, b) => a.start - b.start).map(item => [item.title, timeLabel(item.start)]))]);
  `);
  assert.deepEqual(JSON.parse(actual), ["09:17", ...Array.from({length: 3}, () => [
    ["On now", "08:50"], ["Later", "11:00"],
  ])]);
});

test("later Guide API windows are available when XMLTV has no listings", () => {
  const run = loadGuide();
  const length = run(`
    guideSource = "hdhomerun";
    const bounds = timelineBounds(start + 900);
    (bounds.last - bounds.first) / windowSeconds;
  `);
  assert.equal(length, 4);
});

test("Melbourne schedules fill the morning gap when the HDHomeRun live guide cannot load", async () => {
  const start = Date.parse("2026-12-02T09:00:00+11:00") / 1000;
  const requests = [];
  const run = loadGuide(start, {fetch: async url => {
    requests.push(url);
    return {ok: true, json: async () => url === "api/guide-window"
      ? {ok: false, error: {message: "HDHomeRun live guide unavailable"}}
      : {ok: true, guide_channels: [{id: "melbourne:7", number: "7"}], programmes: [
        {guide_channel: "melbourne:7", title: "Morning from Melbourne", start, stop: start + 5400},
        {guide_channel: "melbourne:7", title: "Before noon", start: start + 5400, stop: start + 10800},
        {guide_channel: "melbourne:7", title: "Alternate noon", start: start + 10800, stop: start + 14400},
      ]}};
  }});
  run(`
    const now = start + 77 * 60;
    Date.now = () => now * 1000;
    guideSource = "hdhomerun";
    melbourneFallback = true;
    renderGuide = () => {};
    guideChannels.set("xml-7", {id: "xml-7", number: "7"});
    programmes = [{guide_channel: "xml-7", title: "HDHomeRun midday", start: start + 10800, stop: start + 14400}];
  `);
  await run("loadGuideWindow(range, now)");
  assert.deepEqual(requests, ["api/guide-window", "api/guide-melbourne"]);
  assert.deepEqual(JSON.parse(run(`
    JSON.stringify(programmesInWindow(range, now).sort((a, b) => a.start - b.start).map(item => item.title))
  `)), ["Morning from Melbourne", "Before noon", "HDHomeRun midday"]);
});

test("Melbourne listings fill a later gap while the guide retains every tuner channel", async () => {
  const requests = [];
  const run = loadGuide(start, {fetch: async url => {
    requests.push(url);
    return {ok: true, json: async () => url === "api/guide-window"
      ? {ok: true, guide_channels: [], programmes: []}
      : {ok: true, guide_channels: [{id: "melbourne:2", number: "2"}], programmes: [
        {guide_channel: "melbourne:2", title: "Alternate first show", start, stop: start + 3600},
        {guide_channel: "melbourne:2", title: "Missing show", start: start + 3600, stop: start + 7200},
        {guide_channel: "melbourne:2", title: "Alternate third show", start: start + 7200, stop: start + 10800},
      ]}};
  }});
  run(`
    guideSource = "hdhomerun";
    melbourneFallback = true;
    renderGuide = () => {};
    lineup.set("200", {channel: "200", name: "ABC Radio", url: null});
    guideChannels.set("xml-2", {id: "xml-2", number: "2"});
    programmes = [
      {guide_channel: "xml-2", title: "First show", start, stop: start + 3600},
      {guide_channel: "xml-2", title: "Third show", start: start + 7200, stop: start + 10800},
    ];
  `);
  await run("loadGuideWindow(range, start - 3600)");
  assert.deepEqual(requests, ["api/guide-window", "api/guide-melbourne"]);
  assert.deepEqual(JSON.parse(run(`
    JSON.stringify(groupAirings(programmesInWindow(range, start - 3600), "").map(row =>
      [row.number, row.items.sort((a, b) => a.start - b.start).map(item => item.title)]))
  `)), [["2", ["First show", "Missing show", "Third show"]], ["7", []], ["70", []], ["200", []]]);
});

test("the timeline reaches future XMLTV listings beyond the live fallback", () => {
  const run = loadGuide();
  const result = run(`
    guideSource = "hdhomerun";
    const late = start + 2 * daySeconds;
    const stations = ["2", "7", "70"].map(channel => ({id: "xml-" + channel, number: channel}));
    guideChannels = new Map(stations.map(station => [station.id, station]));
    programmes = stations.map(station => ({
      guide_channel: station.id, title: "Future programme", start: late, stop: late + 3600,
    }));
    const bounds = timelineBounds(start);
    const pageStart = bounds.first + Math.floor((late - bounds.first) / windowSeconds) * windowSeconds;
    const visible = programmesInWindow({start: pageStart, stop: bounds.last}, start);
    JSON.stringify([bounds.last, visible.map(item => guideChannels.get(item.guide_channel).number)]);
  `);
  assert.deepEqual(JSON.parse(result), [start + 2 * 86400 + 3600, ["2", "7", "70"]]);
});
