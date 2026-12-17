"""Offline contract with pinned AstrBot. Set FFA_TEST_DASHBOARD_DIST to its dist folder."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fat_fish_management import plugin_transaction as market
from fat_fish_management.dependencies import patch_market_notice


class NoticeTest(unittest.IsolatedAsyncioTestCase):
    def test_local_changes_are_plain_language(self):
        from fat_fish_management.plugin_review import installation_notice
        row = dict(aliases={"hello": "hello1"}, route_digest="1", route_local=True,
                   review=[{"capability": "data_directory"}])
        text = installation_notice(row)
        self.assertIn("/hello1", text)
        self.assertNotIn("临时图片", text)
        self.assertNotIn("DeepSeek Harness", text)
        silent = dict(aliases={}, route_digest="1", route_local=True,
                      review=[{"capability": "data_directory"}])
        self.assertEqual(installation_notice(silent), "")
        row.update(data_bindings={"output": "target"}, review=[{"capability": "data_bindings"}])
        text = installation_notice(row)
        self.assertIn("/hello1", text)
        self.assertNotIn("你批准", text)
        self.assertNotIn("其他操作", text)

    async def test_update_forwards_install_receipt(self):
        notice = {"ffa_notice": "指令变化"}
        manager = SimpleNamespace(install_plugin=AsyncMock(return_value=notice))
        result = await market.update(manager, SimpleNamespace(name="demo", repo="repo"), "", "", "")
        self.assertEqual(result, notice)
        self.assertIsNone(market._expected.get())

    def test_unknown_dashboard_is_never_modified(self):
        with tempfile.TemporaryDirectory() as folder:
            asset = Path(folder) / "assets/ExtensionPage-D3XSZnUj.js"
            asset.parent.mkdir()
            asset.write_bytes(b"unknown")
            with self.assertRaises(ValueError):
                patch_market_notice(Path(folder))
            self.assertEqual(asset.read_bytes(), b"unknown")

    @unittest.skipUnless(os.environ.get("FFA_TEST_DASHBOARD_DIST") and shutil.which("node"),
                         "requires pinned AstrBot, dashboard and Node")
    async def test_native_install_notice_to_dashboard(self):
        from astrbot.dashboard.api.plugins import _run_service
        from astrbot.dashboard.services.plugin_service import PluginService

        native = AsyncMock()
        install = market.installation(native)

        async def local_install(*args, **kwargs):
            return await install(None, "fixture")

        service = SimpleNamespace(
            _ensure_not_demo=lambda: None,
            resolve_market_install_info=AsyncMock(return_value=None),
            plugin_manager=SimpleNamespace(install_plugin=local_install),
        )
        decisions = [
            market.plugin_overlay.PendingReview(dict(
                aliases={}, review=[{"capability": "create_task"}], sha256="f"*64)),
            market.BlockedOperation("main.py", 1, operation="set_event_loop"),
            ValueError("secret"),
        ]
        messages = []
        for decision in decisions:
            with patch.object(market, "transaction", side_effect=decision):
                payload = {"url": "https://github.com/example/demo"}
                response = await _run_service(PluginService.install_plugin(service, payload))
                self.assertEqual(response["status"], "error")
                self.assertNotIn("secret", response["message"])
                messages.append(response)
        native.assert_not_awaited()
        with tempfile.TemporaryDirectory() as folder:
            relative = Path("assets/ExtensionPage-D3XSZnUj.js")
            asset = Path(folder) / relative
            asset.parent.mkdir()
            shutil.copyfile(Path(os.environ["FFA_TEST_DASHBOARD_DIST"]) / relative, asset)
            patch_market_notice(asset.parent.parent)
            data = asset.read_text(encoding="utf8")
            patch_market_notice(asset.parent.parent)
            self.assertEqual(data, asset.read_text(encoding="utf8"))
            code = data[data.index("g=(e,t)=>{if(typeof e==="):data.index(",At=k({}),rl=")]
            handler = data[data.index("Ql=async e=>"):data.index(",Yl=async({source")]
            success = data[data.index("es=async(e,t)=>"):data.index(",Vl=async(e=!1)=>")]
            update = data[data.index("gl=async()=>{const e=se.extensionName"):data.index(",Ba=()=>{if(Rt.value.length")]
            batch = data[data.index("na=async()=>{var t,l,n,c,p;if(ue.value"):data.index(",Oa=async e=>{const t=e.activated")]
            self.assertIn('"white-space":"pre-wrap"', data)
            script = """
const assert=require('node:assert/strict'), N={}, Je={}, bt={}, Sa={}, i=x=>x, Ve=async()=>{};
const timers=[], setTimeout=fn=>timers.push(fn);
const T={}, Ue={}, Y={}, ae=Ve, Me=Ve, Ge=Ve, ra=Ve, ct=Ve;
const se={extensionName:"demo"},Lt=()=>({}),cl=()=>true,la=()=>{},A={},ia=Ve;
const ue={value:false},Rt={value:[{name:"demo"}]},Z=()=>"",receipt={ffa_notice:"新指令 /hello1"};
const results=[{name:"demo", status:"ok", ...receipt}];
const $={update:async()=>({data:{status:"ok",data:receipt}}),
         updateMany:async()=>({data:{status:"ok",data:{results}}})};
const """ + ",".join((code, handler, success, update, batch)) + """;
(async ([review,block,other])=>{
 Se(1,'previous');
 assert.equal(await Ql(review),false);
 timers.shift()();
 assert.equal(timers.length,0);
 assert.equal(N.show,true);
 assert.equal(N.statusCode,3);
 assert.match(N.result,/市场插件审核/);
 assert.equal(Je.value,false);
 Yt();
 assert.equal(N.show,false);
 await Ql(block);
 assert.equal(N.show,true);
 assert.equal(N.statusCode,2);
 assert.match(N.result,/不能通过 DeepSeek Harness 批准/);
 assert.equal(timers.length,0);
 Yt();
 await Ql(other);
 assert.equal(N.show,false);
 assert.equal(Je.value,true);
 assert.equal(bt.value,other.message);
 await es({message:"安装成功",data:{name:"demo",ffa_notice:"原指令不变，新插件使用 /hello1。"}},"url");
 assert.equal(N.show,true);
 assert.equal(N.statusCode,3);
 assert.match(N.title,/已安装/);
 assert.match(N.result,/hello1/);
 assert.equal(timers.length,0);
 Yt();
 await gl();
 assert.equal(N.show,true);
 assert.match(N.title,/已更新/);
 assert.match(N.result,/hello1/);
 await timers.shift()();
 assert.equal(timers.length,0);
 assert.equal(N.show,true);
 Yt();
 await na();
 assert.equal(N.statusCode,3);
 assert.match(N.result,/demo.*hello1/s);
 assert.equal(timers.length,0);
 Yt();
 results.push({name:"other",status:"error",message:"failure"});
 await na();
 assert.equal(N.statusCode,2);
 assert.match(N.result,/failure.*hello1/s);
 Yt();
 assert.equal(N.show,false);
 await es({message:"普通安装成功",data:{name:"demo"}},"url");
 assert.equal(Je.value,true);
 assert.equal(bt.value,"普通安装成功");
 assert.equal(N.show,false);
})(JSON.parse(process.argv[1])).catch(e=>{console.error(e);process.exitCode=1});
"""
            subprocess.run(["node", "-e", script, json.dumps(messages)], check=True, timeout=15)
