import { mountClipboard } from './desktop-clipboard.mjs?v=2';

// Desktop tools live inside the viewer, including when it is opened standalone.
export function mountTools(getRfb, opts = {}) {
  const embedded = Boolean(opts && opts.embedded);
  const onClipboardChange = typeof opts?.onClipboardChange === 'function' ? opts.onClipboardChange : null;
  let viewOnly = false;
  const focusDesktop = () => {
    const rfb = getRfb();
    if (rfb && !viewOnly && !rfb.viewOnly) rfb.focus?.();
  };
  const root = document.createElement('div');
  root.id = 'desktop-tools';
  if (embedded) root.dataset.embedded = '1';
  root.innerHTML = `
    <style>
      #desktop-tools {
        --panel:#0d0f15; --elev:#161922; --tx:#e8ebf2; --muted:#98a0b0; --teal:#3ecfb2; --line:#ffffff1f;
        position:fixed; z-index:15; color:var(--tx); font:13px system-ui,sans-serif; color-scheme:dark;
      }
      #desktop-tools[data-theme=light] {
        --panel:#fff; --elev:#e9ebf1; --tx:#1a1e27; --muted:#4d5563; --teal:#0d9d84; --line:#0c101a29;
        color-scheme:light;
      }
      #desktop-tools :is(nav,section,aside) {
        background:color-mix(in srgb,var(--panel) 95%,transparent); border:1px solid var(--line);
        box-shadow:0 10px 15px -3px #0002,0 4px 6px -4px #0002; backdrop-filter:blur(12px); border-radius:12px;
      }
      #desktop-tools nav { display:flex; gap:4px; max-width:calc(100vw - 30px); overflow:auto;
        color:var(--muted); font-size:11.5px; font-weight:700; padding:4px 6px }
      #desktop-tools[data-edge=top] nav { border-radius:0 0 12px 12px; border-top:0 }
      #desktop-tools[data-edge=bottom] nav { border-radius:12px 12px 0 0; border-bottom:0 }
      #desktop-tools nav button svg { color:var(--teal) }
      #desktop-tools button {
        background:transparent; color:inherit; font:inherit; border:none; border-radius:7px;
        padding:6px; cursor:pointer; display:flex; align-items:center; gap:6px; white-space:nowrap;
      }
      #desktop-tools button:hover, #desktop-tools [aria-expanded=true] { background:var(--elev) }
      #desktop-tools .sandbox-source::after { content:""; width:6px; height:6px; border-radius:50%; background:var(--teal) }
      #desktop-tools button:disabled { opacity:.5; cursor:wait }
      #desktop-tools .grip { touch-action:none; cursor:grab; user-select:none }
      #desktop-tools .grip:active { cursor:grabbing }
      #desktop-tools section { position:fixed; width:340px; max-width:calc(100vw - 16px); box-sizing:border-box;
        padding:12px; overflow:auto; overscroll-behavior:contain }
      #desktop-tools header, #desktop-tools footer { display:flex; align-items:center; justify-content:space-between; gap:8px }
      #desktop-tools header { padding-right:10px }
      #desktop-tools footer button { flex:1; justify-content:center; background:var(--elev); font-size:12px; padding:8px }
      #desktop-tools footer button:last-child { background:var(--tx); color:var(--panel) }
      #desktop-tools footer button:hover { opacity:.84 }
      #desktop-tools textarea { display:block; width:100%; box-sizing:border-box; resize:none; margin:8px 0 12px;
        background:var(--panel); color:inherit; border:1px solid var(--line); border-radius:8px; padding:9px;
        font:inherit; line-height:1.6; height:126px; max-height:max(60px,calc(var(--space) - 114px)) }
      #desktop-tools textarea:focus { outline:1px solid var(--teal) }
      #desktop-tools label { display:flex; gap:6px; align-items:center; font-size:12px; color:var(--muted); cursor:pointer }
      #desktop-tools input { accent-color:var(--teal); margin:0 }
      #desktop-tools aside { position:fixed; bottom:80px; left:50%; transform:translateX(-50%);
        padding:8px 14px; pointer-events:none; width:max-content; max-width:85vw }
      #desktop-tools output:not(:empty) { display:block; color:var(--muted); font-size:12px; margin-top:10px }
      #desktop-tools .settings { margin-left:auto; color:var(--muted); font-size:16px }
      #desktop-tools .size { position:absolute; right:0; top:0; width:22px; height:22px; cursor:nesw-resize;
        touch-action:none; color:var(--muted); user-select:none; display:grid; place-items:center }
      #desktop-tools .below .size { top:auto; bottom:0; transform:scaleY(-1); cursor:nwse-resize }
      #desktop-tools[data-embedded="1"] .below .size { left:0; right:auto; top:auto; bottom:0; transform:scale(-1,-1); cursor:nesw-resize }
    </style>
    <nav aria-label="沙箱工具">
      <button class="grip" title="拖动工具栏，双击复位" aria-label="移动工具栏，方向键移动，回车复位">
        <svg width="12" height="18" fill="currentColor" aria-hidden="true">
          <path stroke="currentColor" stroke-width="3" stroke-linecap="round" d="M3 3h0m6 0h0M3 9h0m6 0h0M3 15h0m6 0h0"/>
        </svg>
      </button>
    </nav>`;
  document.body.append(root);
  // The noVNC document is a separate iframe; theme variables do not inherit.
  let parentTheme;
  try { if (window.parent !== window) parentTheme = window.parent.document.documentElement; } catch {}
  function syncTheme() {
    // Standalone viewers have no workbench theme to inherit.
    const theme = parentTheme?.dataset.theme;
    root.dataset.theme = theme === 'dark' ? 'dark' : 'light';
  }
  if (parentTheme) new MutationObserver(syncTheme).observe(parentTheme, { attributes:true, attributeFilter:['data-theme'] });
  syncTheme();
  const nav = root.querySelector('nav');
  if (embedded) nav.style.display = 'none';
  const grip = nav.querySelector('.grip');
  let position, drag, active, clipboardEntry;
  const clamp = (v, max) => Math.max(8, Math.min(v, max - 8));

  function moveToolbar(x, y) {
    const edge = y <= 10 ? 'top' : y + nav.offsetHeight >= innerHeight - 10 ? 'bottom' : 'free';
    position = { x, y, edge };
    layout();
  }

  function layout() {
    if (embedded) {
      root.dataset.edge = 'top';
      root.style.left = '0px';
      root.style.top = '0px';
      root.style.bottom = '';
      if (!active) return;
      const panel = active.panel;
      panel.classList.add('below');
      const top = 12;
      panel.style.maxHeight = Math.max(0, innerHeight - top - 16) + 'px';
      panel.style.setProperty('--space', panel.style.maxHeight);
      const parsedW = parseFloat(panel.style.width);
      const panelW = Number.isFinite(parsedW) && parsedW > 0 ? parsedW : (panel.offsetWidth || 340);
      panel.style.left = clamp(innerWidth - panelW - 12, innerWidth - panelW) + 'px';
      panel.style.top = top + 'px';
      return;
    }
    const edge = position?.edge ?? 'bottom';
    root.dataset.edge = edge;
    const w = nav.offsetWidth, h = nav.offsetHeight;
    const x = clamp(position?.x ?? (innerWidth - w) / 2, innerWidth - w);
    const y = edge === 'top' ? 0 : edge === 'bottom' ? innerHeight - h : clamp(position.y, innerHeight - h);
    root.style.left = x + 'px';
    root.style.bottom = edge === 'bottom' ? '0' : '';
    root.style.top = edge === 'bottom' ? 'auto' : y + 'px';
    if (!active) return;
    const panel = active.panel;
    const above = y > innerHeight - y - h;
    panel.style.maxHeight = Math.max(0, (above ? y : innerHeight - y - h) - 16) + 'px';
    panel.style.setProperty('--space', panel.style.maxHeight);
    panel.classList.toggle('below', !above);
    panel.style.left = clamp(x + (w - panel.offsetWidth) / 2, innerWidth - panel.offsetWidth) + 'px';
    panel.style.top = (above ? y - panel.offsetHeight - 8 : y + h + 8) + 'px';
  }
  grip.onpointerdown = e => {
    if (e.button !== 0 || drag) return;
    grip.setPointerCapture(e.pointerId);
    drag = { id:e.pointerId, x:e.clientX - root.offsetLeft, y:e.clientY - root.offsetTop };
  };
  grip.onpointermove = e => {
    if (drag?.id !== e.pointerId) return;
    moveToolbar(e.clientX - drag.x, e.clientY - drag.y);
  };
  grip.onlostpointercapture = () => { drag = null; };
  grip.ondblclick = () => { position = null; layout(); };
  grip.onkeydown = e => {
    if (e.key === 'Enter') return grip.ondblclick();
    const delta = { ArrowLeft:[-16,0], ArrowRight:[16,0], ArrowUp:[0,-16], ArrowDown:[0,16] }[e.key];
    if (!delta) return;
    e.preventDefault();
    moveToolbar(root.offsetLeft + delta[0], root.offsetTop + delta[1]);
  };
  function close() {
    if (!active) return;
    const wasClipboard = Boolean(clipboardEntry && active.button === clipboardEntry.button);
    active.button.setAttribute('aria-expanded', 'false');
    active.controller.abort();
    active.panel.remove();
    active = null;
    if (wasClipboard) onClipboardChange?.(false);
  }
  function openOrToggle(button, label, render) {
    const toggleOff = active?.button === button;
    close();
    if (toggleOff) {
      focusDesktop();
      return false;
    }
    const panel = document.createElement('section');
    panel.setAttribute('aria-label', label);
    const controller = new AbortController();
    active = { button, panel, controller };
    button.setAttribute('aria-expanded', 'true');
    root.append(panel);
    render({ panel, signal:controller.signal, layout, dismiss:() => { close(); focusDesktop(); } });
    layout();
    if (clipboardEntry && button === clipboardEntry.button) onClipboardChange?.(true);
    return true;
  }
  function addTool(specOrLabel, iconArg, renderArg) {
    const spec = typeof specOrLabel === 'object' && specOrLabel !== null
      ? specOrLabel
      : { id: '', label: specOrLabel, icon: iconArg, render: renderArg };
    const { id = '', label, icon, render } = spec;
    const button = document.createElement('button');
    button.innerHTML = icon;
    button.append(label);
    button.setAttribute('aria-expanded', 'false');
    if (id) button.dataset.toolId = id;
    nav.append(button);
    const entry = { id, button, label, render };
    if (id === 'clipboard' || (!id && label === '剪贴板')) clipboardEntry = entry;
    button.onclick = () => openOrToggle(button, label, render);
    return button;
  }
  const clipboard = mountClipboard({ root, getRfb, addTool });
  new ResizeObserver(layout).observe(nav);
  root.addEventListener('keydown', e => {
    if (e.key === 'Escape') { close(); focusDesktop(); }
    e.stopPropagation();
  });
  root.addEventListener('keyup', e => e.stopPropagation());
  document.addEventListener('pointerdown', e => { if (!root.contains(e.target)) close(); });
  window.addEventListener('resize', layout);
  root.hidden = true;
  function isClipboardOpen() {
    return Boolean(active && clipboardEntry && active.button === clipboardEntry.button);
  }
  function toggleClipboard() {
    if (!clipboardEntry || root.hidden) {
      if (active) close();
      else onClipboardChange?.(false);
      return false;
    }
    return openOrToggle(clipboardEntry.button, clipboardEntry.label, clipboardEntry.render);
  }
  function setViewOnly(flag) {
    viewOnly = Boolean(flag);
    clipboard.setViewOnly?.(viewOnly);
    if (viewOnly) clipboard.cancel?.();
  }
  return {
    setConnected(connected) {
      clipboard.cancel();
      clipboard.setViewOnly?.(viewOnly);
      if (!connected) close();
      root.hidden = !connected;
      layout();
    },
    setViewOnly,
    toggleClipboard,
    isClipboardOpen,
  };
}
