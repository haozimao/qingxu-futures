// 期货研究工作区，隔离只读归因、显式批量回测和数据版本查看。
import React,{useState,useEffect} from 'react';
import './study.css';

const fmt=x=>Number.isFinite(x)?x.toLocaleString('zh-CN',{maximumFractionDigits:3}):'未知';
const pct=x=>Number.isFinite(x)?fmt(x*100)+'%':'未知';
const phase={train:'训练',validation:'验证',test:'样本外'};
function exportJson(data,name){
  const a=document.createElement('a');
  a.href=URL.createObjectURL(new Blob([typeof data==="string"?data:JSON.stringify(data,null,2)],{type:'application/json'}));
  a.download=name+'.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000)
}
function Grid({head,rows}){
  return <div className="table-wrap"><table><thead><tr>{head.map(x=><th key={x}>{x}</th>)}</tr></thead>
    <tbody>{rows.map((r,i)=><tr key={i}>{r.map((v,j)=><td key={j}>{v??'—'}</td>)}</tr>)}</tbody></table></div>
}
function Fields({items}){
  return <div className="form-grid">{items.map(([k,label,value,type='number'])=><label className="field" key={k}>{label}
    <input required type={type} name={k} step="any" defaultValue={value}/></label>)}</div>
}

function Experiment({strategies,templates,api,refresh,notify}){
  const [sid,pick]=useState(''),[plan,set]=useState(null),[busy,loading]=useState(false);
  const strategy=strategies.find(s=>s.id===sid);
  const spec=templates.find(s=>s.plugin===strategy?.plugin);
  const fields=Object.keys(spec?.parameters||{});
  async function preview(e){
    e.preventDefault();set(null);
    const data=Object.fromEntries(new FormData(e.currentTarget));
    try{
      const grid={};
      for(const k of fields){
        const raw=data['grid.'+k]?.trim();delete data['grid.'+k];
        if(raw)grid[k]=raw.split(/[,，]/).map(x=>{if(!x.trim()||!Number.isFinite(Number(x)))throw Error('参数需要用逗号分隔的数字');return Number(x)})
      }
      loading(true);
      const input={...data,grid};
      const result=await api('/studies/plan','POST',input);
      if(!result.cells?.length||result.cells.some(c=>!c.contracts||c.quotes.some(q=>!q.trim())))throw Error('合约预览不完整，请核对主服务与任务进程版本，统一版本后重新预览。');
      set({...result,input})
    }catch(err){notify(err.message,true)}finally{loading(false)}
  }
  async function launch(){
    loading(true);
    try{
      const r=await api('/studies/plan','POST',{...plan.input,confirmation:plan.digest});
      set(null);notify('已排队 '+r.ids.length+' 个历史回测，批次 '+r.digest.slice(0,8));refresh()
    }catch(err){set(null);notify(err.message,true)}finally{loading(false)}
  }
  return <section className="panel"><h3>滚动参数实验</h3>
    <p>使用现有策略的当前源码。训练、验证、样本外各独立回测，每轮按样本外天数前移。每轮在训练段按原始净损益最高选取，平局取输入顺序第一组。每批至多 12 个任务。</p>
    <form onSubmit={preview} onChange={()=>set(null)}>
      <fieldset disabled={busy}>
        <label className="field">实验策略<select name="strategy_id" required value={sid} onChange={e=>pick(e.target.value)}>
          <option value="">选择已启用策略</option>{strategies.filter(s=>s.enabled).map(s=><option key={s.id} value={s.id}>{s.name}</option>)}</select></label>
        {spec&&<div key={sid}>
          <Fields items={[['symbol','实际合约',spec.script_symbol||'','text'],['bar_seconds','周期（秒）',spec.bar_seconds||60],['start','训练起日','','date'],['train','训练自然日',60],['validation','验证自然日',20],['test','样本外自然日',20],['folds','滚动轮数',1],['commission','手续费（元/手）',5],['balance','初始资金（元）',100000]]}/>
          <label className="field">实验标记（可选，重复试验请更换标记）<input name="tag" maxLength={48}/></label>
          <h4>参数网格</h4><p>填写一至两项，用逗号分隔，如 5,10。空白沿用配置，至少生成两组不同参数。</p>
          <div className="form-grid">{fields.map(k=><label className="field" key={k}>{k} · 当前 {strategy.params[k]}<input name={'grid.'+k} placeholder="保持当前值"/></label>)}</div>
          <button className="button primary">预览回测矩阵</button>
        </div>}
      </fieldset>
    </form>
    {plan&&<><Grid head={['轮次','阶段','起始','截止','参数','行情范围','持仓与交易调用']} rows={plan.cells.map(c=>[c.fold,phase[c.phase],c.start,c.end,JSON.stringify(c.params),c.quotes.join('、')+(c.dynamic?' · 含动态订阅':''),Object.entries(c.contracts||{}).map(([method,v])=>method+' · '+v.join('、')).join(' / ')||'未识别'])}/>
      <p>批次 {plan.digest.slice(0,12)} · 执行会运行原生 Python 并连接历史数据服务。请逐项核对策略、合约和订阅范围，确认源码可信。</p>
      <button className="button" onClick={()=>exportJson(plan,'plan')}>下载预览</button>
      <button className="button primary" disabled={busy} onClick={launch}>确认创建 {plan.cells.length} 个历史回测</button></>}
  </section>
}

function FoldResult({fold:f}){
  const ranked=f.ranked??f.complete;
  return <div>
    <h4>{f.batch.slice(0,8)} · 第 {f.fold} 轮</h4>
    {ranked?<p>训练优选 {JSON.stringify(f.values)} · 训练净额极差 {fmt(f.spread)} 元。验证与样本外沿用该组参数。</p>
      :<p className="notice">暂停训练排名 · {f.phase_status?.train||'请核对完整批次和行情轨迹'}</p>}
    <Grid head={['阶段','优选组净额（元）','评价状态']} rows={Object.entries(phase).map(([k,label])=>[
      label,fmt(f.scores?.[k]),f.phase_status?.[k]||(ranked?'已评价':'待核对')
    ])}/>
    {ranked&&<details><summary>第 {f.fold} 轮 · 参数边际敏感度</summary>
      <p>仅用训练样本，按取值对其余组合等权平均，差值相对上一个取值。</p>
      <Grid head={['参数','取值','样本数','平均净额','相邻差值']} rows={f.sensitivity.map(s=>[s.parameter,s.level,s.count,fmt(s.mean),fmt(s.delta)])}/>
    </details>}
  </div>
}

function Report({r}){
  const p=r.portfolio;
  return <section className="panel">
    <div className="panel-title"><h3>归因报告 · {r.sha256.slice(0,12)}</h3><button className="button" onClick={()=>exportJson(r.archive||r,'study-'+r.sha256.slice(0,10))}>导出研究报告</button></div>
    <p>按持仓均价和期末最新价估算，单位元。原始净额扣除已知手续费，账户差额为账户变动减任务净额。未知费用不按零计算。</p>
    <Grid head={['任务','合约','阶段','已实现','浮盈','手续费','原始净额','回测账户','差额','模拟滑点成本','漏过轮次','压力净额']}
      rows={r.rows.map(x=>[x.id,x.symbol,phase[x.experiment?.phase],fmt(x.pnl?.realized),fmt(x.pnl?.floating),fmt(x.pnl?.fees),fmt(x.pnl?.net),fmt(x.account),fmt(x.residual),fmt(x.slippage),x.omitted,fmt(x.stress)])}/>
    {r.rows.map(x=><details key={x.id}><summary>{x.id} · {x.status} · {x.reason||JSON.stringify(x.params)}</summary>
      <p>{x.day_scope?'涉及交易日 '+(x.day_scope.days.join('、')||'未确定'):x.start+' — '+x.end} · {x.fault||'无故障分类'} · 源码 {x.revision||'未知'} · 配置 {x.config||'未知'}</p>
      <p>每手费用读回 {fmt(x.costs?.commission)} 元 · 每手保证金读回 {fmt(x.costs?.margin)} 元 · 标记价 {fmt(x.mark)} · 乘数 {fmt(x.multiple)}</p>
      {x.scenario&&<Grid head={['场景','净手数','保证金率','占用','剩余资金','风险度']} rows={x.scenario.map((s,i)=>[['基准','调整仓位','提高比例'][i],s.lots,pct(s.rate),fmt(s.margin),fmt(s.available),pct(s.risk)])}/>}
      {x.daily&&<Grid head={['交易日','资金调整后收益','净值']} rows={x.daily.series.map(s=>[s.day,pct(s.change),fmt(s.nav)])}/>}</details>)}
    <h4>策略与账户</h4>
    <Grid head={['策略编号','样本数','缺项','任务合计','每次平均']} rows={r.groups.map(x=>[x.strategy,x.count,x.unknown,fmt(x.net),fmt(x.average)])}/>
    <p>独立回测的合计可能包含重叠样本，不能视为账户收益。压力试算沿用其余原始成交，按顺序跳过完整的空仓到空仓交易轮次，不重算后续信号。</p>
    {r.account&&<>
      <h4>模拟账户交易日归因</h4>
      <p>账户净变动 {fmt(r.account.net)} · 未归属 {fmt(r.account.residual)}。按所选任务覆盖的交易日去重，夜盘与次日凌晨按交易日历归属。全账户当日数据可能包含其他策略和手工交易。</p>
      {r.account.net==null&&<div className="notice error" role="status">
        <strong>数据不完整，暂不汇总账户收益。</strong>
        {!!r.account.coverage?.calendar_missing.length&&<div>缺少交易日历 · {r.account.coverage.calendar_missing.join('、')}</div>}
        {!!r.account.coverage?.observation_missing.length&&<div>缺少账户观察 · {r.account.coverage.observation_missing.join('、')}</div>}
        {!!r.account.coverage?.empty_tasks.length&&<div>未匹配到交易日的任务 · {r.account.coverage.empty_tasks.join('、')}</div>}
        {r.account.days.some(x=>x.net==null)&&<div>部分交易日缺少权益或出入金字段。</div>}
      </div>}
      {!!r.account.days.length&&<Grid head={['交易日','扣除出入金的净变动','手续费','观察时间（上海）']} rows={r.account.days.map(x=>[x.day,fmt(x.net),fmt(x.commission),new Date(x.observed*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'})])}/>}
    </>}
    <h4>日收益与参数敏感度</h4>
    <p>天勤日收益指标 · 年化 {r.settings.annual} 日 · 无风险利率 {pct(r.settings.rate)} · 最大回撤按正值展示。没有完整日结记录时不计算。</p>
    <Grid head={['任务','参数组合','累计收益','最大回撤','夏普','索提诺','卡玛']} rows={r.rows.map(x=>[x.id,JSON.stringify(x.experiment?.values||x.params),pct(x.daily?.total),pct(x.daily?.drawdown),fmt(x.daily?.metrics.sharpe),fmt(x.daily?.metrics.sortino),fmt(x.daily?.metrics.calmar)])}/>
    {r.folds.map(f=><FoldResult key={f.batch+f.fold} fold={f}/>)}
    <h4>组合风险观察</h4>
    <p>仅按各任务期末快照分别估值，未对齐估值时刻。已估名义敞口 {fmt(p.gross)} 元 / 预算 {fmt(p.limit)} 元 · {p.exceeded?'超过预算':p.missing.length?'估值不完整，无法确认是否超预算':'预算内'} · 未估 {p.missing.length} 项。</p>
    {!!p.missing.length&&<p>未估任务 · {p.missing.join('、')}</p>}
    <p>共同日期等权最大回撤 {pct(p.equal_weight?.drawdown)} · 同品种反向敞口 {p.conflicts.join('、')||'未发现'}。仅提示，不触发交易。</p>
    <div className="form-grid">{[['品种净敞口',p.products],['板块总敞口',p.sectors]].map(([k,v])=><Grid key={k} head={[k,'元']} rows={Object.entries(v).map(([s,n])=>[s,fmt(n)])}/>)}</div>
    {p.correlations.length>0&&<Grid head={['任务 A','任务 B','共同日数','日收益相关系数']} rows={p.correlations.map(x=>[x.a,x.b,x.days,fmt(x.value)])}/>}
  </section>
}

function Review({api,notify}){
  const [list,show]=useState([]),[asOf,at]=useState(''),[files,select]=useState([]);
  async function submit(e){
    e.preventDefault();show([]);
    try{
      const snapshots=await Promise.all(files.map(async f=>(await f.text()).replace(/^\uFEFF/,'')));
      const result=await api('/studies/datasets','POST',{snapshots,as_of:asOf?Date.parse(asOf+'+08:00')/1000:Date.now()/1000});
      show(result);if(!result.length)notify('截止时点没有已封存的数据')
    }catch(err){notify(err.message,true)}
  }
  const statuses={empty:'无数据',disconnected:'连接中断',permission:'权限不足或待确认',stale:'已过期',ready:'已有快照',trading:'连续交易',auction:'集合竞价',closed:'非交易时段',unknown:'未知枚举'};
  return <section className="panel"><h3>研究数据回放</h3><p>选取本机 research_data.py 封存的 JSON，最多 20 份。按首次封存时间查看同类最新快照，留空使用当前时刻。主力变化只作提醒，不修改任务合约。</p>
    <form onSubmit={submit}><div className="form-grid">
      <label className="field">数据快照<input type="file" required multiple accept=".json" onChange={e=>{select([...e.target.files]);show([])}}/></label>
      <label className="field">截至北京时间<input type="datetime-local" value={asOf} onChange={e=>{at(e.target.value);show([])}}/></label></div>
      <button className="button primary">核对并回放</button>
    </form>
    {list.map((x,i)=><div key={i}><h4>{x.kind} · {x.symbol} · {statuses[x.state]}</h4>
      <p>{x.source} · SDK {x.sdk} · {new Date(x.visible*1000).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai'})} · 同组快照 {x.hashes.length} · 同期内容变化 {x.revision_count} 次 · {x.count} 行 · 重复 {x.duplicates} 行 · 空值 {x.missing} · K 线跨间隔 {x.intervals??'不适用'}（含休市）</p>
      {x.changes.map((c,j)=><p key={j} className="notice">主力变更 {c.old} → {c.new} · {c.time}</p>)}
      {x.sample.length>0&&<Grid head={Object.keys(x.sample[0])} rows={x.sample.map(row=>Object.keys(x.sample[0]).map(k=>JSON.stringify(row[k])))}/>}
    </div>)}
    {list.length>0&&<button className="button" onClick={()=>exportJson(list,'dataset-review')}>导出回放摘要</button>}
    <p>表格仅显示末 20 行。官方状态与本地日历推断分列，注意接收时间及状态冲突。席位未上榜不代表零持仓，历史最新修订值不能反推当时可见信息。</p>
  </section>
}

function Attribution({api,notify}){
  const [ids,select]=useState([]),[tasks,set]=useState([]),[kind,mode]=useState('backtest'),[location,place]=useState('active'),[offset,page]=useState(0),[revision,reload]=useState(0);
  const [report,show]=useState(null),[busy,loading]=useState(false);
  useEffect(()=>{
    let alive=true;
    set([]);
    api('/tasks?kind='+kind+'&location='+location+'&offset='+offset).then(list=>{if(alive)set(list)}).catch(e=>notify(e.message,true));
    return()=>{alive=false}
  },[kind,location,offset,revision]);
  function update(next){select(next);show(null)}
  async function submit(e){
    e.preventDefault();loading(true);show(null);
    const data=Object.fromEntries([...new FormData(e.currentTarget)].map(([k,v])=>[k,Number(v)]));
    try{show(await api('/studies/report','POST',{...data,ids}))}catch(err){notify(err.message,true)}finally{loading(false)}
  }
  return <><section className="panel"><fieldset disabled={busy}>
    <h3>选择研究记录</h3>
    <div className="study-actions">
      <select aria-label="研究账户" value={kind} onChange={e=>{mode(e.target.value);page(0);update([])}}><option value="backtest">历史回测</option><option value="simulation">快期模拟</option></select>
      <select aria-label="研究位置" value={location} onChange={e=>{place(e.target.value);page(0)}}><option value="active">当前记录</option><option value="archived">已归档</option></select>
      <button className="button small" onClick={()=>reload(revision+1)}>刷新列表</button>
      <button className="button small" disabled={!offset} onClick={()=>page(offset-200)}>上一页</button>
      <button className="button small" disabled={tasks.length<200} onClick={()=>page(offset+200)}>下一页</button>
      <button className="button small" onClick={()=>update([])}>清除所选（{ids.length}/24）</button>
    </div>
    <div className="study-tasks">{tasks.map(t=>{
      const cfg=t.config,b=cfg.experiment?.batch;
      return <div key={t.id}><label><input type="checkbox" checked={ids.includes(t.id)} disabled={ids.length>=24&&!ids.includes(t.id)} onChange={e=>update(e.target.checked?[...ids,t.id]:ids.filter(id=>id!==t.id))}/>
        {cfg.name} · {cfg.symbol} · {t.status} · {t.id} {b&&' · 第 '+cfg.experiment.fold+' 轮 '+phase[cfg.experiment.phase]}</label>
        {b&&<button className="text-button" onClick={()=>update(tasks.filter(x=>x.config.experiment?.batch===b).map(x=>x.id))}>选中本页同批 {b.slice(0,8)}</button>}</div>
    })}{!tasks.length&&<p>当前页暂无记录。可先查看参数实验或导入研究数据。</p>}</div>
    <form onSubmit={submit} onChange={()=>show(null)}>
      <h4>成本与成交压力</h4>
      <Fields items={[['ticks','每手每次滑点（跳）',1],['fee_factor','手续费倍数',1],['miss_every','每 N 轮漏过一轮（0 关闭）',0],['annual','年化交易日',250],['rate','年无风险利率（小数）',0.025]]}/>
      <details><summary>保证金试算与组合预算</summary>
        <p>逐任务用假定本金和期末价试算。调整量为带符号净手数，不考虑组合优惠、其他冻结资金或交易所实际开平限制。</p>
        <Fields items={[['capital','假定本金（元）',100000],['delta','净仓调整量',0],['margin','基准保证金率',0.12],['raised','压力保证金率',0.18],['budget','总名义敞口上限（元）',500000]]}/>
      </details>
      <button className="button primary" disabled={!ids.length||busy}>生成归因报告</button>
    </form>
  </fieldset></section>{report&&<Report r={report}/>}</>
}

export default function StudyLab(props){
  const [tab,choose]=useState(0);
  return <div className="study-lab">
    <div className="study-actions">{['收益归因与风险','参数敏感性','研究数据','模拟组合'].map((name,i)=><button key={name} className={'button '+(tab===i?'primary':'')} onClick={()=>choose(i)}>{name}</button>)}</div>
    {tab===0?<Attribution {...props}/>:tab===1?<Experiment {...props}/>:tab===2?<Review {...props}/>:<Shadow {...props}/>}
  </div>
}

function Shadow({api,notify}){
  const [r,set]=useState(null);
  async function inspect(e){
    e.preventDefault();set(null);
    try{set(await api('/studies/shadow','POST',Object.fromEntries(new FormData(e.currentTarget))))}catch(err){notify(err.message,true)}
  }
  return <section className="panel"><h3>模拟账户风险观察</h3>
    <p>只读取已连接的快期模拟观察与缓存合约目录。包括外部持仓和活动开仓挂单。按持仓最新价、挂单限价估值，平仓挂单不预先减仓。</p>
    <form onSubmit={inspect} onChange={()=>set(null)}>
      <Fields items={[['notional','总名义敞口预算（元）',500000],['sector','单板块预算（元）',250000],['shock','全仓不利变动比例',0.05]]}/>
      <button className="button primary">读取模拟快照</button>
    </form>
    {r&&<>
      <p>观察时点 {new Date(r.observed*1000).toLocaleString('zh-CN')} · 已估总敞口 {fmt(r.gross)} 元 · 不利变动估计损失 {fmt(r.stress)} 元</p>
      <p className="notice">{r.exceeded?'超过总预算':r.missing.length?'总预算状态未知':'总预算内'} · {r.over.length?'已超预算板块 '+r.over.join('、'):r.missing.length?'板块预算状态未知':'各板块均在预算内'} · 方向冲突 {r.conflicts.join('、')||'未发现'}</p>
      <p>外部仓单 {r.external.join('、')||'未报告'} · 未估合约 {r.missing.join('、')||'无'}。有缺项时总额不完整。快照时点不能证明逐合约报价新鲜，不自动报单或修改风控。</p>
      <Grid head={['合约','板块','项目','多','空','价格','乘数','敞口']} rows={r.rows.map(o=>[o.symbol,o.sector,o.kind==='pending'?'开仓挂单':'持仓',o.buy,o.sell,fmt(o.price),o.multiple,fmt(o.gross)])}/>
      <div className="form-grid">{[['品种净敞口',r.products],['板块总敞口',r.sectors]].map(([k,v])=><Grid key={k} head={[k,'元']} rows={Object.entries(v).map(([s,n])=>[s,fmt(n)])}/>)}</div>
      <button className="button" onClick={()=>exportJson(r,'risk-observation')}>导出模拟风险快照</button>
    </>}
  </section>
}
