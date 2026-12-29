// 按审计入库顺序回看单笔任务委托。撤单请求和委托终态均不能代替成交记录。
import React, {useEffect, useRef, useState} from 'react';

const names = {DIFF_OPEN:'持续对账差异',DIFF_REVIEW:'差异处置',DIFF_END:'差异观察结束',SIGNAL:'目标持仓信号',RISK_STATE:'风险占用',SYNC_STATE:'同步状态',MANUAL_RECONCILIATION:'人工核对',RISK_BLOCK:'风控拦截',SUBMIT_UNKNOWN:'提交未确认',SDK_RETURN:'SDK 调用返回',ORDER_INTENT:'委托意图', ORDER_REPORT:'委托回报', CANCEL_REQUEST:'撤单请求', TRADE:'成交记录'};
const sides = {BUY:'买',SELL:'卖',OPEN:'开仓',CLOSE:'平仓',CLOSETODAY:'平今'};
const states = {ALIVE:'活动中',FINISHED:'已结束'};
const stamp = new Intl.DateTimeFormat('zh-CN', {
  timeZone:'Asia/Shanghai', month:'2-digit', day:'2-digit', year:'numeric',
  hour:'2-digit', minute:'2-digit', second:'2-digit', hour12:false
});

function describe({event_type:type,data:d}) {
  const side = [sides[d.direction],sides[d.offset]].filter(Boolean).join(' ');
  if(type==='DIFF_OPEN') return '账本 '+d.gross+' 手 · 账户 '+d.actual+' 手 · 详见原始记录';
  if(type==='DIFF_END') return '本次观察未再发现原差异，仍需核对柜台';
  if(type==='DIFF_REVIEW') return d.actor+' · '+d.note+' · 仅留档';
  if(type==='RISK_STATE') return `持仓 ${d.gross} 手 · 开仓预占 ${d.open_left} 手 · 未分类 ${d.unknown_left??0} 手 · 登记挂单 ${d.orders.length} 笔`;
  if(type==='SIGNAL') return `${d.status==='failed'?'调用失败':d.status==='accepted'?'调用已接受':'历史记录'} · 目标净仓 ${d.target} 手 · 参考收盘价 ${d.close??'未知'}`;
  if(type==='SYNC_STATE') return d.pending?'委托、成交或持仓待核对，保留风险额度':'同步标记已解除，请结合风险占用记录核对';
  if(type==='MANUAL_RECONCILIATION') return d.basis||'已人工核对';
  if(type==='SUBMIT_UNKNOWN') return 'SDK 调用异常，是否到达柜台未知，请勿重复报单';
  if(type==='SDK_RETURN') return '接口调用已返回，尚需核对柜台回报';
  if(type==='RISK_BLOCK') return ({account:'账户额度或状态',strategy:'策略或报价保护',rate:'报单频率'})[d.stage]+' · 未提交';
  if(type==='CANCEL_REQUEST') return '已记录撤单请求，等待后续回报';
  if(type==='ORDER_INTENT') return `${side} · ${d.volume} 手 · ${d.market==null?'':(d.market?'市价':'限价')+' / '+(d.advanced||'普通')+' · '}申报参考价 ${d.price??'未知'}`;
  if(type==='ORDER_REPORT') return `${states[d.status]||'状态未知'} · 原委托 ${d.volume_orign??'未知'} 手 · 剩余 ${d.volume_left??'未知'} 手`;
  if(type==='TRADE') return `${side} · 本笔 ${d.volume??'未知'} 手 · 成交价 ${d.price??'未知'} · 成交号 ${d.trade_id||'未知'}`;
  return '详见原始记录';
}

function Timeline({row,api,close,taskView=false}) {
  const panel=useRef(null);
  useEffect(()=>{panel.current?.scrollIntoView({block:'nearest'})},[row.seq]);
  const [items,setItems]=useState([]);
  const [after,setAfter]=useState(0);
  const [attempt,retry]=useState(0);
  const [more,setMore]=useState(false);
  const [error,setError]=useState('');
  const [loading,setLoading]=useState(true);
  useEffect(()=>{
    let active=true;
    setLoading(true);
    setError('');
    api('/audit/'+row.seq+'/order?after='+after+'&task_view='+taskView).then(page=>{
      if(!active)return;
      setItems(old=>after?[...old,...page.events]:page.events);
      setMore(page.more);
    }).catch(e=>{if(active)setError(e.message)}).finally(()=>{if(active)setLoading(false)});
    return ()=>{active=false};
  },[row.seq,after,attempt,taskView]);
  const latest=items.findLast(i=>taskView?i.event_type==='RISK_STATE':['ORDER_REPORT','TRADE'].includes(i.event_type));
  const pending=items.findLast(i=>taskView?i.event_type==='SYNC_STATE':['ORDER_INTENT','SUBMIT_UNKNOWN','SDK_RETURN','CANCEL_REQUEST','RISK_BLOCK','ORDER_REPORT'].includes(i.event_type));
  return <section ref={panel} className="notice" style={{overflowWrap:'anywhere'}}>
    <button type="button" className="button small" onClick={close}>收起时间线</button>
    <h3>{taskView?'任务风险回放':'委托时间线'} · {row.symbol}</h3>
    <p>任务 {row.task_id}{!taskView&&' · 委托 '+row.order_id}</p>
    {taskView&&<p>按任务查看所有委托与风险变化。旧记录未采集的占用、信号及提交状态均为未知。</p>}
    <p>按账本写入顺序显示，时间为北京时间。回报可能延迟或乱序，已结束不代表全部成交。</p>
    {!!items.length&&<div className="muted">
      独立审计账本 · 已加载范围内{taskView?'最后占用快照':'最后委托或成交回报'} {latest?stamp.format(latest.created*1000):'未知'}
      {pending&&pending!==latest&&<div>{describe(pending)}</div>}
    </div>}
    <ol style={{paddingLeft:'1.5rem',maxHeight:'42vh',overflowY:'auto'}}>
      {items.map(item=><li key={item.seq} style={{marginBottom:'0.8rem'}}>
        <strong>{names[item.event_type]||item.event_type}</strong> · {stamp.format(item.created*1000)} · #{item.seq}
        {taskView&&item.order_id&&<div>委托 {item.order_id}</div>}
        <div>{describe(item)}</div>
        {item.signal_id&&<div>信号编号 {item.signal_id}</div>}
        {item.event_type==='ORDER_INTENT'&&<div>
          {({manual:'手工委托',sdk:'SDK 调仓',flatten:'停止平仓'})[item.data.source]||'来源未知'}
          {item.data.signal&&' · 最近目标 '+item.data.signal.target+' 手'}
          {item.data.signal?.signal_id&&' · 信号编号 '+item.data.signal.signal_id}
          <br/>策略版本 {item.data.revision||'未知'} · {item.data.risk_enabled==null?'风控记录未知':item.data.risk_enabled?'开仓风控已启用':'开仓风控未启用'}
        </div>}
        {item.event_type==='RISK_STATE'&&item.data.orders.map(o=><div key={o.order_id}>{o.order_id} · {sides[o.offset]||'开平未知'} · 余 {o.volume_left} 手</div>)}
        <details><summary>原始记录</summary><pre className="audit-data">{JSON.stringify(item.data,null,2)}</pre></details>
      </li>)}
    </ol>
    {loading?<p role="status">读取中…</p>:error?<p role="alert">{error} <button className="button small" onClick={()=>retry(n=>n+1)}>重试</button></p>:
      more?<button className="button small" onClick={()=>setAfter(items.at(-1).seq)}>加载后续回报</button>:
      <button className="button small" onClick={()=>{setAfter(0);retry(n=>n+1)}}>重新读取时间线</button>}
  </section>;
}

// 从任务详情选择历史委托，按真实编号查找锚点，不依赖最近 200 条记录。
export function TaskHistory({task,api,children}) {
  const [filter,setFilter]=useState(null);
  const [row,setRow]=useState(null);
  const [error,setError]=useState('');
  useEffect(()=>{
    if(filter===null)return;
    let active=true;
    const params=new URLSearchParams({kind:task.kind,task_id:task.id,order_id:filter});
    api('/audit?'+params).then(rows=>{
      if(!active)return;
      if(rows.length)setRow(rows[0]);
      else setError('暂无该任务的独立审计记录，无法还原历史占用。');
    }).catch(e=>{if(active)setError(e.message)});
    return ()=>{active=false};
  },[filter,task.id,task.kind]);
  function select(id){if(id===filter&&row)return;setError('');setRow(null);setFilter(id)}
  return <>
    <button className="button small" onClick={()=>select('')} disabled={filter===''}>任务风险回放</button>
    {error&&<p role="alert">{error} <button onClick={()=>select(null)}>关闭</button></p>}
    {filter!==null&&!error&&!row&&<p role="status">正在读取任务流水…</p>}
    {row&&<Timeline row={row} api={api} taskView={!filter} close={()=>select(null)}/>}
    {children(id=>{if(id!==filter)select(id)})}
  </>;
}

export default function OrderHistory({api,rows,kind,dt}) {
  const [selected,select]=useState(null);
  const visible=rows.filter(row=>row.kind===kind);
  return <>
    <p className="muted">最近 200 条审计记录。选择任务委托可追溯更早的回报，每次读取 100 条。</p>
    {selected&&<Timeline key={selected.seq+'-'+selected.taskView} taskView={selected.taskView} row={selected} api={api} close={()=>select(null)}/>}
    <div className="table-wrap"><table>
      <thead><tr><th>时间</th><th>类型</th><th>任务 / 合约</th><th>委托与数据</th></tr></thead>
      <tbody>{visible.map(row=><tr key={row.seq}>
        <td>{dt(row.created)}</td><td>{names[row.event_type]||row.event_type}</td>
        <td>{row.task_id||'账户记录'}<small className="muted">{row.symbol}</small></td>
        <td><code>{row.order_id}</code>
          {row.order_id&&row.task_id&&<button type="button" className="button small" onClick={()=>select(row)}>查看时间线</button>}
          {row.task_id&&<button className="button small" onClick={()=>select({...row,taskView:true})}>风险回放</button>}
          <pre className="audit-data">{JSON.stringify(row.data,null,2)}</pre>
        </td>
      </tr>)}</tbody>
    </table>{!visible.length&&<p className="muted">暂无该账户类型的审计记录。</p>}</div>
  </>;
}
