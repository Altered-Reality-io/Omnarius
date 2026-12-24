// Custom report builder: draws the filter rows and column chips from the
// field list the server sends, and writes the result into #spec-input as JSON
// on submit. The server re-checks everything (reports/custom.py).
(function () {
  const meta = JSON.parse(document.getElementById("builder-meta").textContent);
  let spec = JSON.parse(document.getElementById("builder-spec").textContent);
  const ops = meta._ops;
  const $ = (id) => document.getElementById(id);
  const el = (tag, props = {}, kids = []) => {
    const node = Object.assign(document.createElement(tag), props);
    kids.forEach((k) => node.append(k));
    return node;
  };
  const option = (value, label, selected) => el("option", { value, textContent: label, selected });
  const fields = () => meta[spec.source].fields;
  const field = (key) => fields().find((f) => f.key === key);

  function drawSource() {
    const select = $("b-source");
    select.replaceChildren(...Object.keys(meta).filter((k) => k !== "_ops")
      .map((k) => option(k, meta[k].label, k === spec.source)));
    $("b-match").value = spec.match;
  }

  function valueInputs(f, row) {
    const op = ops[f.kind].find((o) => o.key === row.op) || ops[f.kind][0];
    const set = (key) => (e) => { row[key] = e.target.value; };
    if (op.values === 0) return [];
    if (f.choices && op.values === 1) {
      const select = el("select", { onchange: set("value") }, [option("", "pick…", !row.value),
        ...f.choices.map(([v, l]) => option(v, l, String(v) === row.value))]);
      return [select];
    }
    const type = (f.kind === "date" || f.kind === "datetime") && op.values !== "n" ? "date"
      : ["int", "num", "bytes"].includes(f.kind) || op.values === "n" ? "number" : "text";
    const input = (key, placeholder) => el("input", { type, value: row[key] || "", placeholder, oninput: set(key) });
    if (op.values === 2) return [input("value", "from"), el("span", { textContent: "and", className: "faint" }), input("value2", "to")];
    if (op.values === "n") return [input("value", "days"), el("span", { textContent: "days", className: "faint" })];
    return [input("value", "value")];
  }

  function drawFilters() {
    const box = $("b-filters");
    box.replaceChildren(...spec.filters.map((row, i) => {
      const f = field(row.field) || fields().find((x) => x.filterable);
      row.field = f.key;
      if (!ops[f.kind].some((o) => o.key === row.op)) row.op = ops[f.kind][0].key;
      const fieldSelect = el("select", {
        onchange: (e) => { row.field = e.target.value; row.op = ""; row.value = row.value2 = ""; drawFilters(); },
      }, fields().filter((x) => x.filterable).map((x) => option(x.key, x.label, x.key === row.field)));
      const opSelect = el("select", { onchange: (e) => { row.op = e.target.value; drawFilters(); } },
        ops[f.kind].map((o) => option(o.key, o.label, o.key === row.op)));
      const remove = el("button", { type: "button", className: "btn ghost icon", title: "Remove filter", textContent: "×",
        onclick: () => { spec.filters.splice(i, 1); drawFilters(); } });
      return el("div", { className: "b-filter" }, [fieldSelect, opSelect, ...valueInputs(f, row), remove]);
    }));
  }

  let dragged = null;
  function drawColumns() {
    const box = $("b-columns");
    box.replaceChildren(...spec.columns.map((key, i) => {
      const chip = el("span", { className: "b-chip", draggable: true }, [
        el("span", { textContent: (field(key) || { label: key }).label }),
        el("button", { type: "button", textContent: "×", title: "Remove column",
          onclick: () => { spec.columns.splice(i, 1); drawColumns(); } }),
      ]);
      chip.addEventListener("dragstart", () => { dragged = i; chip.classList.add("dragging"); });
      chip.addEventListener("dragend", () => chip.classList.remove("dragging"));
      chip.addEventListener("dragover", (e) => e.preventDefault());
      chip.addEventListener("drop", (e) => {
        e.preventDefault();
        if (dragged === null || dragged === i) return;
        const [moved] = spec.columns.splice(dragged, 1);
        spec.columns.splice(i, 0, moved);
        dragged = null;
        drawColumns();
      });
      return chip;
    }));
    const add = $("b-add-column");
    add.replaceChildren(option("", "+ Add column…", true),
      ...fields().filter((f) => !spec.columns.includes(f.key)).map((f) => option(f.key, f.label)));
    const sort = $("b-sort");
    sort.replaceChildren(option("", "(none)", !spec.sort),
      ...fields().filter((f) => f.filterable).map((f) => option(f.key, f.label, f.key === spec.sort)));
    $("b-desc").value = spec.desc ? "1" : "";
  }

  function drawAll() { drawSource(); drawFilters(); drawColumns(); }

  $("b-source").addEventListener("change", (e) => { spec = structuredClone(meta[e.target.value].default); drawAll(); });
  $("b-match").addEventListener("change", (e) => { spec.match = e.target.value; });
  $("b-add-filter").addEventListener("click", () => {
    const first = fields().find((f) => f.filterable);
    spec.filters.push({ field: first.key, op: ops[first.kind][0].key, value: "", value2: "" });
    drawFilters();
  });
  $("b-add-column").addEventListener("change", (e) => { if (e.target.value) { spec.columns.push(e.target.value); drawColumns(); } });
  $("b-sort").addEventListener("change", (e) => { spec.sort = e.target.value; });
  $("b-desc").addEventListener("change", (e) => { spec.desc = e.target.value === "1"; });
  $("builder").addEventListener("submit", () => { $("spec-input").value = JSON.stringify(spec); });
  drawAll();
})();
