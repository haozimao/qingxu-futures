// 显示本机 MCP 启动参数。仅复制必要字段，兼容尚未返回启动配置的旧服务。
import React,{useRef,useState} from 'react';
import {Copy,Plug} from 'lucide-react';
import './McpConfig.css';

function legacyLaunch(settings){
  const path=settings?.strategy_path;
  if(!path || !/\\strategies$/i.test(path))return null;
  const root=path.slice(0,path.lastIndexOf('\\'));
  return {
    command:root+'\\.venv\\Scripts\\python.exe',
    args:['-I','-B',root+'\\scripts\\qingxu_mcp.py'],
    env:{QUANT_PORT:String(settings.port),QUANT_DATA_DIR:settings.data_path}
  };
}

function formatLaunch(launch,format){
  const {command,args,env}=launch;
  if(format==='toml'){
    return ['[mcp_servers.qingxu]','command = '+JSON.stringify(command),
      'args = '+JSON.stringify(args),'','[mcp_servers.qingxu.env]',
      ...Object.entries(env).map(([key,value])=>key+' = '+JSON.stringify(value))].join('\n');
  }
  const server={command,args,env};
  return JSON.stringify(format==='json'?{mcpServers:{qingxu:server}}:server,null,2);
}

export default function McpConfig({settings,notify}){
  const [format,setFormat]=useState('json');
  const box=useRef(null);
  const launch=settings?.mcp || legacyLaunch(settings);
  if(!launch)return null;
  const text=formatLaunch(launch,format);
  async function copy(){
    try{
      await navigator.clipboard.writeText(text);
      notify('已复制 MCP 配置');
    }catch{
      box.current?.select();
      notify('浏览器未允许复制，请按 Ctrl+C 复制选中的配置',true);
    }
  }
  return <section className="panel mcp-config" aria-label="MCP 配置">
    <div className="panel-title">
      <div><h3>MCP 配置</h3><p>qingxu · 本机 stdio · 无需网页登录</p></div>
      <Plug size={21}/>
    </div>
    <div className="mcp-toolbar">
      <div className="mcp-formats" role="group" aria-label="配置格式">
        {[['json','通用 JSON'],['single','单服务 JSON'],['toml','Codex TOML']].map(([key,label])=>
          <button key={key} type="button" aria-pressed={format===key} onClick={()=>setFormat(key)}>{label}</button>)}
      </div>
      <button className="button primary" type="button" onClick={copy}><Copy size={15}/>复制配置</button>
    </div>
    <p className="mcp-tip">{{json:'适用于使用 mcpServers 的客户端。已有配置时，仅将 qingxu 条目合并到原列表。',single:'在客户端添加名为 qingxu 的 stdio 服务，粘贴下方 JSON，或按字段填写命令、参数和环境变量。',toml:'将下方内容加入 Codex 的 config.toml。已有 qingxu 配置时，请替换对应段落。'}[format]}</p>
    <textarea ref={box} aria-label="MCP 配置内容" readOnly spellCheck={false} wrap="off" rows={Math.min(14,text.split('\n').length)} value={text}/>
    {!settings.mcp&&<p className="mcp-tip">当前服务版本未提供启动参数。配置按策略目录推算，私有目录使用默认值 .local。</p>}
    <p className="mcp-tip">仅向同一台电脑、同一 Windows 用户下的可信 Agent 提供。连接后可使用全部 MCP 工具，包括查询账户快照和保存草稿。配置不含密钥。</p>
  </section>;
}
