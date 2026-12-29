// 合约联动选择：交易所和品种变化时清空旧合约，实时场景过滤已到期合约。
import React,{useEffect,useState} from 'react';

const exchanges={SHFE:'上海期货交易所',DCE:'大连商品交易所',CZCE:'郑州商品交易所',INE:'上海国际能源交易中心',GFEX:'广州期货交易所',CFFEX:'中国金融期货交易所'};
export default function ContractSelector({kind,value,onChange,api}){
  const [data,setData]=useState(null),[exchange,setExchange]=useState(''),[product,setProduct]=useState(''),[search,setSearch]=useState(''),[error,setError]=useState(''),[refreshing,setRefreshing]=useState(false);
  useEffect(()=>{let live=true;async function load(){try{const d=await api('/contracts?kind='+kind);if(live){setData(d);setError('')}}catch(e){if(live)setError(e.message)}}load();const timer=setInterval(load,5000);return()=>{live=false;clearInterval(timer)}},[kind]);
  const records=data?.records||[],available=Object.keys(exchanges).filter(e=>records.some(r=>r.exchange_id===e));
  const products=[...new Set(records.filter(r=>r.exchange_id===exchange).map(r=>r.product_id))].sort();
  const name=p=>{const r=records.find(r=>r.exchange_id===exchange&&r.product_id===p);return r?.instrument_name?.replace(/[\d０-９]+$/,'')||p};
  const contracts=records.filter(r=>r.exchange_id===exchange&&r.product_id===product&&(!search||`${r.instrument_id} ${r.instrument_name}`.toLowerCase().includes(search.toLowerCase()))).sort((a,b)=>(a.expire_datetime||0)-(b.expire_datetime||0)||a.instrument_id.localeCompare(b.instrument_id));
  const selected=records.find(r=>r.instrument_id===value);
  useEffect(()=>{if(data&&value&&!data.records.some(r=>r.instrument_id===value))onChange('')},[data,value]);
  async function refresh(){setRefreshing(true);try{await api('/contracts/refresh','POST');setError('')}catch(e){setError(e.message)}finally{setRefreshing(false)}}
  return <div className="contract-picker">
    <div className="contract-heading"><strong>选择交易合约</strong><button className="button small" type="button" disabled={refreshing||data?.status?.state==='loading'} onClick={refresh}>{data?.status?.state==='loading'?'天勤查询中…':'刷新合约目录'}</button></div>
    {error&&<div className="notice error">{error}</div>}
    {data?.status?.error&&<div className="notice error">{data.status.error}</div>}
    {data?.status?.state==='loading'&&<div className="notice">正在从天勤获取合约目录{data.status.total?`（${data.status.loaded} / ${data.status.total}）`:''}，请稍候。{records.length>0?'可先使用上次成功的目录。':''}</div>}
    {!records.length&&data?.status?.state!=='loading'&&<div className="notice">暂无合约目录，请先在系统设置中连接快期账户，再刷新目录。</div>}
    <div className="form-grid">
      <label className="field"><span>交易所</span><select aria-label="交易所" required value={exchange} onChange={e=>{setExchange(e.target.value);setProduct('');setSearch('');onChange('')}}><option value="">请选择交易所</option>{available.map(e=><option value={e} key={e}>{exchanges[e]} · {e}</option>)}</select></label>
      <label className="field"><span>交易品种</span><select aria-label="交易品种" required disabled={!exchange} value={product} onChange={e=>{setProduct(e.target.value);setSearch('');onChange('')}}><option value="">请选择品种</option>{products.map(p=><option value={p} key={p}>{name(p)} · {p}</option>)}</select></label>
      <label className="field"><span>筛选合约</span><input disabled={!product} value={search} onChange={e=>setSearch(e.target.value)} placeholder="输入月份或代码，如 2701"/></label>
      <label className="field"><span>交易合约</span><select aria-label="交易合约" required disabled={!product} value={value} onChange={e=>onChange(e.target.value)}><option value="">请选择合约（{contracts.length}个）</option>{selected&&!contracts.some(r=>r.instrument_id===value)&&<option value={value}>{selected.instrument_name} · {value}</option>}{contracts.map(r=><option value={r.instrument_id} key={r.instrument_id}>{r.instrument_name} · {r.instrument_id}{r.expired?' · 已到期':''}</option>)}</select></label>
    </div>
    {value&&<p className="contract-code">已选代码：<code>{value}</code>{selected?.expire_datetime&&<> · 到期日 {new Date(selected.expire_datetime*1000).toLocaleDateString('zh-CN',{timeZone:'Asia/Shanghai'})}</>}</p>}
    <small className="muted">来源：天勤 TqSdk{data?.updated_at?' · 更新于 '+new Date(data.updated_at*1000).toLocaleString('zh-CN'):''}{data?.stale&&records.length?' · 目录已超过24小时，请刷新':''}。{kind==='backtest'?'包含已到期合约；请核对回测日期是否在合约存续期内，历史数据权限及覆盖以天勤返回为准。':'仅列出未到期的实际期货合约；未到期不代表当前交易时段或账户可下单。'}</small>
  </div>
}
