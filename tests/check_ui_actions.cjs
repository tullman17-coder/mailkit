// Exercises the shipped event handlers with an inert DOM and fake API.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const elements = new Map();
function element(id) {
  if (!elements.has(id)) elements.set(id, {
    id, value: '', disabled: false, hidden: false, textContent: '', dataset: {}, events: {},
    classList: {add(){}, remove(){}}, addEventListener(name, fn){ this.events[name] = fn; },
    focus(){}, setAttribute(){}, querySelectorAll(){return [];},
    reset(){ for (const key of ['to','subject','body']) element(key).value = ''; },
  });
  return elements.get(id);
}
const calls = [];
let approve = false;
const context = {
  console, URL, URLSearchParams, setTimeout: () => 0,
  window: {confirm: () => approve},
  location: {protocol:'file:',search:''},
  localStorage: {getItem(){return '';}, setItem(){}},
  document: {getElementById:element, querySelectorAll(){return [];}},
  fetch: async (url, opts) => {
    const body = opts.body && JSON.parse(opts.body);
    calls.push({url, body, method:opts.method});
    const data = url.includes('/unsubscribe') && !body.confirmation_token
      ? {method:'https_one_click',target:'https://list.example.test/unsubscribe/private-token',confirmation_token:'token'}
      : {status:'draft_saved',mailbox:'Drafts'};
    return {ok:true, json:async()=>({ok:true,data})};
  },
};
let code = fs.readFileSync(process.argv[2], 'utf8');
assert(code.includes('\n  connect();\n})();'));
code = code.replace('\n  connect();\n})();', '\n  window.testState = state;\n})();');
vm.runInNewContext(code, context);
const state = context.window.testState;
const event = (submitter) => ({preventDefault(){},submitter:{id:submitter}});
(async () => {
  state.account = 'work';
  state.current = {id:'original',account_id:'work',from:[{address:'noreply@example.test'}],
    reply_to:[{address:'support@example.test'}],subject:'Question',list_unsubscribe:'<https://list.example.test/u>'};
  element('reply-btn').events.click();
  assert.equal(element('to').value, 'support@example.test');
  element('body').value = 'For Tom to review';
  state.account = 'other'; // Account switches cannot retarget an open reply.
  const submit = element('compose-form').events.submit;
  await Promise.all([submit(event('compose-save-draft')), submit(event('compose-save-draft'))]);
  assert.equal(calls.length, 1);
  assert(calls[0].url.endsWith('/v1/reply'));
  assert.deepEqual(calls[0].body, {account:'work',id:'original',to:['support@example.test'],
    subject:'Re: Question',body:'For Tom to review',draft:true});
  element('compose-btn').events.click();
  element('to').value='new@example.test';element('subject').value='New';element('body').value='New note';
  await submit(event('compose-send'));
  assert(calls.at(-1).url.endsWith('/v1/send'));
  assert.equal(calls.at(-1).body.account,'other');
  assert.equal(calls.at(-1).body.id,undefined);
  const before=calls.length;
  await element('unsubscribe-btn').events.click();
  assert.equal(calls.length,before+1); // Cancel stops at preview.
  approve=true;
  await element('unsubscribe-btn').events.click();
  assert.equal(calls.at(-1).body.confirmation_token,'token');
  assert.equal(calls.at(-1).body.account,'work');
  console.log('Mailkit UI reply/draft/account/single-flight/unsubscribe handlers passed');
})().catch(e => {console.error(e);process.exitCode=1;});
