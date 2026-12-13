// Spam guard for the site's forms (D-036, D-037).
// 1. fill_ms: when a form is sent, its hidden fill_ms field gets how long the page has been open (milliseconds).
//    The API holds back, without emailing, submissions where it is missing or under 3 seconds.
// 2. Cloudflare Turnstile: the first time a visitor focuses a form, Cloudflare's script is loaded and a check is
//    rendered into the form's [data-turnstile] box. It stays invisible and out of the layout (--quiet) unless
//    Cloudflare wants an interaction (appearance: interaction-only). Its token travels in the hidden cf-turnstile-response field it adds to the form.
//    If a form is sent before a token is ready, the send is held until Turnstile answers (at most WAIT_MS), then
//    sent again; the server decides what to do with a missing or failed token. Nothing loads for visitors who
//    never touch a form, and nothing loads when the box has no site key.
// Both run in the capture phase, so they act before the kit's form handler (system.js) reads the form with new FormData.
const SCRIPT = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit&onload=imkanTurnstileLoaded';
// Cloudflare's published always-pass test key: previews and local runs never use the real key.
const TEST_KEY = '1x00000000000000000000AA';
const LIVE_HOSTS = ['imkan.ai', 'www.imkan.ai'];
const WAIT_MS = 8000;

let loading = null;
const loadTurnstile = () => loading ??= new Promise((resolve, reject) => {
  window.imkanTurnstileLoaded = () => resolve(window.turnstile);
  const script = document.createElement('script');
  script.src = SCRIPT;
  script.async = true;
  script.onerror = () => reject(new Error('Turnstile did not load'));
  document.head.append(script);
});

for (const form of document.querySelectorAll('form')) {
  const timing = form.querySelector('input[name="fill_ms"]');
  const box = form.querySelector('[data-turnstile]');
  const liveKey = box ? (box.dataset.sitekey || '').trim() : '';
  const key = !box ? '' : LIVE_HOSTS.includes(location.hostname) ? liveKey : TEST_KEY;
  if (!timing && !key) continue;

  let state = 'idle'; // idle | loading | ready | failed
  let widget = null;
  let token = '';
  let used = false;
  let holding = false;
  let pass = false;
  let timer = 0;

  const release = () => {
    if (!holding) return;
    holding = false;
    clearTimeout(timer);
    pass = true;
    form.requestSubmit();
  };

  const start = () => {
    if (!key || state !== 'idle') return;
    state = 'loading';
    loadTurnstile().then((turnstile) => {
      widget = turnstile.render(box, {
        sitekey: key,
        theme: document.documentElement.dataset.theme === 'dark' ? 'dark' : 'light',
        appearance: 'interaction-only',
        size: 'flexible',
        callback: (t) => { token = t; used = false; release(); },
        'expired-callback': () => { token = ''; },
        'error-callback': () => { token = ''; box.classList.remove('form__turnstile--quiet'); release(); },
        // Cloudflare wants an interaction: give the box its place in the form so the check can be seen
        'before-interactive-callback': () => box.classList.remove('form__turnstile--quiet'),
      });
      state = 'ready';
    }).catch(() => { state = 'failed'; release(); });
  };

  if (key) form.addEventListener('focusin', start);

  form.addEventListener('submit', (e) => {
    if (timing) timing.value = String(Math.round(performance.now()));
    if (!key || state === 'failed') return;
    if (pass) { pass = false; if (token) used = true; return; }
    if (token && !used) { used = true; return; }
    // No fresh token yet: hold this send and send again once Turnstile answers.
    e.preventDefault();
    e.stopImmediatePropagation();
    if (holding) return;
    holding = true;
    if (state === 'ready' && used && widget !== null) { token = ''; used = false; window.turnstile.reset(widget); }
    start();
    timer = setTimeout(release, WAIT_MS);
  }, { capture: true });
}
