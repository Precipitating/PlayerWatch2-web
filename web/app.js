"use strict";

const TOKEN = document.body.dataset.token;
const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const ENCODERS = {
  libx264: "your CPU",
  h264_nvenc: "your NVIDIA graphics card",
  h264_qsv: "your Intel graphics",
  h264_amf: "your AMD graphics card",
  h264_videotoolbox: "your Mac's video hardware",
};
const TUNABLE_LABELS = {
  post_action_padding: "Extra seconds after each action",
  goal_celebration_duration: "Goal celebration length (seconds)",
  pass_fallback: "Pass length when no receiver is found (seconds)",
  max_pass_extension: "Longest a pass clip may run (seconds)",
  shot_fallback: "Shot length when no follow-up is found (seconds)",
  max_shot_extension: "Longest a shot clip may run (seconds)",
  action_fallback: "Other actions: length when no follow-up is found (seconds)",
  max_action_extension: "Other actions: longest clip (seconds)",
  transition_time: "Transition length (seconds)",
};
const PLAYER_STATES = {
  waiting: "Waiting", working: "Working", combining: "Joining the halves", done: "Finished",
  failed: "Failed", cancelled: "Cancelled", no_actions: "No matching actions",
};

const state = {
  config: null,
  matchId: null,
  players: [],
  selected: [],
  pcfg: {},
  valid: { first: false, second: false, wm: true },
  logNext: 0,
  jobState: "idle",
  timer: null,
  lastRender: "",
};

async function api(path, body) {
  const res = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    headers: { "X-Token": TOKEN, "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  let data = null;
  try { data = await res.json(); } catch { /* not JSON */ }
  if (!res.ok) throw new Error((data && data.error) || "Something went wrong.");
  return data;
}

function setNote(el, text, kind = "") {
  el.textContent = text;
  el.className = el.className.replace(/\b(ok|bad)\b/g, "").trim() + (kind ? " " + kind : "");
}

/* ---------- saving what the user typed ---------- */

function save() {
  try {
    localStorage.setItem("playerwatch", JSON.stringify({
      link: $("#link").value, first: $("#path-first").value, second: $("#path-second").value,
      wm: $("#path-wm").value, startOffset: $("#startOffset").value,
      off1: $("#off-1").value, off2: $("#off-2").value,
      sync: $("input[name=sync]:checked").value,
    }));
  } catch { /* storage may be blocked */ }
}

function restore() {
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem("playerwatch") || "{}"); } catch { /* ignore */ }
  if (saved.link) $("#link").value = saved.link;
  if (saved.startOffset) $("#startOffset").value = saved.startOffset;
  if (saved.off1 !== undefined) $("#off-1").value = saved.off1;
  if (saved.off2 !== undefined) $("#off-2").value = saved.off2;
  if (saved.sync) { const r = $(`input[name=sync][value=${saved.sync}]`); if (r) r.checked = true; }
  for (const key of ["first", "second", "wm"]) {
    if (saved[key]) { $("#path-" + key).value = saved[key]; checkFile(key); }
  }
  updateSyncMode();
}

/* ---------- files ---------- */

async function checkFile(key) {
  const input = $("#path-" + key), note = $("#note-" + key);
  const value = input.value.trim();
  if (!value) {
    state.valid[key] = key === "wm";
    setNote(note, "");
  } else {
    try {
      const info = await api("/api/check_file", { path: value, kind: key === "wm" ? "image" : "video" });
      input.value = info.path;
      state.valid[key] = true;
      if (info.duration) {
        const m = Math.floor(info.duration / 60), s = Math.round(info.duration % 60);
        setNote(note, `${info.width}×${info.height}, ${m} min ${s} s long${info.has_audio ? "" : ", no audio"}`, "ok");
      } else {
        setNote(note, "Found", "ok");
      }
    } catch (e) {
      state.valid[key] = false;
      setNote(note, e.message, "bad");
    }
  }
  save();
  refresh();
}

function wireFiles() {
  for (const key of ["first", "second", "wm"]) {
    $("#path-" + key).addEventListener("change", () => checkFile(key));
  }
  $$("[data-browse]").forEach((button) => button.addEventListener("click", async () => {
    const key = button.dataset.for;
    button.disabled = true;
    const label = button.textContent;
    button.textContent = "Choosing…";
    try {
      const { path } = await api("/api/browse", { kind: button.dataset.browse });
      if (path) { $("#path-" + key).value = path; await checkFile(key); }
    } catch (e) {
      setNote($("#note-" + key), e.message, "bad");
    } finally {
      button.disabled = false;
      button.textContent = label;
    }
  }));
  $$("[data-clear]").forEach((button) => button.addEventListener("click", () => {
    $("#path-" + button.dataset.clear).value = "";
    checkFile(button.dataset.clear);
  }));
}

/* ---------- match ---------- */

async function loadMatch() {
  const button = $("#loadMatch"), status = $("#matchStatus");
  button.disabled = true;
  setNote(status, "Loading the match. This can take up to a minute the first time…");
  try {
    const data = await api("/api/load_match", { link: $("#link").value.trim() });
    state.matchId = data.match_id;
    state.players = data.players;
    state.selected = state.selected.filter((id) => data.players.some((p) => p.id === id));
    setNote(status, `Loaded ${data.players.length} players${data.cached ? " (from your saved matches)" : ""}.`, "ok");
    $("#playersEmpty").hidden = true;
    $("#playersBox").hidden = false;
    renderPlayers();
    renderConfigs();
  } catch (e) {
    state.matchId = null;
    setNote(status, e.message, "bad");
  } finally {
    button.disabled = false;
    save();
    refresh();
  }
}


/* ---------- finding a club's latest match ---------- */

const finder = { club: null, matches: [], showAll: false };

function showClubMessage(text, kind = "") { setNote($("#clubStatus"), text, kind); }

function fixturesUrl(club) {
  return `https://www.whoscored.com/teams/${club.id}/fixtures${club.slug ? "/" + club.slug : ""}`;
}

async function findClub() {
  const button = $("#findClub");
  $("#clubResults").hidden = true;
  $("#clubMatches").hidden = true;
  button.disabled = true;
  showClubMessage("Searching…");
  try {
    const { clubs } = await api("/api/find_club", { query: $("#clubQuery").value });
    if (clubs.length === 1) { showClubMessage(""); await pickClub(clubs[0]); return; }
    showClubMessage("Choose the club:");
    const box = $("#clubResults");
    box.innerHTML = clubs.map((c, i) =>
      `<button data-club="${i}">${esc(c.name)}${c.country ? `<span class="sub">${esc(c.country)}</span>` : ""}</button>`).join("");
    box._clubs = clubs;
    box.hidden = false;
  } catch (e) {
    showClubMessage(e.message, "bad");
  } finally {
    button.disabled = false;
  }
}

const SHORT_LIST = 6;

// Lower case and drop accents so "Atletico" finds "Atlético"
const fold = (s) => String(s).normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase();

function prettyDate(iso) {
  const d = new Date(iso + "T00:00:00");
  return isNaN(d) ? iso : d.toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });
}

function renderClubMatches() {
  const terms = fold($("#matchFilter").value).split(/\s+/).filter(Boolean);
  const from = $("#dateFrom").value, to = $("#dateTo").value;
  const filtering = terms.length > 0 || !!from || !!to;
  const all = finder.matches;

  const hits = all.filter((m) => {
    const haystack = fold(`${m.home} ${m.away} ${m.score} ${m.date} ${prettyDate(m.date)} ${m.time}`);
    return terms.every((t) => haystack.includes(t)) && (!from || m.date >= from) && (!to || m.date <= to);
  });
  // A search looks through every match found, and shows every hit
  const shown = filtering || finder.showAll ? hits : hits.slice(0, SHORT_LIST);

  const previous = ($("input[name=clubMatch]:checked") || {}).value;
  const keep = shown.some((m) => m.url === previous) ? previous : (shown[0] || {}).url;
  $("#clubMatchList").innerHTML = '<legend class="sr">Matches</legend>' + shown.map((m) => `
    <label><input type="radio" name="clubMatch" value="${esc(m.url)}" ${m.url === keep ? "checked" : ""}>
      <span>${m.home && m.away
        ? `${esc(m.home)}${m.score ? ` <span class="score">${esc(m.score)}</span> ` : " v "}${esc(m.away)}`
        : `Match ${esc(m.id)}${m.score ? ` <span class="score">${esc(m.score)}</span>` : ""}`}<span class="when">${esc(prettyDate(m.date))}${m.time ? " " + esc(m.time) : ""}</span></span>
    </label>`).join("");

  const count = $("#matchCount");
  if (!hits.length) {
    setNote(count, `No matches fit that search. ${all.length} played matches were found.`, "bad");
  } else if (filtering) {
    setNote(count, `${hits.length} of ${all.length} matches fit, newest first.`);
  } else if (finder.showAll || all.length <= SHORT_LIST) {
    setNote(count, `${all.length} played matches, newest first.`, "ok");
  } else {
    setNote(count, `The latest ${SHORT_LIST} of ${all.length} played matches, newest first.`, "ok");
  }

  const toggle = $("#showAll");
  toggle.hidden = filtering || all.length <= SHORT_LIST;
  toggle.textContent = finder.showAll ? `Show only the latest ${SHORT_LIST}` : `Show all ${all.length} matches`;
  $("#useMatch").disabled = shown.length === 0;
}

function showMatches(matches) {
  finder.matches = matches;
  finder.showAll = false;
  $("#matchFilter").value = "";
  $("#dateFrom").value = "";
  $("#dateTo").value = "";
  $("#matchFilters").hidden = false;
  $("#useMatch").hidden = false;
  renderClubMatches();
  $("#clubMatches").hidden = false;
}

/* ---------- searching earlier seasons ---------- */

const older = { club: null, busy: false };

function mergeMatches(list) {
  const byId = new Map(finder.matches.map((m) => [m.id, m]));
  for (const m of list) byId.set(m.id, m);
  finder.matches = [...byId.values()].sort((a, b) => `${b.date} ${b.time}`.localeCompare(`${a.date} ${a.time}`));
  $("#matchFilters").hidden = false;
  $("#useMatch").hidden = false;
  $("#fixturesLink").hidden = true;
  $("#clubMatches").hidden = false;
  renderClubMatches();
}

async function setupOlder(club) {
  older.club = club;
  const status = $("#olderStatus");
  $("#olderBox").hidden = false;
  $("#olderTour").innerHTML = "";
  setNote(status, "Finding this club's tournaments…");
  const [mine, all] = await Promise.all([
    api("/api/club_tournaments", { team_id: club.id, slug: club.slug }).then((d) => d.tournaments).catch(() => []),
    api("/api/tournaments", {}).then((d) => d.tournaments).catch(() => []),
  ]);
  if (older.club !== club) return;  // a different club was chosen meanwhile
  const option = (t) => `<option value="${esc(t.region_id)}/${esc(t.tournament_id)}">${esc(t.label)}</option>`;
  const mineIds = new Set(mine.map((t) => `${t.region_id}/${t.tournament_id}`));
  const rest = all.filter((t) => !mineIds.has(`${t.region_id}/${t.tournament_id}`));
  $("#olderTour").innerHTML =
    (mine.length ? `<optgroup label="${esc(club.name)}'s tournaments">${mine.map(option).join("")}</optgroup>` : "") +
    (rest.length ? `<optgroup label="All tournaments">${rest.map(option).join("")}</optgroup>` : "");
  $("#loadOlder").disabled = !$("#olderTour").options.length;
  setNote(status, mine.length ? "" : "Couldn't tell which tournaments this club plays in, so all are listed. Pick its league.");
}

async function loadOlder() {
  if (older.busy || !older.club) return;
  const club = older.club, status = $("#olderStatus"), button = $("#loadOlder");
  const [region, tournament] = $("#olderTour").value.split("/");
  const span = Number($("#olderSpan").value);
  older.busy = true;
  button.disabled = true;
  try {
    setNote(status, "Looking up the seasons…");
    const { seasons } = await api("/api/tournament_seasons", { region, tournament });
    const chosen = span ? seasons.slice(0, span) : seasons;
    let added = 0, empty = 0, lastError = "";
    for (const [i, season] of chosen.entries()) {
      if (older.club !== club) return;
      setNote(status, `Loading ${season.name} (${i + 1} of ${chosen.length}). Found ${added} matches so far…`);
      try {
        const { matches } = await api("/api/season_matches",
          { region, tournament, season: season.id, name: season.name, stage: "", team_id: club.id });
        added += matches.length;
        mergeMatches(matches);
      } catch (e) {
        empty += 1;
        lastError = e.message;
      }
    }
    if (!added) setNote(status, lastError || "No matches found.", "bad");
    else setNote(status, `Added ${added} matches from ${chosen.length - empty} of ${chosen.length} seasons.` +
      (empty ? ` ${empty} had no matches for this club in that tournament.` : ""), "ok");
  } catch (e) {
    setNote(status, e.message, "bad");
  } finally {
    older.busy = false;
    button.disabled = false;
  }
}

async function pickClub(club) {
  finder.club = club;
  $("#clubResults").hidden = true;
  $("#clubMatches").hidden = true;
  $("#olderBox").hidden = true;
  setupOlder(club);
  showClubMessage(`Looking up ${club.name}'s matches…`);
  const link = $("#fixturesLink");
  link.href = fixturesUrl(club);
  try {
    const { matches } = await api("/api/club_matches", { team_id: club.id, slug: club.slug });
    showMatches(matches);
    link.hidden = true;
    showClubMessage(club.name, "ok");
  } catch (e) {
    showClubMessage(e.message + " Open the club's fixtures page, click the match you want and paste its link above.", "bad");
    finder.matches = [];
    $("#clubMatchList").innerHTML = "";
    $("#matchFilters").hidden = true;
    $("#matchCount").textContent = "";
    $("#showAll").hidden = true;
    $("#useMatch").hidden = true;
    link.hidden = false;
    $("#clubMatches").hidden = false;
  }
}

function useClubMatch() {
  const chosen = $("input[name=clubMatch]:checked");
  if (!chosen) return;
  $("#link").value = chosen.value;
  save();
  loadMatch();
  $("#match").scrollIntoView({ behavior: "smooth", block: "start" });
}

function wireFinder() {
  $("#findClub").addEventListener("click", findClub);
  $("#clubQuery").addEventListener("keydown", (e) => { if (e.key === "Enter") findClub(); });
  $("#clubResults").addEventListener("click", (e) => {
    const button = e.target.closest("[data-club]");
    if (button) pickClub($("#clubResults")._clubs[Number(button.dataset.club)]);
  });
  $("#useMatch").addEventListener("click", useClubMatch);
  for (const id of ["#matchFilter", "#dateFrom", "#dateTo"]) {
    $(id).addEventListener("input", renderClubMatches);
  }
  $("#clearFilters").addEventListener("click", () => {
    $("#matchFilter").value = ""; $("#dateFrom").value = ""; $("#dateTo").value = "";
    renderClubMatches();
  });
  $("#showAll").addEventListener("click", () => { finder.showAll = !finder.showAll; renderClubMatches(); });
  $("#loadOlder").addEventListener("click", loadOlder);
}

/* ---------- sync ---------- */

function syncMode() { return $("input[name=sync]:checked").value; }

function updateSyncMode() {
  $("#calibrate").hidden = syncMode() === "match";
  refresh();
}

function offsets() {
  if (syncMode() === "match") return [0, 0];
  const a = $("#off-1").value.trim(), b = $("#off-2").value.trim();
  if (a === "" || b === "" || isNaN(a) || isNaN(b)) return null;
  return [Number(a), Number(b)];
}

async function showFrame(half) {
  const key = half === "1" ? "first" : "second";
  const box = $("#frame-" + half);
  if (!state.valid[key]) { box.innerHTML = "<p>Choose this half's video first.</p>"; return; }
  box.innerHTML = "<p>Loading frame…</p>";
  const query = new URLSearchParams({ path: $("#path-" + key).value.trim(), minute: $("#min-" + half).value, token: TOKEN });
  try {
    const res = await fetch("/api/frame?" + query);
    if (!res.ok) throw new Error(((await res.json().catch(() => ({}))).error) || "Couldn't read a frame.");
    const img = new Image();
    img.alt = "A frame from the video showing the match clock";
    img.src = URL.createObjectURL(await res.blob());
    box.replaceChildren(img);
  } catch (e) {
    box.innerHTML = `<p class="bad">${esc(e.message)}</p>`;
  }
}

async function setOffset(half) {
  const status = $("#syncStatus");
  try {
    const { offset } = await api("/api/calibrate", {
      half: Number(half), minute: Number($("#min-" + half).value), shown: $("#shown-" + half).value,
    });
    $("#off-" + half).value = offset;
    setNote(status, `${half === "1" ? "First" : "Second"} half offset set to ${offset} seconds.`, "ok");
  } catch (e) {
    setNote(status, e.message, "bad");
  }
  save();
  refresh();
}

function buildTunables() {
  const grid = $("#tunables");
  grid.innerHTML = Object.keys(state.config.tunables).map((key) => `
    <div><label for="t-${key}">${esc(TUNABLE_LABELS[key] || key)}</label>
    <input id="t-${key}" data-tunable="${key}" type="number" step="0.1"
           min="${state.config.tunable_minimums[key]}" value="${state.config.tunables[key]}"></div>`).join("");
}

/* ---------- players ---------- */

function newPlayerConfig() {
  return { manual_end: false, end_offset: 3, custom_audio: "", action_conclusion: "Both", filtered_events: [], transition: "" };
}

function renderPlayers() {
  const query = $("#playerSearch").value.trim().toLowerCase();
  const list = $("#playerList");
  list.innerHTML = state.players
    .filter((p) => p.name.toLowerCase().includes(query))
    .map((p) => `<li><label><input type="checkbox" value="${esc(p.id)}" ${state.selected.includes(p.id) ? "checked" : ""}> ${esc(p.name)}</label></li>`)
    .join("") || '<li><label>No players match that search.</label></li>';
  const n = state.selected.length;
  setNote($("#selCount"), n ? `${n} selected` : "Select the players you want compilations for.");
}

function renderConfigs() {
  const box = $("#configs");
  const names = Object.fromEntries(state.players.map((p) => [p.id, p.name]));
  $("#configHead").hidden = state.selected.length === 0;
  $("#copyFirst").hidden = state.selected.length < 2;

  const transitions = ['<option value="">None (straight cuts)</option>', '<option value="random">Random</option>']
    .concat(state.config.transitions.map((t) => `<option value="${t}">${t}</option>`)).join("");
  const groups = Object.entries(state.config.action_groups);

  box.innerHTML = state.selected.map((pid, index) => {
    const c = (state.pcfg[pid] ||= newPlayerConfig());
    return `
    <details class="pcard" ${index === 0 ? "open" : ""} data-card="${esc(pid)}">
      <summary>${esc(names[pid])}</summary>
      <div class="body">
        <div class="field"><span class="t">When each clip ends</span>
          <label class="inl"><input type="radio" name="end-${esc(pid)}" value="auto" data-pid="${esc(pid)}" data-field="manual_end" ${c.manual_end ? "" : "checked"}> Work it out from what happens next (pass received, shot saved…)</label>
          <label class="inl"><input type="radio" name="end-${esc(pid)}" value="manual" data-pid="${esc(pid)}" data-field="manual_end" ${c.manual_end ? "checked" : ""}> A fixed time after the action:
            <input type="number" class="narrow" min="0" step="1" value="${esc(c.end_offset)}" data-pid="${esc(pid)}" data-field="end_offset" ${c.manual_end ? "" : "disabled"} aria-label="Seconds after the action"> seconds</label>
        </div>
        <div class="field"><label class="t" for="concl-${esc(pid)}">Which actions to include</label>
          <select id="concl-${esc(pid)}" data-pid="${esc(pid)}" data-field="action_conclusion">
            ${["Both", "Successful", "Unsuccessful"].map((v) => `<option ${c.action_conclusion === v ? "selected" : ""}>${v}</option>`).join("")}
          </select>
          <details class="acts"><summary>Only certain action types${c.filtered_events.length ? ` (${c.filtered_events.length} chosen)` : " (all are included)"}</summary>
            ${groups.map(([group, actions]) => `
              <p class="grp">${esc(group)}</p>
              <div class="checks">${actions.map((a) => `<label><input type="checkbox" data-pid="${esc(pid)}" data-action="${esc(a)}" ${c.filtered_events.includes(a) ? "checked" : ""}> ${esc(a)}</label>`).join("")}</div>`).join("")}
          </details>
        </div>
        <div class="field"><label class="t" for="trans-${esc(pid)}">Transition between clips</label>
          <select id="trans-${esc(pid)}" data-pid="${esc(pid)}" data-field="transition">${transitions.replace(`value="${c.transition}"`, `value="${c.transition}" selected`)}</select>
        </div>
        <div class="field"><label class="t" for="audio-${esc(pid)}">Custom audio <span class="opt">optional, replaces the match sound</span></label>
          <div class="row">
            <input id="audio-${esc(pid)}" type="text" spellcheck="false" value="${esc(c.custom_audio)}" placeholder="Choose a file or paste its path" data-pid="${esc(pid)}" data-field="custom_audio">
            <button data-audio-browse="${esc(pid)}">Browse</button>
            <button class="quiet" data-audio-clear="${esc(pid)}">Clear</button>
          </div>
        </div>
      </div>
    </details>`;
  }).join("");
  refresh();
}

function wirePlayers() {
  $("#playerSearch").addEventListener("input", renderPlayers);
  $("#selectNone").addEventListener("click", () => { state.selected = []; renderPlayers(); renderConfigs(); });
  $("#playerList").addEventListener("change", (e) => {
    const box = e.target.closest("input[type=checkbox]");
    if (!box) return;
    state.selected = box.checked ? [...state.selected, box.value] : state.selected.filter((id) => id !== box.value);
    renderPlayers();
    renderConfigs();
  });

  const configs = $("#configs");
  configs.addEventListener("input", (e) => {
    const t = e.target, c = state.pcfg[t.dataset.pid];
    if (!c) return;
    if (t.dataset.field === "end_offset") c.end_offset = t.value;
    if (t.dataset.field === "custom_audio") c.custom_audio = t.value.trim();
  });
  configs.addEventListener("change", (e) => {
    const t = e.target, c = state.pcfg[t.dataset.pid];
    if (!c) return;
    if (t.dataset.field === "manual_end") {
      c.manual_end = t.value === "manual";
      $(`[data-pid="${t.dataset.pid}"][data-field=end_offset]`).disabled = !c.manual_end;
    } else if (t.dataset.field === "action_conclusion") {
      c.action_conclusion = t.value;
    } else if (t.dataset.field === "transition") {
      c.transition = t.value;
    } else if (t.dataset.field === "custom_audio") {
      c.custom_audio = t.value.trim();
    } else if (t.dataset.action) {
      const set = new Set(c.filtered_events);
      t.checked ? set.add(t.dataset.action) : set.delete(t.dataset.action);
      c.filtered_events = [...set];
      const summary = t.closest(".acts").querySelector("summary");
      summary.textContent = `Only certain action types${set.size ? ` (${set.size} chosen)` : " (all are included)"}`;
    }
  });
  configs.addEventListener("click", async (e) => {
    const button = e.target.closest("button");
    if (!button) return;
    const browse = button.dataset.audioBrowse, clear = button.dataset.audioClear;
    if (browse) {
      button.disabled = true;
      try {
        const { path } = await api("/api/browse", { kind: "audio" });
        if (path) { state.pcfg[browse].custom_audio = path; $(`#audio-${CSS.escape(browse)}`).value = path; }
      } catch (err) { alert(err.message); }
      button.disabled = false;
    } else if (clear) {
      state.pcfg[clear].custom_audio = "";
      $(`#audio-${CSS.escape(clear)}`).value = "";
    }
  });
  $("#copyFirst").addEventListener("click", () => {
    const [first, ...others] = state.selected;
    for (const id of others) state.pcfg[id] = JSON.parse(JSON.stringify(state.pcfg[first]));
    renderConfigs();
  });
}

/* ---------- readiness ---------- */

function missing() {
  const list = [];
  if (!state.matchId) list.push("load the match");
  if (!state.valid.first || !state.valid.second) list.push("choose both videos");
  if (!state.valid.wm) list.push("fix the watermark path or clear it");
  if (offsets() === null) list.push("set the offset for both halves");
  if (!state.selected.length) list.push("select at least one player");
  return list;
}

function refresh() {
  const gaps = missing();
  const running = state.jobState === "running";
  $("#missing").innerHTML = gaps.map((g) => `<li>${esc(g)}</li>`).join("");
  $("#start").disabled = gaps.length > 0 || running;
  $("#start").textContent = running ? "Working…" : "Start";

  const done = {
    match: !!state.matchId,
    videos: state.valid.first && state.valid.second && state.valid.wm,
    sync: offsets() !== null,
    players: state.selected.length > 0,
    run: state.jobState === "done",
  };
  for (const [step, ok] of Object.entries(done)) {
    $("#" + step).classList.toggle("done", ok);
    $(`.rail a[data-step=${step}]`).parentElement.classList.toggle("done", ok);
  }
}

/* ---------- running ---------- */

function collect() {
  const settings = {};
  $$("[data-tunable]").forEach((i) => { settings[i.dataset.tunable] = i.value; });
  const [o1, o2] = offsets();
  return {
    link: $("#link").value.trim(),
    first_half_path: $("#path-first").value.trim(),
    second_half_path: $("#path-second").value.trim(),
    watermark_path: $("#path-wm").value.trim(),
    first_half_offset: o1, second_half_offset: o2,
    start_offset: $("#startOffset").value,
    settings,
    players: state.selected.map((id) => ({ id, ...state.pcfg[id] })),
  };
}

async function start() {
  const banner = $("#runError");
  banner.hidden = true;
  try {
    await api("/api/start", collect());
    state.logNext = 0;
    state.lastRender = "";
    $("#log").textContent = "";
    state.jobState = "running";
    refresh();
    $("#results").scrollIntoView({ behavior: "smooth", block: "nearest" });
    beginPolling();
  } catch (e) {
    banner.className = "banner";
    banner.textContent = e.message;
    banner.hidden = false;
  }
}

function beginPolling() {
  clearInterval(state.timer);
  poll();
  state.timer = setInterval(poll, 1000);
}

async function poll() {
  let data;
  try { data = await api("/api/status?since=" + state.logNext); } catch { return; }
  state.jobState = data.state;
  state.logNext = data.log_next;
  renderSystem(data.system);
  renderResults(data);
  appendLog(data.log);

  const running = data.state === "running";
  $("#cancel").hidden = !running;
  if (!running) clearInterval(state.timer);
  refresh();
}

function appendLog(lines) {
  if (!lines.length) return;
  const pre = $("#log"), atEnd = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 20;
  pre.textContent += (pre.textContent ? "\n" : "") + lines.join("\n");
  $("#logBox").hidden = false;
  if (atEnd) pre.scrollTop = pre.scrollHeight;
}

function halfInfo(h) {
  if (h.events === 0) return { pct: 0, cls: "empty", text: "No actions" };
  if (h.state === "done") return { pct: 100, cls: "done", text: "Done" };
  if (h.state === "empty") return { pct: 0, cls: "empty", text: "Nothing inside the video" };
  if (h.state === "working") {
    const pct = h.total ? Math.round((h.done / h.total) * 100) : 0;
    return { pct, cls: "", text: h.total ? `${h.done} of ${h.total} steps` : "Starting" };
  }
  return { pct: 0, cls: "", text: "Waiting" };
}

function renderResults(data) {
  const banner = $("#runError");
  if (data.state === "cancelled") {
    banner.className = "banner info"; banner.textContent = "Cancelled. Finished files were kept."; banner.hidden = false;
  } else if (data.state === "failed" || (data.state === "done" && data.error)) {
    banner.className = "banner"; banner.textContent = data.error; banner.hidden = false;
  } else if (data.state === "done") {
    banner.className = "banner info"; banner.textContent = "All done."; banner.hidden = false;
  } else {
    banner.hidden = true;
  }

  const signature = JSON.stringify(data.players);
  if (signature === state.lastRender) return;
  state.lastRender = signature;

  $("#results").innerHTML = Object.entries(data.players).map(([pid, p]) => {
    const a = halfInfo(p.halves.FirstHalf), b = halfInfo(p.halves.SecondHalf);
    const kind = p.state === "failed" ? "bad" : p.state === "done" ? "ok" : "";
    const files = (p.outputs || []).map((o) => o.split(/[\\/]/).pop());
    return `
    <article class="res">
      <header><h3>${esc(p.name)}</h3><span class="state ${kind}">${esc(PLAYER_STATES[p.state] || p.state)}</span></header>
      <div class="pitch" role="img" aria-label="First half ${a.pct} percent, second half ${b.pct} percent">
        <div class="h ${a.cls}"><div class="fill" style="width:${a.pct}%"></div></div>
        <div class="h ${b.cls}"><div class="fill" style="width:${b.pct}%"></div></div>
      </div>
      <div class="captions"><span>First half: ${esc(a.text)}</span><span>Second half: ${esc(b.text)}</span></div>
      ${p.error ? `<p class="err">${esc(p.error)}</p>` : ""}
      ${files.length ? `<div class="outs"><code>${files.map(esc).join(", ")}</code><button data-open="${esc(p.outputs[0])}">Open folder</button></div>` : ""}
    </article>`;
  }).join("");
}

function renderSystem(system) {
  if (!system) return;
  const where = ENCODERS[system.encoder] || system.encoder;
  $("#sysline").textContent =
    `Video is encoded with ${where}, ${system.jobs} ${system.jobs === 1 ? "job" : "jobs"} at a time, ${system.ram_gb} GB of memory free.`;
}

/* ---------- start up ---------- */

async function init() {
  state.config = await api("/api/config");
  renderSystem(state.config.system);
  buildTunables();
  wireFiles();
  wirePlayers();
  wireFinder();
  restore();

  $("#loadMatch").addEventListener("click", loadMatch);
  $("#link").addEventListener("keydown", (e) => { if (e.key === "Enter") loadMatch(); });
  $("#link").addEventListener("change", save);
  $("#startOffset").addEventListener("change", save);
  $$("input[name=sync]").forEach((r) => r.addEventListener("change", () => { updateSyncMode(); save(); }));
  $$("[data-frame]").forEach((b) => b.addEventListener("click", () => showFrame(b.dataset.frame)));
  $$("[data-setoffset]").forEach((b) => b.addEventListener("click", () => setOffset(b.dataset.setoffset)));
  ["#off-1", "#off-2"].forEach((s) => $(s).addEventListener("input", () => { save(); refresh(); }));
  $("#start").addEventListener("click", start);
  $("#cancel").addEventListener("click", async () => {
    $("#cancel").disabled = true;
    try { await api("/api/cancel", {}); } catch { /* the next poll shows the state */ }
    $("#cancel").disabled = false;
  });
  $("#results").addEventListener("click", async (e) => {
    const button = e.target.closest("[data-open]");
    if (!button) return;
    try { await api("/api/open", { path: button.dataset.open }); } catch (err) { alert(err.message); }
  });

  // Pick up a run that is already going (or just finished) if the page was reloaded
  try {
    const data = await api("/api/status?since=0");
    if (data.state !== "idle") { state.jobState = data.state; if (data.state === "running") beginPolling(); else { renderResults(data); appendLog(data.log); } }
  } catch { /* ignore */ }
  refresh();
}

init().catch((e) => {
  document.body.insertAdjacentHTML("afterbegin", `<p class="banner">${esc(e.message)}</p>`);
});
