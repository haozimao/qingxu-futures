// 记录整理界面：异常先核对，再归档或回收；恢复记录不恢复交易。
// 记录整理仅调用平台记录接口；恢复记录不会启动策略或改变交易账户。
import React,{useEffect,useState} from 'react';

const active=t=>['queued','starting','running','stopping'].includes(t.status);
const abnormal=t=>['needs_attention','interrupted','failed'].includes(t.status);

// 列表和详情共用操作，避免两处对归档、回收及永久删除采用不同规则。
export function RecordActions({task,api,onChanged,onOpen,onGone}){
  const [busy,setBusy]=useState(false),[error,setError]=useState('');
  if(active(task))return null;
  async function move(action){
    setBusy(true);setError('');
    try{await api('/tasks/'+task.id+'/record','POST',{action});await onChanged();onGone?.()}catch(e){setError(e.message)}finally{setBusy(false)}
  }
  async function purge(){
    const confirmation=prompt('将永久删除这条平台记录及其结果文件，无法从回收站恢复。账户服务器的成交不受影响。请输入“永久删除”确认：');
    if(confirmation!=='永久删除')return;
    setBusy(true);setError('');
    try{await api('/tasks/'+task.id,'DELETE',{confirmation});await onChanged();onGone?.()}catch(e){setError(e.message)}finally{setBusy(false)}
  }
  const unresolved=['needs_attention','interrupted'].includes(task.status)&&!task.reviewed_at;
  return <div className="record-actions">
    {task.location==='trash'?<><button className="button small" disabled={busy} onClick={()=>move('restore')}>恢复记录</button><button className="button small danger" disabled={busy} onClick={purge}>永久删除</button></>:unresolved?<button className="button small" onClick={onOpen}>处理异常</button>:<>
      {task.location==='archived'?<button className="button small" disabled={busy} onClick={()=>move('restore')}>取消归档</button>:<button className="button small" disabled={busy} onClick={()=>move('archive')}>归档</button>}
      <button className="button small" disabled={busy} onClick={()=>move('trash')}>移入回收站</button>
    </>}
    {error&&<span className="record-error" role="alert">{error}</span>}
  </div>;
}

// 处理流程始终重新读取当前账户，不把任务结束时的历史快照当成当前持仓。
export function RecoveryPanel({task,api,onChanged,onRetry}){
  const [check,setCheck]=useState(null),[note,setNote]=useState(''),[confirmed,setConfirmed]=useState(false),[busy,setBusy]=useState(false),[error,setError]=useState('');
  useEffect(()=>{let alive=true;api('/tasks/'+task.id+'/check').then(data=>alive&&setCheck(data)).catch(e=>alive&&setError(e.message));return()=>{alive=false}},[task.id]);
  if(!abnormal(task))return null;
  async function perform(action){
    setBusy(true);setError('');
    try{
      if(action==='connect')await api(task.kind==='live'?'/live/connection':'/connection','POST');
      if(action==='review')await api('/tasks/'+task.id+'/review','POST',{confirmed,note});
      setCheck(await api('/tasks/'+task.id+'/check'));await onChanged();
    }catch(e){setError(e.message)}finally{setBusy(false)}
  }
  return <section className="recovery-panel">
    <h3>{task.reviewed_at?'异常已核对处理':'处理异常记录'}</h3>
    <p>原始错误保留在运行记录中。重新连接只恢复账户查询；旧策略不会自动继续交易。</p>
    <div className="notice">{check?.message||'正在读取当前账户状态…'}{check?.symbol&&<> · {check.symbol}</>}</div>
    {task.reviewed_at?<p className="muted">核对时间：{new Date(task.reviewed_at*1000).toLocaleString('zh-CN')} {task.review_note&&<> · {task.review_note}</>}</p>:<>
      <label className="field"><span>处理说明（可选）</span><input maxLength={500} value={note} onChange={e=>setNote(e.target.value)} placeholder="例如：已重新连接，核对该合约无挂单及持仓"/></label>
      <label className="checkbox"><input type="checkbox" checked={confirmed} onChange={e=>setConfirmed(e.target.checked)}/>我已核对当前账户，并确认该任务合约无持仓及未完成委托</label>
    </>}
    <div className="actions">
      {task.kind!=='backtest'&&<button className="button" disabled={busy} onClick={()=>perform('connect')}>重新连接账户</button>}
      <button className="button" disabled={busy} onClick={()=>perform('refresh')}>刷新账户核对</button>
      {!task.reviewed_at&&<button className="button primary" disabled={busy||!confirmed||!check?.clear} onClick={()=>perform('review')}>标记已核对处理</button>}
      {task.reviewed_at&&task.location!=='trash'&&<button className="button" disabled={busy} onClick={onRetry}>重新配置并创建新任务</button>}
    </div>
    {error&&<div className="notice error" role="alert">{error}</div>}
  </section>;
}

// 切换位置只改变查询范围；当前任务列表中不混入已归档及回收站记录。
export function RecordViews({value,onChange}){
  return <div className="record-toolbar"><div className="tabs">{[['active','当前记录'],['archived','已归档'],['trash','回收站']].map(([key,label])=><button key={key} className={value===key?'selected':''} onClick={()=>onChange(key)}>{label}</button>)}</div><small className="muted">归档和回收可恢复；仅整理平台记录，不删除账户服务器的成交。</small></div>;
}
