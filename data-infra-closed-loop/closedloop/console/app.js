"use strict";
const $ = id => document.getElementById(id);
const roleNames = {operator:"运维 / 数据管理员", annotator:"标注员", reviewer:"复核员"};
const terminal = new Set(["SUCCEEDED","REJECTED","FAILED","CANCELLED"]);
let session = null, selectedTask = null, selectedWorkflow = null, cursor = "", mediaURL = null;

function notice(message, error=false) {
  $("notice").textContent = message;
  $("notice").classList.toggle("error", error);
  $("notice").hidden = !message;
}
async function request(path, data, binary=false) {
  if (!session) throw new Error("请先连接服务");
  const currentSession=session;
  const response = await fetch(path,{method:data===undefined?"GET":"POST",
    headers:{"Authorization":"Bearer "+currentSession.token,...(data===undefined?{}:{"Content-Type":"application/json"})},
    ...(data===undefined?{}:{body:JSON.stringify(data)})});
  if(session!==currentSession)throw new Error("会话已结束");
  if (!response.ok) {
    const error = await response.json().catch(()=>({error:"请求失败"}));
    throw new Error(error.error || "请求失败 ("+response.status+")");
  }
  const value=await (binary ? response.blob() : response.json());
  if(session!==currentSession)throw new Error("会话已结束");
  return value;
}
function reportError(error) { notice(error.message || String(error),true); }
function busy(button, fn) {
  button.disabled=true;
  Promise.resolve().then(fn).catch(reportError).finally(()=>{button.disabled=false;});
}
function cell(text) {
  const td=document.createElement("td");td.textContent=text===null||text===undefined?"—":String(text);return td;
}
function button(text, handler) {
  const b=document.createElement("button");b.textContent=text;b.type="button";
  b.addEventListener("click",()=>busy(b,handler));return b;
}
function emptyTable(tbody, width, text) {
  const tr=document.createElement("tr"),td=cell(text);td.colSpan=width;tr.append(td);tbody.replaceChildren(tr);
}
function rows(tbody, records, values, action, width, empty) {
  tbody.replaceChildren();
  if (!records.length) {emptyTable(tbody,width,empty);return;}
  for (const record of records) {
    const tr=document.createElement("tr");
    for (const value of values(record)) tr.append(cell(value));
    if (action) {const td=cell("");td.append(action(record));tr.append(td);}
    tbody.append(tr);
  }
}
function resetMedia() {
  if (mediaURL) URL.revokeObjectURL(mediaURL);
  mediaURL=null;$("preview").removeAttribute("src");$("preview").hidden=true;
}
function logout() {
  session=null; selectedTask=null;selectedWorkflow=null;cursor="";resetMedia();
  for (const id of ["operator","labeling","refresh","logout","task-detail","workflow-detail","experiment-json","quality-json","sample-warnings"]) $(id).hidden=true;
  for(const id of ["metrics","workflows","samples","experiments","tasks","sample-features","vote-evidence","workflow-json","experiment-json","quality-json","quality-summary","quarantine","sample-warnings"]) $(id).replaceChildren();
  $("quality-id").value="";
  $("sample-summary").textContent="";
  $("login").hidden=false;$("token").value="";$("session-name").textContent="未连接";notice("");
}
$("logout").addEventListener("click",logout);
$("login-form").addEventListener("submit",event=>{
  event.preventDefault();
  busy(event.submitter,async()=>{
    session={role:$("role").value,token:$("token").value};
    try { await refresh(); }
    catch(error){logout();throw error;}
    $("token").value="";$("login").hidden=true;
    $("operator").hidden=session.role!=="operator";$("labeling").hidden=session.role==="operator";
    $("session-name").textContent=roleNames[session.role];
    $("refresh").hidden=false;$("logout").hidden=false;
    notice("已连接");
  });
});
$("refresh").addEventListener("click",()=>busy($("refresh"),refresh));
async function refresh() {
  if(session.role==="operator") await refreshOperator(); else await refreshTasks();
}
async function refreshOperator() {
  const [status,queue,workflows,experiments,quarantine]=await Promise.all([
    request("/v1/status"),request("/v1/queue"),request("/v1/workflows"),request("/v1/experiments"),request("/v1/quality/quarantine")]);
  const metrics=[["接入事件",status.events],["已质检样本",status.jobs.SUCCEEDED||0],["待处理",queue.pending],
    ["过期租约",queue.expired,true],["隔离样本",queue.quarantined,true],["数据版本",status.releases]];
  $("metrics").replaceChildren(...metrics.map(([name,value,alert])=>{
    const div=document.createElement("div");div.className="metric"+(alert&&value?" alert":"");
    const label=document.createElement("span");label.textContent=name;const count=document.createElement("strong");count.textContent=value;div.append(label,count);return div;
  }));
  $("active-model").textContent=status.active_deployment?"活动模型 · "+status.active_deployment.run_id:"尚无活动模型";
  $("quality-summary").textContent="已登记 "+status.feature_contracts+" 个契约 · 已完成 "+status.quality_checks+" 次质量检查（含重复检查）";
  rows($("quarantine"),quarantine,r=>[r.sample_id,r.source,r.error],r=>button("证据",async()=>{
    $("quality-kind").value="sample";$("quality-id").value=r.sample_id;await showQuality();
  }),4,"暂无隔离样本");
  rows($("workflows"),workflows,w=>[w.id,w.stage,w.state],w=>button("详情",()=>showWorkflow(w.id)),4,"暂无闭环迭代");
  rows($("experiments"),experiments,e=>[e.id,e.state,e.end_at],e=>button("报告",async()=>{
    const report=await request("/v1/experiments/report",{experiment_id:e.id});
    $("experiment-json").textContent=JSON.stringify(report,null,2);$("experiment-json").hidden=false;
    await refreshOperator();
  }),4,"暂无灰度实验");
  cursor="";await listSamples();
  if(selectedWorkflow) await showWorkflow(selectedWorkflow);
}
async function showQuality() {
  const id=$("quality-id").value.trim(), contract=$("quality-kind").value==="contract";
  const result=contract?await request("/v1/contracts/get",{schema:id}):await request("/v1/quality/sample",{sample_id:id});
  $("quality-json").textContent=JSON.stringify(result,null,2);$("quality-json").hidden=false;
}
$("quality-form").addEventListener("submit",event=>{event.preventDefault();busy(event.submitter,showQuality);});
async function listSamples() {
  const found=await request("/v1/samples",{after:cursor});
  rows($("samples"),found,s=>[s.id,s.source,s.event_time],s=>button("选择",async()=>{
    $("assign-sample").value=s.id;$("assign-sample").focus();
  }),4,"没有待分派样本");
  $("next-samples").hidden=found.length<100;
  if(found.length) cursor=found[found.length-1].id;
}
$("next-samples").addEventListener("click",()=>busy($("next-samples"),listSamples));
async function showWorkflow(id) {
  const data=await request("/v1/workflows/status",{workflow_id:id});
  selectedWorkflow=id;$("workflow-detail").hidden=false;
  $("workflow-json").textContent=JSON.stringify(data,null,2);
  $("approve-canary").hidden=!(data.state==="WAITING"&&data.stage==="APPROVE_CANARY");
  $("approve-promotion").hidden=!(data.state==="WAITING"&&data.stage==="APPROVE_PROMOTION");
  $("cancel-workflow").hidden=terminal.has(data.state);
}
for(const [id,gate] of [["approve-canary","canary"],["approve-promotion","promotion"]]) {
  $(id).addEventListener("click",()=>busy($(id),async()=>{
    await request("/v1/workflows/approve",{workflow_id:selectedWorkflow,gate});
    notice("审批已记录");await refreshOperator();
  }));
}
$("cancel-workflow").addEventListener("click",()=>busy($("cancel-workflow"),async()=>{
  if(!window.confirm("取消当前迭代？已生成的数据版本会保留。"))return;
  await request("/v1/workflows/cancel",{workflow_id:selectedWorkflow});
  notice("迭代已取消");await refreshOperator();
}));
function names(text) {return text.split(/[,，]/).map(x=>x.trim()).filter(Boolean);}
$("workflow-form").addEventListener("submit",event=>{
  event.preventDefault();busy(event.submitter,async()=>{
    const config=JSON.parse($("workflow-config").value);config.budget=Number($("budget").value);
    const voters=names($("workflow-voters").value);
    if(voters.length){config.voters=voters;config.reviewer=$("workflow-reviewer").value.trim();}
    else if($("workflow-reviewer").value.trim())throw new Error("请同时提供投票人员");
    const id=$("workflow-id").value.trim();
    await request("/v1/workflows/create",{workflow_id:id,configuration:config});
    selectedWorkflow=id;notice("迭代已入队，协调器将逐步执行");await refreshOperator();
  });
});
$("assign-form").addEventListener("submit",event=>{
  event.preventDefault();busy(event.submitter,async()=>{
    await request("/v1/annotations/assign",{sample_id:$("assign-sample").value.trim(),revision:Number($("revision").value),
      voters:names($("assign-voters").value),reviewer:$("assign-reviewer").value.trim()});
    notice("任务已分派");await refreshOperator();
  });
});
async function refreshTasks() {
  const reviewer=session.role==="reviewer";
  $("annotation-title").textContent=reviewer?"独立复核工作台":"标注工作台";
  const tasks=await request(reviewer?"/v1/annotations/review-tasks":"/v1/annotations/tasks");
  $("tasks").replaceChildren();
  if(!tasks.length){const p=document.createElement("p");p.className="muted";p.textContent="暂无待办任务";$("tasks").append(p);}
  for(const task of tasks) {
    const b=button(task.sample_id,()=>showTask(task));b.className="task";
    const sub=document.createElement("span");sub.textContent="修订 "+task.revision+" · "+task.votes_received+"/"+task.votes_required+" 份投票";
    b.append(sub);$("tasks").append(b);
  }
}
async function showTask(task) {
  const reviewer=session.role==="reviewer";
  const details=await request(reviewer?"/v1/annotations/review-detail":"/v1/annotations/detail",task);
  selectedTask={sample_id:details.sample_id,revision:details.revision,details};resetMedia();
  $("task-detail").hidden=false;$("sample-summary").textContent=details.source+" · "+details.feature_schema+" · "+details.event_time;
  $("sample-features").replaceChildren(...details.features.map((v,i)=>{
    const span=document.createElement("span"),feature=details.feature_definitions?.[i];span.className="feature";
    span.textContent=(feature?feature.name:"x"+(i+1))+" = "+Number(v).toPrecision(5)+(feature?" "+feature.unit:"");return span;
  }));
  const warnings=details.quality_warnings||[];
  $("sample-warnings").textContent="质量告警："+warnings.map(w=>w.code+(w.field?" / "+w.field:"")).join("；");
  $("sample-warnings").hidden=!warnings.length;
  $("load-media").hidden=!details.has_media;$("review-evidence").hidden=!reviewer;
  $("vote-evidence").replaceChildren();
  if(reviewer) for(const vote of details.votes) {
    const row=document.createElement("div");row.className="vote-row";
    const left=document.createElement("span");left.textContent=vote.voter;
    const right=document.createElement("span");right.textContent=(vote.label===-1?"无法判断":"类别 "+vote.label)+(vote.confidence==null?"":" · 置信度 "+vote.confidence)+(vote.reason?" · "+vote.reason:"");
    row.append(left,right);$("vote-evidence").append(row);
  }
  $("confidence-field").hidden=reviewer;$("label-reason").value="";$("confidence").value="";
  $("submit-label").textContent=reviewer?"确认复核":"提交标注";
  $("submit-label").disabled=details.state!=="OPEN" || (reviewer&&details.votes.length<details.required_votes);
  const labels=new Set((details.votes||[]).map(v=>v.label));
  $("label-result").value=reviewer&&labels.size===1&&!labels.has(-1)?String([...labels][0]):"0";
}
$("load-media").addEventListener("click",()=>busy($("load-media"),async()=>{
  const reviewer=session.role==="reviewer";const task=selectedTask;
  const blob=await request(reviewer?"/v1/annotations/review-media":"/v1/annotations/media",{sample_id:task.sample_id,revision:task.revision},true);
  if(selectedTask!==task)return;
  resetMedia();mediaURL=URL.createObjectURL(blob);$("preview").src=mediaURL;$("preview").hidden=false;
}));
$("annotation-form").addEventListener("submit",event=>{
  event.preventDefault();busy(event.submitter,async()=>{
    const reviewer=session.role==="reviewer",task=selectedTask;
    if(!task)throw new Error("请选择任务");
    const raw=$("label-result").value, reason=$("label-reason").value.trim();
    const data={sample_id:task.sample_id,revision:task.revision};
    if(reviewer) {
      const labels=new Set(task.details.votes.map(v=>v.label));
      if(raw==="unknown"){data.unresolved=true;data.reason=reason;}
      else if(labels.size===1&&!labels.has(-1)){
        if(Number(raw)!==[...labels][0])throw new Error("一致投票请确认相同类别，或记录无法判断");
      } else {data.arbitration=Number(raw);data.reason=reason;}
    } else {
      data.label=raw==="unknown"?null:Number(raw);data.reason=reason;
      if($("confidence").value!=="")data.confidence=Number($("confidence").value);
    }
    await request(reviewer?"/v1/annotations/review":"/v1/annotations/vote",data);
    notice("结果已保存");selectedTask=null;resetMedia();$("task-detail").hidden=true;await refreshTasks();
  });
});
