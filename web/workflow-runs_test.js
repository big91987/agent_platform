const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');

test('owned run history opens after workflow access is revoked',async()=>{
 const id='a'.repeat(32),run={id:'b'.repeat(32),workflow_id:id,definition:{name:'旧流程'},input:'旧任务',status:'completed'};
 const content={innerHTML:''},calls=[];
 const ctx=vm.createContext({document:{querySelector:()=>content},setInterval,clearInterval,$:()=>content,calls,id,run});
 vm.runInContext(fs.readFileSync(__dirname+'/workflow-runs.js','utf8'),ctx);
 vm.runInContext(`api=async path=>{calls.push(path);if(path==='/api/workflows/'+id){const e=new Error('forbidden');e.status=403;throw e}if(path==='/api/workflow-runs?workflow_id='+id)return [run];throw new Error(path)};heading=(title,description,action)=>'<h1>'+title+'</h1>'+action;esc=x=>x;`,ctx);
 await vm.runInContext('workflowRunsView(id)',ctx);
 assert.match(content.innerHTML,/旧流程 · 运行记录/);
 assert.match(content.innerHTML,new RegExp(run.id));
 assert.doesNotMatch(content.innerHTML,/打开编排/);
 assert.deepEqual(calls,['/api/workflow-runs?workflow_id='+id,'/api/workflows/'+id]);
});

test('workflow overview groups inaccessible history under its own Runs entry',async()=>{
 const id='c'.repeat(32),content={innerHTML:''};
 const ctx=vm.createContext({window:{addEventListener(){}},document:{querySelector:()=>content},state:{me:{admin:false}},$:()=>content});
 vm.runInContext(fs.readFileSync(__dirname+'/workflows.js','utf8'),ctx);
 ctx.id=id;
 vm.runInContext("api=async path=>path==='/api/workflows'?[]:path==='/api/workflow-run-groups'?[{id,name:'历史编排'}]:Promise.reject(Error(path));heading=()=>'<h1>智能体编排</h1>';esc=x=>x;",ctx);
 await vm.runInContext('workflowsView()',ctx);
 assert.match(content.innerHTML,/历史运行/);
 assert.match(content.innerHTML,new RegExp('/workflows/'+id+'/runs'));
 assert.doesNotMatch(content.innerHTML,/workflow-runs\//,'overview must group by workflow, not list all runs');
});

test('run delivery shows only verified deployment links and warns when PR head changed',()=>{
 const ctx=vm.createContext({URL,esc:x=>x});
 vm.runInContext(fs.readFileSync(__dirname+'/workflow-runs.js','utf8'),ctx);
 const base={pull_request_url:'https://github.com/demo/repo/pull/7',actions_url:'https://github.com/demo/repo/actions',run_head_sha:'a'.repeat(40),current_head_sha:'b'.repeat(40),state:'open',draft:true,merged:false,deployments:[]};
 ctx.delivery=base;
 const before=vm.runInContext('workflowDeliveryHTML(delivery)',ctx);
 assert.match(before,/尚未合并/);
 assert.match(before,/原 QA 结论不覆盖当前 PR/);
 assert.doesNotMatch(before,/打开效果地址/);
 ctx.delivery={...base,state:'closed',draft:false,merged:true,main_sha:'c'.repeat(40),deployments:[{environment:'local-preview',state:'success',version:'c'.repeat(40),url:'http://127.0.0.1:5545/admin/',log_url:'https://github.com/demo/repo/actions/runs/1'}]};
 const after=vm.runInContext('workflowDeliveryHTML(delivery)',ctx);
 assert.match(after,/已合并提交/);
 assert.match(after,/查看已合并 PR/);
 assert.match(after,/打开效果地址/);
 assert.match(after,/127\.0\.0\.1:5545/);
 ctx.delivery.deployments.push({...ctx.delivery.deployments[0],version:'d'.repeat(40)});
 const history=vm.runInContext('workflowDeliveryHTML(delivery)',ctx);
 assert.equal((history.match(/打开效果地址/g)||[]).length,1,'historical successes must not link the current fixed address as an old version');
 ctx.delivery.deployments[0].url='javascript:alert(1)';
 assert.doesNotMatch(vm.runInContext('workflowDeliveryHTML(delivery)',ctx),/href="javascript:/);
});

test('actual input drawer reads frozen step context including legacy input',async()=>{
 const elements=new Map(),el=id=>{if(!elements.has(id))elements.set(id,{innerHTML:'',setAttribute(){},focus(){}});return elements.get(id)};
 const ctx=vm.createContext({window:{addEventListener(){}},document:{querySelectorAll:()=>[]},$:el,esc:x=>String(x??''),toast(){},api:async path=>{assert.equal(path,'/api/workflow-runs/run1/steps/2/context');return {role_instructions:'角色正文',project_instructions:['AGENTS.md'],tools:['complete_node'],input:'冻结输入',context_version:0,workflow_revision:7}}});
 for(const f of ['workflow-panel.js','workflow-runs.js'])vm.runInContext(fs.readFileSync(__dirname+'/'+f,'utf8'),ctx);
 vm.runInContext("workflowRunPage={id:'run1',run:{id:'run1',definition:{nodes:[{id:'dev',name:'研发',kind:'agent'}]},steps:[{seq:2,node_id:'dev',status:'completed',result:{summary:'完整结果',artifacts:['result.txt']}}]}}",ctx);
 await vm.runInContext("workflowStepContextDialog('run1',2)",ctx);
 const html=el('#wf-step-details').innerHTML+el('#wf-step-input-content').innerHTML;
 assert.match(html,/冻结输入/);assert.match(html,/AGENTS.md/);assert.match(html,/complete_node/);assert.match(html,/readonly/);
 assert.match(html,/role="tablist"/);assert.match(html,/完整结果/);
 el('#wf-step-panel-close').onclick();assert.equal(el('#wf-step-details').hidden,true);
});
test('continuation budget is paused for inspection and does not invent a user question',async()=>{
 const elements=new Map(),el=id=>{if(!elements.has(id))elements.set(id,{innerHTML:'',querySelectorAll:()=>[]});return elements.get(id)};
 const run={id:'run',workflow_id:'workflow',status:'waiting',seq:1,input:'task',definition:{name:'预算验收',revision:1,nodes:[{id:'dev',name:'研发',kind:'agent',prompt:'执行'}],edges:[]},steps:[{seq:1,node_id:'dev',status:'waiting',wait_kind:'limit',wait_reason:'已达到2次上限',continuations:2,conversation_id:'conv'}]};
 const ctx=vm.createContext({esc:x=>String(x??''),$:el,document:{querySelectorAll:()=>[]},api:async path=>path.endsWith('/notifications')?[]:run});
 vm.runInContext(fs.readFileSync(__dirname+'/workflow-runs.js','utf8'),ctx);
 vm.runInContext("workflowRunPage={id:'run'}",ctx);await vm.runInContext("refreshWorkflowRun('run')",ctx);
 assert.match(el('#wf-run-header').innerHTML,/自动继续上限/);
 assert.match(el('#wf-run-controls').innerHTML,/节点尚未完成/);
 assert.doesNotMatch(el('#wf-run-controls').innerHTML,/继续澄清/);
});
test('open result drawer follows a newly accepted result on the same node execution',async()=>{
 const elements=new Map(),el=id=>{if(!elements.has(id))elements.set(id,{innerHTML:'',querySelectorAll:()=>[],setAttribute(){},focus(){}});return elements.get(id)};
 const run={id:'run',workflow_id:'wf',status:'running',seq:1,input:'task',definition:{name:'测试',revision:1,nodes:[{id:'dev',name:'研发',kind:'agent'}],edges:[]},steps:[{seq:1,node_id:'dev',status:'running',conversation_id:'conv'}]};
 const ctx=vm.createContext({window:{addEventListener(){}},document:{querySelectorAll:()=>[]},esc:x=>String(x??''),$:el,api:async path=>path.endsWith('/notifications')?[]:run});
 for(const f of ['workflow-panel.js','workflow-runs.js'])vm.runInContext(fs.readFileSync(__dirname+'/'+f,'utf8'),ctx);
 vm.runInContext("workflowRunPage={id:'run'}",ctx);await vm.runInContext("refreshWorkflowRun('run')",ctx);await vm.runInContext("workflowStepDetails('run',1,'result')",ctx);
 assert.match(el('#wf-step-details').innerHTML,/尚无已接受/);
 run.steps[0].result={summary:'已接受的最新结果'};run.steps[0].status='completed';
 await vm.runInContext("refreshWorkflowRun('run')",ctx);
 assert.match(el('#wf-step-details').innerHTML,/已接受的最新结果/);
});

test('completed node labels previous waiting as history and unchanged refresh preserves the drawer DOM',()=>{
 const elements=new Map(),el=id=>{if(!elements.has(id))elements.set(id,{innerHTML:'',setAttribute(){},focus(){}});return elements.get(id)};
 const ctx=vm.createContext({window:{addEventListener(){}},document:{querySelectorAll:()=>[]},esc:x=>String(x??''),$:el});
 for(const f of ['workflow-panel.js','workflow-runs.js'])vm.runInContext(fs.readFileSync(__dirname+'/'+f,'utf8'),ctx);
 vm.runInContext("workflowRunPage={id:'run',selectedStep:2,stepTab:'result',run:{input:'task'}};step={seq:2,node_id:'dev',status:'completed',wait_kind:'input',wait_reason:'账单周期',result:{summary:'已交付'}};node={id:'dev',name:'研发',kind:'agent'};renderWorkflowStepDetails(workflowRunPage,step,node)",ctx);
 assert.match(el('#wf-step-details').innerHTML,/历史等待记录 · /);
 el('#wf-step-details').innerHTML+='<!-- reading state -->';
 vm.runInContext('renderWorkflowStepDetails(workflowRunPage,step,node)',ctx);
 assert.match(el('#wf-step-details').innerHTML,/reading state/);
});
test('typed completion output remains readable in step details',async()=>{
 const elements=new Map(),el=id=>{if(!elements.has(id))elements.set(id,{innerHTML:'',setAttribute(){},focus(){}});return elements.get(id)};
 const ctx=vm.createContext({window:{addEventListener(){}},document:{querySelectorAll:()=>[]},$:el,esc:x=>String(x??'')});
 for(const f of ['workflow-panel.js','workflow-runs.js'])vm.runInContext(fs.readFileSync(__dirname+'/'+f,'utf8'),ctx);
 vm.runInContext("workflowRunPage={id:'r',run:{id:'r',definition:{nodes:[{id:'dev',name:'检查',kind:'agent'}]},steps:[{seq:1,node_id:'dev',status:'completed',result:{summary:'完成',inputs:{verdict:{passed:true},files:['a','b']}}}]}}",ctx);
 await vm.runInContext("workflowStepDetails('r',1)",ctx);
 assert.doesNotMatch(el('#wf-step-details').innerHTML,/\[object Object\]/);
 assert.match(el('#wf-step-details').innerHTML,/<dd>\{"passed":true\}<\/dd>/);
 assert.match(el('#wf-step-details').innerHTML,/<dd>\["a","b"\]<\/dd>/);
});

test('exhausted run exposes inspected bounded return without replaying the completed command',async()=>{
 const elements=new Map(),el=id=>{if(!elements.has(id))elements.set(id,{innerHTML:'',querySelectorAll:()=>[]});return elements.get(id)};
 const run={id:'run',workflow_id:'wf',status:'failed',seq:40,max_steps:40,error:'maximum node executions reached; inspect loop before starting another run',input:'task',definition:{name:'测试',revision:1,max_steps:40,nodes:[{id:'tests',name:'固定测试',kind:'connector'},{id:'dev',name:'研发',kind:'agent'}],edges:[{source:'tests',route:'failed',target:'dev'}]},steps:[{seq:40,node_id:'tests',status:'completed',connector_dispatched:true,result:{route:'failed',summary:'exit 2'}}]};
 const calls=[];
 const ctx=vm.createContext({esc:x=>String(x??''),$:el,toast(){},document:{querySelectorAll:()=>[]},api:async(path,method,body)=>{if(method==='POST')calls.push({path,body});return path.endsWith('/notifications')?[]:run}});
 vm.runInContext(fs.readFileSync(__dirname+'/workflow-runs.js','utf8'),ctx);
 vm.runInContext("workflowRunPage={id:'run'}",ctx);await vm.runInContext("refreshWorkflowRun('run')",ctx);
 const html=el('#wf-run-controls').innerHTML;
 assert.match(html,/id="wf-return-form"/);
 assert.match(html,/id="wf-return-max-steps"/);
 assert.match(html,/min="41" max="1000"/);
 assert.match(html,/value="dev" selected/);
 assert.doesNotMatch(html,/id="wf-resume-form"/);
 el('#wf-return-target').value='dev';el('#wf-return-reason').value=' inspected failure ';el('#wf-return-max-steps').value='60';
 await el('#wf-return-form').onsubmit({preventDefault(){}});
 assert.equal(calls.length,1);assert.equal(calls[0].path,'/api/workflow-runs/run/return');assert.equal(calls[0].body.max_steps,60);assert.equal(calls[0].body.target,'dev');assert.equal(calls[0].body.seq,40);
});

test('execution shows frozen arguments and original tool result without offering replay',async()=>{
 const elements=new Map(),el=id=>{if(!elements.has(id))elements.set(id,{innerHTML:'',querySelectorAll:()=>[],setAttribute(){},focus(){}});return elements.get(id)};
 const run={id:'r',workflow_id:'wf',status:'failed',seq:1,input:'task',definition:{name:'工具操作',revision:1,nodes:[{id:'call',kind:'execution',name:'写入',execution:{mode:'mcp',server_id:'github',tool:'create_issue',arguments:{title:'指定标题'}}}],edges:[]},steps:[{seq:1,node_id:'call',status:'failed',execution_dispatched:true,execution_receipt:{kind:'mcp',mcp:{isError:true,content:[{type:'text',text:'业务拒绝原文'}],structuredContent:{code:'quota'}}}}]};
 const ctx=vm.createContext({window:{addEventListener(){}},document:{querySelectorAll:()=>[]},esc:x=>String(x??''),$:el,api:async path=>path.endsWith('/notifications')?[]:run});
 for(const f of ['workflow-panel.js','workflow-runs.js'])vm.runInContext(fs.readFileSync(__dirname+'/'+f,'utf8'),ctx);
 vm.runInContext("workflowRunPage={id:'r'}",ctx);await vm.runInContext("refreshWorkflowRun('r');",ctx);await vm.runInContext("workflowStepDetails('r',1,'result')",ctx);
 assert.match(el('#wf-step-details').innerHTML,/业务拒绝原文/);
 assert.match(el('#wf-step-details').innerHTML,/指定标题/);
 assert.match(el('#wf-step-details').innerHTML,/quota/);
 assert.doesNotMatch(el('#wf-run-controls').innerHTML,/id="wf-resume-form"/);
});

test('released Run environment displays its history and offers no resume or return',async()=>{
 const elements=new Map(),el=id=>{if(!elements.has(id))elements.set(id,{innerHTML:'',querySelectorAll:()=>[]});return elements.get(id)};
 const run={id:'run',workflow_id:'workflow',status:'stopped',seq:1,input:'task',environment:{status:'released',id:'env1',image:'fixed-image',updated:'2026-10-13T00:00:00Z',history:[{status:'unconfirmed',error:'creation response lost'},{status:'ready'},{status:'released'}]},definition:{name:'隔离环境',revision:1,max_steps:10,nodes:[{id:'review',name:'人工检查',kind:'approval'}],edges:[]},steps:[{seq:1,node_id:'review',status:'stopped'}]};
 const ctx=vm.createContext({esc:x=>String(x??''),$:el,document:{querySelectorAll:()=>[]},api:async path=>path.endsWith('/notifications')?[]:run});
 vm.runInContext(fs.readFileSync(__dirname+'/workflow-runs.js','utf8'),ctx);
 vm.runInContext("workflowRunPage={id:'run'}",ctx);await vm.runInContext("refreshWorkflowRun('run')",ctx);
 assert.match(el('#wf-run-controls').innerHTML,/环境已释放/);
 assert.match(el('#wf-run-controls').innerHTML,/creation response lost/);
 assert.doesNotMatch(el('#wf-run-controls').innerHTML,/id="wf-resume-form"|id="wf-return-form"/);
});

test('unknown native process blocks continuation and preserves explicit environment recovery',async()=>{
 const elements=new Map(),el=id=>{if(!elements.has(id))elements.set(id,{innerHTML:'',querySelectorAll:()=>[]});return elements.get(id)};
 const run={id:'run',workflow_id:'workflow',status:'failed',seq:1,input:'task',definition:{name:'原生恢复',revision:1,max_steps:10,nodes:[{id:'dev',name:'研发',kind:'agent'}],edges:[]},steps:[{seq:1,node_id:'dev',status:'failed',conversation_id:'conv'}],environment:{status:'ready',id:'owned',image:'runtime',history:[]},native_processes:[{status:'unconfirmed',error:'原进程结果未知'}]};
 const ctx=vm.createContext({esc:x=>String(x??''),$:el,document:{querySelectorAll:()=>[]},api:async path=>path.endsWith('/notifications')?[]:run});
 vm.runInContext(fs.readFileSync(__dirname+'/workflow-runs.js','utf8'),ctx);
 vm.runInContext("workflowRunPage={id:'run'}",ctx);await vm.runInContext("refreshWorkflowRun('run')",ctx);
 const html=[...elements.values()].map(x=>x.innerHTML).join('');
 assert.match(html,/原生执行结果待核对/);assert.match(html,/核对环境/);assert.match(html,/释放环境/);assert.doesNotMatch(html,/id="wf-resume-form"|id="wf-return-form"/);
});


test('execution details show recorded directory and variable sources without resolving credentials',()=>{
 const ctx=vm.createContext({esc:x=>String(x??'')});vm.runInContext(fs.readFileSync(__dirname+'/workflow-runs.js','utf8'),ctx);
 ctx.run={workspace_path:'/workspace',definition:{environment:'opensandbox'}};
 ctx.step={execution_receipt:{cwd:'/workspace/services/api',env_names:['APP_ENV','TOKEN','WORKFLOW_INPUT_FILE']}};
 ctx.node={execution:{mode:'command',env:{APP_ENV:'test'},env_refs:{TOKEN:'PROJECT_TOKEN'}}};
 const html=vm.runInContext('workflowExecutionLocationHTML(run,step,node)',ctx);
 assert.match(html,/\/workspace\/services\/api/);assert.match(html,/APP_ENV · 节点配置/);assert.match(html,/TOKEN · 引用 PROJECT_TOKEN/);assert.match(html,/WORKFLOW_INPUT_FILE · 运行输入文件/);
 ctx.node.execution.mode='mcp';assert.doesNotMatch(vm.runInContext('workflowExecutionLocationHTML(run,step,node)',ctx),/\/workspace/);
});

test('start dialog submits a configured choice through the existing parameters field',async()=>{
 const form={},fields={'#wf-start-form':form,'#wf-task':{value:'task'},'#wf-workspace':{value:'/work'},'#wf-input-test_scope':{value:'quick'},'#dialog':{close(){}}};
 let html,req;
 const ctx=vm.createContext({
  w:{id:'wf',name:'研发',revision:1,entry:'start',start_nodes:[],nodes:[],input_choices:[{key:'test_scope',label:'测试范围',options:[{value:'full',label:'全量'},{value:'quick',label:'快速'}]}]},
  $:id=>fields[id],esc:x=>String(x),dialog:value=>{html=value},go(){},toast:error=>{throw Error(error)},
  api:async(path,method,data)=>{req={path,method,data};return {id:'run'}},
  platformInputs:{body:(key,args)=>args,accepted(){}}
 });
 vm.runInContext(fs.readFileSync(__dirname+'/workflow-runs.js','utf8'),ctx);
 await vm.runInContext('startWorkflowDialog(w)',ctx);
 assert.match(html,/测试范围/);
 assert.match(html,/<option value="quick">快速<\/option>/);
 await form.onsubmit({submitter:{},preventDefault(){}});
 assert.equal(req.data.parameters.test_scope,'quick');
});
