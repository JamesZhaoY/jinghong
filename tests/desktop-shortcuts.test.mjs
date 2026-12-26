// Run with node --test tests/desktop-shortcuts.test.mjs
import test from 'node:test';
import assert from 'node:assert/strict';
import { installShortcuts } from '../host/desktop-clipboard.mjs';
import { setTimeout as wait } from 'node:timers/promises';

function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}

function viewer({ platform = 'Win32', copy, upload, readText = async () => 'fallback', sourceChanged } = {}) {
  const handlers = {};
  const notices = {};
  const replayed = [];
  const canvas = { matches: () => true, dispatchEvent: e => replayed.push(e.key) };
  const document = {
    createElement: () => Object.assign(notices, { setAttribute(){} }), activeElement: canvas, hasFocus: () => true,
    addEventListener: (type, fn) => { handlers[type] = fn; },
  };
  const requests = [], keys = [], writes = [];
  const event = { target:canvas, isTrusted:true, preventDefault(){}, stopImmediatePropagation(){} };
  const paste = () => handlers.paste({ ...event, clipboardData:{ getData:() => 'native' } });
  const rfb = { sendKey(_, key) {
    if (key === 'KeyV' || key === 'Enter') keys.push(key);
    if (key === 'KeyV') paste(); // Simulate feedback.
  }};
  const controls = installShortcuts({ append(){} }, () => rfb, {
    document, window:document, sourceChanged,
    navigator:{ platform, clipboard:{ readText, writeText:async t => writes.push(t) } },
    request:async data => {
      requests.push(data);
      if (copy && data.copy_selection) return copy();
      if (upload && data.text) return upload(data.text);
      return { text:'remote' };
    },
  });
  function press(key, extra) {
    let consumed = false;
    handlers.keydown({ ...event, type:'keydown', ctrlKey:key !== 'Enter', key, ...extra, preventDefault() { consumed = true; } });
    return consumed;
  }
  function release(key, extra) {
    handlers.keyup({ ...event, type:'keyup', key, ...extra, preventDefault() {} });
  }
  return { controls, press, release, paste, requests, keys, writes, handlers, notices, replayed, canvas };
}

test('native paste, key repeat and remote echoes share one transfer', async () => {
  const v = viewer();
  v.press('v');
  v.press('v', { repeat:true });
  v.paste();
  v.paste();
  await wait(0);
  assert.deepEqual(v.requests, [{ text:'native' }]);
  assert.deepEqual(v.keys, ['KeyV']);
});

test('late native event cannot repeat fallback paste', async () => {
  const v = viewer({ platform:'MacIntel' });
  v.press('v', { ctrlKey:false, metaKey:true });
  await wait(0);
  v.paste();
  await wait(0);
  assert.deepEqual(v.requests, [{ text:'fallback' }]);
  assert.deepEqual(v.keys, ['KeyV']);
});

test('only a fresh, trusted shortcut can write to the local clipboard', async () => {
  const v = viewer();
  v.paste();
  v.press('c', { isTrusted:false });
  v.press('c');
  v.controls.cancel();
  await wait(0);
  assert.deepEqual(v.writes, []);
  v.press('c');
  await wait(0);
  v.controls.enabled = false;
  v.press('v');
  v.paste();
  await wait(0);
  assert.equal(v.requests.length, 2);
  assert.deepEqual(v.writes, ['remote']);
});

test('manual sandbox clipboard survives repeated paste until local import is restored', async () => {
  const v = viewer({ platform:'MacIntel' });
  v.controls.useSandbox = true;
  v.press('v', { ctrlKey:false, metaKey:true });
  v.press('v');
  v.paste();
  await wait(0);
  assert.deepEqual(v.keys, ['KeyV', 'KeyV']);
  assert.deepEqual(v.requests, []);
  v.controls.useSandbox = false;
  v.press('v');
  v.paste();
  await wait(0);
  assert.deepEqual(v.requests, [{ text:'native' }]);
});

for (const platform of ['Win32', 'MacIntel']) {
  test(platform + ' fast copy, click and paste waits for the selection', async () => {
    const { promise, resolve } = deferred();
    const v = viewer({ platform, copy:() => promise });
    const mod = platform === 'Win32' ? {} : { ctrlKey:false, metaKey:true };
    if (mod.metaKey) v.press('Meta', mod);
    v.press('c', mod);
    v.handlers.pointerdown();
    v.press('v', mod);
    v.paste();
    assert.deepEqual(v.keys, []);
    resolve({ text:'新内容' });
    await wait(0);
    assert.deepEqual(v.requests, [{ copy_selection:true }]);
    assert.deepEqual(v.writes, ['新内容']);
    assert.deepEqual(v.keys, ['KeyV']);
  });
}

test('failed copy cannot paste old local text', async () => {
  const v = viewer({ copy:async () => { throw { status:409 }; } });
  v.press('c');
  v.press('v');
  v.paste();
  await wait(0);
  assert.match(v.notices.textContent, /会话已关闭/);
  assert.equal(v.requests.length, 1);
  assert.deepEqual(v.keys, []);
});

test('focus loss discards both copy and queued paste', async () => {
  const v = viewer();
  v.press('c');
  v.press('v');
  v.handlers.blur();
  await wait(0);
  assert.deepEqual(v.writes, []);
  assert.deepEqual(v.keys, []);
});

test('Windows logo key and AltGr do not trigger clipboard imports', async () => {
  const v = viewer();
  v.press('v', { ctrlKey:false, metaKey:true });
  v.press('v', { altKey:true });
  await wait(0);
  assert.deepEqual(v.requests, []);
});

test('empty selection blocks the following stale paste even after RPC returns', async () => {
  const v = viewer({ copy:async () => ({ text:'' }) });
  v.press('c');
  await wait(0);
  assert.equal(v.press('v'), true);
  v.paste();
  assert.equal(v.press('Enter'), true);
  assert.equal(v.press('Enter'), false);
  await wait(0);
  assert.deepEqual(v.keys, []);
  assert.equal(v.requests.length, 1);
});

for (const cancel of ['pointerdown', 'blur']) {
  test('failed copy still guards stale text after ' + cancel + ' cancels a queued paste', async () => {
    const job = deferred();
    const v = viewer({ copy:() => job.promise });
    v.press('c');
    v.press('v');
    v.handlers[cancel]();
    job.resolve({ text:'' });
    await wait(0);
    v.press('v');
    v.paste();
    await wait(0);
    assert.deepEqual(v.requests, [{ copy_selection:true }]);
    assert.deepEqual(v.keys, []);
  });
}

test('two intentional pastes wait for a single remote copy', async () => {
  const job = deferred();
  const v = viewer({ copy:() => job.promise });
  v.press('c');
  v.press('v');
  v.press('v');
  job.resolve({ text:'123' });
  await wait(0);
  assert.deepEqual(v.keys, ['KeyV', 'KeyV']);
  assert.equal(v.requests.length, 1);
});

test('independent key presses serialize uploads and Enter follows the final paste', async () => {
  const job = deferred();
  const v = viewer({ upload:() => job.promise });
  v.press('v');
  v.paste();
  v.press('v');
  v.paste();
  const intercepted = v.press('Enter');
  await wait(0);
  assert.equal(v.requests.length, 1);
  assert.deepEqual(v.keys, []);
  job.resolve({});
  await wait(0);
  assert.deepEqual(v.keys, ['KeyV', 'KeyV', 'Enter']);
  assert.equal(v.requests.length, 2);
  assert.ok(intercepted);
  assert.equal(v.press('Enter'), false);
});

test('Enter before native paste waits for the clipboard fallback', async () => {
  const v = viewer();
  assert.equal(v.press('v'), false);
  assert.equal(v.press('Enter'), true);
  await wait(0);
  assert.deepEqual(v.keys, ['KeyV', 'Enter']);
});

test('failed transfer does not submit or paste', async () => {
  const v = viewer({ upload:async () => { throw { status:504 }; } });
  v.press('v');
  v.paste();
  assert.equal(v.press('Enter'), true);
  await wait(0);
  assert.deepEqual(v.keys, []);
  assert.match(v.notices.textContent, /超时/);
});

test('switching focus cancels pending Enter and paste', async () => {
  const v = viewer();
  v.press('v');
  v.paste();
  assert.equal(v.press('Enter'), true);
  v.handlers.blur();
  await wait(0);
  assert.deepEqual(v.keys, []);
});

test('source indicator follows the effective shortcut setting', () => {
  const changes = [];
  const v = viewer({ sourceChanged:active => changes.push(active) });
  v.controls.useSandbox = true;
  v.controls.enabled = false;
  v.controls.enabled = true;
  assert.deepEqual(changes, [true, false, true]);
});

test('remote feedback from an earlier paste cannot supply a later shortcut', async () => {
  const v = viewer();
  v.press('v');
  v.paste();
  v.press('v');
  await wait(0);
  assert.deepEqual(v.requests, [{ text:'native' }, { text:'fallback' }]);
  assert.deepEqual(v.keys, ['KeyV', 'KeyV']);
});

test('fallback takes a snapshot while an earlier upload is pending', async () => {
  const job = deferred();
  let local = 'second';
  const v = viewer({ readText:async () => local, upload:() => job.promise });
  v.press('v');
  v.paste();
  v.press('v');
  await wait(0);
  local = 'never requested';
  job.resolve({});
  await wait(0);
  assert.deepEqual(v.requests, [{ text:'native' }, { text:'second' }]);
});

for (const edit of [false, true]) {
  test(edit ? 'editing clears the failed paste guard' : 'failed paste blocks one Enter including repeat', async () => {
    const v = viewer({ upload:async () => { throw { status:504 }; } });
    v.press('v');
    v.paste();
    v.release('v');
    await wait(0);
    if (edit) v.press('x', { ctrlKey:false });
    assert.equal(v.press('Enter'), !edit);
    assert.equal(v.press('Enter', { repeat:true }), !edit);
    v.handlers.keyup({ key:'Enter' });
    assert.equal(v.press('Enter'), false);
    assert.deepEqual(v.keys, []);
  });
}

test('losing focus before fallback avoids a local clipboard read', async () => {
  let reads = 0;
  const v = viewer({ readText:async () => { reads++; return 'private'; } });
  v.press('v');
  v.handlers.blur();
  await wait(0);
  assert.equal(reads, 0);
  assert.deepEqual(v.requests, []);
});

test('typing after paste stays after the paste and cancels stale-submit protection', async () => {
  const job = deferred();
  const v = viewer({ upload:() => job.promise });
  v.press('v');
  v.paste();
  assert.equal(v.press(' ', { ctrlKey:false }), true);
  v.release(' ');
  job.resolve({});
  await wait(0);
  assert.deepEqual(v.replayed, [' ', ' ']);
  assert.equal(v.press('Enter'), false);
});

test('shifted typing waits behind a pending paste', async () => {
  const job = deferred();
  const v = viewer({ upload:() => job.promise });
  v.press('v');
  v.paste();
  v.press('Shift', { ctrlKey:false, shiftKey:true });
  v.press('A', { ctrlKey:false, shiftKey:true });
  v.release('A', { shiftKey:true });
  v.release('Shift');
  job.resolve({});
  await wait(0);
  assert.deepEqual(v.replayed, ['Shift', 'A', 'A', 'Shift']);
  assert.deepEqual(v.keys, ['KeyV']);
});

test('repeated deferred keys preserve every press and release', async () => {
  const job = deferred();
  const v = viewer({ upload:() => job.promise });
  v.press('v');
  v.paste();
  v.press('a', { ctrlKey:false });
  v.press('a', { ctrlKey:false });
  v.release('a');
  v.release('a');
  job.resolve({});
  await wait(0);
  assert.deepEqual(v.replayed, ['a', 'a', 'a', 'a']);
});

test('held keys count one release while every repeat is replayed', async () => {
  const job = deferred();
  const v = viewer({ upload:() => job.promise });
  v.press('v');
  v.paste();
  v.press('a', { ctrlKey:false });
  v.press('a', { ctrlKey:false, repeat:true });
  v.release('a');
  job.resolve({});
  await wait(0);
  assert.deepEqual(v.replayed, ['a', 'a', 'a']);
  assert.equal(v.press('Enter'), false);
  v.press('v');
  v.paste();
  await wait(0);
  assert.equal(v.requests.length, 2);
});

test('a lone modifier does not clear a failed paste guard', async () => {
  const v = viewer({ upload:async () => { throw { status:504 }; } });
  v.press('v');
  v.paste();
  v.press('Shift', { ctrlKey:false });
  v.release('Shift');
  await wait(0);
  assert.equal(v.press('Enter'), true);
  assert.deepEqual(v.keys, []);
});

test('a deferred modifier keeps a successful paste submit-ready', async () => {
  const v = viewer({ upload:async () => ({}) });
  v.press('v');
  v.paste();
  v.press('Shift', { ctrlKey:false });
  v.release('Shift');
  await wait(0);
  assert.equal(v.press('Enter'), false);
  assert.deepEqual(v.keys, ['KeyV']);
});

test('a modifier release is replayed if the paste finishes first', async () => {
  const v = viewer({ upload:async () => ({}) });
  v.press('v');
  v.paste();
  v.press('Shift', { ctrlKey:false });
  await wait(0);
  v.release('Shift');
  await wait(0);
  assert.deepEqual(v.replayed, ['Shift', 'Shift']);
});

test('focus loss clears suppressed shortcut key state', async () => {
  const v = viewer({ copy:async () => ({ text:'copied' }) });
  v.press('c');
  v.handlers.blur();
  v.release('c');
  v.press('c');
  await wait(0);
  assert.deepEqual(v.writes, ['copied']);
});

test('copy keyup is suppressed after cancelling an older operation', () => {
  const v = viewer();
  v.press('c');
  let prevented = false;
  v.handlers.keyup({
    isTrusted:true, key:'c', target:v.canvas,
    preventDefault() { prevented = true; }, stopImmediatePropagation() {},
  });
  assert.equal(prevented, true);
});

test('viewOnly prevents clipboard shortcut interception and cancels pending jobs', async () => {
  const job = deferred();
  const v = viewer({ copy:() => job.promise });
  // Trigger a copy while interactive, then enter viewOnly -> pending copy is cancelled.
  v.press('c');
  assert.equal(v.requests.length, 1);
  v.controls.setViewOnly(true);
  job.resolve({ text:'should-not-write' });
  await wait(0);
  assert.deepEqual(v.writes, []);
  assert.deepEqual(v.keys, []);

  // While viewOnly=true, Ctrl+C and Ctrl+V are not intercepted and send no RPC/keystrokes.
  assert.equal(v.press('c'), false);
  assert.equal(v.press('v'), false);
  v.paste();
  await wait(0);
  assert.equal(v.requests.length, 1);
  assert.deepEqual(v.keys, []);

  // Turning viewOnly back off restores normal clipboard shortcuts (first paste clears stale-copy guard).
  v.controls.setViewOnly(false);
  assert.equal(v.press('v'), true);
  assert.match(v.notices.textContent, /上次复制未完成/);
  v.press('v');
  v.paste();
  await wait(0);
  assert.equal(v.requests.length, 2);
  assert.deepEqual(v.keys, ['KeyV']);
});
