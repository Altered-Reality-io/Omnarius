// Show only the fields that fit the chosen type: a monitor has no IP address. Unclassified shows all.
(() => {
  const cats = JSON.parse(document.getElementById("type-categories").textContent);
  const pick = document.getElementById("id_asset_type");
  const apply = () => {
    const cat = cats[pick.value] || "";
    document.querySelectorAll("[data-show]").forEach(el => { el.hidden = cat && !el.dataset.show.split(" ").includes(cat); });
    // Custom fields: only those for this type (no types ticked = every type).
    let shown = 0;
    document.querySelectorAll("[data-types]").forEach(el => {
      const types = el.dataset.types.split(" ").filter(Boolean);
      el.hidden = types.length > 0 && !types.includes(pick.value);
      if (!el.hidden) shown++;
    });
    const title = document.querySelector("[data-custom-title]");
    if (title) title.hidden = shown === 0;
  };
  pick.addEventListener("change", apply);
  apply();
})();
