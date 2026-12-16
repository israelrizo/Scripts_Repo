/* Light / dark / system mode, interface theme and size, kept in this browser. Loaded in <head> without defer, so the page is
   painted once with the right colours. Pages listen to "jmcc:theme" to redraw their charts. */
(function () {
  const root = document.documentElement, dark = matchMedia('(prefers-color-scheme: dark)');
  const MODES = ['light', 'system', 'dark'], THEMES = ['performance', 'console', 'visor'];
  const SIZES = ['auto', '90', '100', '125', '150', '175'];
  const read = (k, ok, def) => { try { const v = localStorage.getItem(k); return ok.includes(v) ? v : def; } catch (e) { return def; } };
  const keep = (k, v) => { try { localStorage.setItem(k, v); } catch (e) { /* private window: only for this page */ } };
  let mode = read('jmcc.mode', MODES, 'system'), theme = read('jmcc.theme', THEMES, 'performance'), size = read('jmcc.size', SIZES, 'auto');

  const mark = () => {
    document.querySelectorAll('[data-set-mode]').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.setMode === mode)));
    document.querySelectorAll('[data-set-theme]').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.setTheme === theme)));
    document.querySelectorAll('[data-set-size]').forEach((b) => b.setAttribute('aria-pressed', String(b.dataset.setSize === size)));
  };
  // room of the window in units of the interface size; "auto" is the formula of app.css
  const fold = () => {
    const w = window.innerWidth, scale = size === 'auto' ? Math.min(1.6, Math.max(1, 1 + (w - 1920) * 0.0003125)) : size / 100;
    root.toggleAttribute('data-narrow', w / scale <= 900);
  };
  window.addEventListener('resize', fold);
  const apply = () => {
    root.dataset.theme = theme;
    root.dataset.size = size;
    fold();
    root.dataset.scheme = mode === 'system' ? (dark.matches ? 'dark' : 'light') : mode;
    mark();
    window.dispatchEvent(new Event('jmcc:theme'));
  };
  apply();
  dark.addEventListener('change', () => { if (mode === 'system') apply(); });
  window.addEventListener('storage', (ev) => {   // changed in another tab
    if (ev.key && !ev.key.startsWith('jmcc.')) return;
    mode = read('jmcc.mode', MODES, 'system'); theme = read('jmcc.theme', THEMES, 'performance'); size = read('jmcc.size', SIZES, 'auto'); apply();
  });

  document.addEventListener('DOMContentLoaded', () => {
    mark();
    const btn = document.getElementById('theme-btn'), menu = document.getElementById('theme-menu');
    const side = document.getElementById('side'), burger = document.getElementById('side-btn');
    const open = (b, el, on) => { if (!b) return; if (el === menu) el.hidden = !on; else el.classList.toggle('open', on); b.setAttribute('aria-expanded', String(on)); };
    document.addEventListener('click', (ev) => {
      const m = ev.target.closest('[data-set-mode]'), t = ev.target.closest('[data-set-theme]');
      if (m) { mode = m.dataset.setMode; keep('jmcc.mode', mode); apply(); }
      if (t) { theme = t.dataset.setTheme; keep('jmcc.theme', theme); apply(); }
      const z = ev.target.closest('[data-set-size]');
      if (z) { size = z.dataset.setSize; keep('jmcc.size', size); apply(); }
      if (btn && btn.contains(ev.target)) open(btn, menu, menu.hidden);
      else if (menu && !menu.hidden && (t || !menu.contains(ev.target))) { open(btn, menu, false); if (t) btn.focus(); }
      if (burger && burger.contains(ev.target)) open(burger, side, !side.classList.contains('open'));
      else if (side && side.classList.contains('open') && (!side.contains(ev.target) || ev.target.closest('[data-quick-open]'))) open(burger, side, false);
    });
    document.addEventListener('keydown', (ev) => {
      if (ev.key !== 'Escape') return;
      if (menu && !menu.hidden) { open(btn, menu, false); btn.focus(); }
      if (side && side.classList.contains('open')) { open(burger, side, false); burger.focus(); }
    });
  });
})();
