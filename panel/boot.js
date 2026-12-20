"use strict";
if(location.protocol==="https:")document.querySelector("#local-hint")?.remove();
const form=document.querySelector("#login");
const root=ReactDOM.createRoot(document.querySelector("#root"));
const post=body=>({method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
let meta;
form.onsubmit=async event=>{
  event.preventDefault();
  const password=form.elements.password.value;
  form.reset();
  const result=await fetch("./login",post({password})).then(r=>r.json()).catch(()=>null);
  if (result?.ok) {sessionStorage.removeItem("fish-last-operation");location.reload();}
  else document.querySelector("#problem").textContent=result?.error||"连接失败，请稍后重试。";
};
// A newer poll must not silently rebase an in-progress edit onto someone else's changes.
const drafts=new WeakMap();
document.addEventListener("input",event=>{
  const card=event.target.closest(".fb-card");
  if (card && meta && !drafts.has(card)) drafts.set(card,meta.revision);
},true);
let pending;
async function reconcile() {
  const id=pending || sessionStorage.getItem("fish-last-operation");
  if (!id) return;
  const response=await fetch("./operations/"+id);
  if ([403,404].includes(response.status)) {sessionStorage.removeItem("fish-last-operation");pending=null;return;}
  if (!response.ok) throw Error("暂时无法核对上次操作。");
  const {entry}=await response.json();
  if (["queued","pending"].includes(entry.result)) throw Error("上次操作结果待核对，请查看运行总览。");
  sessionStorage.removeItem("fish-last-operation");
  pending=null;
}
window.fishPanel={
  async logout(){
    const response=await fetch("./logout",post({})).catch(()=>null);
    if (!response?.ok) {window.alert("无法确认退出，请检查服务连接。");return;}
    sessionStorage.removeItem("fish-last-operation");
    location.reload();
  },
  async request(url,options){
    const body=options.body && JSON.parse(options.body);
    const write=!!body && url==="/ffa-bilibili/api/settings" && body.action!=="plugin-reviews";
    const card=document.activeElement?.closest(".fb-card");
    const id=body && crypto.randomUUID().replaceAll("-","");
    if (body) {
      if (!meta) throw Error("请等待实例状态更新。");
      const revision=drafts.get(card) ?? meta.revision;
      if (write && revision!==meta.revision) throw Error("编辑期间设置已变更，请重新加载页面核对。");
      if (write) {
        await reconcile();
        sessionStorage.setItem("fish-last-operation",id);
        pending=id;
      }
      Object.assign(options.headers??={},{"X-FFA-ID":id,"X-FFA-Instance":encodeURIComponent(meta.alias),"If-Match":revision});
    }
    const response=await fetch("."+url,options);
    if (response.status===401) {
      root.render(null);form.hidden=false;meta=null;
    } else if (url==="/ffa-bilibili/api/settings" && !options.method && response.ok) {
      meta=(await response.clone().json()).panel;
    }
    if (write && response.status<500) {
      pending=null;
      sessionStorage.removeItem("fish-last-operation");
      if (response.ok) drafts.delete(card);
    }
    return response;
  },
};
window.fishPanel.load=async({factory})=>{
  const response=await window.fishPanel.request("/ffa-bilibili/api/settings",{}).catch(()=>null);
  if (!response) {
    document.querySelector("#root").textContent="面板服务暂时不可用，请刷新重试。";
    return;
  }
  if (response.status===401) return;
  const register=fn=>fn();
  factory(()=>React).apply({effect:register,slots:{
    inject:(_,fn)=>fn(),register:(_,Page)=>root.render(React.createElement(Page)),
  }});
};
