/* Shared by the pages where goods are entered: Sell, Inbound, Correct order. */
(function () {
  'use strict';

  /* ---- Barcode scanner ------------------------------------------------------
     A scanner types its digits a few milliseconds apart and ends with Enter. With
     the focus anywhere but the search box, those digits used to land in whatever
     field was open (a price of 8.00 became 8.006294015102413) and the Enter pressed
     the focused button. Such a burst is taken back out of the field and handed over.

     own       selector of the search box, which reads scans by itself
     onScan    function (code): a scan on the page, outside any dialog
     dialogs   {dialog id: function (code)}; in any other dialog a text field
               keeps the scan (a product search may want it) and a button ignores it */
  const GAP = 50;            // ms between two keys; nobody types eight digits this fast
  const SHORTEST = 8;        // EAN-8
  window.scanGuard = function (options) {
    const dialogs = options.dialogs || {};
    let run = null;
    document.addEventListener('keydown', (e) => {
      const el = e.target;
      if (!(el instanceof Element) || el.matches('textarea') || el.matches(options.own)) { run = null; return; }
      const now = e.timeStamp;
      if (/^\d$/.test(e.key) && !e.ctrlKey && !e.altKey && !e.metaKey) {
        if (run && run.el === el && now - run.last <= GAP) run.code += e.key;
        else run = { el: el, before: el.value, code: e.key };
        run.last = now;
        return;
      }
      const scan = run;
      run = null;
      if ((e.key !== 'Enter' && e.key !== 'Tab') || !scan || scan.el !== el) return;
      if (now - scan.last > GAP * 2 || scan.code.length < SHORTEST) return;
      const open = document.querySelector('.modal.show');
      const handler = open ? dialogs[open.id] : options.onScan;
      const field = el.matches('input');
      if (!handler && field) return;
      e.preventDefault();
      e.stopImmediatePropagation();
      if (!handler) return;
      if (field && el.value !== scan.before) {
        el.value = scan.before;
        el.dispatchEvent(new Event('input', { bubbles: true }));
      }
      handler(scan.code);
    }, true);
  };

  /* ---- Work not sent yet ----------------------------------------------------
     Kept in this tab until it is recorded, so a refresh or a refused form does not
     empty it. A draft marked sent only comes back on a page that says the server
     refused it (failed = true): anything else could record the same goods twice. */
  const KEEP = 12 * 60 * 60 * 1000;
  window.entryDraft = function (name) {
    const key = 'draft:' + name;
    let sent = false;
    function drop() { try { sessionStorage.removeItem(key); } catch (e) { /* storage off */ } }
    return {
      drop: drop,
      save: function (data) {
        if (sent) return;
        if (!data) { drop(); return; }
        try { sessionStorage.setItem(key, JSON.stringify({ at: Date.now(), data: data })); } catch (e) { /* storage off or full */ }
      },
      send: function () {
        sent = true;
        try {
          const row = JSON.parse(sessionStorage.getItem(key) || 'null');
          if (row) sessionStorage.setItem(key, JSON.stringify(Object.assign(row, { sent: true })));
        } catch (e) { /* storage off */ }
      },
      read: function (failed) {
        let row = null;
        try { row = JSON.parse(sessionStorage.getItem(key) || 'null'); } catch (e) { /* not ours */ }
        if (!row || !row.data || (row.sent && !failed) || Date.now() - row.at > KEEP) { drop(); return null; }
        return row.data;
      },
    };
  };
}());
