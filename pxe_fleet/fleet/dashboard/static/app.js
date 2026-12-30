"use strict";

const $ = selector => document.querySelector(selector);
const dialog = $("dialog");
const escapeHTML = value => String(value ?? "").replace(/[&<>"']/g, ch =>
  ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"})[ch]);
const icon = name => `<svg aria-hidden="true"><use href="./art.svg#${name}"/></svg>`;
$("#home-stack").hidden = location.pathname !== "/fleet/";
const statuses = {online: "Online", attention: "Needs attention", offline: "Offline",
                  waiting: "Waiting", unknown: "Unknown"};
const columns = {hostname: "Client", status: "Status", ip: "IP address", model: "Model",
                 image: "Network OS", deployment: "Deployment", last_seen: "Last seen"};
let data, updatedAt, timer, selected, sorting = "", direction = 1, busy = false;
let view = localStorage.getItem("view") === "grid" ? "grid" : "list";

function theme(value) {
  document.documentElement.dataset.theme = value;
  $("#theme").innerHTML = icon(value === "dark" ? "sun" : "moon");
  localStorage.setItem("theme", value);
}
theme(localStorage.getItem("theme") || "light");
$("#theme").onclick = () => theme(document.documentElement.dataset.theme === "dark" ? "light" : "dark");

function elapsed(seconds) {
  if (seconds < 5) return "Just now";
  if (seconds < 60) return `${Math.floor(seconds)}s ago`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`;
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`;
  return `${Math.floor(seconds / 86400)}d ago`;
}

function since(timestamp) {
  if (timestamp == null) return data.monitoring ? "Never" : "—";
  return `<time data-time="${escapeHTML(timestamp)}" title="${new Date(timestamp * 1000).toLocaleString()}">${elapsed(data.now - timestamp)}</time>`;
}

function tick() {
  if (!data) return;
  const age = (Date.now() - updatedAt) / 1000;
  $("#synced").textContent = $("#error").hidden ? "Updated " + elapsed(age).toLowerCase() : "Refresh failed";
  document.querySelectorAll("time[data-time]").forEach(t => {
    t.textContent = elapsed(data.now + age - Number(t.dataset.time));
  });
}

function toast(message) {
  clearTimeout(timer);
  $("#toast").textContent = message;
  $("#toast").hidden = false;
  timer = setTimeout(() => $("#toast").hidden = true, 5500);
}

function showConfigurationStatus() {
  const errors = [...data.config_errors];
  if (data.startup_error && !errors.length) errors.push(data.startup_error);
  if (data.reload_error && !errors.length) errors.push(data.reload_error);
  $("#configuration").hidden = !errors.length;
  $("#configuration-errors").replaceChildren(...errors.map(message => {
    const item = document.createElement("li");
    item.textContent = message;
    return item;
  }));
  $("#configuration-action").textContent = data.controller_status ?
    "Fleet will retry automatically after corrections." : "Correct the configuration to restore the client view.";
}

function scheduled(timestamp) {
  if (!timestamp) return "—";
  const date = new Date(timestamp * 1000);
  return date.toLocaleString(undefined, {weekday:"short", hour:"numeric", minute:"2-digit"});
}

function duration(seconds) {
  const minutes = Math.floor(seconds / 60);
  return minutes ? `${minutes}m ${Math.floor(seconds % 60)}s` : `${Math.floor(seconds)}s`;
}

function controller() {
  const b = data.build;
  const running = b?.status === "running";
  const live = data.controller_status === "running";
  const idle = !data.clients.length && !data.config_errors.length;
  $("#controller").hidden = !data.controller_status && !data.storage;
  $("#check").hidden = !live || idle || data.demo;
  $("#check").disabled = running || data.check_queued || data.applying || !!data.reload_error;
  const state = {running:"Running", paused:"Paused", starting:"Starting"}[data.controller_status] || "Journal";
  const label = data.check_queued ? "Check queued" : running ? b.phase :
    idle ? "Waiting for clients" : b?.phase || (live ? "Preparing first check" : "Boot services paused");
  const progress = b?.total && !idle ? `${b.completed} of ${b.total} checked` : "";
  const meta = running ? [escapeHTML(b.arch), escapeHTML(b.hostname), progress, "Started " + since(b.started)] :
    [progress, b?.failures && `${b.failures} failed`, b?.finished && "Finished " + since(b.finished),
     data.next_check && !idle && "Next check " + scheduled(data.next_check)];
  $("#run").innerHTML = `<div class="eyebrow">${icon("server")} Controller <span class="badge ${live ? "online" : ""}">${state}</span></div>
    ${data.controller_status ? `<strong class="${b?.status === "failed" && !idle ? "danger" : ""}">${escapeHTML(label)}</strong>
      <div class="meta">${meta.filter(Boolean).join(" · ")}</div>` : "Monitoring client reports"}
    ${running ? `<progress max="${b.total}" value="${b.completed}" aria-label="Clients checked"></progress>` : ""}`;
  const disk = data.storage;
  $("#disk").hidden = !disk;
  if (disk) {
    const gib = bytes => (bytes / 2 ** 30).toFixed(1);
    $("#disk").innerHTML = `<div class="eyebrow">Controller storage</div>
      <strong class="${disk.free < disk.reserve * 2 ** 30 ? "danger" : ""}">${gib(disk.free)} GiB free <small>of ${gib(disk.total)} GiB</small></strong>
      <div class="meta"><code>${escapeHTML(disk.path)}</code> · ${disk.reserve} GiB minimum</div>`;
  }
}

const phases = {packages:"APT packages", services:"Restarting services", containers:"Podman containers", sync:"Syncing app data"};
function appStatus(c) {
  const step = phases[c.update_phase];
  if (c.updating) return step || "Updating apps";
  if (c.update_failed) return step ? `${step} failed` : "Update failed";
  return c.last_update ? "Successful" : "No result";
}

function deployment(c) {
  if (c.thermostat_revision === "missing") return "Missing config.toml";
  if (c.thermostat_revision === "unavailable") return "Cannot read config.toml";
  if (!data.monitoring) return "Not monitored";
  if (c.needs_reload) return "Settings pending";
  const {stage, title} = c.rollout;
  if (c.pending || c.trial || c.sd_failed || stage.startsWith("sd_") || stage === "staged") return title;
  if (["queued", "running", "failed"].includes(c.build?.status)) return c.build.phase;
  if (c.updating || c.update_failed) return appStatus(c);
  return title;
}

function jobDetails(c) {
  const job = c.build;
  if (!job) return "";
  const timing = job.started ? duration((job.finished || data.now) - job.started) : "";
  return `<h3>OS build · ${c.architecture}</h3>
    <div class="job"><strong class="${job.status === "failed" ? "danger" : ""}">${escapeHTML(job.phase)}</strong>
      <span>${timing}</span></div>
    ${job.generation ? `OS ID <code>${escapeHTML(job.generation)}</code>` : ""}
    ${job.status === "failed" ? "<p>Check the controller log for this build stage.</p>" : ""}`;
}

function rootDetails(c) {
  const locations = c.locations;
  if (!locations) return "";
  const path = (name, value) => `<div class="path"><small>${name}</small><code>${escapeHTML(value)}</code></div>`;
  return `<h3>Root locations</h3>
    ${c.os_storage === "ram" ? `<p>Runs in RAM · Root ${escapeHTML(c.ram_root_size)} · Temporary app data ${escapeHTML(c.ram_data_size)}</p>` : ""}
    ${c.build?.base ? path("Prepared base", c.build.base) : ""}
    ${c.build?.status === "running" && c.build.staging ? path("Staging root", c.build.staging) : ""}
    ${locations.roots.map(root => `<div class="root">
      <strong>${root.roles.join(" · ")}</strong>
      ${path(root.available ? "Controller" : "Missing on controller", root.path)}
      ${root.export ? path("NFS root", (data.server ? data.server + ":" : "") + root.export) : ""}
    </div>`).join("") || "<p>No OS images published yet.</p>"}
    ${path("TFTP directory", locations.boot)}
    ${locations.appdata ? path(c.alpine ? "Private application data" : "Application data", locations.appdata) : ""}`;
}

async function sync(change) {
  if (busy && !change) return;
  // A background refresh must never replace a newer save response.
  const token = busy = Symbol();
  $("#refresh").disabled = true;
  try {
    const response = await fetch("./api/fleet", change ? {
      method: "POST", body: JSON.stringify(change),
      headers: {"Content-Type": "application/json", "X-PXE-Dashboard": "1"}
    } : {});
    if (response.status === 401 && !$("#home-stack").hidden) {
      location.replace("/");
      return;
    }
    const result = await response.json();
    if (busy !== token) return;
    if (!response.ok) throw new Error(result.error || "Fleet request failed.");
    data = result;
    updatedAt = Date.now();
    $("#error").hidden = true;
    $("#demo").hidden = !data.demo;
    $("#server").innerHTML = icon("server") + escapeHTML(data.server || "Local config");
    showConfigurationStatus();
    controller();
    const notes = [];
    if (!data.monitoring && !data.controller_status && !data.config_errors?.length)
      notes.push("Configuration only. Connect a controller state file with --state for live health.");
    if (!data.can_add && !data.config_errors?.length && data.controller_status !== "starting")
      notes.push("Read-only configuration. Mount the Fleet configuration directory writable to add or edit clients.");
    if (change) {
      const added = change.action === "add" && data.clients.find(c => c.serial === change.serial.toLowerCase().slice(-8));
      if (added?.thermostat_revision === "missing" && data.can_add) thermostat(added);
      else dialog.close();
      if (change.action === "add") clearFilters();
      if (change.action === "check") toast("OS check queued.");
      else if (change.action === "thermostat") toast("config.toml saved for the next startup.");
      else toast(data.demo ? "Demo updated." : "Configuration saved.");
    }
    if (data.applying && !data.reload_error)
      notes.push(data.build?.status === "running" ? "Settings saved. Fleet will apply them when the current build step finishes." : "Applying client settings…");
    if (data.controller_status === "paused" && !data.startup_error && !data.config_errors.length)
      notes.push(data.clients.length ? "Starting boot services…" : "Add a client to start boot services automatically.");
    if (!data.controller_status && data.clients.some(c => c.needs_reload))
      notes.push("The controller journal still shows earlier client settings.");
    $("#notice").textContent = notes.join(" ");
    $("#notice").hidden = !notes.length;
    render();
    if (dialog.open && selected && window.getSelection().isCollapsed) details(selected);
    tick();
  } catch (error) {
    if (busy !== token) return;
    const target = change && dialog.open ? $("#form-error") : $("#error");
    target.hidden = false;
    target.textContent = error.message + (!change && data ? " Showing the last successful refresh." : "");
    if (change) target.scrollIntoView({block: "nearest"});
    tick();
  } finally {
    if (busy === token) {
      busy = false;
      $("#refresh").disabled = false;
      if (change?.action === "check" && data) controller();
      if ($("#submit")) $("#submit").disabled = false;
    }
  }
}

function badge(c) {
  return `<span class="badge ${c.status}" title="${escapeHTML(c.reason)}">${statuses[c.status]}</span>`;
}
function identity(c) {
  return `<span class="identity">${icon("board")}<span><strong>${escapeHTML(c.hostname)}</strong><code>${c.serial}</code></span></span>`;
}
function imageName(c) {
  return c.alpine ? "Alpine" : "Pi OS";
}
function imageLabel(c) {
  return `${imageName(c)} <span class="storage">${c.os_storage.toUpperCase()}</span>`;
}
function model(c) {
  return "Raspberry Pi " + c.model.slice(2);
}

function render() {
  const activity = location.hash === "#activity";
  document.querySelectorAll("nav a").forEach(a => {
    if (a.hash === (activity ? "#activity" : "#clients")) a.setAttribute("aria-current", "page");
    else a.removeAttribute("aria-current");
  });
  $("#title").textContent = activity ? "Activity" : "Fleet overview";
  document.title = (activity ? "Activity" : "Clients") + " · PXE Fleet";
  $("#add").hidden = activity || data?.can_add === false;
  $("#add").disabled = !data;
  $("#ssh").hidden = activity || !data?.can_add;
  if (!data) return;
  if (data.config_errors?.length) {
    $("#activity").hidden = true;
    $("#clients").hidden = true;
    return;
  }
  $("#activity").hidden = !activity;
  $("#clients").hidden = activity;
  if (activity) {
    $("#activity").innerHTML = `<div class="intro">Latest 200 events · OS IDs identify network images. SD revisions identify boot files on the card.</div>` +
      (data.activity.map(e => `<div class="event"><strong>${escapeHTML(e.hostname)}</strong><span>${escapeHTML(e.message)}</span>${since(e.time)}</div>`).join("") ||
      '<div class="empty">No changes observed yet. Client health, configuration and boot changes will appear here.</div>');
    return;
  }
  const status = $("#status").value, filter = $("#model").value, query = $("#query").value.trim().toLowerCase();
  const cards = ["", "online", "attention", "offline"];
  $("#metrics").innerHTML = cards.map(key => {
    const count = data.clients.filter(c => !key || c.status === key).length;
    return `<button class="metric" data-status="${key}" aria-pressed="${key === status}">
      <span>${statuses[key] || "Total clients"}<b>${key && !data.monitoring ? "—" : count}</b></span>
      ${icon(key || "total")}</button>`;
  }).join("");
  const visible = data.clients.filter(c => (!filter || filter === c.model) && (!status || status === c.status)
    && [c.hostname, c.ip, c.serial].some(value => value.includes(query)));
  if (sorting) {
    const value = c => sorting === "deployment" ? deployment(c) : sorting === "image" ? imageName(c) + c.os_storage : c[sorting];
    visible.sort((a, b) => direction * (sorting === "last_seen" ? value(a) - value(b)
      : value(a).localeCompare(value(b), "en", {numeric: true})));
  }
  $("#list").setAttribute("aria-pressed", view === "list");
  $("#grid").setAttribute("aria-pressed", view === "grid");
  const rows = visible.map(c => `<tr data-id="${c.serial}">
    <td><button class="client" data-open="${c.serial}">${identity(c)}</button></td>
    <td>${badge(c)}<span class="compact">${escapeHTML(deployment(c))}</span></td><td><code>${c.ip}</code></td><td>${model(c)}</td>
    <td>${imageLabel(c)}</td><td class="deployment ${c.build?.status === "failed" ? "danger" : ""}">${escapeHTML(deployment(c))}</td><td>${since(c.last_seen)}</td>
    <td>${icon("chevron")}</td></tr>`).join("");
  const grid = visible.map(c => `<button class="tile" data-id="${c.serial}" data-open="${c.serial}">
    ${identity(c)}<span>${model(c)} · <code>${c.ip}</code></span>
    <span>${imageLabel(c)}</span><span>${escapeHTML(deployment(c))}</span><span>${badge(c)}${since(c.last_seen)}</span></button>`).join("");
  const header = Object.entries(columns).map(([key, label]) => {
    const dir = sorting === key ? (direction > 0 ? "ascending" : "descending") : "none";
    return `<th aria-sort="${dir}"><button data-sort="${key}">${label}${icon(sorting === key ? (direction > 0 ? "up" : "down") : "sort")}</button></th>`;
  }).join("");
  const result = $("#results");
  const focus = document.activeElement;
  result.innerHTML = !visible.length ? `<div class="empty">${data.clients.length ? "No matching clients." : "No clients configured."}</div>`
    : view === "grid" ? `<div class="tiles">${grid}</div>`
    : `<table><thead><tr>${header}<th></th></tr></thead><tbody>${rows}</tbody></table>`;
  for (const attr of ["data-sort", "data-open", "data-status"]) {
    if (focus.hasAttribute(attr)) $(`[${attr}="${focus.getAttribute(attr)}"]`)?.focus({preventScroll:true});
  }
  $("#count").textContent = `Showing ${visible.length} of ${data.clients.length} clients`;
  $("#clear").hidden = !(query || filter || status);
}

function clearFilters() {
  $("#query").value = $("#model").value = $("#status").value = "";
  render();
}
$("#clear").onclick = clearFilters;
$("#results").onclick = event => {
  const key = event.target.closest("[data-sort]")?.dataset.sort;
  const serial = event.target.closest("[data-id]")?.dataset.id;
  if (key) {
    direction = sorting === key ? -direction : 1;
    sorting = key;
    render();
  } else if (serial) details(serial);
};
$("#metrics").onclick = event => {
  const button = event.target.closest("button");
  if (!button) return;
  $("#status").value = button.dataset.status;
  render();
};
for (const id of ["grid", "list"]) $("#" + id).onclick = () => {
  localStorage.setItem("view", view = id);
  render();
};
$("#query").oninput = $("#status").onchange = $("#model").onchange = render;
$("#check").onclick = () => {
  show("Check for OS updates?", `<p>Fleet will check all configured clients and publish any new builds.
    Clients may reboot when updates are ready.</p>`, cancel + '<button class="button primary" id="submit">Run check</button>');
  $("#submit").onclick = () => {
    $("#submit").disabled = true;
    sync({action:"check"});
  };
};
$("#refresh").onclick = () => sync();
window.onhashchange = render;

function show(title, content, actions = "") {
  selected = null;
  const scroll = dialog.querySelector(".body")?.scrollTop || 0;
  const focused = dialog.contains(document.activeElement) && document.activeElement.id;
  dialog.innerHTML = `<div class="dialog-head"><h2 id="dialog-title">${title}</h2>
    <button class="icon" id="close" aria-label="Close">${icon("close")}</button></div>
    <div class="body">${content}<p id="form-error" class="notice error" role="alert" hidden></p></div>
    ${actions ? `<div class="actions">${actions}</div>` : ""}`;
  $("#close").onclick = () => dialog.close();
  if ($("#cancel")) $("#cancel").onclick = () => dialog.close();
  if (!dialog.open) dialog.showModal();
  else if (focused) document.getElementById(focused)?.focus({preventScroll:true});
  $(".body").scrollTop = scroll;
}
dialog.onclick = e => {
  if (e.target === dialog) dialog.close();
};
dialog.onclose = () => {
  selected = null;
  if ($("#toml")) $("#toml").value = "";
};
const cancel = '<button class="button" id="cancel">Cancel</button>';

function details(serial) {
  const c = data.clients.find(item => item.serial === serial);
  if (!c) return dialog.close();
  const keys = c.ssh_authorized_keys ?? data.ssh_authorized_keys;
  const facts = entries => `<dl>${entries.map(([key,value]) =>
    `<dt>${key}</dt><dd>${value || "—"}</dd>`).join("")}</dl>`;
  show("Client details", `<div class="profile">${identity(c)}${badge(c)}</div>
    <p>${escapeHTML(c.reason)}</p>
    ${c.thermostat_revision && c.thermostat_revision !== "unavailable" && data.can_add ?
      `<button class="button" id="thermostat">${c.thermostat_revision === "missing" ? "Add" : "Replace"} config.toml</button>` : ""}
    ${c.needs_reload ? "<p>The controller is still using an earlier configuration.</p>" : ""}
    ${facts([["Last seen", since(c.last_seen)], ["IP address", c.ip], ["Model", model(c)],
             ["Network OS", imageLabel(c)], ["SD updates", c.sd_updates ? "Enabled" : "Disabled"],
             ["SSH configuration", keys.length ? `<code>ssh root@${c.ip}</code> · ${c.ssh_authorized_keys ? "Client keys" : "Fleet keys"}` : "Disabled"]])}
    ${keys.length && c.ssh_host_fingerprint ? `<div class="path">
      <h3>Registered SSH fingerprint · Ed25519</h3>
      <code>${escapeHTML(c.ssh_host_fingerprint)}</code></div>` : ""}
    <h3>Rollout · ${data.monitoring ? escapeHTML(c.rollout.title) : "Not monitored"}</h3>
    ${data.monitoring ? `<p>${c.status === "offline" ? "At last contact · " : ""}${escapeHTML(c.rollout.detail)}</p>` : ""}
    ${c.rollout.slot ? facts([["Booted SD partition", String(c.rollout.slot)],
             ["Running SD revision", escapeHTML(c.rollout.revision?.slice(0, 12))],
             ["Target SD revision", escapeHTML(c.rollout.target?.slice(0, 12))]]) : ""}
    ${c.pending_since ? `<p>Started ${since(c.pending_since)} · Health deadline ${scheduled(c.pending_since + data.timeout)}</p>` : ""}
    ${facts([["Reported OS", escapeHTML(c.reported)], ["Active OS", escapeHTML(c.active)],
             ["Pending OS", escapeHTML(c.pending)], ["Previous OS", escapeHTML(c.previous)],
             ["Blocked OS images", String(c.failed)]])}
    ${jobDetails(c)}
    <h3>${c.alpine ? "Application data sync" : "Application updates"}</h3>
    ${facts([["Last report", escapeHTML(appStatus(c))],
             ["Last success", c.last_update ? since(c.last_update) : "—"], ["Next attempt", scheduled(c.next_update)]])}
    ${rootDetails(c)}
    ${c.boot_options.length ? `<h3>Boot options</h3><pre>${escapeHTML(c.boot_options.join("\n"))}</pre>` : ""}`,
    data.writable ? `<button class="link danger" id="remove">Remove client</button>
     <button id="edit" class="button primary">${icon("edit")}Edit client</button>` : "");
  selected = serial;
  if ($("#thermostat")) $("#thermostat").onclick = () => thermostat(c);
  if (data.writable) {
    $("#edit").onclick = () => edit(c);
    $("#remove").onclick = () => remove(c);
  }
}

function remove(c) {
  const version = data.version;
  const impact = data.demo ? "This only changes the demo." :
    "Power it off first. Fleet will withdraw boot and network access, unregister this serial and archive its files under <code>removed/</code>. Adding it again creates a fresh client." +
    (data.controller_status ? " The Activity tab will show the archive location." : "");
  show("Remove client?", `<p>Remove <strong>${escapeHTML(c.hostname)}</strong> from the configuration?</p><p>${impact}</p>`,
    cancel + '<button class="button red" id="submit">Remove client</button>');
  $("#submit").onclick = () => {
    $("#submit").disabled = true;
    sync({version, action: "remove", serial: c.serial});
  };
}

function thermostat(c) {
  const version = data.version;
  const revision = c.thermostat_revision;
  show(`Thermostat · ${escapeHTML(c.hostname)}`, `
    <form id="form" autocomplete="off">
      <label class="full">config.toml<textarea id="toml" rows="13" required spellcheck="false"
        autocapitalize="off" placeholder="Paste the complete thermostat configuration"></textarea></label>
      <small class="full">${revision === "missing" ? "A client waiting for this file can retry immediately." :
        "This replaces the saved file. A running thermostat reads it on the next boot."}
        The file is private and cannot be read back here. Maximum 4 KiB.</small>
    </form>`, cancel + '<button class="button primary" id="submit" form="form">Save config.toml</button>');
  $("#form").onsubmit = event => {
    event.preventDefault();
    $("#submit").disabled = true;
    sync({action:"thermostat", serial:c.serial, version, revision, toml:$("#toml").value});
  };
  $("#toml").focus();
}

const keyLines = field => field.value.split("\n").map(line => line.trim()).filter(Boolean);
const keyField = keys => `<label class="full">SSH public keys<textarea name="ssh_keys" spellcheck="false"
  rows="4" placeholder="One OpenSSH public key per line">${escapeHTML(keys?.join("\n"))}</textarea></label>`;
$("#ssh").onclick = () => {
  const version = data.version;
  show("Fleet SSH keys", `<form id="form">
    ${keyField(data.ssh_authorized_keys)}
    <small class="full">These keys grant root access on clients that inherit Fleet keys.
    Leave blank to disable inherited access. Changes can trigger a new OS rollout and reboot.</small>
    </form>`, cancel + '<button class="button primary" id="submit" form="form">Save keys</button>');
  $("#form").onsubmit = event => {
    event.preventDefault();
    $("#submit").disabled = true;
    sync({action:"ssh", version, ssh_authorized_keys:keyLines($("#form").elements.ssh_keys)});
  };
};

function edit(c) {
  const version = data.version;
  const field = (label, key, attrs = "") => `<label>${label}<input name="${key}" value="${escapeHTML(c?.[key])}" required ${attrs}></label>`;
  show(c ? "Edit client" : "Add client", `
    <form id="form">
    ${c ? "" : `<label class="full">Profile<select name="profile">
      <option value="pi">Raspberry Pi OS</option><option value="thermostat">Alpine · MQTT thermostat</option>
    </select></label>`}
    ${field("Hostname", "hostname", 'placeholder="living-room" maxlength="63"')}
    ${field("Reserved IPv4 address", "ip", 'placeholder="192.0.2.21"')}
    ${field("Pi serial", "serial", c ? "disabled" : 'placeholder="1234abcd"')}
    <label>Model<select name="model">${[1,2,3,4,5].map(n => `<option value="pi${n}">Raspberry Pi ${n}</option>`).join("")}</select></label>
    <label>OS storage<select name="os_storage"><option value="nfs">NFS</option><option value="ram">RAM</option></select></label>
    <label class="check"><input type="checkbox" name="sd_updates" ${c?.sd_updates === false ? "" : "checked"}>Automatic SD updates</label>
    ${field("RAM root size", "ram_root_size")}${field("RAM data size", "ram_data_size")}
    <label class="full">Boot options<textarea name="boot_options" rows="3" placeholder="One setting per line">${escapeHTML(c?.boot_options.join("\n"))}</textarea></label>
    <label class="full">Root SSH access<select name="ssh_mode">
      <option value="inherit">Inherit Fleet keys (${data.ssh_authorized_keys.length})</option>
      <option value="override">Override with client keys</option>
      <option value="disabled">Disabled</option></select></label>
    ${keyField(c?.ssh_authorized_keys)}
    <small class="full" id="hint"></small>
    </form>`, cancel + `<button id="submit" class="button primary" form="form">${c ? "Save changes" : "Add client"}</button>`);
  const f = $("#form").elements;
  f.ssh_mode.value = !c?.ssh_authorized_keys ? "inherit" : c.ssh_authorized_keys.length ? "override" : "disabled";
  f.ssh_mode.onchange = () => {
    f.ssh_keys.parentNode.hidden = f.ssh_mode.value !== "override";
    f.ssh_keys.required = !f.ssh_keys.parentNode.hidden;
  };
  f.ssh_mode.onchange();
  function storage() {
    for (const key of ["ram_root_size", "ram_data_size"]) {
      f[key].disabled = f.os_storage.value !== "ram";
      f[key].parentNode.hidden = f[key].disabled;
    }
  }
  function profile() {
    const alpine = c?.alpine ?? (f.profile.value === "thermostat");
    f.model.value = c?.model || (alpine ? "pi2" : "pi4");
    f.model.disabled = alpine;
    f.os_storage.value = c?.os_storage || (alpine ? "ram" : "nfs");
    f.os_storage.disabled = !!c || alpine;
    f.ram_root_size.value = c?.ram_root_size || (alpine ? data.thermostat.ram_root_size : "50%");
    f.ram_data_size.value = c?.ram_data_size || (alpine ? data.thermostat.ram_data_size : "10%");
    if (!c) f.boot_options.value = alpine ? data.thermostat.boot_options.join("\n") : "";
    $("#hint").textContent = (alpine && !c ? "After adding the client, provide its private config.toml. " : "")
      + (data.demo ? "Demo changes are temporary." : "Match the DHCP reservation. Fleet will apply changes and check for OS updates automatically.");
    storage();
  }
  if (!c) f.profile.onchange = profile;
  f.os_storage.onchange = storage;
  profile();
  $("#form").onsubmit = event => {
    event.preventDefault();
    const fields = {hostname: f.hostname.value.trim(), ip: f.ip.value.trim(), model: f.model.value,
      ssh_authorized_keys: f.ssh_mode.value === "inherit" ? null : f.ssh_mode.value === "disabled" ? [] : keyLines(f.ssh_keys),
      os_storage: f.os_storage.value, sd_updates: f.sd_updates.checked,
      boot_options: f.boot_options.value.split("\n").map(s => s.trim()).filter(Boolean)};
    if (f.ssh_mode.value === "override" && !fields.ssh_authorized_keys.length) {
      f.ssh_keys.focus();
      return;
    }
    if (fields.os_storage === "ram") {
      fields.ram_root_size = f.ram_root_size.value.trim();
      fields.ram_data_size = f.ram_data_size.value.trim();
    }
    $("#submit").disabled = true;
    sync({version, action: c ? "edit" : "add", serial: f.serial.value.trim(), profile: f.profile?.value, fields});
  };
  $(".body").scrollTop = 0;
  f.hostname.focus();
}
$("#add").onclick = () => edit(null);
$("#help").onclick = () => show("Dashboard help", `
  <h3>Monitoring</h3><p>This view refreshes every 3 seconds. Online clients passed their last health check.
  Waiting includes first contact and boot checks. After two minutes without a report a client appears offline.</p>
  <h3>Boot checks</h3><p>The client checks services about every 30 seconds and requires 60 seconds of healthy results.
  This checks service status, which does not guarantee sensor readings or MQTT connectivity.</p>
  <p>If SD firmware, device trees, boot settings or the loader differ, the Pi updates the inactive SD slot and
  reboots once to test it. The previous slot remains the default until service checks pass again.
  Both slots load the OS over the network.</p>
  <h3>Configuration</h3><p>Choose Add client to register a Pi. Select an existing client to inspect its OS images and SD boot files or edit it.
  Storage and serial are fixed after creation.
  Update DHCP reservations separately. The controller applies changes automatically and checks affected builds.
  A published OS image still needs a healthy client report before it becomes active.</p>
  <h3>OS checks</h3><p>Check for updates runs the normal build and rollout process for all clients. Changed images can trigger client reboots.</p>
  ${data?.demo ? "<p>Demo mode uses simulated reports. Your edits disappear when the dashboard process stops.</p>" : ""}`);

render();
sync();
setInterval(tick, 1000);
setInterval(() => sync(), 3000);
