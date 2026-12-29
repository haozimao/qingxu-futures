// 期货账户对账页面，展示持仓与委托差异及人工核对记录。
import React,{useEffect,useState} from 'react';

const detailLabels={long:'多头',short:'空头',today:'今多',history:'昨多',short_today:'今空',short_history:'昨空',volume:'成交量',price:'成交价',direction:'买卖方向',offset:'开平',commission:'手续费',position:'分方向持仓',day:'同交易日成交'};
export function DeadlineEditor({config,setConfig}){
  const [symbol,choose]=useState(''),[day,date]=useState('');
  const deadlines=config.deadlines||{};
  function remove(key){
    const next={...deadlines};
    delete next[key];
    setConfig({...config,deadlines:next});
  }
  return <><h3>交割与期货公司禁开日</h3>
    <p>按实际合约设置，含当日。添加后需保存开仓风控。</p>
    <div className="form-grid">
      <label className="field">实际合约<input value={symbol} placeholder="SHFE.rb2701" onChange={e=>choose(e.target.value.trim())}/></label>
      <label className="field">禁开交易日<input type="date" value={day} onChange={e=>date(e.target.value)}/></label>
    </div>
    <button className="button" type="button" disabled={!symbol||!day} onClick={()=>{setConfig({...config,deadlines:{...deadlines,[symbol]:day}});choose('');date('')}}>添加禁开日</button>
    {Object.entries(deadlines).map(([key,value])=><p key={key}>{key} · {value} <button className="button small" type="button" onClick={()=>remove(key)}>移除</button></p>)}
  </>;
}

const labels={balance:'权益（元）',commission:'手续费（元）',volume:'成交总手数',gross:'双边持仓总手数'};
const funds={pre_balance:'昨结权益',deposit:'入金',withdraw:'出金',margin:'保证金',frozen_margin:'冻结保证金',available:'可用资金'};
const operations={open:'开仓',close:'平仓',cancel:'撤单'};
function summary(data,type){
  if(data.task){
    const status=data.note?'处置已留档 · '+data.note:type==='DIFF_END'?'观察中已无该差异':'持续差异 · '+(data.details||[]).map(d=>detailLabels[d.field]).join('、');
    return data.symbol+' · 任务 '+data.task+' · '+status;
  }
  if(data.target)return data.symbol+' → '+data.target+(data.remaining?' · 旧合约仍有仓单':' · 观察时旧合约无仓单');
  return data.day+' · '+Object.entries(data.differences).map(([k,v])=>(labels[k]||funds[k])+' '+(v??'未知')).join(' / ');
}

export default function Reconciliation({api,kind,setKind}){
  const [data,setData]=useState(null),[error,setError]=useState(''),[message,setMessage]=useState('');
  const scope=kind+'-'+data?.identity;
  const path='/reconciliation/'+kind;
  useEffect(()=>{
    let active=true;
    async function load(){
      try{const next=await api(path);if(active){setData({...next,kind});setError('')}}
      catch(e){if(active){setData(null);setError(e.message)}}
    }
    load();const timer=setInterval(load,3000);
    return ()=>{active=false;clearInterval(timer)};
  },[kind]);
  async function record(e){
    e.preventDefault();
    const fields=Object.fromEntries([...new FormData(e.currentTarget)].filter(([,v])=>v!==''));
    setMessage('');
    try{const r=await api(path,'POST',{...fields,identity:data.identity});setMessage({scope,text:summary(r)})}
    catch(err){setMessage({scope,text:err.message})}
  }
  const r=data?.kind===kind?data.report:null;
  return <>
    <label className="field">核对账户<select aria-label="核对账户" value={kind} onChange={e=>setKind(e.target.value)}><option value="simulation">快期模拟</option><option value="live">期货实盘</option></select></label>
    {error&&<div className="notice error">{error}</div>}
    {r&&<section key={data.identity}>
      <h3>交易日 {r.day||'日历未知'} · {r.halted?'开仓保护已触发':'账户观察'}</h3>
      <div className="notice">{r.differences.length?'账本与账户存在差异，请核对':'已登记合约的总仓量与挂单数量一致'} · 额外仓单 {r.external.join('、')||'无'}</div>
      {r.incomplete?.map(v=><p key={v.symbol}>{v.symbol} · 数据不足，暂不能核对 {v.fields.map(k=>detailLabels[k]||k).join('、')}</p>)}
      {r.differences.map(v=><div className="notice" key={v.symbol+v.task} style={{overflowWrap:'anywhere'}}>
        <strong>{v.symbol} · 任务 {v.task}</strong>
        <div>{v.gross!==v.actual?'持仓差异':'持仓总量一致'} · 账本 {v.gross} 手 · 账户 {v.actual} 手 · 账户挂单 {v.orders} 笔</div>
        {v.stage&&<div>{v.stage==='persistent'?'持续差异，请人工核对':'观察中，可能存在回报延迟'} · {v.seconds} 秒</div>}
        {v.details?.map((d,i)=><div key={i}>{detailLabels[d.field]} · 任务 {d.expected??'未知'} / 账户 {d.actual??'未知'} {d.order_id&&' · 委托 '+d.order_id} {d.trade_id&&' · 成交 '+d.trade_id}</div>)}
        {v.pending&&<div>成交与持仓等待同步，请勿重复报单</div>}
        {v.missing?.map(id=><div key={id}>账户未见账本挂单 · {id}</div>)}
        {v.unexpected?.map(id=><div key={id}>账本未登记的挂单 · {id}</div>)}
        {v.changed?.map(o=><div key={o.order_id}>挂单余量差异 · {o.order_id} · 账本 {o.expected} 手 · 账户 {o.actual} 手</div>)}
        {v.stage==='persistent'&&<form onSubmit={record}>
          <input type="hidden" name="review_task" value={v.task}/><input type="hidden" name="symbol" value={v.symbol}/>
          <label className="field">处置依据（不要填写账号或密码）<input required maxLength={300} name="note"/></label>
          <button className="button small">记录处置</button> 仅留档，不解除风险占用
        </form>}
      </div>)}
      {message?.scope===scope&&<div className="notice" style={{overflowWrap:'anywhere'}}>{message.text}</div>}
      <p>成交 {r.totals.volume} 手 · {r.flow.map(v=>v.exchange_id+' '+operations[v.operation]+' '+v.count+' 次').join(' / ')||'暂无平台报撤单'}</p>
      {kind==='simulation'&&<Candidate api={api}/>}
      <h3>每日结算核对</h3>
      {kind==='live'&&<StatementUpload days={data.days} identity={data.identity} api={api}/>}
      <p>输入柜台结算单汇总，差额按柜台减平台最后观察值计算。未收盘或观察中断时请人工复核。</p>
      <form onSubmit={record}>
        <label className="field">观察日期与采样时间<select name="day" required>{Object.entries(data.days).map(([day,a])=><option key={day} value={day}>{day} · {new Date(a.observed*1000).toLocaleString('zh-CN')}</option>)}</select></label>
        <div className="form-grid">{Object.entries(labels).map(([k,v])=><label key={k} className="field">{v}<input name={k} type="number" step={['gross','volume'].includes(k)?1:0.01} required/></label>)}</div>
        <details><summary>更多资金项目（选填，单位元）</summary>
          <p>留空不比对。请选择与观察时点口径一致的项目。</p>
          <div className="form-grid">{Object.entries(funds).map(([k,v])=><label className="field" key={k}>{v}<input name={k} type="number" step="0.01"/></label>)}</div>
        </details>
        <button className="button primary">核对并留档</button>
      </form>
      <h3>人工移仓计划</h3>
      <p>仅记录同品种换月意向并检查旧合约，不发单。先独立处理旧仓及挂单，再单独确认新任务。</p>
      <form onSubmit={record}><div className="form-grid"><label className="field">旧合约<input name="symbol" required/></label><label className="field">新合约<input name="target" required/></label></div>
        <button className="button">记录并检查旧合约</button></form>

      <h3>近期记录</h3> {data.events.map((v,i)=><div key={v.time+'-'+i} style={{overflowWrap:'anywhere'}}>
        <p>{new Date(v.time*1000).toLocaleString('zh-CN')} · {summary(v.data,v.type)}</p>
        {v.type==='FILE_CHECK'&&<StatementDetails value={v.data}/>}
        {v.data.statement&&<details><summary>查看核对时的柜台与平台数据</summary>
          {Object.entries(v.data.statement).map(([k,val])=><p key={k}>{labels[k]||funds[k]} · 柜台 {val??'未知'} / 平台 {v.data.baseline[k]??'未知'}</p>)}
        </details>}
      </div>)}
    </section>}
  </>;
}

function StatementUpload({days,identity,api}){
  const [status,set]=useState(null),[busy,loading]=useState(false);
  async function submit(e){
    e.preventDefault();
    const form=new FormData(e.currentTarget),file=form.get('statement');
    if(!file.size||file.size>1048576){set('文件须非空且不超过 1 MiB');return}
    loading(true);set(null);
    try{
      const content=await new Promise((resolve,reject)=>{
        const reader=new FileReader();
        reader.onload=()=>resolve(reader.result.split(',')[1]);
        reader.onerror=()=>reject(Error('文件读取失败'));
        reader.readAsDataURL(file);
      });
      set(await api('/reconciliation/live/file','POST',{identity,day:form.get('day'),content}));
    }catch(err){set(err.message)}finally{loading(false)}
  }
  return <details className="notice"><summary>导入结算单核对</summary>
    <p>请先确认期货公司及资金账号。单日人民币文本，UTF-8 或 GB18030，最大 1 MiB。仅向本机提交，留存摘要和差异，不保存原文，不解除占用。</p>
    <form onSubmit={submit}>
      <label className="field">文件交易日<select name="day" required>{Object.keys(days).map(d=><option key={d}>{d}</option>)}</select></label>
      <label className="field">结算文件<input name="statement" type="file" required accept=".txt"/></label>
      <button className="button" disabled={busy}>核对文件并留档</button>
    </form>
    {typeof status==='string'?<p>{status}</p>:status&&<><p>{summary(status)}</p><StatementDetails value={status}/></>}
  </details>
}

function StatementDetails({value:v}){
  const fields={...detailLabels,pos_long:'多头',pos_short:'空头',missing:'缺少明细',ambiguous:'编号缺失或重复',platform_only:'仅平台记录',statement_only:'仅柜台记录'};
  return <div style={{overflowWrap:'anywhere'}}>
    <p>{v.duplicate?'重复文件，显示首次核对结果':'结算文件'} · 第 {v.revision} 版 · {v.encoding} · {v.sha256}</p>
    <p>明细差异或未核实项 {v.issue_count} 条（最多显示 100 条）。请结合实际结算时点人工确认。</p>
    {v.issues.map((i,n)=><p key={n}>{i.section==='trades'?'成交':'持仓'} {i.instrument} {i.section==='trades'&&i.trade} · {fields[i.field]} {'statement' in i&&<>柜台 {i.statement??'未知'} / 平台 {i.baseline??'未知'}</>}</p>)}
  </div>
}

const checks={days:'不足 10 个观察日',continuity:'最近连续覆盖不足 10 个交易日',night:'缺少夜盘',gaps:'观察中断或多段连接',differences:'存在差异或缺少最新核对',pending:'仍有待核对占用',tasks:'缺少完整策略任务或终态',current:'当前观察需复核'};
function CalendarCoverage({value}){
  if(!value)return null;
  return <>
    <p>最近连续覆盖 {value.streak} 个交易日 · 历史最长 {value.longest} 个交易日</p>
    <p>每天有采样即计入覆盖。日内断线、多段连接和日终核对另行检查。</p>
    {Object.entries({observation_missing:'交易日缺少观察',calendar_missing:'缺少日历',calendar_conflicts:'休市日存在观察'}).map(([key,title])=>
      value[key]?.length>0&&<details key={key}><summary>{title}（{value[key].length} 天）</summary><p>{value[key].join('、')}</p></details>)}
  </>;
}
function Candidate({api}){
  const [r,set]=useState(null);
  async function inspect(){
    try{set(await api('/candidate/simulation'))}catch(e){set(e.message)}
  }
  function download(){
    const a=document.createElement('a');
    a.href=URL.createObjectURL(new Blob([JSON.stringify(r,null,2)],{type:'application/json'}));
    a.download='candidate-'+r.version+'.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000);
  }
  return <section className="notice" style={{overflowWrap:'anywhere'}}>
    <h3>候选版模拟观察</h3>
    <p>按当前版本和快期账户统计。观察日可不连续，需人工核对交易日历、周末、重连与日终差异。</p>
    <button className="button small" onClick={inspect}>刷新模拟验收记录</button>
    {typeof r==='string'?<p>{r}</p>:r&&<>
      <p>青序 {r.version} · SDK {r.sdk} · 快照 {new Date(r.observed_at*1000).toLocaleString('zh-CN')}</p>
      <strong>已观察 {Object.keys(r.days).length} 个交易日 · {r.tasks.length} 个任务 · {r.pending} 项待核对</strong>
      <CalendarCoverage value={r.continuity}/>
      <p>{r.flags.map(k=>checks[k]).join(' / ')||'仍需人工验收'}</p>
      <button className="button small" onClick={download}>导出模拟验收记录</button>
      {Object.entries(r.days).reverse().map(([d,x])=><p key={d}>{d} · {x.samples} 次采样 · {x.sessions} 段 · 间断 {x.gaps} 次 · {x.night?'含夜盘时段':'无夜盘样本'} · {x.issues?'出现过差异或未知项 · ':''}{x.checked?'已填项目差额为零':'日终待核对'}</p>)}
      <p>这份记录不证明已连续运行或实盘就绪。导出不带源码、账号和凭据。</p>
    </>}
  </section>
}
