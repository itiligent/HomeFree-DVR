const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {test} = require("node:test");
const vm = require("node:vm");

const app = fs.readFileSync(path.join(__dirname, "../gui/app.js"), "utf8").replace(/\nmain\(\);\s*$/, "");

test("Record now stays available for a second tuner and returns when a recording stops", async () => {
  const elements = new Map();
  const calls = [];
  const timers = new Map();
  let free = 2, nextTimer = 0;
  const document = {getElementById(id) {
    if (!elements.has(id)) {
      elements.set(id, {value: "", dataset: {}, classList: {toggle() {}}, close() {}});
    }
    return elements.get(id);
  }};
  const context = vm.createContext({
    document,
    confirm: () => true,
    fetch: async url => {
      calls.push(url);
      return {ok: true, json: async () => ({
        ok: true, device: {total: 2, free, unknown: 0}, job: {status: "recording"},
      })};
    },
    setTimeout: (callback, delay) => {
      timers.set(++nextTimer, {callback, delay});
      return nextTimer;
    },
    clearTimeout: id => timers.delete(id),
  });
  const run = script => vm.runInContext(script, context);
  run(app);
  run(`
    refreshJobs = () => {};
    renderJobs = () => {};
    $("manual-form").dataset.live = "true";
    $("manual-channel").value = "2";
  `);
  const badge = document.getElementById("tuners");
  const record = document.getElementById("record-now");
  const poll = async () => {
    assert.equal(timers.size, 1);
    const [id, {callback, delay}] = timers.entries().next().value;
    assert.equal(delay, 5000);
    timers.delete(id);
    await callback();
  };

  await run("refreshStatus()");
  assert.equal(badge.textContent, "2 / 2 tuners free");
  await run("submitManual({preventDefault() {}})");
  assert.deepEqual(calls.slice(-2), ["api/record-now", "api/status"]);
  await new Promise(setImmediate);

  free = 1;
  await poll();
  assert.equal(badge.textContent, "1 / 2 tuners free");
  assert.equal(record.disabled, false);
  assert.equal(Boolean(record.hidden), false);
  await run("submitManual({preventDefault() {}})");
  assert.deepEqual(calls.slice(-2), ["api/record-now", "api/status"]);
  await new Promise(setImmediate);

  free = 0;
  await poll();
  assert.equal(record.disabled, true);
  assert.equal(Boolean(record.hidden), false);
  await run('stopOrCancelJob({id: "recording", programme_title: "Live programme", status: "recording"}, {})');
  assert.deepEqual(calls.slice(-2), ["api/cancel", "api/status"]);
  await new Promise(setImmediate);

  free = 1;
  await poll();
  assert.equal(badge.textContent, "1 / 2 tuners free");
  assert.equal(record.disabled, false);
});
