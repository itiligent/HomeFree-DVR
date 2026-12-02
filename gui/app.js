"use strict";

const $ = id => document.getElementById(id);
const tickSeconds = 30 * 60;
const windowSeconds = 12 * tickSeconds;
const daySeconds = 24 * 60 * 60;
const channelOrder = new Intl.Collator("en-AU", {numeric: true});
const pending = new Set(["queued", "submitting"]);
const running = new Set(["starting", "recording"]);
const cancellable = new Set([...pending, ...running]);
const active = new Set([...cancellable, "finalizing"]);
const playable = new Set(["completed", "partial"]);
const settingsFields = {device_override: "device-override", output_dir: "output-dir", log_dir: "log-dir",
  job_dir: "job-dir", timezone_mode: "timezone-mode"};
const noPadding = {pre_padding_minutes: 0, post_padding_minutes: 0};
let zone, shortDate, recordingDate, guideDate, timeOfDay, dateKey, clock, exactTime;
let guideChannels = new Map();
let programmes = [], lineup = new Map(), jobs = [];
const overrides = new Map();
let guideSource, settingsRevision, reviewBack, reviewDraft, reviewTimer, reviewRequest;
let guidePage = 0, timelineRange = null, guideWindow = null, programme = null, schedule = null;
let savedPadding = noPadding, manualPaddingDefault = true;
let guideMessage = "Loading guide…", jobMessage = "Loading recordings…";
let guideBusy = false, liveBusy = false, jobsBusy = false, lastLiveSequence = 0;
let melbourneFallback = false;
let streamBusy = false;
let jobsRevision = 0;
let statusTimer, statusBusy = false, statusPending = false;
let freeTuners = null, openingRecordNow = false;

function node(tag, text, className) {
  const item = document.createElement(tag);
  if (text !== undefined) item.textContent = text;
  if (className) item.className = className;
  return item;
}

function message(id, text, error = false) {
  $(id).hidden = !text;
  $(id).textContent = text || "";
  $(id).classList.toggle("error", error);
}

async function api(action, body = {}, signal) {
  const response = await fetch(`api/${action}`, {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body), signal,
  });
  if (!response.ok) throw new Error(`HomeFree DVR returned HTTP ${response.status}.`);
  return response.json();
}

function checked(response) {
  if (response.ok) return response;
  const jobReason = response.jobs?.find(item => item.reason)?.reason;
  throw new Error(jobReason || response.error?.message || "The recorder could not complete the request.");
}

function setZone(name) {
  const hours = {timeZone: name, hour: "2-digit", minute: "2-digit", hourCycle: "h23"};
  shortDate = new Intl.DateTimeFormat("en-AU", {timeZone: name, day: "numeric", month: "short"});
  recordingDate = new Intl.DateTimeFormat("en-AU", {timeZone: name, day: "numeric", month: "short", year: "numeric"});
  guideDate = new Intl.DateTimeFormat("en-AU", {timeZone: name, weekday: "short", day: "numeric", month: "short"});
  timeOfDay = new Intl.DateTimeFormat("en-GB", hours);
  dateKey = new Intl.DateTimeFormat("sv-SE", {timeZone: name, year: "numeric", month: "2-digit", day: "2-digit"});
  clock = new Intl.DateTimeFormat("en-AU", {...hours, timeZoneName: "short"});
  exactTime = new Intl.DateTimeFormat("en-AU", {...hours, year: "numeric", month: "short", day: "numeric",
    second: "2-digit", timeZoneName: "shortOffset"});
  zone = name;
  updateClock();
}

function updateClock() {
  $("timezone").textContent = `${zone} · ${clock.format(new Date())}`;
  if (timelineRange && !guidePage && !guideBusy && !$("guide-view").hidden && !$("day").value &&
      epochNow() >= timelineRange.start + tickSeconds) {
    renderGuide();
  } else {
    updateNowMarker();
  }
  if ($("programme-dialog").open) updateWindow();
}

const epochNow = () => Date.now() / 1000;
const iso = seconds => new Date(seconds * 1000).toISOString().replace(/\.000Z$/, "Z");
const dayOf = seconds => dateKey.format(new Date(seconds * 1000));
const timeLabel = seconds => timeOfDay.format(new Date(seconds * 1000));
const dateLabel = seconds => shortDate.format(new Date(seconds * 1000));
const recordingDateLabel = seconds => recordingDate.format(new Date(seconds * 1000));
const guideDateLabel = seconds => guideDate.format(new Date(seconds * 1000));
const dateTime = (seconds, formatDate = dateLabel) => `${formatDate(seconds)}, ${timeLabel(seconds)}`;
const timestamp = seconds => seconds == null ? null : exactTime.format(new Date(seconds * 1000));
const offsetLabel = seconds => clock.formatToParts(new Date(seconds * 1000)).find(part => part.type === "timeZoneName")?.value;

function windowLabel(start, stop, formatDate = dateLabel) {
  if (stop == null) return `${dateTime(start, formatDate)} onwards`;
  const sameDay = dayOf(start) === dayOf(stop);
  if (offsetLabel(start) !== offsetLabel(stop)) {
    const local = seconds => clock.format(new Date(seconds * 1000));
    return `${formatDate(start)}, ${local(start)} – ${sameDay ? "" : `${formatDate(stop)}, `}${local(stop)}`;
  }
  return `${dateTime(start, formatDate)} – ${sameDay ? timeLabel(stop) : dateTime(stop, formatDate)}`;
}

function setOptions(id, entries, placeholder, value) {
  const select = $(id);
  select.replaceChildren(new Option(placeholder, ""), ...entries.map(([key, label]) => new Option(label, key)));
  select.value = value || "";
  if (select.selectedIndex < 0) select.selectedIndex = 0;
}

const channelLabel = channel => `${channel.channel} · ${channel.name}`;
const sortedLineup = () => [...lineup.values()].sort((a, b) => channelOrder.compare(a.channel, b.channel));

function channelOptions(requireStream = false) {
  return sortedLineup().filter(channel => !requireStream || channel.url)
    .map(channel => [channel.channel, channelLabel(channel)]);
}

function setLineup(channels) {
  lineup = new Map(channels.map(channel => [channel.channel, channel]));
  setOptions("filter-channel", channelOptions(), "All channels", $("filter-channel").value);
}

function assignedChannel(station) {
  return station && lineup.get(overrides.get(station.id) ?? station.number);
}

function guideLabel(station) {
  const channel = assignedChannel(station);
  return channel ? channelLabel(channel) : station.name;
}

function updateGuideDays() {
  const days = new Map();
  for (const item of programmes) {
    days.set(dayOf(item.start), guideDateLabel(item.start));
    days.set(dayOf(item.stop - 1), guideDateLabel(item.stop - 1));
  }
  const today = dayOf(epochNow());
  setOptions("day", [...days].filter(([day]) => day >= today).sort(), "Now and upcoming", $("day").value);
}

async function refreshStatus() {
  if (statusBusy) {
    statusPending = true;
    return;
  }
  clearTimeout(statusTimer);
  statusBusy = true;
  const button = $("tuners");
  try {
    const {device} = await api("status");
    if (device?.address) $("device-address").textContent = device.address;
    const known = device?.total != null;
    freeTuners = known ? device.free : null;
    const label = known ? `${device.free} / ${device.total} tuners free` : "Tuner status unknown";
    if (button.textContent !== label) button.textContent = label;
    button.dataset.state = !known || device.unknown ? "unknown" : device.free ? "free" : "busy";
    button.title = device?.reason || "Refresh tuner status";
  } catch {
    freeTuners = null;
    const label = "Tuner status unavailable";
    if (button.textContent !== label) button.textContent = label;
    button.dataset.state = "unknown";
    button.title = "Refresh tuner status";
  } finally {
    updateRecordNow();
    statusBusy = false;
    // Recording workers can acquire or release the tuner after the request returns.
    statusTimer = setTimeout(refreshStatus, statusPending ? 0 : 5000);
    statusPending = false;
  }
}

function updateRecordNow() {
  const button = $("record-now");
  button.disabled = openingRecordNow || freeTuners === 0;
  button.title = freeTuners === 0 ? "No tuner is confirmed free." : "";
}

async function loadGuide(fromOptions = false, refresh = false) {
  if (guideBusy) return;
  guideBusy = true;
  $("load-guide").disabled = true;
  $("refresh-guide").disabled = true;
  const button = $(fromOptions ? "load-guide" : "refresh-guide");
  const label = button.textContent;
  button.textContent = "Loading…";
  message("guide-options-message", "");
  try {
    const source = (fromOptions ? $("source").value : guideSource).trim();
    const result = await api("guide", {source, refresh});
    if (result.lineup) setLineup(result.lineup);
    checked(result);
    guideChannels = new Map(result.guide_channels.map(item => [item.id, item]));
    overrides.clear();
    programme = null;
    if ($("programme-dialog").open) $("programme-dialog").close();
    programmes = result.programmes;
    melbourneFallback = result.melbourne_fallback;
    guideSource = source;
    guideWindow = null;
    updateGuideDays();
    guideMessage = programmes.length ? "No matching programmes in this time window." : "The guide has no current or upcoming programmes.";
    const skipped = result.skipped ? `${result.skipped} guide entries had incomplete or invalid times or details.` : "";
    message("notice", [result.warning, skipped].filter(Boolean).join(" "));
    guidePage = 0;
    $("guide-scroll").scrollLeft = 0;
    if (fromOptions) $("guide-options-dialog").close();
  } catch (error) {
    if (fromOptions) message("guide-options-message", error.message);
    if (!programmes.length) {
      guideMessage = `${error.message} Change the source in Guide options.`;
    } else {
      message("notice", `${error.message} The previous guide is still displayed.`, true);
    }
  } finally {
    guideBusy = false;
    $("load-guide").disabled = false;
    $("refresh-guide").disabled = false;
    button.textContent = label;
    renderGuide();
  }
}

async function loadGuideWindow(range, now) {
  const {start, stop} = range;
  if (guideBusy || guideSource?.toLowerCase() !== "hdhomerun" ||
      $("guide-view").hidden || (guideWindow?.start === start && guideWindow.stop === stop)) return;
  const request = {start, stop, pending: 0};
  guideWindow = request;
  const first = Math.max(start, now);
  const schedules = airingsByChannel(programmes.filter(item => overlaps(item, first, stop)));
  if (lineup.size && [...lineup.keys()].every(number => coversWindow(schedules.get(number), first, stop))) return;

  const sources = [["programmes", "guide-window"]];
  if (melbourneFallback) sources.push(["melbourne", "guide-melbourne"]);
  request.pending = sources.length;
  await Promise.all(sources.map(async ([field, action]) => {
    try {
      const result = checked(await api(action, {start}));
      if (guideWindow !== request) return;
      for (const station of result.guide_channels) guideChannels.set(station.id, station);
      request[field] = result.programmes;
    } catch (error) {
      request.error ||= error.message;
    } finally {
      request.pending -= 1;
      if (guideWindow === request) renderGuide();
    }
  }));
}

function localDayStart(day) {
  const utcMidnight = Date.parse(`${day}T00:00:00Z`) / 1000;
  let first = utcMidnight - daySeconds, last = utcMidnight + daySeconds;
  while (first < last) {
    const mid = Math.floor((first + last) / 2);
    if (dayOf(mid) < day) first = mid + 1;
    else last = mid;
  }
  return first;
}

function timelineBounds(now) {
  const previousTick = Math.floor(now / 60) * 60 - (Number(timeLabel(now).slice(-2)) % 30) * 60;
  const day = $("day").value;
  if (day && day >= dayOf(now)) {
    const tomorrow = iso(Date.parse(`${day}T00:00:00Z`) / 1000 + daySeconds).slice(0, 10);
    return {first: Math.max(previousTick, localDayStart(day)), last: localDayStart(tomorrow)};
  }
  if (day) $("day").value = "";
  const defaultSpan = guideSource?.toLowerCase() === "hdhomerun" ? daySeconds : windowSeconds;
  const last = programmes.reduce((end, item) => Math.max(end, item.stop), previousTick + defaultSpan);
  return {first: previousTick, last};
}

const overlaps = (item, start, stop) => item.start < stop && item.stop > start;
const isOnAir = (item, now) => item.start <= now && now < item.stop;
const percent = (seconds, range) => `${seconds / (range.stop - range.start) * 100}%`;

function airingsByChannel(items) {
  const schedules = new Map();
  for (const item of items) {
    const number = assignedChannel(guideChannels.get(item.guide_channel))?.channel;
    if (!number) continue;
    if (!schedules.has(number)) schedules.set(number, []);
    schedules.get(number).push(item);
  }
  return schedules;
}

function coversWindow(items = [], start, stop) {
  let coveredUntil = start;
  for (const item of [...items].sort((a, b) => a.start - b.start)) {
    if (item.start > coveredUntil) break;
    coveredUntil = Math.max(coveredUntil, item.stop);
    if (coveredUntil >= stop) return true;
  }
  return false;
}

function programmesInWindow(range, now) {
  const inWindow = item => item.stop > now && overlaps(item, range.start, range.stop);
  const widerGuide = programmes.filter(inWindow);
  if (guideWindow?.start !== range.start) return widerGuide;
  const {programmes: direct = [], melbourne = []} = guideWindow;
  if (!direct.length && !melbourne.length) return widerGuide;
  const schedules = airingsByChannel(widerGuide);
  const additions = [];
  for (const [items, allowUnmapped] of [[direct, true], [melbourne, false]]) {
    for (const item of items) {
      if (!inWindow(item)) continue;
      const number = assignedChannel(guideChannels.get(item.guide_channel))?.channel;
      const current = isOnAir(range, now) && isOnAir(item, now);
      if (!number) {
        if (allowUnmapped && !lineup.size && (!widerGuide.length ||
            (current && !widerGuide.some(airing => isOnAir(airing, now))))) additions.push(item);
        continue;
      }
      const listings = schedules.get(number) || [];
      // Keep the higher-priority listing for each interval, including what is on air now.
      if (listings.some(airing => current ? isOnAir(airing, now) : overlaps(airing, item.start, item.stop))) continue;
      additions.push(item);
      listings.push(item);
      schedules.set(number, listings);
    }
  }
  return [...widerGuide, ...additions];
}

function updateNowMarker() {
  if (!timelineRange) return;
  const now = epochNow();
  const visible = timelineRange.start <= now && now < timelineRange.stop;
  $("timeline").dataset.current = String(visible);
  if (visible) $("timeline").style.setProperty("--now-position", percent(now - timelineRange.start, timelineRange));
}

function groupAirings(items, selected) {
  const rows = new Map(sortedLineup().filter(station => !selected || station.channel === selected)
    .map(station => [station.channel, {number: station.channel, label: channelLabel(station), items: []}]));
  const unmapped = new Map();
  for (const item of items) {
    const station = guideChannels.get(item.guide_channel);
    if (!station) continue;
    const channel = assignedChannel(station);
    if (channel) rows.get(channel.channel).items.push(item);
    else {
      if (!unmapped.has(station.id)) unmapped.set(station.id, {label: station.name, items: []});
      unmapped.get(station.id).items.push(item);
    }
  }
  return [...rows.values(), ...[...unmapped.values()].sort((a, b) => channelOrder.compare(a.label, b.label))];
}

function selectProgramme(item, button) {
  programme = item;
  message("programme-message", "");
  const previous = $("programmes").querySelector('[data-selected="true"]');
  if (previous) previous.dataset.selected = "false";
  button.dataset.selected = "true";
  renderSelection();
  $("programme-dialog").showModal();
}

function timelineRow(channel, range, now, showEmpty) {
  const row = node("div", undefined, "timeline-row");
  row.setAttribute("role", "row");
  const label = node("div", channel.label, "timeline-channel");
  label.setAttribute("role", "rowheader");
  const track = node("div", undefined, "timeline-track");
  track.setAttribute("role", "cell");
  if (showEmpty && channel.number && !channel.items.length) {
    track.append(node("span", "No listings in this window", "timeline-empty"));
  }
  const laneStops = [];
  for (const item of channel.items.sort((a, b) => a.start - b.start || a.stop - b.stop)) {
    const start = Math.max(range.start, item.start), stop = Math.min(range.stop, item.stop);
    const availableLane = laneStops.findIndex(end => end <= start);
    const lane = availableLane < 0 ? laneStops.length : availableLane;
    laneStops[lane] = stop;
    const button = node("button", undefined, "timeline-slot");
    button.style.left = percent(start - range.start, range);
    button.style.width = percent(stop - start, range);
    button.style.setProperty("--lane", lane);
    button.dataset.onNow = String(item.start <= now);
    button.dataset.selected = String(item === programme);
    button.title = `${item.title} · ${windowLabel(item.start, item.stop)}`;
    button.setAttribute("aria-label", button.title);
    button.setAttribute("aria-haspopup", "dialog");
    button.append(node("span", timeLabel(item.start), "slot-time"), node("span", item.title, "slot-title"));
    button.addEventListener("click", () => selectProgramme(item, button));
    track.append(button);
  }
  track.style.setProperty("--lanes", Math.max(1, laneStops.length));
  row.append(label, track);
  return row;
}

function renderTimeAxis(range) {
  const lastDay = dayOf(range.stop - 1);
  const crossesMidnight = dayOf(range.start) !== lastDay;
  const midnight = crossesMidnight ? localDayStart(lastDay) : range.stop;
  const daySegments = [[range.start, midnight]];
  if (crossesMidnight) daySegments.push([midnight, range.stop]);
  $("date-axis").replaceChildren(...daySegments.map(([start, stop]) => {
    const segment = node("div", undefined, "date-segment");
    segment.style.width = percent(stop - start, range);
    const label = node("time", guideDateLabel(start));
    label.dateTime = dayOf(start);
    label.title = label.textContent;
    segment.append(label);
    return segment;
  }));
  const ticks = [];
  const offsetChanges = offsetLabel(range.start) !== offsetLabel(range.stop - 1);
  for (let time = range.start; time < range.stop; time += tickSeconds) {
    const tick = node("time", offsetChanges ? clock.format(new Date(time * 1000)) : timeLabel(time), "time-tick");
    tick.dateTime = iso(time);
    tick.title = timestamp(time);
    tick.style.left = percent(time - range.start, range);
    tick.style.width = percent(Math.min(tickSeconds, range.stop - time), range);
    ticks.push(tick);
  }
  $("time-axis").replaceChildren(...ticks);
  const timeline = $("timeline");
  timeline.style.setProperty("--timeline-width", `${(range.stop - range.start) * 175 / 3600}px`);
  timeline.style.setProperty("--tick-step", percent(tickSeconds, range));
  timeline.dataset.midnight = String(crossesMidnight);
  if (crossesMidnight) timeline.style.setProperty("--midnight-position", percent(midnight - range.start, range));
  timelineRange = range;
  updateNowMarker();
}

function renderGuide(seekSearch = false) {
  const now = epochNow();
  const {first, last} = timelineBounds(now);
  const selected = $("filter-channel").value;
  const query = $("search").value.trim().toLocaleLowerCase();
  const matchesFilter = item => (!selected || assignedChannel(guideChannels.get(item.guide_channel))?.channel === selected) &&
    (!query || `${item.title} ${item.episode}`.toLocaleLowerCase().includes(query));
  const finalPage = Math.max(0, Math.ceil((last - first) / windowSeconds) - 1);
  guidePage = Math.min(finalPage, Math.max(0, guidePage));
  const pageRange = () => {
    const start = first + guidePage * windowSeconds;
    return {start, stop: Math.min(start + windowSeconds, last)};
  };
  let range = pageRange();
  let visible = programmesInWindow(range, now).filter(matchesFilter);
  if (seekSearch && query && !visible.length) {
    const nextMatch = programmes.find(item => item.stop > now && overlaps(item, first, last) &&
      !overlaps(item, range.start, range.stop) && matchesFilter(item));
    if (nextMatch) {
      guidePage = Math.floor((Math.max(first, nextMatch.start) - first) / windowSeconds);
      range = pageRange();
      visible = programmesInWindow(range, now).filter(matchesFilter);
      $("guide-scroll").scrollLeft = 0;
    }
  }
  const rows = groupAirings(visible, selected);
  $("timeline").hidden = !rows.length;
  if (rows.length) renderTimeAxis(range);
  else timelineRange = null;
  loadGuideWindow(range, now);
  const windowResult = guideWindow?.start === range.start ? guideWindow : null;
  const loading = guideBusy || Boolean(windowResult?.pending);
  $("programmes").replaceChildren(...rows.map(channel => timelineRow(channel, range, now, !query && !loading)));
  const empty = loading ? "Loading channel listings…" : windowResult?.error ||
    (query ? "No matching programmes in this time window." : guideMessage);
  let listingMessage = visible.length ? "" : empty;
  if (visible.length && !query && isOnAir(range, now) && !visible.some(item => isOnAir(item, now))) {
    listingMessage = loading ? "Loading current programme listings…" :
      windowResult?.error || "Current programme listings are unavailable.";
  }
  message("guide-message", listingMessage);
  const tunerRows = rows.filter(channel => channel.number);
  const details = rows.length ? [windowLabel(range.start, range.stop)] : [];
  if (tunerRows.length && !query) {
    const withListings = tunerRows.filter(channel => channel.items.length).length;
    details.push(`${withListings}/${tunerRows.length} channels with listings`);
    if (isOnAir(range, now)) {
      const onAir = tunerRows.filter(channel => channel.items.some(item => isOnAir(item, now))).length;
      details.push(`${onAir}/${tunerRows.length} on now`);
    }
  }
  $("guide-count").textContent = details.join(" · ");
  $("prev").disabled = guidePage === 0;
  $("next").disabled = guidePage >= finalPage;
}

function renderSelection() {
  if (!programme) return;
  const station = guideChannels.get(programme.guide_channel);
  $("programme-title").textContent = programme.title;
  $("airing").textContent = `${guideLabel(station)} · ${windowLabel(programme.start, programme.stop)}`;
  message("description", [programme.episode, programme.description].filter(Boolean).join(" — "));
  setOptions("station", channelOptions(true), "Choose an HDHomeRun channel", assignedChannel(station)?.channel);
  updateWindow();
}

function updateWindow() {
  if (!programme) return;
  const mapped = $("station").value;
  const now = epochNow(), ended = programme.stop <= now;
  const stream = $("stream-programme");
  stream.hidden = ended || programme.start > now;
  stream.disabled = !mapped || streamBusy;
  $("record-programme").disabled = !mapped || ended;
  const station = assignedChannel(guideChannels.get(programme.guide_channel));
  let matchNote = "";
  if (!mapped) {
    if (station && !station.url) matchNote = "The HDHomeRun did not provide a stream URL for this channel.";
    else if (lineup.size) matchNote = "Choose the matching HDHomeRun channel to record this programme.";
    else matchNote = "The HDHomeRun channel lineup is unavailable.";
  }
  message("match-note", matchNote);
  try {
    const start = programme.start - savedPadding.pre_padding_minutes * 60;
    const stop = programme.stop + savedPadding.post_padding_minutes * 60;
    $("window").textContent = start <= now && !ended ? `As soon as possible – ${dateTime(stop)}` : windowLabel(start, stop);
    const note = ended ? "This programme has already ended." : programme.estimated_end ? "Programme end estimated from the next listing." : "";
    message("padding-note", note);
  } catch (error) {
    $("window").textContent = "";
    message("padding-note", error instanceof RangeError ? "The padding exceeds the supported date range." : error.message);
  }
}

function review(spec, fromDialog) {
  reviewDraft = {...spec, settings_revision: settingsRevision};
  reviewBack = fromDialog;
  const channel = lineup.get(spec.channel);
  $("review-name").textContent = `${spec.programme_title || "Recording"} · ${channel ? channelLabel(channel) : spec.channel}`;
  $("review-before").value = spec.pre_padding_minutes;
  $("review-after").value = spec.post_padding_minutes;
  $(fromDialog).close();
  $("review-dialog").showModal();
  updateReview();
}

function updateReview() {
  clearTimeout(reviewTimer);
  reviewRequest?.abort();
  schedule = null;
  $("queue").disabled = true;
  for (const id of ["review-start", "review-stop", "review-path"]) $(id).textContent = "—";
  const before = $("review-before").valueAsNumber;
  const after = $("review-after").valueAsNumber;
  if (![before, after].every(value => Number.isSafeInteger(value) && value >= 0)) {
    message("review-message", "Enter a nonnegative whole number of minutes for each field.", true);
    return;
  }
  message("review-message", "Checking recording window…");
  const spec = {...reviewDraft, pre_padding_minutes: before, post_padding_minutes: after};
  const request = new AbortController();
  reviewRequest = request;
  reviewTimer = setTimeout(async () => {
    try {
      const result = checked(await api("preview", spec, request.signal));
      if (request.signal.aborted || !$("review-dialog").open) return;
      const job = result.jobs[0];
      schedule = {...spec, output: job.output_path};
      $("review-start").textContent = job.planned_start <= epochNow() ? "As soon as possible" : job.planned_start_local;
      $("review-stop").textContent = job.planned_stop_local;
      $("review-path").textContent = job.output_path;
      message("review-message", "");
      $("queue").disabled = false;
    } catch (error) {
      if (!request.signal.aborted && $("review-dialog").open) message("review-message", error.message, true);
    }
  }, 250);
}

function recordProgramme() {
  review({channel: $("station").value, start: iso(programme.start), stop: iso(programme.stop),
    programme_title: programme.title, ...savedPadding}, "programme-dialog");
}

async function streamProgramme() {
  const selected = programme;
  const channel = $("station").value;
  if (!selected || !channel || streamBusy) return;
  streamBusy = true;
  updateWindow();
  message("programme-message", "Opening live stream…");
  try {
    checked(await api("stream-programme", {channel, start: selected.start, stop: selected.stop}));
    if (programme === selected) message("programme-message", "Live stream opened in the desktop player.");
    refreshStatus();
  } catch (error) {
    if (programme === selected) message("programme-message", error.message, true);
  } finally {
    streamBusy = false;
    updateWindow();
  }
}

async function queueRecording() {
  if (!schedule) return;
  $("queue").disabled = true;
  $("review-padding").disabled = true;
  $("review-back").disabled = true;
  try {
    const result = await api("schedule", schedule);
    const job = result.jobs?.[0];
    if (!job?.queued && job?.status !== "submitting") checked(result);
    $("review-dialog").close();
    message("notice", job?.queued ? `Queued ${job.programme_title || "recording"}.` : "Recording saved. Check Recordings for scheduler status.");
    refreshJobs();
    refreshStatus();
  } catch (error) {
    message("review-message", error.message);
  } finally {
    $("queue").disabled = false;
    $("review-padding").disabled = false;
    $("review-back").disabled = false;
  }
}

async function openManual(isLive) {
  const button = $(isLive ? "record-now" : "manual");
  if (isLive) {
    openingRecordNow = true;
    updateRecordNow();
  } else button.disabled = true;
  try {
    const result = checked(await api("channels"));
    setLineup(result.channels);
    renderGuide();
    setOptions("manual-channel", channelOptions(true), "Choose a channel");
    $("manual-title").textContent = isLive ? "Record now" : "Schedule manually";
    $("manual-zone").textContent = isLive ? "Leave duration blank to record until you stop it." : zone;
    $("manual-form").dataset.live = String(isLive);
    $("schedule-fields").hidden = isLive;
    $("manual-padding").hidden = $("manual-padding").disabled = isLive;
    const padding = manualPaddingDefault ? savedPadding : noPadding;
    $("manual-before").value = padding.pre_padding_minutes;
    $("manual-after").value = padding.post_padding_minutes;
    $("duration-field").hidden = !isLive;
    $("manual-submit").textContent = isLive ? "Start recording" : "Review recording";
    $("manual-start").required = $("manual-stop").required = !isLive;
    message("manual-message", "");
    $("manual-dialog").showModal();
  } catch (error) {
    message("notice", error.message, true);
  } finally {
    if (isLive) {
      openingRecordNow = false;
      updateRecordNow();
    } else button.disabled = false;
  }
}

async function submitManual(event) {
  event.preventDefault();
  const live = $("manual-form").dataset.live === "true";
  const spec = {channel: $("manual-channel").value, output: $("filename").value.trim()};
  $("manual-submit").disabled = true;
  try {
    if (live) {
      checked(await api("record-now", {...spec, duration: $("duration").value.trim()}));
      $("manual-dialog").close();
      $("filename").value = "";
      liveBusy = true;
      jobsRevision += 1;
      message("notice", "Starting recording…");
      refreshJobs();
      refreshStatus();
    } else {
      review({...spec, start: $("manual-start").value.trim(), stop: $("manual-stop").value.trim(),
        pre_padding_minutes: $("manual-before").valueAsNumber,
        post_padding_minutes: $("manual-after").valueAsNumber}, "manual-dialog");
    }
  } catch (error) {
    message("manual-message", error.message);
  } finally {
    $("manual-submit").disabled = false;
  }
}

const canStopOrCancel = job => cancellable.has(job.status) && !job.cancel_requested;
const jobAction = job => running.has(job.status) ? "Stop recording" : "Cancel";
const isCancelledSchedule = job => job.kind === "scheduled" && job.status === "cancelled" && !job.delete_after_cleanup &&
  job.actual_start == null && (job.output_bytes ?? 0) === 0;
const canDelete = job => playable.has(job.status) || isCancelledSchedule(job);
const recordingStatus = job => running.has(job.status) && job.cancel_requested ? "Stopping…" :
  job.status.replace(/^./, letter => letter.toUpperCase());

function showJob(job) {
  $("job-title").textContent = job.programme_title || "Recording details";
  const info = [["Status", recordingStatus(job)], ["Channel", `${job.channel} ${job.channel_name}`],
    ["Planned start", timestamp(job.planned_start)], ["Planned stop", timestamp(job.planned_stop)],
    ["Actual start", timestamp(job.actual_start)], ["Actual stop", timestamp(job.actual_stop)],
    ["Output", job.output_path], ["Partial output", job.status === "partial" ? job.partial_path : null],
    ["Recording log", job.log_path], ["Reason", job.reason]];
  $("job-details").replaceChildren(...info.filter(([, value]) => value).flatMap(([key, value]) => [node("dt", key), node("dd", value)]));
  const open = $("open-job");
  open.hidden = !playable.has(job.status);
  open.onclick = () => openRecording(job, open, "job-message");
  const remove = $("delete-job");
  remove.hidden = !canDelete(job);
  remove.textContent = isCancelledSchedule(job) ? "Delete cancelled job" : "Delete recording";
  remove.onclick = () => deleteRecording(job, remove, "job-message");
  const cancel = $("cancel-job");
  cancel.hidden = !canStopOrCancel(job);
  cancel.textContent = running.has(job.status) ? "Stop recording" : "Cancel recording";
  cancel.onclick = () => stopOrCancelJob(job, cancel, "job-message");
  message("job-message", "");
  $("job-dialog").dataset.id = job.id;
  $("job-dialog").showModal();
}

async function openRecording(job, button, feedback = "notice") {
  button.disabled = true;
  message(feedback, "");
  try {
    checked(await api("open-recording", {id: job.id, settings_revision: settingsRevision}));
  } catch (error) {
    message(feedback, error.message, true);
  } finally {
    button.disabled = false;
  }
}

async function deleteRecording(job, button, feedback = "notice") {
  const path = job.status === "partial" ? job.partial_path : job.output_path;
  const filename = path.split("/").pop();
  const cancelled = isCancelledSchedule(job);
  const confirmation = cancelled ? `Delete the cancelled job “${job.programme_title || filename}”?` :
    `Permanently delete “${filename}” and its recording history entry?`;
  if (!confirm(confirmation)) return;
  button.disabled = true;
  message(feedback, "");
  try {
    checked(await api("delete-recording", {id: job.id, settings_revision: settingsRevision, confirmed: true}));
    jobsRevision += 1;
    jobs = jobs.filter(item => item.id !== job.id);
    if (!jobs.length) jobMessage = "No recordings yet.";
    renderJobs();
    if (feedback === "job-message" && $("job-dialog").dataset.id === job.id) $("job-dialog").close();
    message("notice", cancelled ? "Cancelled job deleted." : "Recording and history entry deleted.");
  } catch (error) {
    message(feedback, error.message, true);
  } finally {
    button.disabled = false;
    refreshJobs();
  }
}

async function stopOrCancelJob(job, button, feedback = "notice") {
  const title = job.programme_title || job.output_path.split("/").pop();
  const prompt = pending.has(job.status) ? `Cancel and delete ${title}?` :
    `Stop ${title} now? HomeFree DVR will keep any video already captured.`;
  if (!confirm(prompt)) return;
  button.disabled = true;
  try {
    const result = checked(await api("cancel", {id: job.id, settings_revision: settingsRevision}));
    jobsRevision += 1;
    jobs = result.deleted ? jobs.filter(item => item.id !== job.id) :
      jobs.map(item => item.id === job.id ? result.job : item);
    if (!jobs.length) jobMessage = "No recordings yet.";
    renderJobs();
    if (feedback === "job-message" && $("job-dialog").dataset.id === job.id) $("job-dialog").close();
    message("notice", result.warnings?.[0] || (result.deleted ? "Scheduled recording cancelled and deleted." :
      running.has(result.job.status) ? "Stopping recording…" : "Recording cancelled."));
  } catch (error) {
    message(feedback, error.message, true);
  } finally {
    button.disabled = false;
    refreshJobs();
    refreshStatus();
  }
}

function renderJobs() {
  const filter = $("job-filter").value;
  const visible = jobs.filter(job => !filter || (filter === "active") === active.has(job.status));
  const rows = visible.map(job => {
    const row = node("tr"), name = node("td"), actions = node("td", undefined, "recording-actions");
    const title = job.programme_title || job.output_path.split("/").pop();
    const details = node("button", title, "job-name");
    details.addEventListener("click", () => showJob(job));
    name.append(details);
    const status = node("td", recordingStatus(job), "job-status");
    status.dataset.state = job.status;
    if (canStopOrCancel(job)) {
      const cancel = node("button", jobAction(job), "button small danger");
      cancel.setAttribute("aria-label", pending.has(job.status) ? `Cancel ${title}` : `Stop recording ${title}`);
      cancel.addEventListener("click", () => stopOrCancelJob(job, cancel));
      actions.append(cancel);
    }
    if (playable.has(job.status)) {
      const open = node("button", "Open", "button small");
      open.setAttribute("aria-label", `Open ${title}`);
      open.addEventListener("click", () => openRecording(job, open));
      actions.append(open);
    }
    if (canDelete(job)) {
      const remove = node("button", "Delete", "button small danger");
      remove.setAttribute("aria-label", `Delete ${title}`);
      remove.addEventListener("click", () => deleteRecording(job, remove));
      actions.append(remove);
    }
    row.append(name, node("td", `${job.channel} · ${job.channel_name}`),
      node("td", windowLabel(job.planned_start, job.planned_stop, recordingDateLabel)), status, actions);
    return row;
  });
  $("jobs").replaceChildren(...rows);
  message("jobs-message", rows.length ? "" : jobMessage);
}

function applyConfig(config) {
  savedPadding = {pre_padding_minutes: config.before, post_padding_minutes: config.after};
  manualPaddingDefault = config.manual_padding;
  if (settingsRevision !== config.settings_revision) {
    jobs = [];
    jobMessage = "Loading recordings…";
    settingsRevision = config.settings_revision;
  }
  if (zone !== config.timezone) {
    setZone(config.timezone);
    updateGuideDays();
    guidePage = 0;
    $("guide-scroll").scrollLeft = 0;
    renderGuide();
  }
  renderSelection();
  renderJobs();
}

async function openSettings() {
  $("settings").disabled = true;
  try {
    const config = checked(await api("config"));
    applyConfig(config);
    for (const [key, id] of Object.entries(settingsFields)) $(id).value = config[key];
    $("device-override").placeholder = config.launch_device;
    $("before").value = config.before;
    $("after").value = config.after;
    $("manual-padding-default").checked = config.manual_padding;
    message("settings-warning", config.settings_warning);
    message("settings-message", "");
    $("reset-settings").disabled = !config.saved_settings && !config.settings_warning;
    $("settings-dialog").showModal();
  } catch (error) {
    message("notice", error.message, true);
  } finally {
    $("settings").disabled = false;
  }
}

async function saveSettings(reset = false) {
  $("save-settings").disabled = true;
  $("restart-gui").disabled = true;
  const resetWasDisabled = $("reset-settings").disabled;
  $("reset-settings").disabled = true;
  message("settings-message", "");
  try {
    const values = Object.fromEntries(Object.entries(settingsFields).map(([key, id]) => [key, $(id).value]));
    const mode = values.timezone_mode.trim();
    if (!reset && mode.toLowerCase() !== "auto") new Intl.DateTimeFormat("en-AU", {timeZone: mode});
    values.before = $("before").valueAsNumber;
    values.after = $("after").valueAsNumber;
    values.manual_padding = $("manual-padding-default").checked;
    const config = checked(await api("save-settings", reset ? {reset: true} : values));
    applyConfig(config);
    $("settings-dialog").close();
    const notice = reset ? "Launch defaults restored." : "Settings saved.";
    const addressPending = (config.device_override || config.launch_device) !== config.device;
    message("notice", addressPending ? `${notice} Relaunch HomeFree DVR to apply the HDHomeRun address.` : notice);
    refreshJobs();
    refreshStatus();
  } catch (error) {
    message("settings-message", error instanceof RangeError ? "Use auto or an IANA timezone such as Australia/Melbourne." : error.message);
  } finally {
    $("save-settings").disabled = false;
    $("restart-gui").disabled = false;
    $("reset-settings").disabled = resetWasDisabled;
  }
}

async function restartGui() {
  if (!window.confirm("Running recordings will be interrupted. Stop HomeFree DVR and restart the GUI?")) return;
  const buttons = ["restart-gui", "save-settings", "reset-settings", "close-settings"].map($);
  const disabled = buttons.map(button => button.disabled);
  for (const button of buttons) button.disabled = true;
  message("settings-message", "Stopping HomeFree DVR and restarting the GUI…");
  try {
    const {gui_instance: previous} = checked(await api("restart", {confirmed: true}));
    for (let attempt = 0; attempt < 40; attempt++) {
      await new Promise(resolve => setTimeout(resolve, 250));
      // The server briefly stops accepting connections while it restarts.
      const config = await api("config").catch(() => null);
      if (config?.ok && config.gui_instance !== previous) {
        window.location.reload();
        return;
      }
    }
    throw new Error("The restarted GUI did not respond. Reload this page to reconnect.");
  } catch (error) {
    message("settings-message", error.message, true);
    buttons.forEach((button, index) => { button.disabled = disabled[index]; });
  }
}

async function refreshJobs() {
  if (jobsBusy) return;
  jobsBusy = true;
  const revisionAtRequest = jobsRevision;
  let revision = settingsRevision;
  try {
    const result = checked(await api("jobs"));
    if (revision !== settingsRevision || revisionAtRequest !== jobsRevision) return;
    if (result.settings_revision !== settingsRevision) {
      const config = checked(await api("config"));
      if (revision !== settingsRevision || revisionAtRequest !== jobsRevision) return;
      applyConfig(config);
      if (result.settings_revision !== settingsRevision) return;
      revision = settingsRevision;
    }
    jobs = result.jobs.filter(job => !job.file_deleted).reverse();
    jobMessage = jobs.length ? "No recordings match this filter." : "No recordings yet.";
    renderJobs();
    if (result.warnings?.length && $("notice").hidden) message("notice", result.warnings[0]);
    liveBusy = result.live.active;
    const updates = (result.live.updates ?? []).filter(update => update.sequence > lastLiveSequence);
    if (updates.length) {
      lastLiveSequence = updates[updates.length - 1].sequence;
      const summaries = updates.map(({result: recording}) => {
        const filename = recording.job?.output_path.split("/").pop();
        const name = filename ? ` “${filename}”` : "";
        if (recording.job?.cancel_requested) return `Stopped recording${name}.`;
        return recording.ok ? `Recording${name} complete.` : (recording.error?.message || "Recording ended.");
      });
      message("notice", summaries.join(" "), updates.some(({result: recording}) => !recording.ok && !recording.job?.cancel_requested));
      refreshStatus();
    }
  } catch (error) {
    if (!jobs.length) {
      jobMessage = error.message;
      renderJobs();
    }
  } finally {
    jobsBusy = false;
    if (revision !== settingsRevision || revisionAtRequest !== jobsRevision) refreshJobs();
  }
}

function switchTab(recordings) {
  $("guide-view").hidden = recordings;
  $("jobs-view").hidden = !recordings;
  $("page-title").textContent = recordings ? "Recordings" : "Programme guide";
  $(recordings ? "guide-tab" : "jobs-tab").removeAttribute("aria-current");
  $(recordings ? "jobs-tab" : "guide-tab").setAttribute("aria-current", "page");
  if (recordings) refreshJobs();
  else if (!guideBusy) renderGuide();
}

async function main() {
  try {
    const config = checked(await api("config"));
    applyConfig(config);
    guideSource = config.guide_source;
    $("device-address").textContent = config.device;
  } catch (error) {
    message("notice", error.message, true);
    return;
  }
  $("source-form").addEventListener("submit", event => { event.preventDefault(); loadGuide(true, true); });
  $("refresh-guide").addEventListener("click", () => loadGuide(false, true));
  $("guide-options").addEventListener("click", () => {
    $("source").value = guideSource;
    message("guide-options-message", "");
    $("guide-options-dialog").showModal();
  });
  $("settings").addEventListener("click", openSettings);
  $("settings-form").addEventListener("submit", event => { event.preventDefault(); saveSettings(); });
  $("reset-settings").addEventListener("click", () => saveSettings(true));
  $("restart-gui").addEventListener("click", restartGui);
  $("settings-dialog").addEventListener("cancel", event => {
    if ($("close-settings").disabled) event.preventDefault();
  });
  $("search").addEventListener("input", () => renderGuide(true));
  $("filter-channel").addEventListener("input", () => renderGuide());
  $("day").addEventListener("input", () => {
    guidePage = 0;
    $("guide-scroll").scrollLeft = 0;
    renderGuide(true);
  });
  $("guide-now").addEventListener("click", () => {
    $("day").value = "";
    guidePage = 0;
    if (!guideWindow?.pending) guideWindow = null;
    $("guide-scroll").scrollLeft = 0;
    renderGuide();
  });
  for (const [id, delta] of [["prev", -1], ["next", 1]]) {
    $(id).addEventListener("click", () => {
      guidePage += delta;
      $("guide-scroll").scrollLeft = 0;
      renderGuide();
    });
  }
  $("station").addEventListener("change", () => {
    overrides.set(programme.guide_channel, $("station").value);
    renderGuide();
    renderSelection();
  });
  $("tuners").addEventListener("click", refreshStatus);
  $("guide-tab").addEventListener("click", () => switchTab(false));
  $("jobs-tab").addEventListener("click", () => switchTab(true));
  $("refresh-jobs").addEventListener("click", refreshJobs);
  $("job-filter").addEventListener("change", renderJobs);
  $("record-programme").addEventListener("click", recordProgramme);
  $("stream-programme").addEventListener("click", streamProgramme);
  $("manual").addEventListener("click", () => openManual(false));
  $("record-now").addEventListener("click", () => openManual(true));
  $("manual-form").addEventListener("submit", submitManual);
  $("review-padding").addEventListener("input", updateReview);
  $("queue").addEventListener("click", queueRecording);
  $("review-dialog").addEventListener("cancel", event => {
    if ($("review-padding").disabled) event.preventDefault();
  });
  $("review-dialog").addEventListener("close", () => {
    if ($("review-dialog").open) return;
    clearTimeout(reviewTimer);
    reviewRequest?.abort();
  });
  $("review-back").addEventListener("click", () => {
    $("review-dialog").close();
    if (reviewBack === "programme-dialog" && !programme) return;
    if (reviewBack === "manual-dialog") {
      $("manual-before").value = $("review-before").value;
      $("manual-after").value = $("review-after").value;
    }
    $(reviewBack).showModal();
  });
  for (const button of document.querySelectorAll("[data-close]")) {
    button.addEventListener("click", () => $(button.dataset.close).close());
  }
  loadGuide();
  refreshStatus();
  refreshJobs();
  setInterval(updateClock, 15000);
  setInterval(() => { if (liveBusy || !$("jobs-view").hidden) refreshJobs(); }, 5000);
}

main();
