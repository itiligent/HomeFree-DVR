const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {test} = require("node:test");
const vm = require("node:vm");

const app = fs.readFileSync(path.join(__dirname, "../gui/app.js"), "utf8").replace(/\nmain\(\);\s*$/, "");

test("queued cancellations delete in one action and older cancelled history remains deletable", async () => {
  function element() {
    return {value: "", dataset: {}, children: [], classList: {toggle() {}},
      append(...children) { this.children.push(...children); },
      replaceChildren(...children) { this.children = children; },
      addEventListener() {}, setAttribute() {}, showModal() {}, close() {}};
  }
  const elements = new Map();
  const document = {createElement: element, getElementById(id) {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  }};
  const confirmations = [], requests = [];
  const context = vm.createContext({document,
    confirm: message => {
      confirmations.push(message);
      return true;
    },
    fetch: async (url, {body}) => {
      requests.push([url, JSON.parse(body)]);
      return {ok: true, json: async () => ({ok: true, deleted: url === "api/cancel"})};
    },
  });
  const run = script => vm.runInContext(script, context);
  run(app);
  run(`
    setZone("Australia/Melbourne");
    refreshJobs = () => {};
    refreshStatus = () => {};
    settingsRevision = 3;
    const cancelled = {id: "cancelled", kind: "scheduled", status: "cancelled", actual_start: null,
      output_bytes: 0, output_path: "/recordings/show.ts", programme_title: "Morning show",
      channel: "2", channel_name: "ABC TV", planned_start: 1796162400, planned_stop: 1796166000};
    jobs = [cancelled, {...cancelled, id: "queued", status: "queued"}];
    $("job-filter").value = "history";
    renderJobs();
    showJob(cancelled);
  `);
  const rows = document.getElementById("jobs");
  assert.equal(rows.children.length, 1);
  assert.deepEqual(rows.children[0].children.at(-1).children.map(button => button.textContent), ["Delete"]);
  assert.equal(document.getElementById("delete-job").textContent, "Delete cancelled job");
  assert.equal(document.getElementById("delete-job").hidden, false);
  assert.equal(document.getElementById("open-job").hidden, true);
  await run('$("delete-job").onclick()');
  assert.deepEqual(confirmations, ["Delete the cancelled job “Morning show”?"]);
  assert.deepEqual(requests, [["api/delete-recording", {id: "cancelled", settings_revision: 3, confirmed: true}]]);
  assert.equal(rows.children.length, 0);
  assert.equal(document.getElementById("notice").textContent, "Cancelled job deleted.");
  run(`
    jobs.push({...cancelled, id: "running-scheduled", status: "recording"},
              {...cancelled, id: "running-manual", kind: "immediate", status: "recording"});
    $("job-filter").value = "active";
    renderJobs();
    showJob(jobs[1]);
  `);
  assert.deepEqual(rows.children.map(row => row.children.at(-1).children[0].textContent),
    ["Cancel", "Stop recording", "Stop recording"]);
  assert.equal(document.getElementById("cancel-job").textContent, "Stop recording");
  run("showJob(jobs[0])");
  assert.equal(document.getElementById("cancel-job").textContent, "Cancel recording");
  await run('$("cancel-job").onclick()');
  assert.equal(confirmations.at(-1), "Cancel and delete Morning show?");
  assert.deepEqual(requests.slice(1), [["api/cancel", {id: "queued", settings_revision: 3}]]);
  assert.equal(rows.children.length, 2);
  assert.equal(document.getElementById("notice").textContent, "Scheduled recording cancelled and deleted.");
  run('$("job-filter").value = "history"; renderJobs()');
  assert.equal(rows.children.length, 0);
});
