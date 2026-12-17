import {test} from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const code = readFileSync(new URL('../plugins/fat_fish_core/views/launcher/launcher.js', import.meta.url), 'utf8');

async function open(hash, token, ok = true) {
  const rows = [], status = {}, calls = [], stored = new Map([['token', token]]);
  const location = {hash, hostname:'127.0.0.1', pathname:'/launcher', replace(path){this.redirect = path}};
  await vm.runInNewContext(code, {
    location, history:{replaceState(){location.hash = ''}},
    document:{getElementById(){return status}, createElement(){return {}}, body:{appendChild(item){rows.push(item)}}},
    localStorage:{getItem:key=>stored.get(key), setItem:(key,val)=>stored.set(key,val), removeItem:key=>stored.delete(key)},
    fetch:async (url, opts)=>{
      calls.push([url,opts.headers.Authorization,location.hash]);
      return {ok, json:async()=>({status:'ok',data:{memory_status:'ready',reminders:'disabled'}})};
    }
  });
  return {status, calls, rows, location, stored};
}

test('direct view uses the existing session, never treats a missing fragment as expired', async ()=>{
  const page = await open('', 'test');
  assert.deepEqual(page.calls,[['/api/v1/plugins/extensions/fat_fish_core/status','Bearer test','']]);
  assert.match(page.status.textContent, /健康概览/);
  assert.ok(page.rows.some(r=>/长期记忆.*已就绪/.test(r.textContent)));
  for (const token of [undefined,'invalid']) {
    const denied = await open('',token,false);
    assert.match(denied.status.textContent,/管理登录/);
    assert.equal(denied.rows[0].href,'/#/auth/login');
  }
});

test('desktop launch clears the fragment and never overwrites credentials for expired links',async ()=>{
  const link = seconds=>'#ffa-login='+encodeURIComponent(JSON.stringify({user:'test',token:'new',expires:Date.now()/1000+seconds}));
  for(const seconds of [-10,200]){
    const denied=await open(link(seconds),'old');
    assert.equal(denied.stored.get('token'),'old');
    assert.equal(denied.calls.length,0);
    assert.match(denied.status.textContent,/失效/);
  }
  const page=await open(link(30),'old');
  assert.deepEqual(page.calls,[['/api/platform/stats','Bearer new','']]);
  assert.equal(page.stored.get('token'),'new');
  assert.equal(page.location.redirect,'/#/dashboard/default');
});
