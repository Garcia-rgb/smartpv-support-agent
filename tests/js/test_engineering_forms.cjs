const fs=require('fs'), vm=require('vm'), assert=require('assert');
const elements=new Map(), sent=[];
function element(){
  const el={children:[],style:{},value:'',removed:false,appendChild(c){this.children.push(c);},
    setAttribute(){},focus(){},remove(){this.removed=true;},querySelectorAll(){return [];}};
  Object.defineProperty(el,'innerHTML',{set(html){
    this.html=html;
    for(const match of html.matchAll(/id="([^"]+)"/g))elements.set(match[1],element());
    this.form=element();
  }});
  el.querySelector=()=>el.form;
  return el;
}
const context={document:{createElement:element,body:element()},state:{busy:false,userId:'alice'},
  chipBox:element(),$:id=>elements.get(id),send:text=>sent.push(text),showLogin:()=>{},
  wrap:element(),fmt:s=>s,stateBlock:()=>null,scroll:()=>{},
  showPointTableForm:(direction = null)=>{
    const dirEl=element();
    dirEl.value=(direction==='south'||direction==='north')?direction:'';
    elements.set('ptDirection',dirEl);
  }};
vm.createContext(context);
context.window = context;
vm.runInContext(fs.readFileSync('static/answer-format.js','utf8'),context);
vm.runInContext(fs.readFileSync('static/engineering-tools.js','utf8'),context);
assert.equal(context.chipBox.children.length,2);
context.openEngineeringForm('modbus_parse');
elements.get('engData').value='01 03 00 00 00 02 C4 0B';
elements.get('engTransport').value='rtu';elements.get('engDirection').value='request';
context.document.body.children.at(-1).form.onsubmit({preventDefault(){}});
assert.equal(sent.length,1);assert(sent[0].includes('RTU 请求报文'));assert(sent[0].includes('C4 0B'));
context.openEngineeringForm('register_decode');
for(const [id,value] of Object.entries({engData:'0x43C8,0x0000',engType:'FLOAT32',engByte:'big',
  engWord:'unknown',engMultiplier:'0.1',engOffset:'0'}))elements.get(id).value=value;
context.document.body.children.at(-1).form.onsubmit({preventDefault(){}});
assert.equal(sent.length,2);assert(sent[1].includes('字序=unknown'));assert(sent[1].includes('乘数=0.1'));
context.openEngineeringForm('modbus_parse');const old=context.document.body.children.at(-1);
context.showLogin();assert(old.removed);context.state.busy=true;
const count=context.document.body.children.length;context.openEngineeringForm('modbus_parse');
assert.equal(context.document.body.children.length,count);
context.state.busy=false;
const html=fs.readFileSync('static/index.html','utf8');
vm.runInContext(html.slice(html.indexOf('function addBot('),html.indexOf('function addQuizResult(')),context);
context.addBot({answer:'点表制作：北向，上传设备协议Word/PDF。',next_action:'point_table'});
context.wrap.children.at(-1).children[0].children[0].onclick();
assert.equal(elements.get('ptDirection').value,'north');

// 2. 新消息携带 action_params.direction=north 且改写文案，仍按结构化预选 north
context.addBot({answer:'已开启点位整理流程。',next_action:'point_table',action_params:{direction:'north'}});
context.wrap.children.at(-1).children[0].children[0].onclick();
assert.equal(elements.get('ptDirection').value,'north');

// 3. 新消息携带 action_params.direction=south
context.addBot({answer:'自定义点表指引。',next_action:'point_table',action_params:{direction:'south'}});
context.wrap.children.at(-1).children[0].children[0].onclick();
assert.equal(elements.get('ptDirection').value,'south');

// 4. 新消息显式给出 action_params.direction=null 时必须留空，即使文案包含“北向”
context.addBot({answer:'点表制作：北向与南向请先确认。',next_action:'point_table',action_params:{direction:null}});
context.wrap.children.at(-1).children[0].children[0].onclick();
assert.equal(elements.get('ptDirection').value,'');

// 5. 纯历史无结构化字段旧消息仍支持兼容按钮与方向
context.addBot({answer:'点表制作：南向，上传设备协议Word/PDF。'});
context.wrap.children.at(-1).children[0].children[0].onclick();
assert.equal(elements.get('ptDirection').value,'south');

// 6. 验证 openWorkflow 非点表分支不会因不存在的 preselected 变量或 ptDirection 抛错
const wfEl=element();
const wfContext={
  WORKFLOWS:{oam:{title:'数采E',description:'描述',placeholder:'请输入'},pointTable:{label:'点表',placeholder:'上传'}},
  workflowPanel:wfEl,chipBox:element(),input:{placeholder:'',focus(){}},defaultPlaceholder:'问点什么',
  esc:s=>s,closeWorkflow:()=>{},showPointTableForm:()=>{},
};
vm.createContext(wfContext);
vm.runInContext(html.slice(html.indexOf('function openWorkflow('),html.indexOf('Object.entries(WORKFLOWS)')),wfContext);
wfContext.openWorkflow('oam');
assert(wfEl.html.includes('数采E'));

console.log('两种工具参数表单、统一聊天提交、注销清理、北向与结构化点表入口、非点表分支：全部通过');
