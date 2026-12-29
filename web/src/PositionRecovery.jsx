// 遗留持仓核对。继续原策略和独立平仓分别预览，逐字确认后才提交。
import React,{useState} from 'react';

const active=t=>['queued','starting','running','stopping'].includes(t.status);
const symbolOf=p=>p.exchange_id+'.'+p.instrument_id;
const describe=p=>symbolOf(p)+' · 多 '+p.pos_long+' 手 · 空 '+p.pos_short+' 手';

export function Exposure({account,tasks,onSelect}){
  if(account.state!=='connected'||account.stale)return <div className="notice">账户快照不可用，无法确认持仓和挂单。请在交易客户端核对，连接恢复后再处理。</div>;
  return (account.positions||[]).map(p=>{
    const matches=tasks.filter(t=>t.config.symbol===symbolOf(p));
    if(matches.some(active))return null;
    const task=matches.find(t=>!t.reviewed_at && t.result?.position?.net===p.pos_long-p.pos_short);
    return <div className="notice error" key={symbolOf(p)}>
      <strong>{describe(p)}</strong> · 当前列表中未见管理该合约的活动任务。请核对持仓归属。
      {task?<button className="button small" onClick={()=>onSelect(task.id)}>核对遗留持仓</button>:' 请查找原任务或在交易客户端处理。'}
    </div>;
  });
}

export function PositionRecovery({task,api,onChanged,resume=false}){
  const [preview,setPreview]=useState(null),[text,setText]=useState(''),[busy,setBusy]=useState(false),[error,setError]=useState(''),[sent,setSent]=useState('');
  if(task.kind==='backtest'||task.reviewed_at)return null;
  const cp=task.result?.checkpoint, origin=task.config.resume_from;
  const policy={off:'仅手动',crash:'进程意外退出',restart:'平台重启',both:'进程意外退出或平台重启'}[task.config.auto_resume||'off'];
  if(active(task))return resume?<p>中断恢复 · {policy}{origin&&' · 继承自 '+origin.parent}</p>:null;
  if(resume&&!cp)return task.result?.position?.net?<p>没有可用的策略断点，无法继续原策略。请核对账户与委托。</p>:null;
  const live=task.kind==='live';
  async function request(submit){
    setBusy(true);setError('');
    try{
      const data=await api('/tasks/'+task.id+(resume?'/resume':'/exit'),'POST',submit?{token:preview.token,text}:{});
      if(!submit){setText('');setPreview(data);return}
      setPreview(null);setSent(data.id);await onChanged();
    }catch(e){setError(e.message);setPreview(null)}
    finally{setBusy(false)}
  }
  if(resume)return <section className="recovery-panel">
    <h3>继续原策略 · {task.config.name}</h3>
    <p>{task.config.symbol} · {cp.target>0?'多':'空'}仓 {Math.abs(cp.target)} 手 · 已处理至 {new Date(cp.cursor/1e6).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'})}（北京时间）</p>
    <p>仅衔接同一交易日的当前或下一根 K 线。请先核对原账户，确认没有其他交易或挂单。新任务使用原始参数，自动恢复关闭。</p>
    {sent?<div className="notice">已提交恢复任务 {sent}，请查看新任务的核对结果。</div>:preview?<div className="notice error" style={{display:'block'}}>
      <strong>{preview.account} · {preview.text}</strong>
      <p>恢复后策略可继续{live?'使用真实资金':''}开平仓。90 秒内输入「{preview.text}」</p>
      <label className="field"><span>恢复确认文字</span><input autoComplete="off" value={text} onChange={e=>setText(e.target.value)}/></label>
      <div className="actions"><button className="button" disabled={busy} onClick={()=>setPreview(null)}>取消恢复</button>
      <button className="button danger" disabled={busy||text!==preview.text} onClick={()=>request(true)}>确认恢复{live?'实盘':'模拟'}策略</button></div>
    </div>:<button className="button" disabled={busy} onClick={()=>request(false)}>核对并预览恢复</button>}
    {error&&<p className="notice error" role="alert">{error}</p>}
  </section>;
  return <section className="recovery-panel">
    <h3>{live?'实盘':'模拟'} · 遗留持仓</h3>
    <p>仅处理原任务的单向持仓。若存在其他来源的持仓、未确认委托或连接中断，请先在交易客户端核对。不会重启原策略。</p>
    {sent?<div className="notice">已提交独立任务 {sent}。尚未确认成交，请在任务列表查看结果并再次核对账户。</div>:
      preview?<div className="notice error" style={{display:'block'}}>
        <strong>{live?'使用真实资金':'快期模拟'} · {preview.account} · {preview.text}</strong>
        <p>将按对手价追单，平掉该合约全部已核对持仓。请确认没有外部操作。90 秒内输入「{preview.text}」</p>
        <label className="field"><span>平仓确认文字</span><input autoComplete="off" value={text} onChange={e=>setText(e.target.value)}/></label>
        <div className="actions"><button className="button" disabled={busy} onClick={()=>setPreview(null)}>取消平仓</button>
          <button className="button danger" disabled={busy||text!==preview.text} onClick={()=>request(true)}>确认提交{live?'实盘':'模拟'}平仓</button></div>
      </div>:<button className="button" disabled={busy} onClick={()=>request(false)}>核对并预览平仓</button>}
    {error&&<p className="notice error" role="alert">{error}</p>}
  </section>;
}
