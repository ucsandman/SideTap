// Copy buttons. Says so when the browser refuses, instead of claiming "Copied".
document.querySelectorAll('[data-copy]').forEach(btn => {
  const label = btn.textContent;
  btn.setAttribute('aria-live', 'polite');
  btn.addEventListener('click', async () => {
    const src = document.getElementById(btn.dataset.copy);
    try {
      await navigator.clipboard.writeText(src.textContent.trim());
      btn.textContent = 'Copied';
    } catch {
      getSelection().selectAllChildren(src);
      btn.textContent = 'Press Ctrl+C';
    }
    setTimeout(() => { btn.textContent = label; }, 1800);
  });
});

// The STOP button on the homepage swaps two real screenshots.
const stop = document.getElementById('stop');
if (stop) stop.addEventListener('click', () => {
  const on = stop.getAttribute('aria-pressed') !== 'true';
  stop.setAttribute('aria-pressed', String(on));
  stop.textContent = on ? 'RESUME' : 'STOP';
  document.getElementById('shot-run').hidden = on;
  document.getElementById('shot-stop').hidden = !on;
  document.getElementById('stop-note').textContent = on
    ? 'Stopped. Nothing can tap or type until you resume. You keep the picture.'
    : 'Running. You and your agent can both tap and type.';
});

// Pro waitlist
const form = document.getElementById('wl-form');
if (form) form.addEventListener('submit', async e => {
  e.preventDefault();
  const msg = document.getElementById('wl-msg');
  const btn = form.querySelector('button');
  btn.disabled = true;
  msg.className = 'wl-msg';
  msg.textContent = 'Adding you…';
  try {
    const r = await fetch('/api/waitlist', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ email: form.elements.email.value.trim() }),
    });
    if (!r.ok) throw new Error(r.status);
    msg.className = 'wl-msg ok';
    msg.textContent = 'You are on the list. One email when Pro ships.';
    form.reset();
  } catch {
    msg.className = 'wl-msg err';
    msg.innerHTML = 'That did not go through. Email <a href="mailto:wes@practicalsystems.io?subject=SideTap%20Pro%20waitlist">wes@practicalsystems.io</a> instead.';
  }
  btn.disabled = false;
});
