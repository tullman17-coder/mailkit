"""Explicit live acceptance: create/read back/delete only our self-addressed test drafts. Never send."""
import hashlib
import json
import sys
from pathlib import Path

from mailkit.cli.client import ApiClient
from mailkit.config import load_config
from mailkit.runtime import open_runtime
from mailkit.errors import NotFoundError


def main():
    assert sys.argv[1:] == ['--live'], 'Requires explicit --live; touches three remote Drafts folders'
    home = Path.home() / '.mailkit'
    client = ApiClient(load_config(home), home)
    runtime = open_runtime(home)
    receipts = []
    for account_id in ('tom', 'tullman17', 'thomasullman30'):
        account = runtime.config.require_account(account_id)
        rows = client.request('GET', '/v1/messages', query={'account': account_id, 'mailbox': 'inbox', 'limit': 20})['data']
        # Never use an original whose existing draft we might disturb.
        chosen = None
        for original in rows:
            raw_key = f"{account_id}:reply:{original.get('message_id') or original['id']}"
            digest = hashlib.sha256(raw_key.encode()).hexdigest()
            if not runtime.store.get_meta('draft:'+digest):
                chosen = (original, digest)
                break
        assert chosen, f'{account_id}: no unused original for bounded test'
        original, digest = chosen
        token = f'mailkit-native-check-{account_id}-{digest[:16]}'
        text = f'Mailkit acceptance test only. DO NOT SEND.\n{token}\n'
        payload = {'account':account_id, 'id':original['id'], 'to':[account.address],
                   'subject':'Mailkit draft check — DO NOT SEND', 'body':text, 'draft':True}
        receipt = client.request('POST', '/v1/reply', body=payload)['data']
        assert receipt['status'] == 'draft_saved' and receipt['sent'] is False
        assert receipt['account_id'] == account_id
        provider, _, _ = runtime.provider_for(account_id)
        try:
            remote = provider.get_message(receipt['mailbox'], str(receipt['uid']), peek=True)
            assert remote.draft and remote.message_id == receipt['message_id']
            assert [a.address for a in remote.to] == [account.address]
            assert remote.body_text.splitlines() == text.splitlines()
            assert remote.in_reply_to == original.get('message_id', '')
            repeat = client.request('POST', '/v1/reply', body=payload)['data']
            assert repeat['id'] == receipt['id'] and repeat['existing'] is True
            status = 'retained_test_draft'
            connection = provider._client()
            cap_status, cap_rows = connection.capability()
            assert cap_status == 'OK'
            capabilities = b' '.join(row if isinstance(row, bytes) else row.encode() for row in cap_rows).upper().split()
            if b'UIDPLUS' in capabilities:
                # Verify exact remote content again; never expunge an entire mailbox.
                owned = provider.get_message(receipt['mailbox'], str(receipt['uid']), peek=True)
                assert owned.message_id == remote.message_id and owned.body_text == remote.body_text
                provider.set_flags(receipt['mailbox'], str(receipt['uid']), add=['Deleted'])
                typ, _ = connection.uid('EXPUNGE', str(receipt['uid']))
                assert typ == 'OK', 'Targeted UID EXPUNGE failed; no broad expunge fallback'
                remaining = provider._search_uids(receipt['mailbox'], ['UID', str(receipt['uid'])])
                assert int(receipt['uid']) not in remaining
                runtime.store.delete_message(receipt['id'])
                key = 'draft:'+digest
                meta = json.loads(runtime.store.get_meta(key))
                assert meta['id'] == receipt['id']
                runtime.store.conn.execute('DELETE FROM meta WHERE key=?', (key,))
                runtime.store.conn.commit()
                status = 'test_draft_removed_exact_uid'
            receipts.append({'account':account_id,'mailbox':receipt['mailbox'],'uid':receipt['uid'],
                             'remote_readback':True,'reply_headers':True,'duplicate_prevented':True,
                             'sent':False,'cleanup':status})
        finally:
            provider.close()
    runtime.close()
    print(json.dumps({'mode':'live-native-imap-no-smtp','accounts':receipts},indent=2))


if __name__ == '__main__':
    main()
