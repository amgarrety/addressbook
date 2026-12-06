// Scan a label or paste an address, then fill the address fields in the same form for review.
(() => {
  const FIELDS = ["line1", "line2", "city", "state", "postal_code"];

  // What a scan or paste filled in is remembered on the field, so the next reading can replace it.
  // A field someone has typed in no longer matches, and is left alone.
  function autoSet(el, value) {
    el.value = value;
    el.dataset.auto = value;
    el.classList.toggle("is-filled", !!value);
  }
  const untouched = (el) => !el.value.trim() || el.value === el.dataset.auto;

  // People named on the label go into the People rows of the new-household form. A new reading replaces
  // the rows an earlier one filled, unless someone has typed in any of them.
  function fillPeople(form, people) {
    const list = form.querySelector("[data-people]");
    if (!list) return;
    const rows = [...list.querySelectorAll("[data-person]")];
    if (!rows.every((r) => [...r.querySelectorAll("input")].every(untouched))) return;
    rows.slice(1).forEach((r) => r.remove());
    rows[0].querySelectorAll("input").forEach((i) => autoSet(i, ""));
    people.forEach((p, i) => {
      const row = i === 0 ? rows[0] : addPerson(list);
      const [first, last] = row.querySelectorAll("input");
      autoSet(first, [p.first, p.middle].filter(Boolean).join(" "));
      autoSet(last, p.last || "");
    });
  }

  function addPerson(list) {
    const row = list.querySelector("[data-person]").cloneNode(true);
    row.querySelectorAll("input").forEach((i) => { i.value = ""; delete i.dataset.auto; i.classList.remove("is-filled"); });
    list.append(row);
    return row;
  }

  document.querySelectorAll("[data-people]").forEach((list) => {
    const add = list.parentElement.querySelector("[data-person-add]");
    if (add) add.addEventListener("click", () => addPerson(list).querySelector("input").focus());
    list.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-person-remove]");
      if (!btn) return;
      const rows = list.querySelectorAll("[data-person]");
      if (rows.length > 1) btn.closest("[data-person]").remove();
      else btn.closest("[data-person]").querySelectorAll("input").forEach((i) => { i.value = ""; i.classList.remove("is-filled"); });
    });
  });

  function fill(form, data, status) {
    const filled = [];
    const set = (name, value) => {
      const el = form.querySelector(`[name="${name}"]`);
      if (!el || !value) return;
      autoSet(el, value);
      filled.push(el);
    };
    FIELDS.forEach((f) => set(f, data[f]));
    if (data.country) set("country", data.country);
    // Name fields exist only on the new-household form. A later reading replaces an earlier one,
    // but never what someone typed there themselves.
    const free = (n) => { const el = form.querySelector(`[name="${n}"]`); return el && untouched(el); };
    if (free("mailing_name")) set("mailing_name", data.name || "");
    if (free("name")) set("name", data.household || "");
    if ("people" in data || data.found) fillPeople(form, data.people || []);

    if (data.usps && data.usps.status === "Y") {
      status.textContent = "Filled in and verified. Check the name before saving.";
    } else if (data.found) {
      status.textContent = "Filled in. Check the highlighted fields before saving.";
    } else if (filled.length) {
      status.textContent = "Some of the address was found. Fill in the rest, or fix the text and try again.";
    } else {
      status.textContent = "No address found. Edit the text and tap “Fill in the fields,” or type it below.";
    }
    status.classList.toggle("text-warn", !data.found);
    showChecks(form, data);
    // The lookup limit was reached: ask the server to queue this address on save, even with automatic checks off
    let pending = form.querySelector('input[name="usps_pending"]');
    if (!pending) {
      pending = Object.assign(document.createElement("input"), { type: "hidden", name: "usps_pending" });
      form.append(pending);
    }
    pending.value = data.usps && data.usps.status === "busy" ? "1" : "";
    if (filled[0]) filled[0].scrollIntoView({ behavior: "smooth", block: "center" });
    setTimeout(() => filled.forEach((el) => el.classList.remove("is-filled")), 4000);
  }

  // Street correction and verification results from the server, plus tappable street suggestions.
  function showChecks(form, data) {
    const box = form.querySelector("[data-capture]");
    const list = box.querySelector("[data-capture-notes]");
    const sugg = box.querySelector("[data-capture-sugg]");
    const icons = { ok: "check", warn: "alert", fixed: "edit" };
    list.replaceChildren(...(data.notes || []).filter((n) => n.text).map((n) => {
      const li = document.createElement("li");
      li.className = n.kind;
      li.innerHTML = `<svg class="i i-sm" aria-hidden="true"><use href="#i-${icons[n.kind] || "check"}"/></svg>`;
      li.append(document.createTextNode(n.text));
      return li;
    }));
    list.hidden = !list.children.length;
    const street = data.street_check || {};
    const options = ["unsure", "unknown"].includes(street.status) ? street.suggestions || [] : [];
    sugg.replaceChildren(...options.map((o) => {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "chip";
      b.textContent = o.line1;
      b.addEventListener("click", () => {
        const el = form.querySelector('[name="line1"]');
        el.value = o.line1;
        el.classList.add("is-filled");
        sugg.hidden = true;
      });
      return b;
    }));
    sugg.hidden = !options.length;
  }

  // A photo of an envelope can hold two addresses (sender and recipient): offer the one not used.
  function showAlternatives(box, form, status, alts) {
    let el = box.querySelector("[data-capture-alts]");
    if (!el) {
      el = Object.assign(document.createElement("div"), { className: "capture-suggestions" });
      el.setAttribute("data-capture-alts", "");
      box.append(el);
    }
    el.replaceChildren();
    if (!alts.length) { el.hidden = true; return; }
    const label = Object.assign(document.createElement("span"), { className: "hint", textContent: "Wrong address? Also on the photo:" });
    el.append(label, ...alts.map((a) => {
      const b = Object.assign(document.createElement("button"), { type: "button", className: "chip" });
      b.textContent = a.label;
      b.addEventListener("click", async () => {
        const box2 = box.querySelector("[data-capture-text]");
        const current = box2.value;
        box2.value = a.text;
        status.textContent = "Reading…";
        try {
          const data = await post("/api/parse-address", new URLSearchParams({ text: a.text }));
          fill(form, data, status);
          // the one it replaced becomes the choice, so you can switch back
          showAlternatives(box, form, status, [{ label: b.dataset.prev || "the previous address", text: current }]);
        } catch (e) { status.textContent = e.message; status.classList.add("text-warn"); }
      });
      b.dataset.prev = [form.querySelector('[name="mailing_name"]')?.value, form.querySelector('[name="line1"]')?.value].filter(Boolean).join(", ");
      return b;
    }));
    el.hidden = false;
  }

  async function post(url, body) {
    const r = await fetch(url, { method: "POST", body });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || "Something went wrong on the server. Try again.");
    return data;
  }

  const boxes = document.querySelectorAll("[data-capture]");
  boxes.forEach((box) => {
    const form = box.closest("form");
    const pane = box.querySelector("[data-capture-pane]");
    const toggle = box.querySelector("[data-capture-toggle]");
    const text = box.querySelector("[data-capture-text]");
    const status = box.querySelector("[data-capture-status]");
    const photo = box.querySelector("[data-capture-photo]");

    const open = () => { pane.hidden = false; toggle.setAttribute("aria-expanded", "true"); };
    toggle.addEventListener("click", () => {
      pane.hidden = !pane.hidden;
      toggle.setAttribute("aria-expanded", String(!pane.hidden));
      if (!pane.hidden) text.focus();
    });

    box.querySelector("[data-capture-parse]").addEventListener("click", async () => {
      if (!text.value.trim()) { text.focus(); return; }
      status.textContent = "Reading…";
      try { fill(form, await post("/api/parse-address", new URLSearchParams({ text: text.value })), status); }
      catch (e) { status.textContent = e.message; status.classList.add("text-warn"); }
    });

    photo.addEventListener("change", async () => {
      const file = photo.files[0];
      if (!file) return;
      status.classList.remove("text-warn");
      status.textContent = "Reading the photo. This takes a few seconds…";
      box.setAttribute("aria-busy", "true");
      const body = new FormData();
      body.append("photo", file);
      try {
        const data = await post("/api/scan-address", body);
        if (data.text) { text.value = data.text; open(); }  // show what was read so it can be corrected
        fill(form, data, status);
        showAlternatives(box, form, status, data.alternatives || []);
      } catch (e) {
        status.textContent = e.message;
        status.classList.add("text-warn");
      } finally {
        box.removeAttribute("aria-busy");
        photo.value = "";
      }
    });
  });

  // Text handed over in the URL fragment (#scan=...) by the iPhone Shortcut, which runs Apple's
  // Live Text recognizer on the phone. Fragments aren't sent to the server, so the text stays out of logs.
  if (location.hash.startsWith("#scan=") && boxes.length) {
    let text = "";
    try { text = decodeURIComponent(location.hash.slice(6).replace(/\+/g, " ")); } catch { text = ""; }
    history.replaceState(null, "", location.pathname + location.search);
    const box = boxes[0];
    const details = box.closest("details");
    if (details) details.open = true;
    if (text.trim()) {
      box.querySelector("[data-capture-text]").value = text;
      box.querySelector("[data-capture-pane]").hidden = false;
      box.querySelector("[data-capture-toggle]").setAttribute("aria-expanded", "true");
      box.querySelector("[data-capture-parse]").click();
    }
  }
})();
