// 实盘页面：账户配置、脱敏快照和独立启动入口，表单提交仍须明确交易确认。
import LiveReadiness from './LiveReadiness.jsx';
import {Exposure} from './PositionRecovery.jsx';
import React,{useState,useRef} from 'react';

const money=n=>Number.isFinite(n)?n.toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2}):'—';
const active=t=>['queued','starting','running','stopping'].includes(t.status);

export default function LiveTrading({api,account,tasks,refresh,notify,onRun,onSelect,TaskTable,OrderTable,TradeTable}){
  const [broker,setBroker]=useState(''),[number,setNumber]=useState(''),[password,setPassword]=useState(''),[busy,setBusy]=useState(false),[tab,setTab]=useState('positions');
  const form=useRef(null);
  const connected=account.state==='connected'&&!account.stale;
  // 当前运行数量来自账户接口，不随归档或回收站筛选而改变。
  const activeCount=account.active_task_count??tasks.filter(active).length;
  const local=['127.0.0.1','localhost','[::1]'].includes(location.hostname);
  async function takeOver(){
    if(!window.confirm('确认人工接管整个实盘账户？青序将停止账户观察和全部实盘策略，禁止新增委托并尝试撤销策略挂单。持仓保留，已提交的委托仍可能成交。请在期货公司客户端核对。'))return;
    setBusy(true);
    try{
      await api('/diagnostics/halt/live','POST');
      notify('已请求接管。请等待策略停止，在期货公司客户端核实挂单和持仓。');
      refresh();
    }catch(e){notify(e.message,true)}finally{setBusy(false)}
  }
  async function perform(save,connect=true){
    setBusy(true);
    try{
      await api(save?'/live/credentials':'/live/connection','POST',save?{broker_id:broker.trim(),account_id:number.trim(),password,...(connect?{}:{connect:false})}:undefined);
      setPassword('');setNumber('');notify(connect?'正在连接实盘账户，请关注已授权的自动恢复任务':'账户已保存，未发起连接');refresh();
    }catch(e){notify(e.message,true)}finally{setBusy(false)}
  }
  return <>
    <div className="notice live-notice"><strong>实盘交易 · 使用真实资金</strong><span>停止默认保留持仓。连接就绪可能触发已授权的自动恢复。手机操作前可先接管整个账户，等待策略停止并在期货公司客户端核对挂单和持仓。接管不会平仓，重新连接会解除账户熔断。</span>
      <button type="button" className="button danger" disabled={busy} onClick={takeOver}>人工接管全部实盘策略</button>
    </div>
    <LiveReadiness api={api} account={account}/>
    <section className="panel live-panel">
      <div className="panel-title"><div><h3>期货实盘账户</h3><p>{account.profile?.broker_id||'尚未配置'} {account.profile?.account_mask||''}</p></div><span className={'badge '+(connected?'running':'needs_attention')}>{connected?'实盘已连接':account.state==='connecting'?'实盘连接中':account.state==='reconnecting'?'实盘正在重连':'实盘未连接'}</span></div>
      {account.error&&<div className="notice error">{account.error}</div>}
      {account.configured&&<button className="button" disabled={busy||activeCount>0} onClick={()=>{form.current.open=true;setBroker(account.profile?.broker_id||'');form.current.querySelector('input').focus()}}>修改实盘账户</button>}
      {activeCount>0&&<p className="muted">当前有活动实盘任务，请先核对并停止后再修改。</p>}
      <details ref={form}><summary>配置 / 更换实盘账户</summary>
        <p className="body-copy">填写期货公司提供的资金账号与交易密码。快期认证沿用系统设置中的账户。凭据在本机加密保存，研究备份不包含凭据。</p>
        <form onSubmit={e=>{e.preventDefault();perform(true,e.nativeEvent.submitter?.value==='connect')}}>
          <div className="form-grid">
            <label className="field"><span>期货公司（SDK名称）</span><input required disabled={!local} value={broker} onChange={e=>setBroker(e.target.value)} placeholder="按天勤支持列表填写，含大写首字母" maxLength={80}/></label>
            <label className="field"><span>期货资金账号</span><input required disabled={!local} value={number} onChange={e=>setNumber(e.target.value)} autoComplete="off" maxLength={128}/></label>
            <label className="field"><span>期货交易密码</span><input required type="password" disabled={!local} value={password} onChange={e=>setPassword(e.target.value)} autoComplete="new-password"/></label>
          </div>
          {!local&&<div className="notice">请在本机 http://127.0.0.1:8765 填写实盘凭据。</div>}
          <div className="actions">{['failed','disconnected'].includes(account.state)&&<button className="button" type="submit" value="save" disabled={busy||!local||activeCount>0}>仅保存，不连接</button>}<button className="button primary" disabled={busy||!local||activeCount>0} type="submit" value="connect">保存并连接实盘</button><a className="text-button" href="https://www.shinnytech.com/blog/tq-support-broker/" target="_blank" rel="noreferrer">天勤支持的期货公司</a></div>
        </form>
      </details>
      {account.halted&&<div className="notice error">实盘已熔断，禁止新增委托。仍有 {activeCount} 个活动任务，请核对柜台挂单与持仓。</div>}
      <div className="actions" style={{marginTop:16}}><button className="button" disabled={busy||!account.configured||activeCount>0||account.state==='connecting'} onClick={()=>perform(false)}>重新连接实盘</button><button className="button danger" disabled={!connected||busy||account.halted} onClick={onRun}>启动实盘策略</button></div>
    </section>
    <Exposure account={account} tasks={tasks} onSelect={onSelect}/>
    <div className="metrics"><div className="metric"><div className="metric-label">实盘账户权益</div><strong>¥ {money(account.account?.balance)}</strong><small>整个实盘账户</small></div><div className="metric"><div className="metric-label">实盘可用资金</div><strong>¥ {money(account.account?.available)}</strong></div><div className="metric"><div className="metric-label">实盘浮动盈亏</div><strong>¥ {money(account.account?.float_profit)}</strong></div><div className="metric"><div className="metric-label">实盘保证金</div><strong>¥ {money(account.account?.margin)}</strong><small>{account.stale?'快照已过期':account.updated_at?new Date(account.updated_at*1000).toLocaleString('zh-CN'):'等待连接'}</small></div></div>
    <section className="panel"><div className="panel-title"><div><h3>实盘策略运行</h3><p>每个合约只由一个实盘策略控制，不接管已有持仓或挂单。</p></div><span>{activeCount} 个正在执行</span></div>{tasks.length?<TaskTable tasks={tasks} onSelect={onSelect} onChanged={refresh}/>:<p className="muted">当前分类没有实盘记录。</p>}</section>
    <section className="panel"><div className="panel-title"><div><h3>实盘账户明细</h3><p>全账户数据，包含交易客户端和其他程序的操作。</p></div></div><div className="tabs">{[['positions','持仓'],['orders','委托'],['trades','成交']].map(([k,label])=><button key={k} className={tab===k?'selected':''} onClick={()=>setTab(k)}>{label}</button>)}</div>
      {tab==='positions'&&<div className="table-wrap"><table><thead><tr><th>合约</th><th>多头</th><th>空头</th><th>浮动盈亏</th></tr></thead><tbody>{(account.positions||[]).map(p=><tr key={p.exchange_id+p.instrument_id}><td>{p.exchange_id}.{p.instrument_id}</td><td>{p.pos_long}</td><td>{p.pos_short}</td><td>{money(p.float_profit)}</td></tr>)}</tbody></table>{!account.positions?.length&&<p className="muted">{connected?'当前无持仓':'连接后显示持仓'}</p>}</div>}
      {tab==='orders'&&<OrderTable orders={account.orders||[]}/>}{tab==='trades'&&<TradeTable trades={account.trades||[]}/>}
    </section>
  </>;
}
