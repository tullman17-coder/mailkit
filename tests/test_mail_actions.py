"""Mail actions never use production transports in these tests."""
from email import policy
from email.parser import BytesParser
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from mailkit.api.routes import dispatch
from mailkit.config import AccountConfig, AppConfig
from mailkit.errors import UsageError


def app_for(original):
    provider = Mock()
    provider.send.return_value = '<sent@example.test>'
    config = AppConfig(accounts={key: AccountConfig(id=key, address=key+'@example.test')
                                for key in ('work', 'other')})
    runtime = SimpleNamespace(config=config, store=SimpleNamespace(get_message=lambda _: original),
                              provider_for=Mock(return_value=(provider, None, None)))
    return SimpleNamespace(runtime=runtime), provider


def original():
    return {'id': 'original', 'account_id': 'work', 'mailbox': 'INBOX', 'native_id': '7',
            'from': [{'address': 'noreply@example.test'}],
            'reply_to': [{'address': 'support@example.test'}],
            'subject': 'Question', 'message_id': 'original@example.test', 'references': ['root@example.test']}


def test_reply_prefers_reply_to_and_keeps_thread():
    app, provider = app_for(original())
    dispatch(app, 'POST', '/v1/reply', {}, {'id': 'original', 'body': 'Answer'}, None)
    sent = provider.send.call_args.args
    assert sent[:2] == ('work@example.test', ['support@example.test'])
    mime = BytesParser(policy=policy.default).parsebytes(sent[2])
    assert str(mime['In-Reply-To']) == '<original@example.test>'
    assert str(mime['References']) == '<root@example.test> <original@example.test>'


@pytest.mark.parametrize('overrides', [
    {'account': 'other'},
    {'to': []},
    {'to': ['bad\r\nBcc: stolen@example.test']},
    {'to': ['not-an-address']},
])
def test_reply_rejects_wrong_account_or_invalid_recipients(overrides):
    app, provider = app_for(original())
    with pytest.raises(UsageError):
        dispatch(app, 'POST', '/v1/reply', {}, {'id': 'original', 'body': 'Answer', **overrides}, None)
    provider.send.assert_not_called()
    provider.set_flags.assert_not_called()


def test_mailbox_discovery_quotes_empty_reference_name():
    from mailkit.providers.imap_smtp import ImapSmtpProvider
    provider = ImapSmtpProvider(AccountConfig(id='work', address='work@example.test'), {})
    client = Mock()
    def list_boxes(reference, pattern):
        return ('OK', [rb'(\HasNoChildren \Drafts) "/" "Drafts"']) if reference == '\"\"' else ('BAD', [])
    client.list.side_effect = client.lsub.side_effect = list_boxes
    provider._client = lambda: client
    assert any(box.role == 'drafts' and box.name == 'Drafts' for box in provider.list_mailboxes())


def test_dotted_imap_hierarchy_has_drafts_role():
    from mailkit.folders import parse_list_line
    box = parse_list_line(rb'(\HasNoChildren) "." "INBOX.Drafts"')
    assert (box.name, box.role) == ('INBOX.Drafts', 'drafts')


def test_save_reply_draft_uses_original_account_without_sending(tmp_path):
    from mailkit.db import Store
    app, provider = app_for(original())
    app.runtime.store = Store(tmp_path)
    from mailkit.parser import parse_rfc822
    message = parse_rfc822(b'From: sender@example.test\r\nReply-To: support@example.test\r\n'
                          b'Message-ID: <original@example.test>\r\nSubject: Question\r\n\r\nQuestion',
                          account_id='work', provider_id='imap', mailbox='INBOX', uid=7, uidvalidity=1)
    app.runtime.store.upsert_message(message)
    provider.save_draft.return_value = {'account_id': 'work', 'mailbox': 'Drafts', 'uid': 8,
                                       'message_id': 'draft@example.test', 'id': 'draft-id'}
    payload = {'id': message.id, 'body': 'Answer for Tom to review', 'draft': True}
    result = dispatch(app, 'POST', '/v1/reply', {}, payload, None)['data']
    assert result['status'] == 'draft_saved'
    assert result['account_id'] == 'work' and result['mailbox'] == 'Drafts'
    mime = BytesParser(policy=policy.default).parsebytes(provider.save_draft.call_args.args[0])
    assert str(mime['To']) == 'support@example.test'
    assert str(mime['In-Reply-To']) == '<original@example.test>'
    assert 'Answer for Tom to review' in mime.get_content()
    provider.send.assert_not_called()
    provider.set_flags.assert_not_called()
    second = dispatch(app, 'POST', '/v1/reply', {}, payload, None)['data']
    assert second['status'] == 'draft_saved'
    # Read back existing receipt/draft instead of creating another remote draft.
    assert provider.save_draft.call_args.kwargs.get('lookup_only') is True


class DraftImap:
    def __init__(self):
        self.raw = None
        self.appends = 0

    def list(self, *_):
        return 'OK', [rb'(\HasNoChildren \Drafts) "/" "Drafts"']

    lsub = list

    def select(self, *_):
        return 'OK', [b'1']

    def status(self, *_):
        return 'OK', [b'"Drafts" (UIDVALIDITY 1)']

    def uid(self, command, *args):
        if command == 'SEARCH':
            return 'OK', [b'8' if self.raw else b'']
        assert command == 'FETCH'
        return 'OK', [(b'1 (UID 8 FLAGS (\\Draft) RFC822.SIZE 200)', self.raw), b')']

    def append(self, mailbox, flags, date, raw):
        assert mailbox == '"Drafts"' and flags == r'(\Draft)'
        self.appends += 1
        self.raw = raw
        return 'OK', [b'[APPENDUID 1 8] Done']


def test_provider_appends_and_reads_back_remote_draft_without_duplicate():
    from mailkit.compose import build_message
    from mailkit.providers.imap_smtp import ImapSmtpProvider
    provider = ImapSmtpProvider(AccountConfig(id='work', address='work@example.test'), {})
    imap = DraftImap()
    provider._client = lambda: imap
    message = build_message(from_addr='work@example.test', to=['support@example.test'], subject='Re: Question',
                            body='For Tom', in_reply_to='original@example.test')
    result = provider.save_draft(message.as_bytes())
    assert result['mailbox'] == 'Drafts' and result['uid'] == 8 and result['account_id'] == 'work'
    assert result['message_id'] == str(message['Message-ID']).strip('<>')
    assert result['draft'] is True
    again = provider.save_draft(message.as_bytes(), lookup_only=True)
    assert again['id'] == result['id'] and imap.appends == 1


def test_smtp_returns_actual_message_id_and_does_not_retry_ambiguous_send(monkeypatch):
    import smtplib
    from mailkit.compose import build_message
    from mailkit.providers.imap_smtp import ImapSmtpProvider
    from mailkit.config import SmtpSettings
    provider = ImapSmtpProvider(AccountConfig(id='work', address='work@example.test',
                                smtp=SmtpSettings(host='smtp.example.test')), {})
    provider._auth = Mock()
    smtp = Mock()
    smtp.sendmail.return_value = {}
    monkeypatch.setattr('mailkit.providers.imap_smtp.smtplib.SMTP_SSL', lambda *a, **k: smtp)
    monkeypatch.setattr('mailkit.providers.imap_smtp.smtplib.SMTP', lambda *a, **k: smtp)
    message = build_message(from_addr='work@example.test', to=['support@example.test'], subject='Answer', body='For Tom')
    assert provider.send('work@example.test', ['support@example.test'], message.as_bytes()) == str(message['Message-ID'])
    smtp.sendmail.reset_mock()
    smtp.sendmail.side_effect = smtplib.SMTPServerDisconnected('Disconnected after submission')
    from mailkit.errors import NetworkError
    with pytest.raises(NetworkError):
        provider.send('work@example.test', ['support@example.test'], message.as_bytes())
    assert smtp.sendmail.call_count == 1


def test_send_normalizes_cc_and_rejects_bad_recipients():
    app, provider = app_for(original())
    dispatch(app, 'POST', '/v1/send', {}, {'account': 'work', 'to': 'recipient@example.test',
             'cc': 'copy@example.test', 'bcc': 'hidden@example.test', 'body': 'For Tom'}, None)
    sent = provider.send.call_args.args
    assert sent[1] == ['recipient@example.test', 'copy@example.test', 'hidden@example.test']
    assert BytesParser(policy=policy.default).parsebytes(sent[2])['Bcc'] is None
    provider.send.reset_mock()
    with pytest.raises(UsageError):
        dispatch(app, 'POST', '/v1/send', {}, {'account': 'work', 'to': ['bad']}, None)
    provider.send.assert_not_called()


def test_reply_cli_draft_uses_explicit_not_default_account(tmp_path, monkeypatch):
    from mailkit.cli.main import main
    from mailkit.config import save_config, DefaultsSettings
    import json
    save_config(AppConfig(accounts={'other': AccountConfig(id='other', address='other@example.test')},
                          defaults=DefaultsSettings(account='other')), tmp_path)
    client = Mock()
    client.request.return_value = {'ok': True, 'data': {'status': 'draft_saved'}}
    import importlib
    monkeypatch.setattr(importlib.import_module('mailkit.cli.main'), 'ApiClient', lambda *a: client)
    body_file = tmp_path / 'reply.txt'
    body_file.write_text('Draft for Tom')
    assert main(['--home', str(tmp_path), '-o', 'json', 'reply', 'original', '--draft', '--body-file', str(body_file)]) == 0
    payload = client.request.call_args.kwargs['body']
    assert payload['account'] is None and payload['draft'] is True and payload['body'] == 'Draft for Tom'


def test_reply_rejects_non_boolean_draft_mode():
    app, provider = app_for(original())
    with pytest.raises(UsageError):
        dispatch(app, 'POST', '/v1/reply', {}, {'id': 'original', 'body': 'Answer', 'draft': 'true'}, None)
    provider.send.assert_not_called()


def test_pending_draft_is_reconciled_not_reappended(tmp_path):
    from mailkit.db import Store
    from mailkit.parser import parse_rfc822
    from mailkit.errors import NetworkError, ConflictError
    app, provider = app_for(original())
    app.runtime.store = Store(tmp_path)
    message = parse_rfc822(b'From: sender@example.test\r\nMessage-ID: <original@example.test>\r\n\r\nQuestion',
                          account_id='work', provider_id='imap', mailbox='INBOX', uid=7, uidvalidity=1)
    app.runtime.store.upsert_message(message)
    modes = []
    def save(raw, *, lookup_only):
        modes.append(lookup_only)
        raise ConflictError('Not found during reconciliation') if lookup_only else NetworkError('APPEND acknowledgment lost')
    provider.save_draft.side_effect = save
    payload = {'id': message.id, 'body': 'Answer', 'draft': True}
    with pytest.raises(NetworkError):
        dispatch(app, 'POST', '/v1/reply', {}, payload, None)
    with pytest.raises(ConflictError):
        dispatch(app, 'POST', '/v1/reply', {}, payload, None)
    assert modes == [False, True]
    provider.send.assert_not_called()


def test_smtp_reports_partial_refusal_without_retry(monkeypatch):
    from mailkit.compose import build_message
    from mailkit.providers.imap_smtp import ImapSmtpProvider
    from mailkit.config import SmtpSettings
    from mailkit.errors import NetworkError
    provider = ImapSmtpProvider(AccountConfig(id='work', address='work@example.test',
                                smtp=SmtpSettings(host='smtp.example.test')), {})
    provider._auth = Mock()
    smtp = Mock()
    smtp.sendmail.return_value = {'refused@example.test': (550, b'No such user')}
    monkeypatch.setattr('mailkit.providers.imap_smtp.smtplib.SMTP_SSL', lambda *a, **k: smtp)
    monkeypatch.setattr('mailkit.providers.imap_smtp.smtplib.SMTP', lambda *a, **k: smtp)
    message = build_message(from_addr='work@example.test', to=['ok@example.test', 'refused@example.test'], subject='Answer', body='For Tom')
    with pytest.raises(NetworkError, match='refused'):
        provider.send('work@example.test', ['ok@example.test', 'refused@example.test'], message.as_bytes())
    assert smtp.sendmail.call_count == 1


def unsubscribe_app(tmp_path, header, post='List-Unsubscribe=One-Click'):
    from mailkit.db import Store
    from mailkit.parser import parse_rfc822
    app, provider = app_for(original())
    app.runtime.store = Store(tmp_path)
    raw = (f'From: list@example.test\r\nTo: work@example.test\r\nMessage-ID: <list@example.test>\r\n'
           f'List-Unsubscribe: {header}\r\nList-Unsubscribe-Post: {post}\r\n\r\nNewsletter').encode()
    message = parse_rfc822(raw, account_id='work', provider_id='imap', mailbox='INBOX', uid=7, uidvalidity=1)
    app.runtime.store.upsert_message(message)
    return app, provider, message


def test_unsubscribe_requires_matching_preview_account_and_write_scope(tmp_path, monkeypatch):
    from mailkit import unsubscribe
    from mailkit.errors import AuthError
    app, provider, message = unsubscribe_app(tmp_path, '<https://list.example.test/u>')
    execute = Mock(return_value={'ok':True,'status':'request_accepted','http_status':204,'subscription_removed':False})
    monkeypatch.setattr(unsubscribe, 'execute', execute)
    payload = {'id': message.id, 'account': 'work'}
    plan = dispatch(app, 'POST', '/v1/unsubscribe', {}, payload, None)['data']
    assert plan['method'] == 'https_one_click' and plan['requires_owner_approval']
    execute.assert_not_called()
    for overrides in ({'account':'other','confirmation_token':plan['confirmation_token']},
                      {'confirmation_token':'bad'}, {'confirmation_token':''}, {'confirmation_token':'é'*64}):
        with pytest.raises(UsageError):
            dispatch(app, 'POST', '/v1/unsubscribe', {}, {**payload,**overrides}, None)
    with pytest.raises(AuthError):
        dispatch(app, 'POST', '/v1/unsubscribe', {}, {**payload,'confirmation_token':plan['confirmation_token']},
                 SimpleNamespace(principal={'scopes':['read']}))
    execute.assert_not_called()
    approved = {**payload,'confirmation_token':plan['confirmation_token'], 'target':'https://evil.example.test/u'}
    result = dispatch(app, 'POST', '/v1/unsubscribe', {}, approved, None)['data']
    assert result['status'] == 'request_accepted' and result['subscription_removed'] is False
    assert execute.call_args.args[0]['target'] == 'https://list.example.test/u'
    again = dispatch(app, 'POST', '/v1/unsubscribe', {}, approved, None)['data']
    assert again['already_requested'] is True
    assert execute.call_count == 1
    provider.send.assert_not_called()


def test_mailto_unsubscribe_is_remote_draft_not_sent(tmp_path):
    app, provider, message = unsubscribe_app(tmp_path, '<mailto:leave@example.test?subject=remove&body=Stop%20mail>', post='')
    provider.save_draft.return_value = {'id':'draft', 'account_id':'work','mailbox':'Drafts','uid':9,'draft':True}
    payload = {'id':message.id,'account':'work'}
    plan = dispatch(app, 'POST', '/v1/unsubscribe', {}, payload, None)['data']
    result = dispatch(app, 'POST', '/v1/unsubscribe', {}, {**payload,'confirmation_token':plan['confirmation_token']}, None)['data']
    assert result['status'] == 'draft_saved' and result['sent'] is False
    mime = BytesParser(policy=policy.default).parsebytes(provider.save_draft.call_args.args[0])
    assert str(mime['To']) == 'leave@example.test' and str(mime['Subject']) == 'remove'
    assert mime.get_content().strip() == 'Stop mail'
    provider.send.assert_not_called()


def test_unsubscribe_unknown_outcome_cannot_repeat(tmp_path, monkeypatch):
    from mailkit import unsubscribe
    from mailkit.errors import NetworkError, ConflictError
    app, _, message = unsubscribe_app(tmp_path, '<https://list.example.test/u>')
    execute = Mock(return_value={'ok':False,'status':'outcome_unknown','subscription_removed':False})
    monkeypatch.setattr(unsubscribe, 'execute', execute)
    plan = dispatch(app, 'POST', '/v1/unsubscribe', {}, {'id':message.id}, None)['data']
    payload = {'id':message.id,'confirmation_token':plan['confirmation_token']}
    with pytest.raises(NetworkError):
        dispatch(app, 'POST', '/v1/unsubscribe', {}, payload, None)
    with pytest.raises(ConflictError):
        dispatch(app, 'POST', '/v1/unsubscribe', {}, payload, None)
    assert execute.call_count == 1


def test_unsubscribe_cli_previews_without_default_account(tmp_path, monkeypatch):
    from mailkit.cli.main import main
    from mailkit.config import save_config, DefaultsSettings
    import importlib
    save_config(AppConfig(accounts={'other':AccountConfig(id='other',address='other@example.test')},
                          defaults=DefaultsSettings(account='other')),tmp_path)
    client=Mock()
    client.request.return_value={'ok':True,'data':{'method':'unavailable'}}
    monkeypatch.setattr(importlib.import_module('mailkit.cli.main'),'ApiClient',lambda *a:client)
    assert main(['--home',str(tmp_path),'-o','json','unsubscribe','original']) == 0
    assert client.request.call_args.kwargs['body'] == {'id':'original','account':None,'confirmation_token':None}


class UTF8DraftImap(DraftImap):
    """Real stdlib APPEND, server fixture deliberately stores exactly the literal it receives."""
    import imaplib
    append = imaplib.IMAP4.append
    utf8_enabled = True

    def _simple_command(self, name, mailbox, flags, date):
        assert name == 'APPEND'
        self.raw = self.literal
        self.appends += 1
        return 'OK', [b'[APPENDUID 1 8] Done']


def test_draft_append_does_not_store_utf8_protocol_wrapper():
    from mailkit.compose import build_message
    from mailkit.providers.imap_smtp import ImapSmtpProvider
    provider = ImapSmtpProvider(AccountConfig(id='work', address='work@example.test'), {})
    imap = UTF8DraftImap()
    provider._client = lambda: imap
    message = build_message(from_addr='work@example.test', to=['work@example.test'], subject='Draft check — do not send', body='For Tom')
    receipt = provider.save_draft(message.as_bytes())
    assert receipt['subject'] == 'Draft check — do not send'
    assert imap.raw.startswith(b'From: ') and not imap.raw.startswith(b'UTF8 (')
    assert imap.utf8_enabled is True


def test_imap_search_quotes_text_arguments_and_refuses_controls():
    from mailkit.providers.imap_smtp import _imap_criteria
    assert _imap_criteria({'subject':'Mailkit draft check'}) == ['SUBJECT','"Mailkit draft check"']
    assert _imap_criteria({'from_':'Name <sender@example.test>'}) == ['FROM','"Name <sender@example.test>"']
    assert _imap_criteria({'text':'a "quote" and \\ slash'}) == ['TEXT',r'"a \"quote\" and \\ slash"']
    with pytest.raises(UsageError):
        _imap_criteria({'subject':'bad\r\nUID STORE 1 +FLAGS \\Deleted'})


def test_reply_rejects_missing_original_recipients():
    message = original()
    message['from'] = message['reply_to'] = []
    app, provider = app_for(message)
    with pytest.raises(UsageError):
        dispatch(app, 'POST', '/v1/reply', {}, {'id': 'original', 'body': 'Answer'}, None)
    provider.send.assert_not_called()
