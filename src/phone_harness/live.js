// Real-time picture and input for viewer.html (server side: live.py, realtime.py).
//
// One WebSocket: HEVC frames come in and go straight to the browser's hardware
// decoder, touches and keys go out as they happen. The page keeps its MJPEG
// <img> and /api/* gestures as the fallback, and nothing here is needed for
// them to work. Loaded before the page script, so it only touches the page's
// functions (showHint, showDot, ...) from callbacks.
'use strict';
const Live = (() => {
  const HEARTBEAT_MS = 500;   // live.py lifts a finger it has not heard of for 2s
  const MOVE_MS = 8;          // 120Hz: the phone's own touch rate, and no more
  const RETRY_MS = [500, 1000, 2000, 5000];
  const HEAD = 14;            // kind u8, key u8, rtp u32, arrival f64 (realtime.py)
  const DOWN = 0, MOVE = 1, UP = 2;
  const WDA_KEYS = {          // the page queues these as W3C key values
    '\uE012': 'ArrowLeft', '\uE014': 'ArrowRight', '\uE013': 'ArrowUp',
    '\uE015': 'ArrowDown', '\uE017': 'Delete', '\uE011': 'Home', '\uE010': 'End',
    '\uE00E': 'PageUp', '\uE00F': 'PageDown',
  };

  let canvas, ctx, wrap;
  let ws = null, tries = 0, retryTimer = null, wanted = false;
  let decoder = null, cfg = null, needKey = true, seq = 0;
  let on = false, rotation = 0;
  let early = null;           // frames that arrived while the decoder was set up
  let given = '';             // why this browser or phone cannot do it
  let changed = () => {};     // tells the page that `on` flipped
  const inFlight = new Map(); // chunk timestamp -> {arrival, sent}
  const acks = [];            // promises waiting for a {t:'keys'} answer

  // ---- numbers for the overlay and the benchmark -----------------------------
  const stat = {server: {}, painted: 0, shown: 0, superseded: 0, age: [], decode: [],
                touch: [], errors: 0, state: 'off', reason: ''};
  const keep = (list, v) => { list.push(v); if (list.length > 600) list.splice(0, 300); };
  const pct = (list, p) => {
    if (!list.length) return null;
    const s = [...list].sort((a, b) => a - b);
    return s[Math.min(s.length - 1, Math.round(p * (s.length - 1)))];
  };

  // ---- connection -------------------------------------------------------------
  function send(obj) {
    if (!ws || ws.readyState !== 1) return false;
    ws.send(JSON.stringify(obj));
    return true;
  }
  function connect() {
    clearTimeout(retryTimer);
    if (!wanted || ws || given || document.hidden) return;
    const mine = ws = new WebSocket('ws://' + location.host + '/api/live');
    mine.binaryType = 'arraybuffer';
    mine.onmessage = (ev) => {
      if (ws !== mine) return;
      if (typeof ev.data === 'string') onNote(JSON.parse(ev.data)); else onFrame(ev.data);
    };
    mine.onclose = () => {
      if (ws !== mine) return;
      ws = null;
      turnOff();
      retryTimer = setTimeout(connect, RETRY_MS[Math.min(tries++, RETRY_MS.length - 1)]);
    };
  }
  function disconnect() {
    clearTimeout(retryTimer);
    const old = ws; ws = null;
    if (old) old.close();
    turnOff();
  }
  function giveUp(why) { given = stat.reason = why; stat.state = 'unavailable'; disconnect(); }

  function onNote(m) {
    if (m.t === 'state') {
      stat.state = m.state; stat.reason = m.reason;
      if (m.state === 'unavailable') giveUp(m.reason);
      else if (m.state !== 'live') turnOff();
      else tries = 0;
    } else if (m.t === 'config') {
      configure(m);
    } else if (m.t === 'rotation') {
      rotation = m.rotation; layout();
    } else if (m.t === 'stats') {
      stat.server = m;
    } else if (m.t === 'keys') {
      const done = acks.shift(); if (done) done(m.ok);
    } else if (m.t === 'refused') {
      dropGesture();
      showHint(m.why === 'stopped' ? 'STOP is on. Press RESUME to touch the phone.'
                                   : 'Phone is busy with another action. That one was dropped.');
    }
  }

  // ---- picture ----------------------------------------------------------------
  async function configure(m) {
    const config = {
      codec: m.codec,
      description: Uint8Array.from(atob(m.description), c => c.charCodeAt(0)),
      optimizeForLatency: true,
      hardwareAcceleration: 'prefer-hardware',
    };
    cfg = m; rotation = m.rotation; needKey = true;
    early = [];                            // the key frame is right behind this note
    let ok = false;
    try { ok = (await VideoDecoder.isConfigSupported(config)).supported; } catch (e) { /* no */ }
    if (cfg !== m) return;                 // a newer config overtook this one
    if (!ok) { giveUp('this browser cannot decode HEVC video'); return; }
    closeDecoder();
    const mine = decoder = new VideoDecoder({
      output: paint,
      error: () => { stat.errors++; if (decoder === mine) { decoder = null; resync(); } },
    });
    mine.configure(config);
    mine.config = config;
    layout();
    const queued = early; early = null;
    (queued || []).forEach(onFrame);
  }
  function closeDecoder() {
    if (decoder && decoder.state !== 'closed') decoder.close();
    decoder = null; inFlight.clear();
  }
  function resync() { if (cfg) { configure({...cfg}); send({k: 'sync'}); } }

  function onFrame(buf) {
    const v = new DataView(buf);
    const key = v.getUint8(1) === 1;
    if (early) { early.push(buf); return; }
    if (!decoder || decoder.state !== 'configured') return;
    if (needKey && !key) return;
    needKey = false;
    const timestamp = ++seq * 1000;
    inFlight.set(timestamp, {arrival: v.getFloat64(6), sent: performance.now()});
    decoder.decode(new EncodedVideoChunk({
      type: key ? 'key' : 'delta', timestamp, data: new Uint8Array(buf, HEAD)}));
  }

  let vsync = 0, lastShown = -1;
  function paint(frame) {
    const meta = inFlight.get(frame.timestamp);
    inFlight.delete(frame.timestamp);
    // Newest wins: with later frames already waiting in the decoder this one is
    // history, and drawing it would only delay them.
    if (decoder && decoder.decodeQueueSize > 2) { stat.superseded++; frame.close(); return; }
    const w = cfg.width || frame.displayWidth, h = cfg.height || frame.displayHeight;
    const W = canvas.width, H = canvas.height;
    // The encoder pads to whole blocks: only the top left w x h is the screen.
    if (rotation % 360 === 0) {
      ctx.drawImage(frame, 0, 0, w, h, 0, 0, W, H);
    } else {
      const side = rotation % 180 !== 0;
      ctx.save();
      ctx.translate(W / 2, H / 2);
      ctx.rotate(rotation * Math.PI / 180);
      const dw = side ? H : W, dh = side ? W : H;
      ctx.drawImage(frame, 0, 0, w, h, -dw / 2, -dh / 2, dw, dh);
      ctx.restore();
    }
    stat.painted++;
    if (lastShown !== vsync) { lastShown = vsync; stat.shown++; }
    if (meta) {
      keep(stat.age, Date.now() - meta.arrival);
      keep(stat.decode, performance.now() - meta.sent);
    }
    watchForChange(frame);
    frame.close();
    if (!on) turnOn();
  }

  function layout() {
    if (!cfg) return;
    const side = rotation % 180 !== 0;
    const w = side ? cfg.height : cfg.width, h = side ? cfg.width : cfg.height;
    canvas.style.aspectRatio = w + ' / ' + h;
    wrap.classList.toggle('wide', w > h);
    // One canvas pixel per screen pixel keeps text as sharp as the monitor
    // allows. Shrinking by more than half in one step skips source pixels and
    // turns small text jagged, so there the browser does the second half.
    const r = canvas.getBoundingClientRect();
    const fit = (r.width || w) * devicePixelRatio / w;
    const scale = Math.min(fit < 0.5 ? fit * 2 : fit, 1);
    const cw = Math.max(1, Math.round(w * scale)), ch = Math.max(1, Math.round(h * scale));
    if (canvas.width !== cw || canvas.height !== ch) {
      canvas.width = cw; canvas.height = ch;
      ctx.imageSmoothingQuality = 'high';
    }
  }
  function turnOn() { on = true; wrap.classList.add('live'); layout(); tickVsync(); changed(); }
  function turnOff() {
    closeDecoder();
    early = null; cfg = null;
    needKey = true;
    while (acks.length) acks.shift()(false);
    dropGesture();
    if (!on) return;
    on = false; wrap.classList.remove('live', 'wide'); changed();
  }
  function tickVsync() { vsync++; if (on) requestAnimationFrame(tickVsync); }

  // ---- touch to picture, measured: the first frame that differs after a press --
  let probe = null, tiny = null, base = null;
  function thumb(frame) {
    if (!tiny) {
      const c = document.createElement('canvas'); c.width = 72; c.height = 156;
      tiny = c.getContext('2d', {willReadFrequently: true});
    }
    tiny.drawImage(frame, 0, 0, 72, 156);
    return tiny.getImageData(0, 0, 72, 156).data;
  }
  let restless = 0;            // when the picture last moved on its own
  function differs(now, was) {
    let moved = 0;
    for (let i = 1; i < now.length; i += 4) if (Math.abs(now[i] - was[i]) > 10) moved++;
    return moved > 20;
  }
  function watchForChange(frame) {
    if (!api.measure) return;
    const t = performance.now(), now = thumb(frame);
    if (probe && t - probe.at > 1500) probe = null;
    if (!probe) {
      if (!base || differs(now, base)) restless = t;
      base = now;
    } else if (differs(now, probe.base)) {
      keep(stat.touch, t - probe.at); probe = null; restless = t;
    }
  }
  // Only from a screen at rest: on a moving one the next frame differs anyway,
  // and the number would be flattering and meaningless.
  function armProbe() {
    const t = performance.now();
    if (probe && t - probe.at > 1500) probe = null;   // nothing changed, no frame came to say so
    if (api.measure && base && !probe && t - restless > 150) probe = {at: t, base};
  }

  // ---- fingers ----------------------------------------------------------------
  const fingers = new Map();  // pointerId -> [u, v]
  let moved = false, moveAt = 0, moveTimer = null, beat = null, pinch = null;
  const at = (ev) => {
    const r = canvas.getBoundingClientRect();
    return [(ev.clientX - r.left) / r.width, (ev.clientY - r.top) / r.height];
  };
  const around = ([x, y], d) => [[x, Math.max(y - d, 0.02)], [x, Math.min(y + d, 0.98)]];
  const contacts = () => pinch ? around(pinch.at, pinch.spread) : [...fingers.values()];
  const touch = (p, c) => send({k: 't', p, c});

  function startBeat() {
    clearInterval(beat);
    beat = setInterval(() => touch(MOVE, contacts()), HEARTBEAT_MS);
  }
  function dropGesture() {            // forget it locally; the phone side is lifted already
    fingers.clear(); pinch = null; finger = null; moved = false;
    clearInterval(beat); clearTimeout(moveTimer); moveTimer = null;
    cancelAnimationFrame(scrollFrame);
  }
  function flushMove() {
    moveTimer = null;
    if (!moved || !fingers.size) return;
    moved = false; moveAt = performance.now();
    touch(MOVE, contacts());
  }
  function onDown(ev) {
    if (ev.pointerType === 'mouse' && ev.button !== 0) return;
    ev.preventDefault();
    if (document.activeElement && document.activeElement !== document.body) document.activeElement.blur();
    if (!on || phoneBusy()) return;
    endScroll();
    canvas.setPointerCapture(ev.pointerId);
    if (fingers.size) { flushMove(); touch(UP, contacts()); }   // one finger becomes two
    if (fingers.size > 1) { dropGesture(); return; }
    fingers.set(ev.pointerId, at(ev));
    armProbe();
    touch(DOWN, contacts());
    startBeat();
    const r = canvas.getBoundingClientRect();
    showDot(ev.clientX - r.left, ev.clientY - r.top, true);
  }
  function onMove(ev) {
    if (!fingers.has(ev.pointerId)) return;
    fingers.set(ev.pointerId, at(ev));
    moved = true;
    const wait = moveAt + MOVE_MS - performance.now();
    if (wait <= 0) flushMove();
    else if (!moveTimer) moveTimer = setTimeout(flushMove, wait);
  }
  function onUp(ev) {
    if (!fingers.has(ev.pointerId)) return;
    if (ev.type === 'pointerup') fingers.set(ev.pointerId, at(ev));
    touch(UP, contacts());
    dropGesture();
    schedulePhoneRefresh();
  }

  // ---- wheel: a finger that follows the wheel -----------------------------------
  // The finger eases toward where the wheel asked, so a notch glides and a
  // trackpad tracks; it lifts at rest, so nothing coasts past what was asked.
  const EASE_MS = 30;          // time to close most of the gap, whatever the monitor's rate
  const SLOP = 0.012;          // about 11pt: iOS ignores a drag shorter than 10
  const REST_MS = 90;
  let finger = null, scrollFrame = 0;
  function onWheel(ev) {
    ev.preventDefault();
    if (!on || fingers.size || phoneBusy()) return;
    const unit = ev.deltaMode === 1 ? 33 : ev.deltaMode === 2 ? 600 : 1;
    const r = canvas.getBoundingClientRect();
    if (ev.ctrlKey) { onPinch(ev, -ev.deltaY * unit); return; }
    if (pinch) return;
    let dx = ev.deltaX * unit, dy = ev.deltaY * unit;
    if (ev.shiftKey && !dx) { dx = dy; dy = 0; }
    if (!finger) {
      const side = Math.abs(dx) > Math.abs(dy);
      const d = side ? dx : dy;
      if (!d) return;
      const [u, v] = at(ev);
      // Start under the pointer so the list under it is the one that scrolls,
      // with room to travel, and never inside an edge strip.
      finger = {side, x: clamp(u, 0.1, 0.9), y: clamp(v, 0.2, 0.8), to: 0, pos: 0, room: 0};
      grab(d);
    }
    finger.to -= (finger.side ? dx / r.width : dy / r.height);
    finger.last = performance.now();
  }
  const clamp = (v, lo, hi) => Math.min(Math.max(v, lo), hi);
  const here = () => finger.side ? [[clamp(finger.x + finger.pos, 0.03, 0.97), finger.y]]
                                 : [[finger.x, clamp(finger.y + finger.pos, 0.05, 0.95)]];
  function grab(d) {
    armProbe();
    touch(DOWN, here());
    finger.to += d > 0 ? -SLOP : SLOP;
    finger.last = finger.stepped = performance.now();
    cancelAnimationFrame(scrollFrame);
    scrollFrame = requestAnimationFrame(scrollStep);
  }
  function scrollStep() {
    if (!finger) return;
    scrollFrame = requestAnimationFrame(scrollStep);
    const now = performance.now(), dt = now - finger.stepped;
    if (dt < MOVE_MS - 1) return;         // a 240Hz monitor must not mean 240 touches a second
    finger.stepped = now;
    const gap = finger.to - finger.pos;
    finger.pos += Math.abs(gap) < 0.0008 ? gap : gap * (1 - Math.exp(-dt / EASE_MS));
    touch(MOVE, here());
    const start = finger.side ? finger.x : finger.y;
    const end = start + finger.pos;
    if (end < 0.06 || end > 0.94) {       // out of glass: lift and take a new grip
      const left = finger.to - finger.pos;
      touch(UP, here());
      const back = end < 0.5 ? 0.8 : 0.2;
      finger[finger.side ? 'x' : 'y'] = back;
      finger.pos = 0; finger.to = left;
      grab(-left);
      return;
    }
    if (finger.pos === finger.to && now - finger.last > REST_MS) endScroll();
  }
  function endScroll() {
    cancelAnimationFrame(scrollFrame);
    if (pinch) endPinch();
    if (!finger) return;
    touch(UP, here());
    finger = null;
    schedulePhoneRefresh();
  }

  // ---- ctrl+wheel (and a trackpad pinch, which browsers report as one) ------------
  // Both fingers stay near the pointer, or one of them lands on a neighbouring
  // panel (Maps' bottom sheet) and the pinch turns into a pan. At the end of
  // that range they lift, and the next notch takes a new grip.
  const PINCH_NEAR = 0.03, PINCH_FAR = 0.13;
  function onPinch(ev, d) {
    if (finger) endScroll();
    if (!pinch) {
      pinch = {at: [clamp(at(ev)[0], 0.05, 0.95), clamp(at(ev)[1], 0.15, 0.85)],
               spread: d > 0 ? 0.04 : 0.12};
      touch(DOWN, contacts());
    }
    pinch.spread = clamp(pinch.spread * Math.exp(d / 400), PINCH_NEAR, PINCH_FAR);
    touch(MOVE, contacts());
    if (pinch.spread === PINCH_NEAR || pinch.spread === PINCH_FAR) { endPinch(); return; }
    clearTimeout(pinch.timer);
    pinch.timer = setTimeout(endPinch, 180);
  }
  function endPinch() {
    if (!pinch) return;
    clearTimeout(pinch.timer);
    touch(UP, contacts());
    pinch = null;
  }

  // ---- scripted drag for the gesture buttons (coordinates 0..1) --------------------
  async function swipe(x1, y1, x2, y2, seconds) {
    if (!on || fingers.size) return false;
    endScroll();
    const t0 = performance.now(), ms = seconds * 1000;
    touch(DOWN, [[x1, y1]]);
    for (;;) {
      await new Promise(requestAnimationFrame);
      const f = Math.min((performance.now() - t0) / ms, 1);
      touch(MOVE, [[x1 + (x2 - x1) * f, y1 + (y2 - y1) * f]]);
      if (f >= 1) break;
    }
    return touch(UP, [[x2, y2]]);
  }

  // ---- keys ---------------------------------------------------------------------
  const TYPEABLE = /^[\x20-\x7e\n\t\b]+$/;
  const answered = (sent) => sent ? new Promise(done => acks.push(done)) : Promise.resolve(false);
  const canType = (text) => on && !!cfg && cfg.keys && TYPEABLE.test(text);
  async function text(s) {
    for (let i = 0; i < s.length; i += 200)
      if (!await answered(send({k: 's', s: s.slice(i, i + 200)}))) return false;
    return true;
  }
  const key = (name, mods) => answered(send({k: 'key', n: WDA_KEYS[name] || name, m: mods || []}));
  const button = (name) => on && send({k: 'b', n: name});

  // ---- overlay ------------------------------------------------------------------
  let box = null, was = null;
  const ms = (v) => v == null ? '–' : v.toFixed(0) + ' ms';
  function drawStats() {
    if (!box || box.hidden) return;
    const now = performance.now(), s = stat.server;
    const span = was ? (now - was.at) / 1000 : 1;
    const shown = was ? (stat.shown - was.shown) / span : 0;
    was = {at: now, shown: stat.shown};
    const lines = on ? [
      `${shown.toFixed(0)} fps shown · ${s.fps ?? '–'} received`,
      `frame age ${ms(pct(stat.age.slice(-120), .5))} · p95 ${ms(pct(stat.age.slice(-120), .95))}`,
      `touch to picture ${ms(pct(stat.touch.slice(-10), .5))}`,
      `${s.mbps ?? '–'} Mbit/s · dropped ${(s.dropped || 0) + stat.superseded}`,
      `SideTap ${s.cpu ?? '–'}% of a core · ${s.mem ?? '–'} MB`,
    ] : [`Standard stream (real-time is ${stat.state})`, stat.reason || given || ''];
    box.textContent = lines.join('\n');
  }

  function init(opts) {
    canvas = opts.canvas; wrap = opts.wrap; box = opts.box; changed = opts.changed;
    ctx = canvas.getContext('2d', {alpha: false, desynchronized: true});
    if (!('VideoDecoder' in window)) { given = stat.reason = 'this browser has no WebCodecs'; return; }
    canvas.addEventListener('pointerdown', onDown);
    canvas.addEventListener('onpointerrawupdate' in window ? 'pointerrawupdate' : 'pointermove', onMove);
    canvas.addEventListener('pointerup', onUp);
    canvas.addEventListener('pointercancel', onUp);
    canvas.addEventListener('wheel', onWheel, {passive: false});
    canvas.addEventListener('contextmenu', ev => ev.preventDefault());
    new ResizeObserver(layout).observe(canvas);
    document.addEventListener('visibilitychange', () => document.hidden ? disconnect() : connect());
    window.addEventListener('blur', () => { if (fingers.size) { touch(UP, contacts()); dropGesture(); } });
    setInterval(drawStats, 1000);
    wanted = true;
    connect();
  }

  const api = {
    init, canType, text, key, button, swipe, stat, pct, drawStats,
    measure: false,
    get on() { return on; },
    get resting() { return !!base && !probe && performance.now() - restless > 300; },
    get state() { return stat.state; },
    get reason() { return given || stat.reason; },
  };
  return api;
})();
