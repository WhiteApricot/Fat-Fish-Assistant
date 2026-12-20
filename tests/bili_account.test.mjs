import test from 'node:test';
import assert from 'node:assert/strict';
import { Readable } from 'node:stream';
import { createBiliAccount } from '../examples/dsh/ffa-bilibili-settings/bili-account.mjs';

const secret = {tag:'secret-tag', key:'secret-key', device:'secret-device', expiresAt:180000};
const status = {_status:{tag:secret.tag}, ok:true, login:'unchecked'};
function fixture() {
  let clock = 0;
  const calls = [];
  const run = async (_, body) => {
    calls.push(body);
    if (body.action === 'qr') return {...status, qr:{state:'waiting', image:'data:image/png;base64,aA=='},
      _challenge:secret};
    if (body.action === 'poll') return {...status, qr:{state:'verified'}, login:'verified'};
    return status;
  };
  return {account:createBiliAccount({}, run, () => clock), calls, tick:n => { clock += n; }};
}

test('account bridge forwards only the exact action and keeps the QR key scoped to its session', async () => {
  const {account, calls, tick} = fixture();
  await assert.rejects(account({action:'status'}, ''), {status:403});
  for (const body of [{action:'poll', _challenge:secret}, {action:'qr', uid:'1'}, {action:'login'}, null]) {
    await assert.rejects(account(body,'A'), {status:400});
  }
  assert.equal(calls.length, 0);
  const data = await account({action:'qr'}, 'A');
  assert.equal(data.qr.state, 'waiting');
  assert.doesNotMatch(JSON.stringify(data), /secret|_challenge|_status/);
  await assert.rejects(account({action:'poll'}, 'B'), {status:409});
  await assert.rejects(account({action:'poll'}, 'A'), {status:429});
  await assert.rejects(account({action:'qr'}, 'A'), {status:429});
  tick(3000);
  assert.equal((await account({action:'cancel'}, 'B')).login, 'unchecked');
  assert.equal((await account({action:'poll'}, 'A')).login, 'verified');
  assert.deepEqual(calls.at(-1)._challenge, secret);
  await assert.rejects(account({action:'poll'}, 'A'), {status:409});
});

test('cancelled or expired QR codes never reach the network', async () => {
  const {account, calls, tick} = fixture();
  await account({action:'status'}, 'A');
  await account({action:'check'}, 'A');
  tick(60000);
  await account({action:'check'}, 'B');
  await account({action:'qr'}, 'A');
  await account({action:'cancel'}, 'A');
  await assert.rejects(account({action:'poll'}, 'A'), {status:409});
  tick(3000);
  await account({action:'qr'}, 'A');
  tick(180000);
  assert.equal((await account({action:'poll'},'A')).qr.state, 'expired');
  assert.deepEqual(calls.map(c => c.action), ['status','check','check','qr','status','qr','status']);
});

test('desktop account route rejects unauthenticated, remote, non-JSON and cross-origin requests', async () => {
  const {default:plugin, configureStandalone} =
    await import('../examples/dsh/ffa-bilibili-settings/server.mjs?account-test');
  const routes = new Map();
  let rejection = 401;
  const host = {connection:{requestRejection:() => rejection},
    webServer:{register(route) { routes.set(route.path, route.handler); }}, effect() {}};
  plugin.apply(host);
  const handler = routes.get('/ffa-bilibili/api/account');
  assert.equal(typeof handler,'function');
  async function request(headers={}, remoteAddress='127.0.0.1', method='POST', body='{}') {
    const req = Readable.from([Buffer.from(body)]);
    req.socket = {remoteAddress};
    req.method = method;
    req.headers = {host:'localhost:8000', origin:'http://localhost:8000', 'content-type':'application/json',
      'x-ffa-view':'f'.repeat(32), ...headers};
    let result;
    await handler(req, {writeHead(code, h) {result = code; assert.equal(h['Cache-Control'], 'no-store');}, end() {}});
    return result;
  }
  assert.equal(await request(),401);
  rejection = null;
  assert.equal(await request({}, '192.0.2.3'),403);
  assert.equal(await request({}, '::1', 'GET'),403);
  assert.equal(await request({origin:'https://outside.invalid'}),403);
  assert.equal(await request({'content-type':'text/plain'}),403);
  assert.equal(await request({'x-ffa-view':''}),403);
  assert.equal(await request({}, '::1', 'POST', 'not-json'),400);
  assert.equal(await request({}, '::1', 'POST', '.'.repeat(257)),413);
  routes.clear();
  configureStandalone({});
  plugin.apply(host);
  assert.equal(routes.has('/ffa-bilibili/api/account'), false);
});

test('all roles see only permitted fields, check authority uses a stable verified user', async () => {
  const calls=[];
  const account=createBiliAccount({}, async (_,payload)=>{
    calls.push(payload);
    return {ok:true,login:'verified',enabled:true,configured:true,canScan:true,checkedAt:123,
      note:'owner-only', qr:{image:'owner-only'}, _challenge:secret,
      capabilities:[{kind:'probe',name:'视频',status:'available',detail:'可用',uid:'owner-only'}]};
  });
  for(const role of ['member','manager','viewer']){
    const result=await account({action:'status'},'session',role);
    assert.doesNotMatch(JSON.stringify(result),/owner-only|login|_challenge|secret/);
    assert.equal(result.canCheck,role==='manager');
    assert.equal(result.canScan,false);
    assert.equal(result.checkedAt,123);
    for(const action of ['poll','qr','cancel','check']){
      await assert.rejects(account({action},'session',role),{status:403});
    }
  }
  await account({action:'check'},'one','manager','u1');
  await account({action:'check'},'two','manager','u1');
  assert.equal(calls.at(-1)._principal,'manager:u1');
  assert.equal(calls.at(-2)._principal,'manager:u1');
  await account({action:'check'},'owner-session','admin','ignore');
  assert.equal(calls.at(-1)._principal,'owner');
  await assert.rejects(account({action:'refresh'},'owner-session'),{status:400});
  const limited=createBiliAccount({},async()=>({ok:false,reason:'quota'}));
  await assert.rejects(limited({action:'check'},'session'),{status:429});
});

test('automatic refresh starts only once and stops on disposal',async()=>{
  const {account,calls}=fixture();
  account.start();
  account.start();
  await new Promise(resolve=>setTimeout(resolve,1100));
  account.close();
  assert.deepEqual(calls,[{action:'refresh'}]);
});
