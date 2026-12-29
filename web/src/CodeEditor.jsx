// 源码工作区：Monaco 本机资源、SDK提示、静态检查及版本恢复；编辑不会启动交易。
import React,{useEffect,useRef,useState} from 'react';
import * as monaco from 'monaco-editor/esm/vs/editor/editor.api';
import 'monaco-editor/esm/vs/basic-languages/python/python.contribution';
import 'monaco-editor/esm/vs/editor/contrib/suggest/browser/suggestController.js';
import 'monaco-editor/esm/vs/editor/contrib/snippet/browser/snippetController2.js';
import 'monaco-editor/esm/vs/editor/contrib/parameterHints/browser/parameterHints.js';
import 'monaco-editor/esm/vs/editor/contrib/hover/browser/hoverContribution.js';
import 'monaco-editor/esm/vs/editor/contrib/find/browser/findController.js';
import 'monaco-editor/esm/vs/editor/contrib/folding/browser/folding.js';
import 'monaco-editor/esm/vs/editor/contrib/comment/browser/comment.js';
import 'monaco-editor/esm/vs/editor/contrib/linesOperations/browser/linesOperations.js';
import 'monaco-editor/esm/vs/editor/contrib/contextmenu/browser/contextmenu.js';
import EditorWorker from 'monaco-editor/esm/vs/editor/editor.worker?worker';
import {X,Plus,Save,Check,Code2,BookOpen,History,Play,Search,Trash2,FileCode2,ChevronDown,PanelRightClose,RotateCcw,Copy,ExternalLink,LoaderCircle,AlertCircle} from 'lucide-react';
import './editor.css';

self.MonacoEnvironment={getWorker:()=>new EditorWorker()};

// 编辑器请求使用同源会话和写入标识，不直接执行用户源码。
async function request(path,method='GET',body){
  const response=await fetch('/api'+path,{method,headers:{'Content-Type':'application/json','X-Quant-Request':'1'},credentials:'same-origin',...(body===undefined?{}:{body:JSON.stringify(body)})});
  const data=await response.json();if(!response.ok)throw Error(typeof data.detail==='string'?data.detail:'请求失败，请检查输入');return data;
}

const STARTER=`"""双均线趋势
快均线高于慢均线时持有多单，否则空仓；只使用已完成K线。
"""
import os
import pandas as pd
from tqsdk import TqApi, TqAuth, TqKq, TargetPosTask
from tqsdk.ta import MA

SYMBOL = ""  # 青序启动时绑定；独立运行前填写实际期货合约
BAR_SECONDS = 60
fast = 5  # 快均线周期
slow = 20  # 慢均线周期
lots = 1  # 目标手数

if fast < 2 or slow <= fast or slow > 500:
    raise ValueError("均线周期须满足2≤快线＜慢线≤500")
if lots < 1 or lots > 10:
    raise ValueError("手数须在1至10之间")

# 独立运行时设置环境变量；在青序中由本次启动配置选择认证、账户及回测区间。
if not SYMBOL:
    raise ValueError("请先指定交易合约")

with TqApi(TqKq(), auth=TqAuth(os.getenv("TQ_USER", "快期账户"), os.getenv("TQ_PASSWORD", "快期密码"))) as api:
    klines = api.get_kline_serial(SYMBOL, BAR_SECONDS, data_length=slow + 2)
    target_pos = TargetPosTask(api, SYMBOL, offset_priority="今昨,开")
    last_bar = None
    while True:
        api.wait_update()
        current_bar = int(klines.datetime.iloc[-1])
        if current_bar == last_bar or not api.is_serial_ready(klines):
            continue
        fast_ma = MA(klines, fast).ma.iloc[-2]
        slow_ma = MA(klines, slow).ma.iloc[-2]
        if pd.isna(fast_ma) or pd.isna(slow_ma):
            continue
        last_bar = current_bar
        # 天勤原始序列最后一根可能形成中，因此读取倒数第二根的均线。
        target_pos.set_target_volume(lots if fast_ma > slow_ma else 0)
        print(f"完整K线快均线{fast_ma:.2f}，慢均线{slow_ma:.2f}")
`;

const SDK_STARTER=`"""MACD原生示例
仅演示官方MACD指标与目标持仓接口，参数和交易规则请按自己的研究确定。
"""
import os
import pandas as pd
from tqsdk import TqApi, TqAuth, TqKq, TargetPosTask
from tqsdk.ta import MACD

SYMBOL = ""  # 青序启动时绑定；独立运行前填写实际期货合约
BAR_SECONDS = 900
short = 12  # MACD快周期
long = 26  # MACD慢周期
signal = 9  # 信号线周期
lots = 1  # 目标手数

if short < 1 or long <= short or signal < 1:
    raise ValueError("MACD周期须为正数且快周期小于慢周期")
if lots < 1 or lots > 10:
    raise ValueError("手数须在1至10之间")

if not SYMBOL:
    raise ValueError("请先指定交易合约")

with TqApi(TqKq(), auth=TqAuth(os.getenv("TQ_USER", "快期账户"), os.getenv("TQ_PASSWORD", "快期密码"))) as api:
    klines = api.get_kline_serial(SYMBOL, BAR_SECONDS, data_length=max(300, long * 10))
    target_pos = TargetPosTask(api, SYMBOL, offset_priority="今昨,开")
    while True:
        api.wait_update()
        if not api.is_changing(klines.iloc[-1], "datetime"):
            continue
        indicator = MACD(klines, short, long, signal)
        diff = indicator["diff"].iloc[-2]
        dea = indicator["dea"].iloc[-2]
        if pd.isna(diff) or pd.isna(dea):
            continue
        # diff是DataFrame已有的方法名，因此用中括号读取指标列。
        target_pos.set_target_volume(lots if diff > dea else 0)
        print(f"完整K线MACD：DIFF={diff:.4f}，DEA={dea:.4f}")
`;

function aliases(source){
  const map={tqsdk:'tqsdk',ta:'tqsdk.ta',tafunc:'tqsdk.tafunc',api:'tqsdk.TqApi'};
  for(const line of source.split('\n')){
    let m=line.match(/^\s*import\s+(tqsdk(?:\.\w+)*)(?:\s+as\s+(\w+))?/);if(m)map[m[2]||m[1].split('.')[0]]=m[2]?m[1]:'tqsdk';
    m=line.match(/^\s*from\s+(tqsdk(?:\.\w+)*)\s+import\s+(.+)$/);if(m)for(const part of m[2].split(',')){const v=part.trim().match(/^(\w+)(?:\s+as\s+(\w+))?/);if(v)map[v[2]||v[1]]=m[1]+'.'+v[1]}
  }
  return map;
}
function canonical(text,map){const [first,...rest]=text.split('.');return (map[first]||first)+(rest.length?'.'+rest.join('.'): '')}
// 补全和侧栏共用参数建议。仅复用脚本已有的合约变量，不在源码中写入月份。
function contractName(source){
  return source.match(/^(symbol)[ \t]*(?::[ \t]*str[ \t]*)?=[ \t]*["']/im)?.[1];
}
function callArgs(entry,symbol){
  return entry.parameters.filter(p=>p.required||(symbol&&entry.path.endsWith('.get_position')&&p.name==='symbol'))
    .map(p=>symbol&&p.name==='symbol'?symbol:p.name);
}
function callText(entry,prefix,symbol){
  const required=callArgs(entry,symbol).map((arg,i)=>'${'+(i+1)+':'+arg+'}');
  return prefix+'('+required.join(', ')+')';
}
function providers(reference,editorRef){
  const entries=reference.entries||[],byPath=new Map(entries.map(e=>[e.path,e]));
  const all=[...entries,...reference.modules.map(path=>({path,name:path.split('.').at(-1),kind:'module',summary:'天勤SDK模块',parameters:[],signature:'',documentation:''}))];
  const disposables=[];
  const kind=e=>e.kind==='module'?monaco.languages.CompletionItemKind.Module:e.kind==='class'?monaco.languages.CompletionItemKind.Class:e.kind==='method'?monaco.languages.CompletionItemKind.Method:monaco.languages.CompletionItemKind.Function;
  disposables.push(monaco.languages.registerCompletionItemProvider('python',{
    triggerCharacters:['.'],provideCompletionItems(model,pos){
      if(model!==editorRef.current?.getModel())return {suggestions:[]};
      const word=model.getWordUntilPosition(pos),before=model.getLineContent(pos.lineNumber).slice(0,pos.column-1);
      const range={startLineNumber:pos.lineNumber,endLineNumber:pos.lineNumber,startColumn:word.startColumn,endColumn:pos.column};
      const text=model.getValue(),map=aliases(text),symbol=contractName(text);let candidates=[],prefix='';
      const dotted=before.match(/([A-Za-z_]\w*(?:\.\w+)*)\.\w*$/);
      const from=before.match(/from\s+(tqsdk(?:\.\w+)*)\s+import\s+\w*$/);
      if(dotted||from){prefix=canonical(from?from[1]:dotted[1],map);candidates=all.filter(e=>e.path.startsWith(prefix+'.')&&!e.path.slice(prefix.length+1).includes('.'))}
      else {
        const imported=Object.entries(map).map(([name,path])=>byPath.has(path)?{...byPath.get(path),name,bound:name}:null).filter(Boolean);
        candidates=[...imported,...all.filter(e=>e.module==='tqsdk.ta'||e.module==='tqsdk.tafunc'||e.path.split('.').length===2)].filter((e,i,arr)=>arr.findIndex(v=>v.path===e.path&&v.name===e.name)===i);
      }
      return {suggestions:candidates.map(e=>{
        const plainImport=!!from;
        const bound=prefix?e.name:e.bound||(e.module==='tqsdk.ta'?'ta.'+e.name:e.module==='tqsdk.tafunc'?'tafunc.'+e.name:e.name);
        return {label:e.name,kind:kind(e),detail:e.path+e.signature,documentation:{value:e.summary+'\n\n'+(e.documentation||'')},insertText:plainImport||e.kind==='module'?e.name:callText(e,bound,symbol),insertTextRules:monaco.languages.CompletionItemInsertTextRule.InsertAsSnippet,range,sortText:(e.usage==='indicator'?'0':'1')+e.name};
      })};
    }
  }));
  disposables.push(monaco.languages.registerHoverProvider('python',{provideHover(model,pos){
    if(model!==editorRef.current?.getModel())return;
    const line=model.getLineContent(pos.lineNumber),regex=/[A-Za-z_]\w*(?:\.\w+)*/g;let m;
    while((m=regex.exec(line))){if(m.index<=pos.column-1&&m.index+m[0].length>=pos.column-1){const e=byPath.get(canonical(m[0],aliases(model.getValue())));if(e)return {range:new monaco.Range(pos.lineNumber,m.index+1,pos.lineNumber,m.index+m[0].length+1),contents:[{value:'```python\n'+e.path+e.signature+'\n```'},{value:e.documentation||e.summary}]};}}
  }}));
  disposables.push(monaco.languages.registerSignatureHelpProvider('python',{
    signatureHelpTriggerCharacters:['(',','],signatureHelpRetriggerCharacters:[','],provideSignatureHelp(model,pos){
      if(model!==editorRef.current?.getModel())return;
      const text=model.getValueInRange(new monaco.Range(1,1,pos.lineNumber,pos.column));
      let depth=0,open=-1;for(let i=text.length-1;i>=0;i--){if(text[i]===')')depth++;if(text[i]==='('){if(depth===0){open=i;break}depth--}}
      if(open<0)return;const call=text.slice(0,open).match(/([A-Za-z_]\w*(?:\.\w+)*)\s*$/);if(!call)return;
      const e=byPath.get(canonical(call[1],aliases(model.getValue())));if(!e)return;
      const current=text.slice(open+1);let nested=0,parameter=0;for(const c of current){if('([{'.includes(c))nested++;else if(')]}'.includes(c))nested--;else if(c===','&&nested===0)parameter++}
      return {value:{signatures:[{label:e.name+e.signature,documentation:{value:e.summary},parameters:e.parameters.map(p=>({label:p.label,documentation:p.required?'必填参数':'可选参数'}))}],activeSignature:0,activeParameter:Math.min(parameter,Math.max(0,e.parameters.length-1))},dispose(){}};
    }
  }));
  return ()=>disposables.forEach(d=>d.dispose());
}

export default function CodeEditor({initialPlugin,onClose,onUse,onChanged}){
  const host=useRef(),editorRef=useRef(),sourceRef=useRef(''),dirtyRef=useRef(false),sourceChange=useRef(),syncing=useRef(false);
  const [review,setReview]=useState(false);
  const [files,setFiles]=useState([]),[plugin,setPlugin]=useState(initialPlugin||''),[source,setSource]=useState(''),[revision,setRevision]=useState(null),[versions,setVersions]=useState([]),[selectedVersion,setSelectedVersion]=useState(''),[dirty,setDirty]=useState(false),[isNew,setIsNew]=useState(!initialPlugin),[loading,setLoading]=useState(true),[busy,setBusy]=useState(false),[error,setError]=useState(''),[notice,setNotice]=useState(''),[check,setCheck]=useState(null),[position,setPosition]=useState({lineNumber:1,column:1}),[reference,setReference]=useState(null),[query,setQuery]=useState(''),[group,setGroup]=useState('all'),[selected,setSelected]=useState(null),[showSdk,setShowSdk]=useState(innerWidth>1100),[editorReady,setEditorReady]=useState(false);
  sourceRef.current=source;dirtyRef.current=dirty;
  const refreshFiles=async()=>{const f=await request('/code');setFiles(f);return f};
  const replaceSource=(text,modified=false)=>{sourceRef.current=text;setSource(text);setDirty(modified);dirtyRef.current=modified;setCheck(null)};
  async function load(name,ask=true){
    if(ask&&dirtyRef.current&&!confirm('当前代码尚未保存，确定切换并放弃修改？'))return;
    setLoading(true);setError('');setNotice('');
    try{const f=await request('/code/'+name);setPlugin(name);setRevision(f.revision);setVersions(f.versions);setIsNew(false);setSelectedVersion('');replaceSource(f.source);setCheck(f.error?{ok:false,diagnostics:[f.error]}:null)}catch(e){setError(e.message)}finally{setLoading(false)}
  }
  function createNew(text=STARTER){if(dirtyRef.current&&!confirm('当前代码尚未保存，确定新建并放弃修改？'))return;setPlugin('custom_strategy');setIsNew(true);setRevision(null);setVersions([]);setSelectedVersion('');replaceSource(text,true);setError('');setNotice('普通Python脚本保存后即可配置运行；顶部 SYMBOL 留空，启动时选择实际合约。行情、持仓和调仓共用 SYMBOL。');setLoading(false)}
  useEffect(()=>{let alive=true;refreshFiles().then(()=>{if(initialPlugin)load(initialPlugin,false);else createNew()}).catch(e=>{setError(e.message);setLoading(false)});request('/sdk/reference').then(r=>{if(alive)setReference(r)}).catch(e=>{if(alive)setError(e.message)});return()=>{alive=false}},[]);
  sourceChange.current=text=>{setSource(text);sourceRef.current=text;setDirty(true);dirtyRef.current=true;setNotice('')};
  useEffect(()=>{
    const ed=monaco.editor.create(host.current,{value:sourceRef.current,language:'python',theme:'vs',automaticLayout:true,minimap:{enabled:false},fontFamily:'Cascadia Code, Consolas, monospace',fontSize:14,lineHeight:23,tabSize:4,insertSpaces:true,scrollBeyondLastLine:false,padding:{top:18,bottom:20},wordWrap:'off',quickSuggestions:true,parameterHints:{enabled:true},suggest:{showWords:true},fixedOverflowWidgets:true,accessibilitySupport:'on',ariaLabel:'Python策略代码编辑器'});
    editorRef.current=ed;const changed=ed.onDidChangeModelContent(()=>{if(!syncing.current)sourceChange.current?.(ed.getValue())});
    const cursor=ed.onDidChangeCursorPosition(e=>setPosition(e.position));setEditorReady(true);
    return()=>{changed.dispose();cursor.dispose();ed.getModel()?.dispose();ed.dispose();editorRef.current=null};
  },[]);
  useEffect(()=>{const ed=editorRef.current;if(ed&&ed.getValue()!==source){syncing.current=true;ed.setValue(source);syncing.current=false}},[source]);
  useEffect(()=>{if(reference&&editorReady)return providers(reference,editorRef)},[reference,editorReady]);
  async function validate(text=sourceRef.current){
    try{const result=await request('/code/check','POST',{source:text});if(sourceRef.current===text)setCheck(result);return result}catch(e){setError(e.message);return null}
  }
  useEffect(()=>{if(loading)return;const timer=setTimeout(()=>validate(source),900);return()=>clearTimeout(timer)},[source,loading]);
  useEffect(()=>{const model=editorRef.current?.getModel();if(model)monaco.editor.setModelMarkers(model,'strategy-check',(check?.diagnostics||[]).map(d=>({severity:d.severity==='warning'?monaco.MarkerSeverity.Warning:monaco.MarkerSeverity.Error,message:d.message,startLineNumber:d.line,startColumn:d.column,endLineNumber:d.line,endColumn:d.column+1})))},[check]);
  useEffect(()=>{const before=e=>{if(dirtyRef.current){e.preventDefault();e.returnValue=''}};window.addEventListener('beforeunload',before);return()=>window.removeEventListener('beforeunload',before)},[]);
  useEffect(()=>{const previous=document.body.style.overflow;document.body.style.overflow='hidden';return()=>{document.body.style.overflow=previous}},[]);
  const saveRef=useRef();saveRef.current=save;
  useEffect(()=>{if(!editorReady)return;const ed=editorRef.current;ed.addAction({id:'qingxu.save',label:'保存策略源码',keybindings:[monaco.KeyMod.CtrlCmd|monaco.KeyCode.KeyS],run:()=>saveRef.current()});ed.addAction({id:'qingxu.check',label:'检查策略源码',keybindings:[monaco.KeyMod.CtrlCmd|monaco.KeyCode.Enter],run:()=>validate()})},[editorReady]);
  async function save(){
    if(busy)return false;setBusy(true);setError('');
    try{const savingSource=sourceRef.current;const result=await validate(savingSource);if(!result?.ok){setNotice('请先修正检查结果中的错误。');return false}const f=await request('/code/'+encodeURIComponent(plugin),'PUT',{source:savingSource,base_revision:revision,message:'网页代码编辑器保存'});setRevision(f.revision);setVersions(f.versions);setIsNew(false);const changed=sourceRef.current!==savingSource;setDirty(changed);dirtyRef.current=changed;await refreshFiles();onChanged();setNotice(changed?'版本已保存；保存期间产生的新修改仍未保存。':'源码已保存；已有运行使用原代码快照，不受本次修改影响。');return !changed}catch(e){setError(e.message);return false}finally{setBusy(false)}
  }
  async function useCode(){const ok=!dirty&&!isNew||await save();if(!ok)return;const result=await validate();if(result?.ok)onUse(plugin)}
  async function restore(id){if(!id)return;if(dirtyRef.current&&!confirm('放弃当前未保存修改，载入所选历史版本？'))return;setBusy(true);try{const v=await request('/code/'+plugin+'/versions/'+id);replaceSource(v.source,true);setSelectedVersion(id);setNotice('已载入历史版本。点击保存后才会替换当前模板。')}catch(e){setError(e.message)}finally{setBusy(false)}}
  async function remove(){if(isNew)return;if(!confirm('删除这个源码模板？需要先删除关联策略实例；历史运行和源码版本会保留。'))return;setBusy(true);try{await request('/code/'+plugin,'DELETE',{base_revision:revision});await refreshFiles();onChanged();createNew();setNotice('模板已删除，历史版本和运行结果保留。')}catch(e){setError(e.message)}finally{setBusy(false)}}
  function close(){if(!dirtyRef.current||confirm('代码尚未保存，确定关闭并放弃修改？'))onClose()}
  function jump(d){const ed=editorRef.current;ed.setPosition({lineNumber:d.line,column:d.column});ed.revealLineInCenter(d.line);ed.focus()}
  async function insert(e){
    const ed=editorRef.current,model=ed.getModel(),selection=ed.getSelection();
    let current=model.getValue();
    const imported=Object.entries(aliases(current)).find(([name,path])=>path===e.path);
    let name=imported?.[0]||e.name,header='';
    if(e.path.startsWith('tqsdk.TqApi.'))name='api.'+e.name;
    else if(e.path.startsWith('tqsdk.TargetPosTask.')||e.path.startsWith('tqsdk.lib.TargetPosTask.'))name='target_pos.'+e.name;
    else if(!imported){const module=e.path.slice(0,e.path.lastIndexOf('.'));header='from '+module+' import '+e.name+'\n';}
    const call=name+'('+callArgs(e,contractName(current)).join(', ')+')';
    const begin=model.getOffsetAt(selection.getStartPosition()),end=model.getOffsetAt(selection.getEndPosition());
    current=current.slice(0,begin)+call+current.slice(end);
    // Python要求模块说明、__future__在前，由静态解析确定安全的导入位置。
    const before=sourceRef.current;
    try{
      if(header){
        const checked=await request('/code/check','POST',{source:current});
        if(sourceRef.current!==before){setError('插入期间源码已修改，请在新的光标位置重试。');return;}
        if(!checked.ok){setError('请先修复Python语法，再插入需要自动导入的接口。');return;}
        const offset=Array.from(current).slice(0,checked.import_offset||0).join('').length;
        current=current.slice(0,offset)+(offset&&!current.slice(0,offset).endsWith('\n')?'\n':'')+header+current.slice(offset);
      }
      replaceSource(current,true);ed.focus();setNotice('已插入原生SDK调用，请核对变量、账户配置和接口权限。');
    }catch(err){setError(err.message);}
  }
  function download(){const file=new Blob([sourceRef.current],{type:'text/x-python;charset=utf-8'});const url=URL.createObjectURL(file);const link=document.createElement('a');link.href=url;link.download=(plugin||'strategy')+'.py';link.click();URL.revokeObjectURL(url);}
  const matching=(reference?.entries||[]).filter(e=>(group==='all'||e.module===group)&&(!query||(e.path+' '+e.summary+' '+e.signature).toLowerCase().includes(query.toLowerCase())));
  return <div className="code-overlay" role="dialog" aria-modal="true" aria-label="策略代码编辑器"><div className={'code-workspace '+(!showSdk?'sdk-hidden':'')}><header className="code-header"><div className="code-heading"><span className="code-logo"><Code2 size={22}/></span><div><h2>策略代码编辑器</h2><p>PYTHON WORKSPACE · 天勤 SDK {reference?.sdk_version||'加载中'}</p></div></div><div className="code-header-actions"><button className="button" onClick={()=>setReview(true)}>离线验收{check?.sdk_calls?.some(x=>x.state==='invalid')?' · 参数待查':''}</button>
  {review&&<ReviewPlan key={plugin} check={check} close={()=>setReview(false)} jump={jump}/>}<button className="button" onClick={()=>setShowSdk(!showSdk)}><BookOpen size={16}/>函数提示</button><button className="icon-button" aria-label="关闭代码编辑器" onClick={close}><X size={24}/></button></div></header><aside className="code-files"><div className="code-pane-title">策略源码 <button className="icon-button" aria-label="新建源码" title="新建源码" onClick={()=>createNew()}><Plus size={17}/></button></div><div className="code-file-list">{files.map(f=><button key={f.plugin} className={plugin===f.plugin&&!isNew?'selected':''} onClick={()=>load(f.plugin)}><FileCode2 size={16}/><span>{f.plugin}.py<small>{f.spec?.name||'定义需要修复'}</small></span>{f.error&&<AlertCircle size={14}/>}</button>)}</div><div className="code-file-help"><b>天勤原生Python</b><code>TqApi · wait_update()</code><p>直接编写普通函数、循环和类，使用官方MA、MACD及交易接口。脚本开头的数字变量可在网页配置。</p><button className="text-button" onClick={()=>createNew(SDK_STARTER)}>使用MACD原生示例</button></div></aside><section className="code-main"><div className="code-toolbar"><div className="code-file-name"><FileCode2 size={17}/>{isNew?<input aria-label="源码文件名" value={plugin} onChange={e=>setPlugin(e.target.value)} placeholder="custom_strategy"/>:<b>{plugin}</b>}<span>.py</span>{dirty&&<i title="有未保存修改"/>}</div><div className="code-toolbar-buttons"><button className="button small" disabled={busy||loading} onClick={()=>validate()}><Check size={15}/>检查</button><button className="button small primary" disabled={busy||loading} onClick={save}><Save size={15}/>{busy?'处理中…':'保存'}</button><button className="button small" disabled={busy||loading} onClick={download}>导出.py</button><button className="button small" disabled={busy||loading} onClick={useCode}><Play size={15}/>配置与回测</button></div></div><div className="code-secondary-toolbar"><select aria-label="切换源码模板" className="code-mobile-files" value={isNew?'':plugin} onChange={e=>e.target.value?load(e.target.value):createNew()}><option value="">新建源码</option>{files.map(f=><option key={f.plugin} value={f.plugin}>{f.plugin}.py</option>)}</select><div className="code-version"><History size={14}/><select aria-label="历史源码版本" value={selectedVersion} onChange={e=>restore(e.target.value)} disabled={!versions.length||busy}><option value="">版本历史{revision?' · '+revision:''}</option>{versions.map(v=><option key={v.id} value={v.id}>{new Date(v.created*1000).toLocaleString('zh-CN')} · {v.revision} · {v.message}</option>)}</select></div><button className="text-button" onClick={()=>createNew(SDK_STARTER)}>MACD原生示例</button><button className="icon-button danger-text" aria-label="删除源码模板" title="删除源码模板" disabled={isNew||busy} onClick={remove}><Trash2 size={15}/></button></div>{error&&<div className="code-notice error" role="alert">{error}<button onClick={()=>setError('')} aria-label="关闭错误提示"><X size={14}/></button></div>}{notice&&<div className="code-notice">{notice}</div>}<div className="monaco-host" ref={host}/>{loading&&<div className="code-loading">正在载入源码…</div>}<div className="code-diagnostics" aria-label="代码检查结果">{check?.diagnostics?.length?check.diagnostics.map((d,i)=><button key={i} onClick={()=>jump(d)}><AlertCircle size={14}/><b>第{d.line}行</b> {d.message}</button>):<span className={check?.ok?'code-check-ok':''}>{check?.ok?<><Check size={14}/>普通Python语法检查通过 · {check.spec?.script_symbol===''?'启动时选择合约':check.spec?.script_symbol?'脚本合约 '+check.spec.script_symbol:'未识别主合约'} · 未执行脚本</>:'正在检查代码…'}</span>}</div><div className="code-statusbar"><span>Ln {position.lineNumber}, Col {position.column} · Python · UTF-8</span><span>Ctrl+S 保存 · Ctrl+Space 补全 · Ctrl+Enter 检查</span></div></section>{showSdk&&<aside className="sdk-panel"><div className="code-pane-title">天勤 SDK 函数参考 <button className="icon-button" aria-label="收起函数提示" onClick={()=>setShowSdk(false)}><PanelRightClose size={17}/></button></div><div className="sdk-search"><Search size={16}/><input aria-label="搜索SDK函数" placeholder="搜索函数、名称或用途" value={query} onChange={e=>setQuery(e.target.value)}/></div><select aria-label="SDK模块筛选" className="sdk-module-select" value={group} onChange={e=>setGroup(e.target.value)}><option value="all">全部公开接口（{reference?.count||0}条）</option>{reference?.modules.map(m=><option key={m} value={m}>{m}</option>)}</select><div className="sdk-result-count">{reference?'匹配 '+matching.length+' 条 · 来源：本机SDK':'正在加载本机SDK文档…'}</div><div className="sdk-list">{matching.slice(0,250).map(e=><button key={e.path} className={selected?.path===e.path?'selected':''} onClick={()=>setSelected(e)}><div><span className={'sdk-kind '+e.kind}>{e.kind==='class'?'C':e.kind==='method'?'m':'f'}</span><b>{e.name}</b><small>{e.usage==='indicator'?'指标':'参考'}</small></div><code>{e.path}</code><p>{e.summary}</p></button>)}{matching.length>250&&<p className="sdk-more">显示前250条，请输入关键词缩小范围。</p>}</div>{selected&&<div className="sdk-detail"><div className="sdk-detail-title"><b>{selected.name}</b><button className="icon-button" aria-label="关闭函数详情" onClick={()=>setSelected(null)}><X size={15}/></button></div><code className="sdk-signature">{selected.path}{selected.signature}</code><div className="sdk-detail-actions"><button className="text-button" disabled={selected.policy?.managed===false} onClick={()=>insert(selected)}>{'插入调用'}</button><a href={selected.url} target="_blank" rel="noreferrer">官方文档 <ExternalLink size={12}/></a></div><p className="notice">{selected.policy?.permission_note||"按账户及运行方式检查权限"}</p><pre>{selected.documentation||selected.summary}</pre></div>}<div className="sdk-footnote">使用天勤原生公开接口；账户和回测模式由启动配置绑定。部分接口需要额外权限，补全不代表已授权或已验证。</div></aside>}</div></div>
}

// 只导出作者填写的约束及静态签名检查，策略源码和凭据不发往外部。
function ReviewPlan({check,close,jump}){
  const steps=[
    ['行情','交易合约、周期、预热、缺失数据与跨年'],
    ['信号','盘中或收盘、等号边界、触发及不触发样本'],
    ['执行','手工或单一控制器、部分成交及撤单在途'],
    ['持仓','多空分开、平今昨、反手及停止后预期'],
    ['风控','额度、亏损、拒单、断线与恢复后的预期']
  ];
  const desc={ok:'参数形状匹配',invalid:'参数不匹配',unknown:'未识别方法',dynamic:'动态参数待核对'};
  const calls=check?.sdk_calls||[];
  function download(e){
    e.preventDefault();
    const fields=new FormData(e.currentTarget);
    const body=['# 策略离线验收任务','使用原生 Python 和 TqSdk。先写离线正反例，再对照回报。禁止自动运行策略、登录或交易。',
      ...steps.map(([k,v])=>'## '+k+' · '+v+'\n'+fields.get(k)),
      '## 静态检查（不证明运行正确）',
      ...calls.map(x=>'第 '+x.line+' 行 '+x.name+' · '+desc[x.state]+' '+x.signature)
    ].join('\n\n');
    const a=document.createElement('a');
    a.href=URL.createObjectURL(new Blob([body],{type:'text/plain;charset=utf-8'}));
    a.download='strategy-review.md';
    a.click();
    setTimeout(()=>URL.revokeObjectURL(a.href),1000);
  }
  return <div className="modal-bg" style={{zIndex:1000,whiteSpace:'normal'}}>
    <div role="dialog" aria-label="策略离线验收" className="panel" style={{background:'white',padding:20,width:'min(700px,94vw)',maxHeight:'86vh',overflow:'auto',textAlign:'left'}}>
      <button className="button small" onClick={close} style={{float:'right'}}>返回编辑</button>
      <h3>策略离线验收</h3>
      <p>按本机 SDK 签名静态检查，未执行策略。动态对象、参数取值和柜台权限仍需核对。</p>
      {calls.map((x,i)=><details key={i}><summary>第 {x.line} 行 · {x.name} · {desc[x.state]}</summary>
        <code style={{overflowWrap:'anywhere',whiteSpace:'normal'}}>{x.signature||'签名未知'}</code>
        <button className="button small" onClick={()=>{close();jump({line:x.line,column:1})}}>定位调用</button>
      </details>)}
      {!calls.length&&<p>{check?.ok?'未识别可静态核对的调用':'请先完成语法检查'}</p>}
      <form onSubmit={download}>
        <p>写下预期，导出供人工或 AI 编写测试。仅本地下载，不附源码。关闭后不保存草稿，请勿填写凭据。</p>
        {steps.map(([k,v])=><label key={k} className="field">{k}<input name={k} required placeholder={v}/></label>)}
        <button className="button primary" disabled={!check?.ok}>导出验收任务书</button>
      </form>
    </div>
  </div>;
}
