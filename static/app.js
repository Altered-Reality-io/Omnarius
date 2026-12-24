// Theme toggle + keyboard shortcuts. Everything else is htmx.
(function () {
  const root = document.documentElement;

  function storedTheme() {
    try { return localStorage.getItem("theme"); } catch { return null; }
  }
  const saved = storedTheme();
  if (saved) root.dataset.theme = saved;

  document.addEventListener("click", (e) => {
    const toggle = e.target.closest("[data-theme-toggle]");
    if (!toggle) return;
    const dark = root.dataset.theme
      ? root.dataset.theme === "dark"
      : matchMedia("(prefers-color-scheme: dark)").matches;
    root.dataset.theme = dark ? "light" : "dark";
    try { localStorage.setItem("theme", root.dataset.theme); } catch {}
  });

  // Phone layout: the menu and the Assets filters fold away; a button opens them
  // (data-toggle-class="menu-open" puts that class on <body>). No effect on desktop.
  document.addEventListener("click", (e) => {
    const button = e.target.closest("[data-toggle-class]");
    if (!button) return;
    const on = document.body.classList.toggle(button.dataset.toggleClass);
    button.setAttribute("aria-expanded", on ? "true" : "false");
  });

  // Error and warning toasts stay until clicked away.
  document.addEventListener("click", (e) => {
    const toast = e.target.closest(".toast.error, .toast.warning");
    if (toast) toast.remove();
  });

  // Clickable rows (queue, device list) that still allow ctrl/middle-click.
  document.addEventListener("click", (e) => {
    const row = e.target.closest("[data-href]");
    if (!row || e.target.closest("a, button, input, select, label, .pick")) return;
    if (e.ctrlKey || e.metaKey) window.open(row.dataset.href, "_blank");
    else window.location = row.dataset.href;
  });

  // Assets list: tick rows, then the bar acts on them (or on every asset the filters match).
  // The row boxes live in the swapped results but belong to the bar's form (form="bulk").
  const bulk = () => document.getElementById("bulk");
  const picks = () => [...document.querySelectorAll('input[name="pick"][form="bulk"]')];
  function bulkUpdate() {
    const form = bulk();
    if (!form) return;
    const boxes = picks(), on = boxes.filter((b) => b.checked).length;
    const table = document.querySelector("table.picking");
    const total = table ? +table.dataset.total : 0;
    const all = form.elements.all_matching.value === "1";
    const pageBox = document.querySelector("[data-pick-page]");
    if (pageBox) {
      pageBox.checked = boxes.length > 0 && on === boxes.length;
      pageBox.indeterminate = on > 0 && on < boxes.length;
    }
    form.hidden = on === 0;
    form.querySelector("[data-bulk-count]").textContent = all ? `All ${total}` : on;
    const more = form.querySelector("[data-bulk-all]");
    more.hidden = !(on === boxes.length && total > boxes.length);
    more.textContent = all ? "Only this page" : `Select all ${total} matching`;
  }
  function bulkCount() {
    const form = bulk(), table = document.querySelector("table.picking");
    return form.elements.all_matching.value === "1" && table ? +table.dataset.total : picks().filter((b) => b.checked).length;
  }
  document.addEventListener("change", (e) => {
    if (e.target.matches("[data-pick-page]")) picks().forEach((b) => { b.checked = e.target.checked; });
    if (e.target.matches("[data-pick-page], input[name=pick]")) {
      if (!e.target.checked && bulk()) bulk().elements.all_matching.value = "";
      bulkUpdate();
    }
  });
  document.addEventListener("click", (e) => {
    const form = bulk();
    if (!form) return;
    if (e.target.closest("[data-bulk-all]")) {
      form.elements.all_matching.value = form.elements.all_matching.value === "1" ? "" : "1";
      bulkUpdate();
    } else if (e.target.closest("[data-bulk-clear]")) {
      form.elements.all_matching.value = "";
      picks().forEach((b) => { b.checked = false; });
      bulkUpdate();
    } else if (e.target.closest(".pick") && !e.target.matches("input")) {
      const box = e.target.closest(".pick").querySelector("input");  // the whole cell ticks the box
      box.click();
    }
  });
  document.addEventListener("keydown", (e) => {
    // Enter in "Give to" or the retire note means that pair's button, not the form's first one.
    if (e.key !== "Enter" || !e.target.closest("#bulk .bulk-pair")) return;
    e.preventDefault();
    e.target.closest(".bulk-pair").querySelector("button").click();
  });
  document.addEventListener("submit", (e) => {
    if (e.target.id !== "bulk") return;
    const form = e.target, filters = location.search.replace(/^\?/, "");
    form.elements.back.value = filters;
    form.elements.filters.value = filters;
    const ask = e.submitter && e.submitter.dataset.confirm;
    const n = bulkCount();
    if (ask && !confirm(ask.replace("{n}", `${n} asset${n === 1 ? "" : "s"}`))) e.preventDefault();
  });
  // Export takes the filters as they are now (the search box changes them without a reload).
  document.addEventListener("click", (e) => {
    const link = e.target.closest("a[data-keep-filters]");
    if (link) link.href = link.href.split("?")[0] + location.search;
  });
  document.addEventListener("htmx:afterSwap", (e) => {
    if (e.target.id === "device-results" && bulk()) { bulk().elements.all_matching.value = ""; bulkUpdate(); }
  });
  document.addEventListener("DOMContentLoaded", bulkUpdate);

  // Fold-out sections (device page): each remembers open or closed in this browser.
  document.addEventListener("DOMContentLoaded", () => {
    document.querySelectorAll("details.fold[data-fold]").forEach((d) => {
      const key = "fold:" + d.dataset.fold;
      let saved = null;
      try { saved = localStorage.getItem(key); } catch {}
      if (saved !== null) d.open = saved === "1";
      d.addEventListener("toggle", () => { try { localStorage.setItem(key, d.open ? "1" : "0"); } catch {} });
    });
  });
  window.addEventListener("pageshow", bulkUpdate);  // back button restores ticked boxes

  // Composer: the note box grows with its text (CSS caps it at 55vh, then it scrolls).
  // Also on paste, and back to its starting size once the form is sent and cleared.
  const grow = (box) => {
    box.style.height = "auto";
    box.style.height = box.scrollHeight + 2 + "px";
  };
  document.addEventListener("input", (e) => {
    if (e.target.matches(".composer textarea")) grow(e.target);
  });
  document.addEventListener("htmx:afterSwap", () => {
    document.querySelectorAll(".composer textarea").forEach(grow);
  });

  // Ticket title: pencil (or E) swaps it for a rename form; Escape or Cancel puts it back.
  const renaming = (on) => {
    const title = document.querySelector(".t-title");
    if (!title) return;
    title.classList.toggle("editing", on);
    if (on) {
      const input = title.querySelector(".rename input[type=text]");
      input.focus();
      input.select();
    }
  };
  document.addEventListener("click", (e) => {
    if (e.target.closest(".rename-btn")) renaming(true);
    else if (e.target.closest(".rename-cancel")) renaming(false);
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && e.target.matches(".rename input")) renaming(false);
  });

  // Attachments: the ticket composer (internal notes only) and the new-ticket form. The hidden file input is the real list;
  // the paperclip, drag-and-drop and pasted screenshots all add to it.
  const MAX_FILE = 25 * 1024 * 1024;
  const sizeText = (n) => n < 1024 * 1024 ? Math.max(1, Math.round(n / 1024)) + " KB" : (n / 1048576).toFixed(1) + " MB";
  const showFiles = (composer) => {
    const input = composer.querySelector(".attach-input");
    const list = composer.querySelector(".attach-list");
    list.replaceChildren(...[...input.files].map((f, i) => {
      const chip = document.createElement("span");
      chip.className = "attach-chip" + (f.size > MAX_FILE ? " too-big" : "");
      const name = document.createElement("span");
      name.textContent = f.name;
      const size = document.createElement("span");
      size.className = "faint";
      size.textContent = f.size > MAX_FILE ? "over 25 MB" : sizeText(f.size);
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "\u00d7";
      remove.title = "Remove";
      remove.setAttribute("aria-label", "Remove " + f.name);
      remove.dataset.index = i;
      chip.append(name, size, remove);
      return chip;
    }));
  };
  const addFiles = (composer, files) => {
    if (composer.matches(".composer:not(.internal)") || !files.length) return;
    const input = composer.querySelector(".attach-input");
    const all = new DataTransfer();
    [...input.files, ...files].forEach((f) => all.items.add(f));
    input.files = all.files;
    showFiles(composer);
  };
  document.addEventListener("click", (e) => {
    const composer = e.target.closest(".attach-zone");
    if (!composer) return;
    if (e.target.closest(".attach-btn")) {
      // A separate picker, so choosing files adds to what was pasted or dropped (picking straight
      // into the real input would replace them, and cancelling would clear them).
      const picker = document.createElement("input");
      picker.type = "file";
      picker.multiple = true;
      picker.addEventListener("change", () => addFiles(composer, [...picker.files]));
      picker.click();
    }
    const remove = e.target.closest(".attach-chip button");
    if (remove) {
      const input = composer.querySelector(".attach-input");
      const kept = new DataTransfer();
      [...input.files].forEach((f, i) => { if (i !== Number(remove.dataset.index)) kept.items.add(f); });
      input.files = kept.files;
      showFiles(composer);
    }
  });
  document.addEventListener("change", (e) => {
    if (e.target.matches(".attach-input")) showFiles(e.target.closest(".attach-zone"));
  });
  document.addEventListener("paste", (e) => {
    const composer = e.target.closest && e.target.closest(".attach-zone");
    const files = [...(e.clipboardData?.files || [])];
    if (composer && files.length) {
      e.preventDefault();
      // Screenshots paste as "image.png"; give them a name worth keeping.
      const stamp = new Date().toISOString().slice(0, 19).replace(/[T:]/g, "-");
      addFiles(composer, files.map((f) => f.name === "image.png"
        ? new File([f], `screenshot-${stamp}.png`, { type: f.type }) : f));
    }
  });
  let dragDepth = 0;
  const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes("Files");
  document.addEventListener("dragenter", (e) => {
    const composer = e.target.closest && e.target.closest(".attach-zone");
    if (composer && hasFiles(e)) { dragDepth++; composer.classList.add("dragging"); }
  });
  document.addEventListener("dragleave", (e) => {
    const composer = e.target.closest && e.target.closest(".attach-zone");
    if (composer && hasFiles(e) && --dragDepth <= 0) { dragDepth = 0; composer.classList.remove("dragging"); }
  });
  document.addEventListener("dragover", (e) => {
    if (e.target.closest && e.target.closest(".attach-zone") && hasFiles(e)) e.preventDefault();
  });
  document.addEventListener("drop", (e) => {
    const composer = e.target.closest && e.target.closest(".attach-zone");
    if (!composer || !hasFiles(e)) return;
    e.preventDefault();
    dragDepth = 0;
    composer.classList.remove("dragging");
    addFiles(composer, [...e.dataTransfer.files]);
  });

  // Triage "Add to ticket": the number typed last fills every row's box, so six vendor
  // emails for one project ticket are six clicks. Enter in a box adds that row.
  const rememberKey = "omnarius.triageTicket";
  let remembered = "";
  try { remembered = sessionStorage.getItem(rememberKey) || ""; } catch (err) { /* private mode */ }
  document.querySelectorAll(".remember-ticket").forEach((box) => { if (!box.value) box.value = remembered; });
  document.addEventListener("input", (e) => {
    if (!e.target.matches(".remember-ticket")) return;
    try { sessionStorage.setItem(rememberKey, e.target.value.trim()); } catch (err) { /* private mode */ }
    document.querySelectorAll(".remember-ticket").forEach((box) => { if (box !== e.target) box.value = e.target.value; });
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && e.target.matches(".remember-ticket")) {
      e.preventDefault();
      e.target.nextElementSibling.click();
    }
  });

  // Composer: public reply vs internal note.
  document.addEventListener("change", (e) => {
    if (e.target.name === "internal_mode") {
      const composer = e.target.closest(".composer");
      const internal = e.target.value === "internal";
      composer.classList.toggle("internal", internal);
      composer.querySelector("textarea").placeholder = internal
        ? "Internal note. Only techs see this."
        : "Email to the requester...";
    }
  });

  // Click a column header to sort a table that shows all of its rows (agents, mail, reports,
  // device details). The paged lists (tickets, devices) sort on the server: their headers are
  // links (a.sorter) and are left alone here. A cell's data-sort, when present, is what it sorts
  // by (dates as ISO); rows marked data-child stay under the row above them, data-pin rows and
  // "nothing here" rows stay at the bottom, and blanks always sort last.
  const SIZE = { b: 1, bytes: 1, kb: 1024, mb: 1024 ** 2, gb: 1024 ** 3, tb: 1024 ** 4 };
  function sortValue(td) {
    if (!td) return null;
    const raw = (td.dataset.sort ?? td.textContent).trim();
    if (raw === "" || raw === "—" || raw === "-" || raw === "?" || raw === "never") return null;
    const m = raw.replace(/,/g, "").match(/^(-?\d+(?:\.\d+)?)\s*(%|°C|h|bytes|B|KB|MB|GB|TB)?$/i);
    if (m) return Number(m[1]) * (SIZE[(m[2] || "").toLowerCase()] || 1);
    return raw;
  }
  function compare(a, b) {
    if (a === null || b === null) return a === b ? 0 : a === null ? 1 : -1;
    if (typeof a === "number" && typeof b === "number") return a - b;
    if (typeof a === "number") return -1;
    if (typeof b === "number") return 1;
    return a.localeCompare(b, undefined, { numeric: true, sensitivity: "base" });
  }
  function sortableHeader(th) {
    return th && th.closest("table.grid thead") && !th.closest("table[data-nosort]")
      && !th.querySelector("a.sorter") && th.textContent.trim() !== "";
  }
  document.addEventListener("click", (e) => {
    const th = e.target.closest("th");
    if (!sortableHeader(th) || e.target.closest("a, button, input, select")) return;
    const table = th.closest("table");
    const tbody = table.tBodies[0];
    if (!tbody) return;
    const col = [...th.parentElement.children].indexOf(th);
    const groups = [], pinned = [];
    for (const tr of tbody.rows) {
      if (tr.hasAttribute("data-pin") || (tr.cells.length === 1 && tr.cells[0].colSpan > 1)) pinned.push(tr);
      else if (tr.hasAttribute("data-child") && groups.length) groups[groups.length - 1].push(tr);
      else groups.push([tr]);
    }
    if (groups.length < 2) return;
    const keyed = groups.map((g) => ({ g, v: sortValue(g[0].cells[col]) }));
    let dir = th.getAttribute("aria-sort") === "ascending" ? "descending"
      : th.getAttribute("aria-sort") === "descending" ? "ascending" : null;
    if (!dir) {
      // Dates: newest first. Everything else: A to Z, smallest first.
      const first = keyed.find((k) => k.v !== null);
      dir = first && typeof first.v === "string" && /^\d{4}-\d\d-\d\d/.test(first.v) ? "descending" : "ascending";
    }
    keyed.sort((x, y) => {
      if (x.v === null || y.v === null) return compare(x.v, y.v);  // blanks last either way
      return dir === "ascending" ? compare(x.v, y.v) : compare(y.v, x.v);
    });
    for (const h of th.parentElement.children) h.removeAttribute("aria-sort");
    th.setAttribute("aria-sort", dir);
    const frag = document.createDocumentFragment();
    keyed.forEach((k) => k.g.forEach((tr) => frag.appendChild(tr)));
    pinned.forEach((tr) => frag.appendChild(tr));
    tbody.appendChild(frag);
  });

  function rows() { return [...document.querySelectorAll("[data-href]")]; }
  let sel = -1;
  function select(i) {
    const r = rows();
    if (!r.length) return;
    sel = Math.max(0, Math.min(r.length - 1, i));
    r.forEach((el, n) => el.classList.toggle("sel", n === sel));
    r[sel].scrollIntoView({ block: "nearest" });
  }
  document.addEventListener("htmx:afterSwap", () => { sel = -1; });

  document.addEventListener("keydown", (e) => {
    const typing = e.target.closest("input, textarea, select, [contenteditable]");
    if (typing) {
      if (e.key === "Escape") e.target.blur();
      if (e.key === "Enter" && (e.ctrlKey || e.metaKey) && e.target.form) {
        e.preventDefault();
        e.target.form.requestSubmit();
      }
      return;
    }
    if (e.ctrlKey || e.metaKey || e.altKey) return;
    const go = (sel_) => { const el = document.querySelector(sel_); if (el) { e.preventDefault(); el.focus(); } };
    switch (e.key) {
      case "/": go("[data-search]"); break;
      case "r": go(".composer textarea"); break;
      case "e": if (document.querySelector(".t-title")) { e.preventDefault(); renaming(true); } break;
      case "c": e.preventDefault(); window.location = "/tickets/new/"; break;
      case "j": select(sel + 1); break;
      case "k": select(sel - 1); break;
      case "Enter": if (sel >= 0) window.location = rows()[sel].dataset.href; break;
    }
  });
})();

// A form with data-confirm asks first (deleting a note and the like).
document.addEventListener("submit", (e) => {
  const form = e.target;
  if (form.matches("form[data-confirm]") && !window.confirm(form.dataset.confirm)) e.preventDefault();
});
// No inline script anywhere (the CSP forbids it); these data- attributes do what onclick= did.
// A button with data-confirm asks before it submits (the bulk form asks for itself, above).
// Asked on click, so an htmx form never starts the request; and on submit too, for Enter in
// a field when that button is the form's first (the browser submits with it, no click).
document.addEventListener("click", (e) => {
  const button = e.target.closest("button[data-confirm]");
  if (!button || button.closest("#bulk")) return;
  if (window.confirm(button.dataset.confirm)) button.dataset.confirmed = "1";
  else e.preventDefault();
});
document.addEventListener("submit", (e) => {
  const button = e.submitter;
  if (!button || !button.dataset || !button.dataset.confirm || e.target.id === "bulk") return;
  if (button.dataset.confirmed) delete button.dataset.confirmed;
  else if (!window.confirm(button.dataset.confirm)) e.preventDefault();
});
// Print buttons outside the print pages (the vault's recovery code).
document.addEventListener("click", (e) => {
  if (e.target.closest("[data-print]")) window.print();
});
// A field with data-submit-on-change submits its form (through htmx if the form uses it).
document.addEventListener("change", (e) => {
  if (e.target.matches("[data-submit-on-change]")) e.target.form.requestSubmit();
});
// Search boxes that only filter through htmx: Enter must not reload the page.
document.addEventListener("submit", (e) => {
  if (e.target.matches("form[data-no-submit]")) e.preventDefault();
});
// Copy buttons: data-copy="#element" (or the element just before the button), or
// data-copy-text="exact text" (the two-factor key: shown in groups, copied without spaces).
document.addEventListener("click", (e) => {
  const button = e.target.closest("[data-copy], [data-copy-text]");
  if (!button) return;
  let text = button.dataset.copyText;
  if (text === undefined) {
    const source = button.dataset.copy ? document.querySelector(button.dataset.copy) : button.previousElementSibling;
    text = source ? source.textContent : null;
  }
  if (text !== null) navigator.clipboard.writeText(text).then(() => { button.textContent = "Copied"; });
});
// A box with data-filter-rows="#table tr" hides the rows that don't contain what's typed.
document.addEventListener("input", (e) => {
  const rows = e.target.dataset && e.target.dataset.filterRows;
  if (!rows) return;
  const q = e.target.value.toLowerCase();
  document.querySelectorAll(rows).forEach((r) => { r.hidden = !r.textContent.toLowerCase().includes(q); });
});
// A revealed secret (BitLocker key) hides itself after data-hide-after seconds.
function startHideTimers(root) {
  (root || document).querySelectorAll("[data-hide-after]:not([data-hiding])").forEach((box) => {
    box.dataset.hiding = "1";
    let left = parseInt(box.dataset.hideAfter, 10) || 60;
    const timer = setInterval(() => {
      left -= 1;
      const label = box.querySelector(".rk-timer");
      if (label) label.textContent = `hides in ${left}s`;
      if (left <= 0) {
        clearInterval(timer);
        box.innerHTML = '<span class="faint small">Hidden. Reload the page to reveal again.</span>';
      }
    }, 1000);
  });
}
document.addEventListener("DOMContentLoaded", () => {
  startHideTimers();
  // The reveal arrives through htmx: start its timer whenever such a box appears.
  new MutationObserver(() => startHideTimers()).observe(document.body, { childList: true, subtree: true });
});
// Attachment viewer: images and PDFs open in a popup over the page (never replacing it),
// with Download and Close, and Previous / Next (or the arrow keys) through every image and
// PDF on the page. Anything else downloads. Middle-click still opens a tab.
(function () {
  let dialog, links = [], at = 0;
  function build() {
    dialog = document.createElement("dialog");
    dialog.className = "viewer";
    dialog.innerHTML = '<div class="viewer-bar">' +
      '<button type="button" class="btn ghost viewer-prev" aria-label="Previous">‹</button>' +
      '<span class="viewer-count faint"></span>' +
      '<button type="button" class="btn ghost viewer-next" aria-label="Next">›</button>' +
      '<span class="viewer-name"></span>' +
      '<a class="btn viewer-download" download>Download</a>' +
      '<button type="button" class="btn ghost viewer-close" aria-label="Close">Close</button></div>' +
      '<div class="viewer-body"></div>';
    document.body.append(dialog);
    dialog.querySelector(".viewer-close").addEventListener("click", () => dialog.close());
    dialog.querySelector(".viewer-prev").addEventListener("click", () => step(-1));
    dialog.querySelector(".viewer-next").addEventListener("click", () => step(1));
    dialog.addEventListener("click", (e) => { if (e.target === dialog) dialog.close(); });  // the backdrop
    dialog.addEventListener("close", () => { dialog.querySelector(".viewer-body").replaceChildren(); });
    dialog.addEventListener("keydown", (e) => {
      if (e.key === "ArrowLeft") { e.preventDefault(); step(-1); }
      else if (e.key === "ArrowRight") { e.preventDefault(); step(1); }
    });
  }
  function step(by) {
    if (links.length < 2) return;
    show((at + by + links.length) % links.length);  // wraps round
  }
  function show(index) {
    at = index;
    const link = links[at];
    const url = new URL(link.href, location.href);
    dialog.querySelector(".viewer-name").textContent = link.dataset.name || "";
    const download = new URL(url); download.searchParams.set("download", "1");
    dialog.querySelector(".viewer-download").href = download.href;
    const many = links.length > 1;
    for (const el of dialog.querySelectorAll(".viewer-prev, .viewer-next, .viewer-count")) el.hidden = !many;
    dialog.querySelector(".viewer-count").textContent = `${at + 1} / ${links.length}`;
    let view;
    if (link.dataset.preview === "image") {
      view = document.createElement("img");
      view.alt = link.dataset.name || "";
    } else {
      view = document.createElement("iframe");
      view.title = link.dataset.name || "PDF";
      url.searchParams.set("preview", "1");
    }
    view.src = url.href;
    dialog.querySelector(".viewer-body").replaceChildren(view);
    dialog.classList.toggle("viewer-pdf", link.dataset.preview === "pdf");
  }
  document.addEventListener("click", (e) => {
    const link = e.target.closest("a[data-preview]");
    if (!link || e.ctrlKey || e.metaKey || e.shiftKey) return;
    e.preventDefault();
    if (!dialog) build();
    links = [...document.querySelectorAll("a[data-preview]")];
    show(Math.max(0, links.indexOf(link)));
    hideThumb();
    dialog.showModal();
    dialog.focus();
    grow(link);
  });

  // The popup grows out of the attachment that was clicked.
  function grow(link) {
    if (window.matchMedia("(prefers-reduced-motion: reduce)").matches || !dialog.animate) return;
    const from = link.getBoundingClientRect(), to = dialog.getBoundingClientRect();
    const dx = from.left + from.width / 2 - (to.left + to.width / 2);
    const dy = from.top + from.height / 2 - (to.top + to.height / 2);
    dialog.animate([
      { transform: `translate(${dx}px, ${dy}px) scale(0.08)`, opacity: 0 },
      { transform: "none", opacity: 1 },
    ], { duration: 220, easing: "cubic-bezier(.2,.8,.2,1)" });
  }

  // Hovering an image attachment shows a thumbnail next to it.
  let thumb, thumbTimer, thumbFor;
  function hideThumb() {
    clearTimeout(thumbTimer); thumbFor = null;
    if (thumb) thumb.hidden = true;
  }
  function showThumb(link) {
    if (!thumb) {
      thumb = document.createElement("div");
      thumb.className = "attach-thumb";
      thumb.append(document.createElement("img"));
      document.body.append(thumb);
    }
    const img = thumb.firstChild;
    if (img.dataset.src !== link.href) { img.dataset.src = link.href; img.src = link.href; img.alt = link.dataset.name || ""; }
    const r = link.getBoundingClientRect();
    thumb.hidden = false;
    const below = r.bottom + 8 + 200 < window.innerHeight;  // flip above when near the bottom
    thumb.style.left = Math.max(8, Math.min(r.left, window.innerWidth - 268)) + "px";
    thumb.style.top = (below ? r.bottom + 8 : r.top - 8 - thumb.offsetHeight) + "px";
    if (!below) img.onload = () => { if (thumbFor === link) thumb.style.top = (r.top - 8 - thumb.offsetHeight) + "px"; };
  }
  document.addEventListener("mouseover", (e) => {
    const link = e.target.closest && e.target.closest('a[data-preview="image"]');
    if (link === thumbFor) return;
    hideThumb();
    if (!link) return;
    thumbFor = link;
    thumbTimer = setTimeout(() => { if (thumbFor === link) showThumb(link); }, 250);
  });
  window.addEventListener("scroll", hideThumb, true);
})();
