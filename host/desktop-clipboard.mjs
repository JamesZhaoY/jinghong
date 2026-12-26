const tooLarge = text => new Blob([text]).size > 1024 * 1024;

export function mountClipboard({ root, getRfb, addTool }) {
  const size = {};
  const embedded = root?.dataset?.embedded === '1';
  let syncPanelViewOnly = null;
  const button = addTool({
    id: 'clipboard',
    label: '剪贴板',
    icon: `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" aria-hidden="true">
    <rect x="8" y="2" width="8" height="5" rx="2"/><path d="M8 5H6a2 2 0 0 0-2 2v13a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V7a2 2 0 0 0-2-2h-2M8 12h8M8 16h6"/>
  </svg>`,
    render: context => {
      clipboardPanel(context, shortcuts, size, {
        getRfb,
        embedded,
        onSyncViewOnly(fn) { syncPanelViewOnly = fn; },
      });
    },
  });
  const shortcuts = installShortcuts(root, getRfb, {
    sourceChanged(value) {
      button.classList.toggle('sandbox-source', value);
      button.title = value ? '粘贴来源：沙箱。打开设置可切换至本地' : '剪贴板';
      button.setAttribute('aria-label', value ? '剪贴板，当前从沙箱粘贴' : '剪贴板');
    },
    viewOnlyChanged() {
      syncPanelViewOnly?.();
    },
  });
  return shortcuts;
}

function pasteRemote(rfb) {
  rfb.sendKey(0xffe3, 'ControlLeft', true);
  try { rfb.sendKey(0x76, 'KeyV'); }
  finally { rfb.sendKey(0xffe3, 'ControlLeft', false); }
}

function clipboardPanel({ panel, signal, layout, dismiss }, shortcuts, size, { getRfb, embedded = false, onSyncViewOnly } = {}) {
  panel.innerHTML = `
    <header><strong>剪贴板</strong>
      <button class="settings" aria-label="剪贴板设置" aria-expanded="false" title="剪贴板设置">⚙</button>
      <button data-action="close" aria-label="关闭">✕</button>
    </header>
    <div class="options" hidden>
      <label><input type="checkbox" name="sync">快捷键同步 · Ctrl / ⌘ + C、V</label>
      <label style="margin-top:8px"><input type="checkbox" name="sandbox">粘贴时使用沙箱剪贴板</label>
    </div>
    <textarea spellcheck="false" aria-label="剪贴板文本" placeholder="输入或粘贴文本，留空则从另一端复制"></textarea>
    <footer><button data-action="local">复制至本地</button><button data-action="sandbox">复制至沙箱</button></footer>
    <output></output>
    <span class="size" title="拖动调整宽高，双击复位"><svg width="12" height="12" fill="none" stroke="currentColor"><path d="M1 2H10V11M5 5H7V7"/></svg></span>`;
  const settings = panel.querySelector('.settings');
  const options = panel.querySelector('.options');
  settings.onclick = () => {
    options.hidden = !options.hidden;
    settings.setAttribute('aria-expanded', String(!options.hidden));
    layout();
  };
  const toggle = panel.querySelector('[name=sync]');
  toggle.checked = shortcuts.enabled;
  const source = panel.querySelector('[name=sandbox]');
  source.checked = shortcuts.useSandbox;
  source.disabled = !toggle.checked;
  toggle.onchange = () => {
    shortcuts.enabled = toggle.checked;
    source.disabled = !toggle.checked;
  };
  source.onchange = () => { shortcuts.useSandbox = source.checked; };
  const field = panel.querySelector('textarea');
  const receive = panel.querySelector('[data-action=local]');
  const send = panel.querySelector('[data-action=sandbox]');
  panel.querySelector('[data-action=close]').onclick = dismiss;
  // Resize away from the toolbar so the grip follows the pointer above or below.
  const handle = panel.querySelector('.size');
  const applySize = () => {
    panel.style.width = size.width || '';
    field.style.height = size.height || '';
    layout();
  };
  let start;
  handle.onpointerdown = e => {
    if (e.button !== 0) return;
    handle.setPointerCapture(e.pointerId);
    start = { x:e.clientX, y:e.clientY, w:panel.offsetWidth, h:field.offsetHeight,
      direction:panel.classList.contains('below') ? 1 : -1 };
  };
  handle.onpointermove = e => {
    if (!start || !handle.hasPointerCapture(e.pointerId)) return;
    const nextW = embedded
      ? start.w - (e.clientX - start.x)
      : start.w + 2 * (e.clientX - start.x);
    size.width = Math.min(innerWidth - 16, Math.max(254, nextW)) + 'px';
    size.height = Math.min(innerHeight, Math.max(64, start.h + start.direction * (e.clientY - start.y))) + 'px';
    applySize();
  };
  handle.onlostpointercapture = () => { start = null; };
  handle.ondblclick = () => { size.width = size.height = ''; applySize(); };
  applySize();
  const status = panel.querySelector('output');
  const hint = msg => { status.textContent = msg; layout(); };
  field.oninput = () => hint('');
  let busy = false;
  const isViewOnly = () => Boolean(shortcuts.viewOnly || getRfb?.()?.viewOnly);
  const syncViewOnly = () => {
    const ro = isViewOnly();
    send.disabled = busy || ro;
    send.title = ro ? '只读观察模式，点击「接管」后可写入沙箱' : '';
  };
  onSyncViewOnly?.(syncViewOnly);
  signal?.addEventListener?.('abort', () => onSyncViewOnly?.(null));
  syncViewOnly();
  async function transfer(outgoing) {
    if (outgoing && isViewOnly()) {
      syncViewOnly();
      return hint('当前为只读观察模式，点击「接管」后才可复制至沙箱。');
    }
    busy = true;
    receive.disabled = send.disabled = field.readOnly = true;
    try {
      let text;
      if (outgoing) {
        try { text = field.value || await navigator.clipboard.readText(); }
        catch { field.focus(); field.select(); return hint('请把文本粘贴到上方，再点「复制至沙箱」。'); }
        if (isViewOnly()) return hint('当前为只读观察模式，点击「接管」后才可复制至沙箱。');
        if (!text) return hint('本机剪贴板没有可用文本。');
        if (tooLarge(text)) return hint('文本超过 1 MB，请分段发送。');
      }
      signal.throwIfAborted();
      const result = !outgoing && field.value ? { text:field.value } : await exchange({ text }, signal);
      signal.throwIfAborted();
      if (outgoing) {
        shortcuts.useSandbox = true;
        return dismiss();
      }
      if (!result.text) return hint('沙箱剪贴板没有可用文本。');
      field.value = result.text;
      try {
        await navigator.clipboard.writeText(result.text);
        hint('已复制到本机剪贴板。');
      } catch {
        field.focus();
        field.select();
        hint('已选中文本，请手动复制。');
      }
    } catch (error) {
      if (!signal.aborted) hint(messageFor(error));
    } finally {
      busy = false;
      receive.disabled = field.readOnly = false;
      syncViewOnly();
    }
  }
  send.onclick = () => transfer(true);
  receive.onclick = () => transfer(false);
}

function messageFor(error) {
  return ({
    401:'登录已过期，请重新登录',
    409:'沙箱会话已关闭，请重新连接',
    413:'文本超过 1 MB，请分段复制',
    504:'剪贴板响应超时，请重试',
  })[error?.status] || '剪贴板传输失败，请检查连接后重试';
}

async function exchange(data, signal) {
  const session_id = new URLSearchParams(location.search).get('session_id') || '';
  const response = await fetch('/api/desktop/clipboard', {
    method:'POST', signal, headers:{ 'Content-Type':'application/json', 'X-Desktop-Tool':'clipboard' },
    body:JSON.stringify({ session_id, ...data }),
  });
  if (!response.ok) throw Object.assign(new Error(), { status:response.status });
  return response.json();
}

export function installShortcuts(root, getRfb, {
  document = globalThis.document, window = globalThis.window, navigator = globalThis.navigator,
  request = exchange, sourceChanged = () => {}, viewOnlyChanged = () => {},
} = {}) {
  const setting = 'jinghong.desktop.clipboard.shortcuts';
  let enabled = true, useSandbox = false, viewOnly = false;
  try { enabled = localStorage.getItem(setting) !== 'off'; } catch {}
  const notice = document.createElement('aside');
  notice.setAttribute('role', 'status');
  root.append(notice);
  notice.hidden = true;
  let copying, queue, acceptNative, fade;
  let blockStalePaste = false, blockSubmit = false, enterHeld = false;
  const deferredKeys = new Map(), suppressedKeys = new Set();
  const keyId = event => event.code || event.key;
  function cancelPaste() {
    blockSubmit = enterHeld = false;
    deferredKeys.clear();
    suppressedKeys.clear();
    queue?.controller.abort();
    queue = null;
    acceptNative?.(''); // Cancel without reading the local clipboard.
  }
  function cancel() {
    cancelPaste();
    if (copying) {
      copying.controller.abort();
      copying = null;
      blockStalePaste = true;
    }
    notice.hidden = true;
  }
  function warn(message) {
    notice.textContent = message;
    notice.hidden = false;
    clearTimeout(fade);
    fade = setTimeout(() => {
      notice.hidden = true;
      if (!queue) blockSubmit = false;
    }, 3000);
  }
  const inViewer = target => enabled && !root.hidden && !viewOnly && !getRfb()?.viewOnly && document.hasFocus()
    && target === document.activeElement && target.matches?.('#screen canvas');

  // A click can move the insertion point while Ctrl+C is still in flight.
  // Keep that copy alive, but invalidate it on blur, disconnect or a newer copy.
  function copy(canvas) {
    cancel();
    blockStalePaste = false;
    const controller = new AbortController();
    const rfb = getRfb();
    const valid = () => !controller.signal.aborted && rfb === getRfb() && inViewer(canvas);
    const job = { controller };
    copying = job;
    job.done = (async () => {
      try {
        const { text } = await request({ copy_selection:true }, controller.signal);
        if (!valid()) return false;
        if (!text) {
          warn('未检测到新复制的文本，本地剪贴板未变更');
          return false;
        }
        try {
          await navigator.clipboard.writeText(text);
        } catch {
          if (valid()) {
            useSandbox = true;
            sourceChanged(true);
            warn('本地写入受限，已切换至沙箱粘贴');
          }
        }
        return valid();
      } catch (error) {
        if (valid()) warn(messageFor(error));
        return false;
      }
    })();
    job.done.then(ok => {
      if (copying !== job) return;
      copying = null;
      blockStalePaste = !ok;
    });
  }

  // Capture text on this keydown, even if another upload is still running.
  function localText(canvas) {
    acceptNative?.();
    return new Promise(resolve => {
      acceptNative = async text => {
        clearTimeout(timer);
        acceptNative = null;
        if (text != null || !inViewer(canvas)) return resolve(text);
        try { resolve(await navigator.clipboard.readText()); }
        catch { resolve(null); }
      };
      const timer = setTimeout(acceptNative, 0);
    });
  }

  // A queued Enter is only allowed after all preceding pastes succeeded.
  function enqueue(canvas, action) {
    const batch = queue ??= { controller:new AbortController(), rfb:getRfb(), tail:Promise.resolve(true) };
    const valid = () => queue === batch && batch.rfb === getRfb() && inViewer(canvas);
    const done = batch.tail = batch.tail.then(ok => ok && valid() && action(batch, valid))
      .catch(error => {
        if (valid()) warn(messageFor(error));
        return false;
      });
    done.then(ok => {
      if (queue !== batch || batch.tail !== done || deferredKeys.size) return;
      queue = null;
      if (ok) blockSubmit = false;
    });
  }

  function deferInput(event, preserveResult = false) {
    const batch = queue;
    const id = keyId(event);
    const down = event.type === 'keydown';
    const replay = typeof KeyboardEvent === 'function'
      ? new KeyboardEvent(event.type, event)
      : event;
    if (!batch) return;
    if (down && !event.repeat) deferredKeys.set(id, (deferredKeys.get(id) || 0) + 1);
    const done = batch.tail = batch.tail.then(ok => {
      if (queue !== batch || !inViewer(event.target)) return false;
      event.target.dispatchEvent(replay);
      return preserveResult ? ok : true;
    });
    done.then(ok => {
      if (queue === batch && batch.tail === done && !deferredKeys.size) {
        queue = null;
        if (ok) blockSubmit = false;
      }
    });
  }

  function paste(event) {
    const job = copying;
    const input = job || useSandbox ? null : localText(event.target);
    if (!input) event.preventDefault();
    enqueue(event.target, async ({ rfb, controller }, valid) => {
      if (job && !await job.done) return false;
      if (input) {
        const text = await input;
        if (!valid()) return false;
        if (!text || tooLarge(text)) {
          warn(text === null ? '无法读取本地剪贴板，请打开剪贴板手动粘贴' : '请粘贴 1 MB 以内的纯文本');
          return false;
        }
        await request({ text }, controller.signal);
      }
      if (!valid()) return false;
      acceptNative?.(); // A remote key must never supply text for a later shortcut.
      pasteRemote(rfb);
      return true;
    });
  }
  // noVNC maps Command to Alt. Defer it until the next key is known,
  // otherwise releasing Alt opens Firefox's menu before remote Ctrl+C.
  const apple = /Mac|iPhone|iPad/.test(navigator.platform || '');
  let deferredMeta;
  document.addEventListener('keyup', e => {
    if (!e.isTrusted) return;
    if (e.key === 'Meta') deferredMeta = null;
    if (e.key === 'Enter') enterHeld = false;
    const id = keyId(e);
    if (suppressedKeys.delete(id)) {
      e.preventDefault();
      e.stopImmediatePropagation();
      return;
    }
    if (!queue && deferredKeys.has(id)) {
      const count = deferredKeys.get(id) - 1;
      if (count) deferredKeys.set(id, count); else deferredKeys.delete(id);
      return;
    }
    if (queue && deferredKeys.has(id) && inViewer(e.target)) {
      const count = deferredKeys.get(id) - 1;
      if (count) deferredKeys.set(id, count); else deferredKeys.delete(id);
      e.preventDefault();
      e.stopImmediatePropagation();
      deferInput(e, ['Alt', 'Shift'].includes(e.key));
    }
  }, true);
  document.addEventListener('keydown', e => {
    if (!e.isTrusted || !inViewer(e.target) || e.isComposing) return;
    if (e.key === 'Meta' && apple) {
      deferredMeta = e;
      e.stopImmediatePropagation();
      return;
    }
    if (e.key === 'Enter' && !e.ctrlKey && !e.metaKey && !e.altKey && !e.shiftKey
        && (queue || blockSubmit || (enterHeld && e.repeat))) {
      e.preventDefault();
      e.stopImmediatePropagation();
      blockSubmit = false;
      enterHeld = true;
      if (queue && !e.repeat) enqueue(e.target, ({ rfb }) => {
        rfb.sendKey(0xff0d, 'Enter');
        return true;
      });
      return;
    }
    const key = e.key.toLowerCase();
    if (!(e.ctrlKey || (e.metaKey && apple)) || e.shiftKey || e.altKey || !['c','v'].includes(key)) {
      if (queue && ['Alt', 'Shift'].includes(e.key)) {
        e.preventDefault();
        e.stopImmediatePropagation();
        deferInput(e, true);
        return;
      }
      if (queue && !['Control', 'Meta', 'Alt', 'Shift'].includes(e.key)) {
        e.preventDefault();
        e.stopImmediatePropagation();
        blockSubmit = blockStalePaste = false;
        deferInput(e);
        return;
      }
      if (e.metaKey && deferredMeta) {
        e.target.dispatchEvent(new KeyboardEvent('keydown', deferredMeta));
        deferredMeta = null;
      }
      if (!['Control','Meta'].includes(e.key)) cancelPaste();
      return;
    }
    e.stopImmediatePropagation();
    if (e.repeat) { e.preventDefault(); return; }
    if (key === 'c') {
      e.preventDefault();
      copy(e.target);
      suppressedKeys.add(keyId(e));
      return;
    }
    // If the paste fails before Enter arrives, don't submit the previous field value.
    blockSubmit = true;
    if (blockStalePaste) {
      e.preventDefault();
      blockStalePaste = false;
      warn('上次复制未完成，已阻止粘贴旧内容。请重新复制或再次粘贴');
    } else {
      paste(e);
    }
  }, true);
  document.addEventListener('paste', e => {
    if (!e.isTrusted || !acceptNative || !inViewer(e.target)) return;
    e.preventDefault();
    e.stopImmediatePropagation();
    acceptNative(e.clipboardData?.getData('text/plain'));
  }, true);
  window.addEventListener('blur', () => { deferredMeta = null; cancel(); });
  document.addEventListener('pointerdown', cancelPaste, true);
  document.addEventListener('visibilitychange', cancel);
  function setViewOnly(flag) {
    viewOnly = Boolean(flag);
    if (viewOnly) cancel();
    viewOnlyChanged(viewOnly);
  }
  return {
    cancel,
    setViewOnly,
    get viewOnly() { return viewOnly; },
    get useSandbox() { return useSandbox; },
    set useSandbox(value) {
      cancel();
      useSandbox = value;
      blockStalePaste = false;
      sourceChanged(enabled && value);
      if (value) warn(enabled ? '已切换至沙箱剪贴板，可按 Ctrl / ⌘ + V 多次粘贴' : '已复制至沙箱剪贴板');
    },
    get enabled() { return enabled; },
    set enabled(value) {
      cancel();
      enabled = value;
      sourceChanged(enabled && useSandbox);
      try { localStorage.setItem(setting, value ? 'on' : 'off'); } catch {}
    },
  };
}
