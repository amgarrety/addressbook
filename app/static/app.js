// Small page behaviours shared by every page.
(() => {
  "use strict";

  // ---------- Forms that save as soon as something changes (data-autosave) ----------
  // The household's groups: tapping a group saves it. The Save button stays for browsers without
  // JavaScript and is hidden otherwise.
  document.querySelectorAll("form[data-autosave]").forEach((form) => {
    const status = form.querySelector("[data-autosave-status]");
    form.querySelectorAll("[data-autosave-button]").forEach((b) => b.remove());
    let pending = Promise.resolve();
    form.addEventListener("change", () => {
      const body = new FormData(form);
      if (status) { status.textContent = "Saving…"; status.classList.remove("text-warn"); }
      // one save at a time, in order, so the last tap always wins
      pending = pending.then(() =>
        fetch(form.action, { method: "POST", body, headers: { "X-Autosave": "1" }, credentials: "same-origin" })
          .then((r) => {
            if (!r.ok) throw new Error();
            if (status) status.textContent = "Saved";
          })
          .catch(() => {
            if (status) { status.textContent = "Couldn't save. Check your connection and try again."; status.classList.add("text-warn"); }
          }));
    });
  });

  // ---------- Parts of a page that update themselves (data-live) ----------
  // While anything on the page is marked data-live-pending (an address waiting to be checked, a queue
  // being worked through), the page quietly fetches itself every few seconds and swaps in the new
  // version of each data-live part, until nothing is pending. A part you're typing in is left alone.
  const POLL_MS = 3000, GIVE_UP_MS = 10 * 60 * 1000;
  const started = Date.now();
  const pendingNow = () => document.querySelector("[data-live-pending]");

  async function refresh() {
    if (document.hidden) return schedule();   // wait until the tab is in view again
    try {
      const r = await fetch(location.href, { headers: { "X-Live": "1" }, credentials: "same-origin" });
      if (!r.ok || r.redirected) return;      // signed out, or the page is gone: stop quietly
      const doc = new DOMParser().parseFromString(await r.text(), "text/html");
      document.querySelectorAll("[data-live][id]").forEach((el) => {
        const fresh = doc.getElementById(el.id);
        if (!fresh || el.contains(document.activeElement)) return;
        // keep expanded sections open
        const open = [...el.querySelectorAll("details")].map((d) => d.open);
        el.replaceWith(fresh);
        fresh.querySelectorAll("details").forEach((d, i) => { if (open[i]) d.open = true; });
      });
    } catch (e) { /* offline for a moment: try again next time */ }
    schedule();
  }
  function schedule() {
    if (pendingNow() && Date.now() - started < GIVE_UP_MS) setTimeout(refresh, POLL_MS);
  }
  schedule();
  document.addEventListener("visibilitychange", () => { if (!document.hidden && pendingNow()) refresh(); });
})();
