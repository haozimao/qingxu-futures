// 研究结果只展示任务保存的证据，历史缺项保持未知，统一使用北京时间。
import React from 'react';

export function barTime(ns){
  return ns>0?new Date(ns/1e6).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false}):'未知';
}

export function Targets({r}){
  const stats=r.target_stats;
  return <>
    <p className="notice">{stats?`调用 ${stats.calls} 次 · 接受 ${stats.calls-stats.failed} 次 · 目标变化 ${stats.changes} 次（含首次设定） · 失败 ${stats.failed} 次`:'旧版记录未区分接受与变化'}
      <br/>显示最近 200 次调用。接受目标后仍需等待委托、成交及持仓回报。时间均为北京时间。</p>
    {r.target_gap&&<p>目标 {r.target_gap.target} 手 · 净仓 {r.target_gap.net} 手 · 差额 {r.target_gap.delta} 手 · 最小限价开仓 {r.target_gap.minimum??'未知'} 手
      {r.target_gap.below_open_min&&'。剩余开仓量不足，SDK 可能结束本轮追单，请核对挂单和回报。'}</p>}
    <div className="table-wrap detail-table"><table>
      <thead><tr>{['调用','调用时行情','参考柱起点','参考收盘价','目标持仓','调用结果'].map(x=><th key={x}>{x}</th>)}</tr></thead>
      <tbody>{(r.signals||[]).slice(-200).reverse().map((s,i)=><tr key={s.call??i}>
        <td>{s.call??'—'}</td><td>{s.confirmed_at_quote||'未知'}</td><td>{barTime(s.time)}</td><td>{s.close??'未知'}</td>
        <td>{s.target} 手</td><td>{s.status==='failed'?'失败 · '+s.error:s.status==='accepted'?(s.changed?'已接受 · 新目标':'已接受 · 重申'):s.reason||'未知'}</td>
      </tr>)}</tbody>
    </table>{!r.signals?.length&&<p>没有记录目标调用。手工委托请查看委托与成交。</p>}</div>
  </>;
}

export function Conditions({r,cfg}){
  const a=r.research_assumptions;
  if(!a?.requests)return <p className="muted">历史任务未保存详细订阅条件，报价来源未知。</p>;
  return <details className="notice" style={{overflowWrap:'anywhere'}}>
    <summary>回测条件 · {({ticks:'Tick 优先',bars:'K 线推算',implicit:'隐式报价待核实'})[a.quote_source]}（按订阅推断）</summary>
    <p>{cfg.start} 至 {cfg.end} · 青序 {cfg.app_version??'未知'} · SDK {a.sdk} · 每手手续费 {a.commission_per_lot??'未知'} 元 · 附加滑点 {a.extra_slippage??'未知'} 跳</p>
    <p>{a.matching}。{a.equity_scope}。初始有效时间行数包含可能未完成的最后一行，不能证明指标预热完成。</p>
    <p>已观察行情（北京时间） {a.first_quote||'未知'} — {a.last_quote||'未知'}。只订阅报价时 SDK 可能隐式补充分钟线。</p>
    {a.quote_sha256&&<p>平台观察到 {a.quote_points} 次报价状态 · 时间与最新价、买一、卖一摘要 {a.quote_sha256}</p>}
    {a.requests.map((x,i)=><p key={i}>{x.symbols.join('、')} · {x.kind==='ticks'?'Tick':x.seconds+' 秒 K 线'} · 请求 {x.requested} 行 · 初始有效 {x.initial_valid} 行
      <br/>初始首行 {barTime(x.first_ns)} · 订阅返回时交易合约行情 {x.quote_at_return||'未知'}</p>)}
  </details>;
}

const rules={
  kama_atr:'KAMA 日线 · 数据就绪后读取上一完整日线，高于均线做多，否则做空。按长短 ATR 之比缩减目标，向下取整，绝对值 1 至配置上限（最多 3 手）。',
  sma_cross:'双均线 · 就绪后读取最近完整柱，快线严格高于慢线持多，相等或低于时目标为零。每根重申状态。',
  channel_breakout:'通道 · 就绪后检查最近完整柱。基准排除突破柱，严格突破上沿做多，跌破下沿退出，相等或区间内不发新目标。',
  daily_trend_ma20:'日线过滤 · 启动不追溯。等日线推进后用已完成日线过滤。前值可相等，当前收盘须严格穿越均线。先平仓并等待新穿越。'
};
const fields={kama:'自适应均线',atr_short:'短期 ATR',atr_long:'长期 ATR',atr_ratio:'短长 ATR 比',lots:'目标手数',fast_ma:'快均线',slow_ma:'慢均线',price:'收盘',high:'前期上沿',low:'前期下沿',previous:'前收',previous_average:'前均线',average:'均线',day_close:'日收',day_fast:'日快线',day_slow:'日慢线'};
export function Rules({binding,changed=[]}){
  return <div style={{overflowWrap:'anywhere'}}>
    <p>{rules[binding?.template]||'未匹配已核对模板，信号触发和预热条件请按本次源码确认。'}</p>
    {binding?.dependencies&&Object.entries(binding.dependencies).map(([k,v])=><div key={k}>本地模块 {k} · {v.slice(0,12)}</div>)}
    {!!changed.length&&<p role="alert">本地依赖已变化或缺失 · {changed.join('、')}</p>}
  </div>;
}

export function Replay({trade:t,r}){
  if(!t)return null;
  const order=r.orders?.find(o=>o.order_id===t.order_id);
  const ctx=r.order_context?.[t.order_id];
  const signal=r.signals?.find(s=>s.call!=null&&s.call===ctx?.signal?.call);
  const inputs=Object.entries(signal?.inputs||{});
  return <section className="notice" style={{overflowWrap:'anywhere'}}>
    <strong>成交回放 · {t.trade_id||'未知'}</strong>
    {ctx?.market!=null&&<p>{ctx.market?'市价':'限价'} · {ctx.advanced||'普通指令'} · 未成交 {order?.volume_left??'未知'} 手</p>}
    <p>{barTime(t.trade_date_time)} 北京时间 · {t.volume} 手 @ {t.price} · 委托 {t.order_id||'未知'} · 余 {order?.volume_left??'未知'} 手</p>
    <p>报单前净仓 {ctx?.before?.net??'未知'} · 该成交首次核对一致时净仓 {t.reconciled_net??'未知'}（可能含同批成交）</p>
    {ctx?.signal?<><p>报单前最近目标 #{ctx.signal.call} · {ctx.signal.target} 手 · 参考柱 {barTime(signal?.time)} · 调用行情 {signal?.confirmed_at_quote||'未知'}</p>
      <p>{inputs.length?inputs.map(([k,v])=>fields[k]+' '+Number(v.toFixed(6))).join(' · '):'指标依据未知'}</p></>:<p>{({manual:'手工委托',flatten:'停止平仓',sdk:'SDK 执行'})[ctx?.source]||'来源未知'} · 无已关联目标</p>}
    <small>按委托号核对成交。最近目标仅供参考，不能证明单一因果关系。图中横坐标靠近采样柱，连线交点不代表成交。</small>
  </section>;
}

export function CompareInputs({tasks}){
  if(tasks.length!==2)return null;
  const [a,b]=tasks.map(t=>t.config);
  const keys=['symbol','bar_seconds','start','end','balance','commission','params','split_mode','sdk_version'];
  const diff=keys.filter(k=>a[k]==null||b[k]==null||JSON.stringify(a[k])!==JSON.stringify(b[k]));
  if(!a.binding?.dependencies||!b.binding?.dependencies||JSON.stringify(a.binding.dependencies)!==JSON.stringify(b.binding.dependencies))diff.push('本地依赖');
  const hashes=tasks.map(t=>t.result?.research_assumptions?.quote_sha256);
  if(!hashes[0]||hashes[0]!==hashes[1])diff.push('报价轨迹');
  return <p className="notice">{diff.length?'比较条件不同或缺失，无法单独归因于策略版本 · '+diff.join('、'):'已记录的参数、区间、费用与依赖一致，仍需核对实际行情覆盖。'}</p>;
}
