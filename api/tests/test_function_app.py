"""Tests for the contact and application endpoints. Storage and email are faked."""

import base64
import json
import os
import sys

import azure.functions as func
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import function_app as fa  # noqa: E402

PDF = b'%PDF-1.4 test file'
DOCX = b'PK\x03\x04 fake docx'
PROD_HOST = {'x-forwarded-host': 'imkan.ai'}
REAL_SITEVERIFY = fa._siteverify  # kept before the autouse fixture fakes it


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    saved, emails = [], []
    monkeypatch.setattr(fa, 'save_entity', lambda table, entity: saved.append((table, dict(entity))))
    monkeypatch.setattr(
        fa, '_send_email',
        lambda subject, plain, html_body, recipients, reply_to=None, attachments=None: (
            emails.append({'subject': subject, 'recipients': recipients, 'attachments': attachments}) or True
        ),
    )
    for name in ('FORMS_TEST_MODE', 'FORMS_TEST_RECIPIENTS', 'CONTACT_NOTIFICATION_RECIPIENTS',
                 'FORMS_RATE_LIMIT', 'FORMS_RATE_WINDOW_SECONDS', 'FORMS_BLOCKED_EMAILS',
                 'TURNSTILE_SECRET_KEY'):
        monkeypatch.delenv(name, raising=False)
    # The spam filter has its own tests below; the other tests check the rest of the flow.
    monkeypatch.setenv('FORMS_SPAM_FILTER', '0')
    fa.reset_rate_limits()

    def no_network(secret, token, ip):
        raise AssertionError('a test reached Cloudflare without faking _siteverify')
    monkeypatch.setattr(fa, '_siteverify', no_network)
    return saved, emails


def json_request(path, body, headers=None, method='POST'):
    h = {'content-type': 'application/json', 'x-forwarded-for': '203.0.113.7', **PROD_HOST, **(headers or {})}
    return func.HttpRequest(method=method, url=f'https://imkan.ai/api/{path}', headers=h,
                            body=json.dumps(body).encode())


def multipart_request(path, fields, files=None, headers=None):
    boundary = 'testboundary123'
    parts = []
    for name, value in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
    for name, (filename, data, ctype) in (files or {}).items():
        parts.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"; filename="{filename}"\r\n'
            f'Content-Type: {ctype}\r\n\r\n'.encode() + data + b'\r\n'
        )
    parts.append(f'--{boundary}--\r\n'.encode())
    h = {'content-type': f'multipart/form-data; boundary={boundary}', 'x-forwarded-for': '203.0.113.7',
         **PROD_HOST, **(headers or {})}
    return func.HttpRequest(method='POST', url=f'https://imkan.ai/api/{path}', headers=h, body=b''.join(parts))


CONTACT = {'firstName': 'Ada', 'lastName': 'Lovelace', 'phone': '+966500000000',
           'email': 'ada@example.com', 'message': 'Hello'}


def body(resp):
    return json.loads(resp.get_body())


# ---------------- contact ----------------

def test_contact_json_still_works(fakes):
    saved, emails = fakes
    resp = fa.handle_contact(json_request('contact', CONTACT))
    assert resp.status_code == 200
    assert body(resp)['success'] is True and body(resp)['testMode'] is False
    assert saved[0][0] == 'contactsubmissions'
    assert saved[0][1]['email'] == 'ada@example.com'
    assert emails[0]['recipients'] == ['felipe@imkan.ai']


def test_contact_multipart_from_new_site(fakes):
    saved, _ = fakes
    resp = fa.handle_contact(multipart_request('contact', CONTACT))
    assert resp.status_code == 200
    assert saved[0][1]['firstName'] == 'Ada'


def test_contact_missing_fields():
    resp = fa.handle_contact(json_request('contact', {**CONTACT, 'phone': ''}))
    assert resp.status_code == 400
    assert body(resp)['error'] == 'Missing required fields'


def test_contact_bad_email():
    resp = fa.handle_contact(json_request('contact', {**CONTACT, 'email': 'nope'}))
    assert resp.status_code == 400


def test_contact_field_too_long():
    resp = fa.handle_contact(json_request('contact', {**CONTACT, 'message': 'x' * 5001}))
    assert resp.status_code == 400


def test_contact_invalid_json():
    req = func.HttpRequest(method='POST', url='https://imkan.ai/api/contact',
                           headers={'content-type': 'application/json', **PROD_HOST}, body=b'{bad')
    assert fa.handle_contact(req).status_code == 400


def test_options_and_get():
    assert fa.handle_contact(json_request('contact', {}, method='OPTIONS')).status_code == 200
    assert fa.handle_contact(json_request('contact', {}, method='GET')).status_code == 405


def test_honeypot_discards_without_saving(fakes):
    saved, emails = fakes
    resp = fa.handle_contact(multipart_request('contact', {**CONTACT, 'company_website': 'spam.example'}))
    assert resp.status_code == 200
    assert saved == [] and emails == []


def test_rate_limit(monkeypatch):
    monkeypatch.setenv('FORMS_RATE_LIMIT', '2')
    assert fa.handle_contact(json_request('contact', CONTACT)).status_code == 200
    assert fa.handle_contact(json_request('contact', CONTACT)).status_code == 200
    assert fa.handle_contact(json_request('contact', CONTACT)).status_code == 429
    other_ip = json_request('contact', CONTACT, headers={'x-forwarded-for': '198.51.100.1:443'})
    assert fa.handle_contact(other_ip).status_code == 200


def test_server_error_hides_details(monkeypatch):
    def boom(table, entity):
        raise RuntimeError('secret connection detail')
    monkeypatch.setattr(fa, 'save_entity', boom)
    resp = fa.handle_contact(json_request('contact', CONTACT))
    assert resp.status_code == 500
    assert 'secret' not in resp.get_body().decode()


# ---------------- test mode ----------------

@pytest.mark.parametrize('host,expected', [
    ('imkan.ai', False),
    ('www.imkan.ai', False),
    ('nice-bush-0890c9503.5.azurestaticapps.net', False),
    ('nice-bush-0890c9503-25.westeurope.5.azurestaticapps.net', True),
    ('localhost', True),
])
def test_test_mode_by_host(fakes, host, expected):
    saved, _ = fakes
    resp = fa.handle_contact(json_request('contact', CONTACT, headers={'x-forwarded-host': host}))
    assert body(resp)['testMode'] is expected
    assert saved[0][0] == ('contactsubmissionstest' if expected else 'contactsubmissions')


def test_test_mode_uses_test_recipients_only(fakes, monkeypatch):
    _, emails = fakes
    monkeypatch.setenv('FORMS_TEST_MODE', '1')
    monkeypatch.setenv('FORMS_TEST_RECIPIENTS', 'qa@example.com')
    fa.handle_contact(json_request('contact', CONTACT))
    assert emails[0]['recipients'] == ['qa@example.com']
    assert emails[0]['subject'].startswith('[TEST]')


def test_test_mode_without_recipients_sends_to_nobody(monkeypatch):
    monkeypatch.setenv('FORMS_TEST_MODE', '1')
    assert fa._notification_recipients(True) == []


def test_force_production_mode(fakes, monkeypatch):
    saved, _ = fakes
    monkeypatch.setenv('FORMS_TEST_MODE', '0')
    fa.handle_contact(json_request('contact', CONTACT, headers={'x-forwarded-host': 'localhost'}))
    assert saved[0][0] == 'contactsubmissions'


# ---------------- apply ----------------

APPLY = {'jobTitle': 'Data Scientist', 'email': 'ada@example.com', 'firstName': 'Ada'}


def test_apply_multipart_upload(fakes):
    saved, emails = fakes
    resp = fa.handle_apply(multipart_request('apply', APPLY, {'cv': ('cv.pdf', PDF, 'application/pdf')}))
    assert resp.status_code == 200, body(resp)
    entity = saved[0][1]
    assert saved[0][0] == 'jobapplications'
    assert entity['cvFileName'] == 'cv.pdf' and entity['cvContentType'] == 'application/pdf'
    assert base64.b64decode(emails[0]['attachments'][0]['contentInBase64']) == PDF


def test_apply_json_base64_still_works(fakes):
    saved, _ = fakes
    req = json_request('apply', {**APPLY, 'cvBase64': base64.b64encode(DOCX).decode(),
                                 'cvFileName': 'cv.docx', 'cvContentType': 'application/octet-stream'})
    resp = fa.handle_apply(req)
    assert resp.status_code == 200
    assert saved[0][1]['cvContentType'].endswith('wordprocessingml.document')


def test_apply_requires_cv():
    assert fa.handle_apply(multipart_request('apply', APPLY)).status_code == 400


def test_apply_rejects_wrong_extension():
    resp = fa.handle_apply(multipart_request('apply', APPLY, {'cv': ('cv.exe', PDF, 'application/pdf')}))
    assert resp.status_code == 400


def test_apply_rejects_mismatched_content():
    resp = fa.handle_apply(multipart_request('apply', APPLY, {'cv': ('cv.pdf', b'MZ not a pdf', 'application/pdf')}))
    assert resp.status_code == 400
    assert 'does not match' in body(resp)['error']


def test_apply_rejects_oversized_cv():
    big = PDF + b'0' * (fa.MAX_CV_BYTES + 1)
    resp = fa.handle_apply(multipart_request('apply', APPLY, {'cv': ('cv.pdf', big, 'application/pdf')}))
    assert resp.status_code == 400
    assert '5 MB' in body(resp)['error']


def test_apply_strips_path_from_filename(fakes):
    saved, _ = fakes
    fa.handle_apply(multipart_request('apply', APPLY, {'cv': ('../../evil/cv.pdf', PDF, 'application/pdf')}))
    assert saved[0][1]['cvFileName'] == 'cv.pdf'
    # Windows-style paths arrive through the JSON route unescaped.
    saved.clear()
    fa.handle_apply(json_request('apply', {**APPLY, 'cvBase64': base64.b64encode(PDF).decode(),
                                           'cvFileName': 'C:\\Users\\x\\cv.pdf'}))
    assert saved[0][1]['cvFileName'] == 'cv.pdf'


def test_apply_requires_job_title():
    resp = fa.handle_apply(multipart_request('apply', {**APPLY, 'jobTitle': ''},
                                             {'cv': ('cv.pdf', PDF, 'application/pdf')}))
    assert resp.status_code == 400


# ---------------- spam filter ----------------

HUMAN = {**CONTACT, 'fill_ms': '24000'}
BOT = {**CONTACT, 'lastName': 'kHtQwPzLmR', 'phone': '512345678', 'fill_ms': '24000'}


@pytest.fixture
def spam_filter_on(monkeypatch):
    monkeypatch.delenv('FORMS_SPAM_FILTER', raising=False)  # on by default


def test_spam_filter_passes_a_person(fakes, spam_filter_on):
    saved, emails = fakes
    resp = fa.handle_contact(multipart_request('contact', HUMAN))
    assert body(resp)['emailed'] is True
    entity = saved[0][1]
    assert entity['PartitionKey'] == 'contact' and 'spamReasons' not in entity
    assert entity['fillMs'] == '24000'
    assert len(emails) == 1


@pytest.mark.parametrize('fields,reason', [
    ({**HUMAN, 'fill_ms': ''}, 'no-timing'),
    ({**HUMAN, 'fill_ms': '800'}, 'too-fast'),
    ({**HUMAN, 'fill_ms': 'soon'}, 'bad-timing'),
    (BOT, 'generated-name'),
])
def test_spam_filter_flags_contact(fakes, spam_filter_on, fields, reason):
    saved, emails = fakes
    resp = fa.handle_contact(multipart_request('contact', fields))
    assert resp.status_code == 200
    data = body(resp)
    assert data['success'] is True and data['emailed'] is False
    table, entity = saved[0]
    assert table == 'contactsubmissions'
    assert entity['PartitionKey'] == 'suspect'
    assert reason in entity['spamReasons'].split(',')
    assert emails == []


def test_spam_filter_flags_json_body(fakes, spam_filter_on):
    saved, emails = fakes
    fa.handle_contact(json_request('contact', HUMAN))
    assert saved[0][1]['spamReasons'] == 'json-body'
    assert emails == []


@pytest.mark.parametrize('last,phone', [
    ('McDonald', '512345678'),       # one capital inside
    ('De La Cruz', '512345678'),     # several words
    ('kHtQwPzLmR', '+966512345678'),  # phone with country code
    ('kHtQwPzLmR', '0512345678'),    # ten digits
    ('ALJOHANI', '512345678'),       # all capitals
])
def test_spam_filter_name_rule_spares_real_shapes(fakes, spam_filter_on, last, phone):
    saved, emails = fakes
    fa.handle_contact(multipart_request('contact', {**HUMAN, 'lastName': last, 'phone': phone}))
    assert saved[0][1]['PartitionKey'] == 'contact'
    assert len(emails) == 1


def test_spam_filter_flags_application_without_timing(fakes, spam_filter_on):
    saved, emails = fakes
    resp = fa.handle_apply(multipart_request('apply', APPLY, {'cv': ('cv.pdf', PDF, 'application/pdf')}))
    assert body(resp)['success'] is True and body(resp)['emailed'] is False
    assert saved[0][0] == 'jobapplications'
    assert saved[0][1]['PartitionKey'] == 'suspect'
    assert saved[0][1]['spamReasons'] == 'no-timing'
    assert emails == []


def test_spam_filter_passes_application_from_the_site(fakes, spam_filter_on):
    saved, emails = fakes
    fa.handle_apply(multipart_request('apply', {**APPLY, 'fill_ms': '90000'},
                                      {'cv': ('cv.pdf', PDF, 'application/pdf')}))
    assert saved[0][1]['PartitionKey'] == 'application'
    assert len(emails) == 1


def test_spam_filter_keeps_test_mode_table(fakes, spam_filter_on):
    saved, _ = fakes
    fa.handle_contact(multipart_request('contact', BOT, headers={'x-forwarded-host': 'localhost'}))
    assert saved[0][0] == 'contactsubmissionstest'
    assert saved[0][1]['PartitionKey'] == 'suspect'


def test_spam_filter_can_be_switched_off(fakes, monkeypatch):
    saved, emails = fakes
    monkeypatch.setenv('FORMS_SPAM_FILTER', '0')
    fa.handle_contact(multipart_request('contact', BOT))
    assert saved[0][1]['PartitionKey'] == 'contact'
    assert len(emails) == 1


def test_timing_field_length_is_limited():
    resp = fa.handle_contact(multipart_request('contact', {**HUMAN, 'fill_ms': '9' * 21}))
    assert resp.status_code == 400


@pytest.mark.parametrize('entry', [
    'Ada@Example.com',
    'sha256:' + __import__('hashlib').sha256(b'ada@example.com').hexdigest(),
])
def test_blocked_email_is_held_back(fakes, spam_filter_on, monkeypatch, entry):
    saved, emails = fakes
    monkeypatch.setenv('FORMS_BLOCKED_EMAILS', f'other@example.org, {entry}')
    resp = fa.handle_contact(multipart_request('contact', {**HUMAN, 'email': ' ADA@example.com'}))
    assert body(resp)['success'] is True and body(resp)['emailed'] is False
    assert saved[0][1]['PartitionKey'] == 'suspect'
    assert saved[0][1]['spamReasons'] == 'blocked-email'
    assert emails == []


def test_blocked_email_applies_to_applications(fakes, spam_filter_on, monkeypatch):
    saved, emails = fakes
    monkeypatch.setenv('FORMS_BLOCKED_EMAILS', 'ada@example.com')
    fa.handle_apply(multipart_request('apply', {**APPLY, 'fill_ms': '90000'},
                                      {'cv': ('cv.pdf', PDF, 'application/pdf')}))
    assert saved[0][1]['spamReasons'] == 'blocked-email'
    assert emails == []


def test_other_emails_pass_the_blocklist(fakes, spam_filter_on, monkeypatch):
    saved, emails = fakes
    monkeypatch.setenv('FORMS_BLOCKED_EMAILS', 'someone@example.org')
    fa.handle_contact(multipart_request('contact', HUMAN))
    assert saved[0][1]['PartitionKey'] == 'contact'
    assert len(emails) == 1


# ---------------- Turnstile ----------------

TOKEN = 'XXXX.DUMMY.TOKEN.XXXX'


@pytest.fixture
def cloudflare(monkeypatch):
    """Fake siteverify: answers with `reply` (or raises it) and records the calls."""
    state = {'reply': {'success': True}, 'calls': []}

    def fake(secret, token, ip):
        state['calls'].append({'secret': secret, 'token': token, 'ip': ip})
        if isinstance(state['reply'], Exception):
            raise state['reply']
        return state['reply']
    monkeypatch.setattr(fa, '_siteverify', fake)
    return state


@pytest.fixture
def live_secret(monkeypatch, spam_filter_on):
    monkeypatch.setenv('TURNSTILE_SECRET_KEY', 'live-secret-for-tests')


def test_turnstile_skipped_without_a_secret(fakes, spam_filter_on, cloudflare):
    saved, emails = fakes
    fa.handle_contact(multipart_request('contact', HUMAN))
    assert saved[0][1]['turnstile'] == 'skipped' and saved[0][1]['PartitionKey'] == 'contact'
    assert cloudflare['calls'] == [] and len(emails) == 1


def test_turnstile_pass(fakes, live_secret, cloudflare):
    saved, emails = fakes
    fa.handle_contact(multipart_request('contact', {**HUMAN, 'cf-turnstile-response': TOKEN}))
    assert cloudflare['calls'] == [{'secret': 'live-secret-for-tests', 'token': TOKEN, 'ip': '203.0.113.7'}]
    assert saved[0][1]['turnstile'] == 'ok' and saved[0][1]['PartitionKey'] == 'contact'
    assert len(emails) == 1


def test_turnstile_failure_is_held_back(fakes, live_secret, cloudflare):
    saved, emails = fakes
    cloudflare['reply'] = {'success': False, 'error-codes': ['invalid-input-response']}
    resp = fa.handle_contact(multipart_request('contact', {**HUMAN, 'cf-turnstile-response': 'forged'}))
    assert body(resp)['success'] is True and body(resp)['emailed'] is False
    assert saved[0][1]['PartitionKey'] == 'suspect'
    assert saved[0][1]['spamReasons'] == 'turnstile-failed'
    assert emails == []


def test_turnstile_missing_token_is_held_back_without_a_call(fakes, live_secret, cloudflare):
    saved, emails = fakes
    fa.handle_contact(multipart_request('contact', HUMAN))
    assert cloudflare['calls'] == []
    assert saved[0][1]['spamReasons'] == 'turnstile-failed'
    assert emails == []


def test_turnstile_outage_lets_the_lead_through(fakes, live_secret, cloudflare):
    saved, emails = fakes
    cloudflare['reply'] = fa.urllib.error.URLError('down')
    fa.handle_contact(multipart_request('contact', {**HUMAN, 'cf-turnstile-response': TOKEN}))
    assert saved[0][1]['turnstile'] == 'unavailable' and saved[0][1]['PartitionKey'] == 'contact'
    assert len(emails) == 1


def test_turnstile_on_applications(fakes, live_secret, cloudflare):
    saved, emails = fakes
    cloudflare['reply'] = {'success': False, 'error-codes': ['timeout-or-duplicate']}
    fa.handle_apply(multipart_request('apply', {**APPLY, 'fill_ms': '90000', 'cf-turnstile-response': TOKEN},
                                      {'cv': ('cv.pdf', PDF, 'application/pdf')}))
    assert saved[0][1]['spamReasons'] == 'turnstile-failed'
    assert emails == []


def test_turnstile_test_mode_uses_the_test_secret(fakes, live_secret, cloudflare):
    saved, _ = fakes
    preview = {'x-forwarded-host': 'nice-bush-0890c9503-44.westeurope.2.azurestaticapps.net'}
    fa.handle_contact(multipart_request('contact', {**HUMAN, 'cf-turnstile-response': TOKEN}, headers=preview))
    assert cloudflare['calls'][0]['secret'] == fa.TURNSTILE_TEST_SECRET
    assert saved[0][0] == 'contactsubmissionstest' and saved[0][1]['turnstile'] == 'ok'


def test_turnstile_test_mode_without_token_is_skipped(fakes, live_secret, cloudflare):
    saved, _ = fakes
    fa.handle_contact(multipart_request('contact', HUMAN, headers={'x-forwarded-host': 'localhost'}))
    assert cloudflare['calls'] == []
    assert saved[0][1]['turnstile'] == 'skipped' and saved[0][1]['PartitionKey'] == 'contact'


def test_turnstile_off_with_the_spam_filter(fakes, monkeypatch, cloudflare):
    saved, emails = fakes
    monkeypatch.setenv('TURNSTILE_SECRET_KEY', 'live-secret-for-tests')  # FORMS_SPAM_FILTER=0 from the fixture
    fa.handle_contact(multipart_request('contact', HUMAN))
    assert cloudflare['calls'] == [] and saved[0][1]['turnstile'] == 'skipped'
    assert len(emails) == 1


def test_turnstile_token_length_is_limited():
    resp = fa.handle_contact(multipart_request('contact', {**HUMAN, 'cf-turnstile-response': 'x' * 2049}))
    assert resp.status_code == 400


def test_siteverify_request_shape(monkeypatch):
    seen = {}

    class Reply:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"success": true}'

    def fake_urlopen(request, timeout):
        seen['url'], seen['timeout'] = request.full_url, timeout
        seen['body'] = dict(fa.urllib.parse.parse_qsl(request.data.decode()))
        return Reply()
    monkeypatch.setattr(fa.urllib.request, 'urlopen', fake_urlopen)
    assert REAL_SITEVERIFY('s3cret', TOKEN, '203.0.113.7') == {'success': True}
    assert seen['url'] == fa.TURNSTILE_VERIFY_URL and seen['timeout'] == fa.TURNSTILE_TIMEOUT_SECONDS
    assert seen['body']['secret'] == 's3cret' and seen['body']['response'] == TOKEN
    assert seen['body']['remoteip'] == '203.0.113.7' and len(seen['body']['idempotency_key']) == 36
    seen.clear()
    REAL_SITEVERIFY('s3cret', TOKEN, 'unknown')
    assert 'remoteip' not in seen['body']
