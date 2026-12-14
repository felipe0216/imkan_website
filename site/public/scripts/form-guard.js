// Spam guard for the site's forms: when a form is sent, its hidden fill_ms field gets how long the page has been
// open (milliseconds). Runs in the capture phase, so the value is in place before the kit's form handler
// (system.js) reads the form with new FormData. The API holds back, without emailing, submissions where it is
// missing or under 3 seconds (api/function_app.py, spam_reasons). Nothing is shown to the visitor.
for (const input of document.querySelectorAll('form input[name="fill_ms"]')) {
  input.form.addEventListener('submit', () => { input.value = String(Math.round(performance.now())); }, { capture: true });
}
