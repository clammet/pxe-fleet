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
                 image: "Boot image", last_seen: "Last seen"};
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
  const errors = [...(data.config_errors || [])];
  if (data.startup_error) errors.push(data.startup_error);
  const paused = data.controller_status === "paused";
  $("#configuration").hidden = !errors.length && !paused;
  $("#configuration-errors").replaceChildren(...errors.map(message => {
    const item = document.createElement("li");
    item.textContent = message;
    return item;
  }));
  $("#configuration-errors").hidden = !errors.length;
  const action = $("#configuration-action");
  if (paused) {
    let instruction = "Restart Fleet to start boot services.";
    if (errors.length)
      instruction = "Correct the Fleet configuration or host network, then restart Fleet.";
    else if (!data.clients.length)
      instruction = data.can_add ? "Add your first client, then restart Fleet."
                                 : "Add a client to the Fleet configuration, then restart Fleet.";
    action.textContent = "Fleet boot services are paused. " + instruction;
  } else {
    action.textContent = data.controller_status === "running"
      ? "Fleet is using its last loaded settings. Restart Fleet after making corrections."
      : "Correct the Fleet configuration file to restore the client view.";
  }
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
    const notes = [];
    if (!data.monitoring && !data.controller_status && !data.config_errors?.length)
      notes.push("Configuration only. Connect a controller state file with --state for live health.");
    if (!data.can_add && !data.config_errors?.length && data.controller_status !== "starting")
      notes.push("Read-only configuration. Mount the Fleet configuration directory writable to add or edit clients.");
    if (change) {
      dialog.close();
      if (change.action === "add") clearFilters();
      if (data.demo) toast("Demo updated. Changes last until the dashboard stops.");
      else toast("Configuration saved. Restart Fleet to apply changes.");
    }
    const changed = data.clients.filter(c => c.needs_reload);
    if (changed.length) notes.push("Configuration differs from controller state for " +
      changed.map(c => c.hostname).join(", ") + ". Restart Fleet in a maintenance window to apply changes.");
    $("#notice").textContent = notes.join(" ");
    $("#notice").hidden = !notes.length;
    render();
    if (dialog.open && selected) details(selected);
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
  $("#title").textContent = activity ? "Activity" : "Client overview";
  document.title = (activity ? "Activity" : "Clients") + " · PXE Fleet";
  $("#add").hidden = activity || data?.can_add === false;
  $("#add").disabled = !data;
  if (!data) return;
  if (data.config_errors?.length) {
    $("#activity").hidden = true;
    $("#clients").hidden = true;
    return;
  }
  $("#activity").hidden = !activity;
  $("#clients").hidden = activity;
  if (activity) {
    $("#activity").innerHTML = `<div class="intro">Changes observed while this dashboard is open · Latest 200 events</div>` +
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
    const value = c => sorting === "image" ? imageName(c) + c.os_storage : c[sorting];
    visible.sort((a, b) => direction * (sorting === "last_seen" ? value(a) - value(b)
      : value(a).localeCompare(value(b), "en", {numeric: true})));
  }
  $("#list").setAttribute("aria-pressed", view === "list");
  $("#grid").setAttribute("aria-pressed", view === "grid");
  const rows = visible.map(c => `<tr data-id="${c.serial}">
    <td><button class="client" data-open="${c.serial}">${identity(c)}</button></td>
    <td>${badge(c)}<span class="compact">${since(c.last_seen)}</span></td><td><code>${c.ip}</code></td><td>${model(c)}</td>
    <td>${imageLabel(c)}</td><td>${since(c.last_seen)}</td>
    <td>${icon("chevron")}</td></tr>`).join("");
  const grid = visible.map(c => `<button class="tile" data-id="${c.serial}" data-open="${c.serial}">
    ${identity(c)}<span>${model(c)} · <code>${c.ip}</code></span>
    <span>${imageLabel(c)}</span><span>${badge(c)}${since(c.last_seen)}</span></button>`).join("");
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
dialog.onclose = () => selected = null;
const cancel = '<button class="button" id="cancel">Cancel</button>';

function details(serial) {
  const c = data.clients.find(item => item.serial === serial);
  if (!c) return dialog.close();
  const facts = entries => `<dl>${entries.map(([key,value]) =>
    `<dt>${key}</dt><dd>${value || "—"}</dd>`).join("")}</dl>`;
  show("Client details", `<div class="profile">${identity(c)}${badge(c)}</div>
    <p>${escapeHTML(c.reason)}</p>
    ${c.needs_reload ? "<p>The controller is still using an earlier configuration.</p>" : ""}
    ${facts([["Last seen", since(c.last_seen)], ["IP address", c.ip], ["Model", model(c)],
             ["Boot image", imageLabel(c)], ["SD updates", c.sd_updates ? "Enabled" : "Disabled"]])}
    <h3>Rollout</h3>
    ${facts([["Reported", escapeHTML(c.reported)], ["Active", escapeHTML(c.active)],
             ["Pending", escapeHTML(c.pending)], ["Previous", escapeHTML(c.previous)],
             ["Failed generations", String(c.failed)]])}
    ${c.updating ? "<p>Application update in progress</p>" : ""}
    ${c.trial ? "<p>SD trial boot in progress</p>" : ""}
    ${c.boot_options.length ? `<h3>Boot options</h3><pre>${escapeHTML(c.boot_options.join("\n"))}</pre>` : ""}`,
    data.writable ? `<button class="link danger" id="remove">Remove client</button>
     <button id="edit" class="button primary">${icon("edit")}Edit client</button>` : "");
  selected = serial;
  if (data.writable) {
    $("#edit").onclick = () => edit(c);
    $("#remove").onclick = () => remove(c);
  }
}

function remove(c) {
  const version = data.version;
  show("Remove client?", `<p>Remove <strong>${escapeHTML(c.hostname)}</strong> from the configuration?
    Fleet retains its state and data. This stops new deployments once the controller reloads.</p>`,
    cancel + '<button class="button red" id="submit">Remove client</button>');
  $("#submit").onclick = () => {
    $("#submit").disabled = true;
    sync({version, action: "remove", serial: c.serial});
  };
}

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
    <small class="full" id="hint"></small>
    </form>`, cancel + `<button id="submit" class="button primary" form="form">${c ? "Save changes" : "Add client"}</button>`);
  const f = $("#form").elements;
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
    $("#hint").textContent = (alpine && !c ? "Uses the thermostat release bundle. Provision the private config.toml separately. " : "")
      + (data.demo ? "Demo changes are temporary." : "Match the DHCP reservation. Restart Fleet to apply saved changes.");
    storage();
  }
  if (!c) f.profile.onchange = profile;
  f.os_storage.onchange = storage;
  profile();
  $("#form").onsubmit = event => {
    event.preventDefault();
    const fields = {hostname: f.hostname.value.trim(), ip: f.ip.value.trim(), model: f.model.value,
      os_storage: f.os_storage.value, sd_updates: f.sd_updates.checked,
      boot_options: f.boot_options.value.split("\n").map(s => s.trim()).filter(Boolean)};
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
  <h3>Monitoring</h3><p>Fleet reports are checked every 10 seconds. Online clients passed their last health check.
  An unconfirmed health check or update error needs attention. After two minutes without a report a client appears offline.
  Waiting clients have never reported.</p>
  <h3>Configuration</h3><p>Choose Add client to register a Pi. Select an existing client to inspect its boot generations or edit it.
  Storage and serial are fixed after creation.
  Update DHCP reservations separately. Restart the Fleet controller during a maintenance window to apply configuration changes.</p>
  ${data?.demo ? "<p>Demo mode uses simulated reports. Your edits disappear when the dashboard process stops.</p>" : ""}`);

render();
sync();
setInterval(tick, 1000);
setInterval(() => sync(), 10000);
