// 实盘验收摘要。只请求本地只读报告，不提交账户、连接、告警或交易操作。
import React,{useEffect,useState} from 'react';
import './liveReadiness.css';

const labels={ok:'符合',attention:'需处理',unknown:'待核实',missing:'未核对',stale:'须重核',matched:'已核对项一致',difference:'差异或缺项'};
const flags={days:'交易日不足',continuity:'最近连续覆盖不足 10 个交易日',night:'缺夜盘记录',gaps:'观察中断',differences:'日终待核',pending:'委托待同步',tasks:'任务证据不足',current:'当前存在差异或缺少核对'};
const timeText=t=>new Date(t*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});

function download(data){
  const href=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:'application/json'}));
  const link=document.createElement('a');
  link.href=href;
  link.download='live-readiness-'+data.version+'-'+Math.floor(data.generated_at)+'.json';
  link.click();
  setTimeout(()=>URL.revokeObjectURL(href),1000);
}

export default function LiveReadiness({api,account}){
  const [report,setReport]=useState(null),[error,setError]=useState(''),[revision,refresh]=useState(0);
  const [stale,setStale]=useState(false);
  useEffect(()=>{
    let active=true,timer;
    setReport(null);setError('');setStale(false);
    const start=Date.now();
    api('/live/readiness').then(data=>{
      if(!active)return;
      if(!Array.isArray(data.checks)||!data.manual_review_required)throw Error('验收报告格式异常，请核对服务版本');
      setReport(data);
      const age=data.observed_at?(data.generated_at-data.observed_at)*1000:0;
      timer=setTimeout(()=>setStale(true),Math.max(0,10000-age-(Date.now()-start)));
    }).catch(e=>{if(active)setError(e.message)});
    return ()=>{active=false;clearTimeout(timer)};
  },[api,revision,account.profile?.key,account.state,account.stale,account.active_task_count]);
  const rows=report?.checks||[],pending=rows.find(x=>x.code==='tasks');
  const sim=report?.simulation, exposure=report?.exposure;
  return <section className="panel live-readiness" aria-label="实盘验收中心">
    <div className="panel-title">
      <div><h3>实盘验收中心</h3><p>仅检查本地记录，不发起登录或交易。结果不能代替柜台确认。</p></div>
      <div className="actions">
        <button className="button small" disabled={!report&&!error} onClick={()=>refresh(x=>x+1)}>重新检查</button>
        {report&&<button className="button small" onClick={()=>download(report)}>导出验收快照</button>}
      </div>
    </div>
    {error?<p className="notice error" role="alert">验收数据不可用 · {error}</p>:!report?<p>正在读取验收记录…</p>:<>
      <div className="readiness-summary">
        {['attention','unknown','ok'].map(s=><span className={'readiness-tag '+s} key={s}>{labels[s]} {rows.filter(r=>r.status===s).length}</span>)}
        <small>v{report.version} · {timeText(report.generated_at)} 北京时间</small>
        {stale&&<strong role="status">历史快照，请重新检查</strong>}
      </div>
      {pending?.status==='attention'&&<p className="notice error">{pending.detail}</p>}
      <details>
        <summary>查看检查结果与人工验收清单</summary>
        {exposure&&<p>快照中有持仓的合约 {exposure.positions} 个，活动委托 {exposure.orders} 笔，成交 {exposure.trades} 笔。</p>}
        <div className="readiness-grid">
          {rows.map(c=><div className="readiness-item" key={c.code}>
            <span className={'readiness-tag '+c.status}>{labels[c.status]}</span>
            <div><strong>{c.title}</strong><p>{c.detail}</p></div>
          </div>)}
        </div>
        {sim&&<p>本版模拟观察 {sim.days} 个交易日，已核对 {sim.checked} 日，采样间断 {sim.gaps} 次。{sim.flags.map(f=>flags[f]).join('、')}</p>}
        {sim?.continuity&&<p>最近连续覆盖 {sim.continuity.streak} 个交易日，历史最长 {sim.continuity.longest} 个交易日。缺口日期可在模拟账户对账中查看。</p>}
        {report.days.length>0&&<div className="table-wrap"><table><thead><tr><th>观察交易日</th><th>手工对账</th><th>结算文件</th></tr></thead>
          <tbody>{report.days.map(d=><tr key={d.day}><td>{d.day}</td><td>{labels[d.manual]}</td><td>{labels[d.file]}</td></tr>)}</tbody>
        </table></div>}
        <h4>仍需人工验收</h4>
        <ol>{report.manual.map(item=><li key={item}>{item}</li>)}</ol>
        <p>风控和熔断请到「系统诊断」核对。检查记录不改变启动条件，也不会解除熔断。</p>
      </details>
    </>}
  </section>;
}
