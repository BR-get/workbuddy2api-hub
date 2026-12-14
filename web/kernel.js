// Panel-only telemetry. Poll only while this settings group is visible.
(function kernelSettings(){
  const el = id => document.getElementById('kernel'+id);
  const panel = el('Panel');
  if(!panel || typeof MutationObserver !== 'function' || !panel.querySelectorAll) return;
  const radios = Array.from(panel.querySelectorAll('input[name="kernelMode"]'));
  if(!radios.length) return;
  const modes = {python:'Python 经典',native:'Go 原生'};
  const protocols = {chat:'Chat',responses:'Responses',messages:'Messages'};
  const reasons = {
    missing_go:'未检测到 Go 内核，请先安装与本版本匹配的网关程序。',
    requires_sqlite:'原生模式需要 SQLite 主账本。请先在系统与维护中转换用量数据。',
    overridden:'启动参数或环境变量已指定内核，请在启动配置中修改。',
    stale:'设置已变更，请刷新后重试。',
    legacy_mode:'旧版兼容模式已移除，当前使用 Python。如需启用 Go，请选择 Go 原生。',
    go_failed:'Go 启动失败或异常退出，已切回 Python。请查看运行日志。',
    drain_timeout:'等待超过 30 秒，已取消切换。现有请求继续运行。',
    unresolved:'存在未决账单，请先核对账本。新的原生请求已暂停。'
  };
  const labels = {route_disabled:'未启用原生路由',other_route:'其他兼容入口',request_shape:'请求格式',unsupported_route:'兼容子路径',
    content_type:'内容类型',headers:'请求头',invalid_json:'JSON 格式',request_id:'请求编号',frame_limit:'控制帧过大',python_delegate:'Python 兼容策略'};
  const text = (id,value) => {if(el(id).textContent!==value) el(id).textContent=value;};
  const fmt = v => Number.isFinite(v) ? v.toLocaleString() : '—';
  const ratio = (n,total) => Number.isFinite(n) && Number.isFinite(total) && total>0 ? (100*n/total).toFixed(1)+'%' : '—';
  const ms = v => Number.isFinite(v) ? fmt(v)+' ms' : '—';
  function showMode(id,mode,routes){
    text(id,tr(modes[mode] || '—'));
    const target=id+'Routes';
    el(target).hidden=mode!=='native';
    const names=Array.isArray(routes) ? Object.keys(protocols).filter(k=>routes.includes(k)).map(k=>protocols[k]) : null;
    text(target,mode!=='native' ? '' : !names ? '—' : names.join(' · ') || tr('未启用原生协议'));
  }
  function tr(msg){
    const i = window.WB_I18N;
    return !i ? msg : i.current()==='en' ? i.translate(msg) : i.current()==='zh-Hant' ? i.translateHant(msg) : msg;
  }
  function node(tag, value){
    const n = document.createElement(tag);
    n.textContent = value;
    return n;
  }
  function grid(id,items){
    el(id).replaceChildren(...items.map(([key,val,alert])=>{
      const div=document.createElement('div');
      if(alert) div.dataset.alert='1';
      div.append(node('span',tr(key)),node('strong',val));
      return div;
    }));
  }
  function row(values){
    const r=document.createElement('tr');
    for(const value of values) r.appendChild(node('td',value));
    return r;
  }
  let data=null, dirty=false, reading=false, switching=false, submitting=false, until=0, timer=0, stale=false;
  let testing=false;
  const selftest=createKernelSelftest(value=>{testing=value;controls();});
  function visible(){
    return !document.hidden && !panel.hidden && panel.getClientRects().length && PANEL_READY && !GATEWAY_DOWN;
  }
  function controls(){
    selftest.block(!data || switching || submitting || stale);
    const locked=testing || !data || submitting || switching || stale || !!data.override;
    el('Modes').disabled=locked;
    const choice=radios.find(r=>r.checked);
    const blocked=locked || reading || !choice || choice.disabled;
    el('Apply').disabled=blocked;
    el('Save').disabled=blocked || !dirty;
    el('Refresh').disabled=reading || submitting;
    text('Apply',tr(data && choice && choice.value===data.running ? '保存并重启内核' : '保存并切换'));
  }
  function render(d){
    const rt=d.runtime||{}, live=d.live||{}, ledger=d.ledger||{};
    const changed=data && d.generation!==data.generation;
    data=d;
    if(changed && dirty){ stale=true; }
    if(!dirty){
      for(const r of radios) r.checked=r.value===d.saved.mode;
      el('Fallback').checked=d.fallback;
    }
    el('Fallback').disabled=d.fallback_override;
    for(const r of radios) r.disabled=r.value!=='python' && (!d.go_available || (r.value==='native' && (!d.sqlite || !!ledger.unresolved)));
    const warnings=[];
    if(d.override) warnings.push(reasons.overridden);
    if(d.reason && reasons[d.reason]) warnings.push(reasons[d.reason]);
    if(!d.go_available) warnings.push(reasons.missing_go);
    else if(!d.sqlite) warnings.push(reasons.requires_sqlite);
    if(ledger.unresolved) warnings.push(reasons.unresolved);
    if(rt.blocked && !ledger.unresolved) warnings.push('结算异常，原生请求已暂停。请检查数据库和运行日志。');
    if(d.pending) warnings.push('已保存的配置与当前运行内核不同。');
    if(d.fallback_override) warnings.push('自动回退由环境变量控制。');
    if(stale) warnings.push(reasons.stale);
    el('Notice').hidden=!warnings.length;
    text('Notice',[...new Set(warnings)].map(tr).join('\n'));
    text('State',tr(!rt.ok?'连接异常':rt.blocked?'结算异常':'运行中'));
    el('State').dataset.warn=(!rt.ok || rt.blocked)?'1':'0';
    const activeRoutes=d.routes ?? rt.native_routes;
    showMode('Running',d.running,activeRoutes);
    showMode('Saved',d.saved.mode,d.saved.routes);
    text('Store',d.sqlite?'SQLite':'JSONL');
    text('Uptime',Math.floor(d.uptime_s/3600)+'h '+Math.floor(d.uptime_s%3600/60)+'m '+d.uptime_s%60+'s');
    text('Updated',new Date().toLocaleTimeString());
    text('Hint',tr(dirty?'修改尚未保存':'切换时最多等待 30 秒，让在途请求完成。'));
    grid('Live',[['对话并发',fmt(rt.independent?rt.deep_active:live.active_chats)+' / '+fmt(live.chat_limit)],['等待转发',fmt(rt.queued)],
                 ['待结算',fmt(rt.pending_settlements ?? ledger.pending)],['未决账单',fmt(ledger.unresolved),ledger.unresolved>0],
                 ['最近一分钟请求',fmt(live.rpm)],['最近一分钟 Token',fmt(live.tpm)],
                 ...(rt.independent?[['Go 独立结算',fmt(rt.deep_settled)]]:[]),['Python 在途请求',fmt(d.requests)],['结算失败',fmt(rt.settlement_failures),rt.settlement_failures>0]]);
    const rows=[];
    for(const engine of ['python','go']){
      const p=d.processes?.[engine];
      if(!p) continue;
      rows.push(row([(engine==='go'?'Go':'Python')+' · '+p.pid,p.cpu_pct==null?'—':p.cpu_pct.toFixed(1)+'%',
                     p.rss_bytes==null?'—':(p.rss_bytes/1048576).toFixed(1)+' MiB',fmt(p.threads),fmt(p.connections)]));
    }
    el('Processes').replaceChildren(...rows);
    text('Build',[d.python_version,rt.go_version && 'Go '+rt.go_version,tr('CPU 按单核计算')].filter(Boolean).join('   /   '));
    el('Forwarding').hidden=d.running!=='native';
    if(!el('Forwarding').hidden){
      grid('Outbound',[['转发中',fmt(rt.outbound_active)],['累计转发',fmt(rt.outbound_calls)],
                       ['转发错误',fmt(rt.outbound_errors),rt.outbound_errors>0]]);
    }
    el('Routes').hidden=!rt.hits;
    if(rt.hits){
      const h=rt.hits;
      // The Go ingress includes this panel GET in its own snapshot.
      const inflight=rt.inflight ?? rt.in_flight;
      grid('Metrics',[['在途请求',fmt(Number.isFinite(inflight)?Math.max(0,inflight-1):null)],
                      ['Go 协程',fmt(rt.goroutines)],['原生尝试次数',fmt(rt.native_attempts)],
                      ['连接复用率',ratio(rt.connections_reused,Number.isFinite(rt.connections_new)?rt.connections_new+rt.connections_reused:null)],
                      ['IPC 调用',fmt(rt.ipc_calls)],['平均 IPC 耗时',ms(rt.ipc_latency_ms)],
                      ['最长 IPC 耗时',ms(rt.ipc_latency_max_ms)],['IPC 异常',fmt(rt.ipc_errors),rt.ipc_errors>0],
                      ['平均授权与调度',ms(rt.prepare_ms)],['平均结算',ms(rt.finish_ms)]]);
      el('Hits').replaceChildren(...[...Object.keys(protocols),'other'].map(key=>{
        const n=h.native?.[key], c=h.delegate?.[key];
        const state=key==='other'||!Array.isArray(activeRoutes)?'—':tr(activeRoutes.includes(key)?'原生已开启':'原生未开启');
        return row([protocols[key]||tr('其他入口'),state,fmt(n),fmt(c),fmt(h.rejected?.[key]),ratio(n,Number.isFinite(c)?n+c:null)]);
      }));
      const chips=[];
      for(const [key,v] of Object.entries(rt.fallback_reasons||{})){
        if(v) chips.push(node('span',tr(labels[key]||key)+' · '+fmt(v)));
      }
      for(const [key,v] of Object.entries(rt.transport_errors||{})){
        if(v) chips.push(node('span',tr('传输异常')+' · '+key+' × '+fmt(v)));
      }
      el('Reasons').replaceChildren(...chips);
    }
  }
  function schedule(){
    clearTimeout(timer);
    if(visible() || switching) timer=setTimeout(refresh,switching?700:5000);
  }
  async function refresh(){
    if(reading || submitting || (!visible() && !switching)) return;
    reading=true;
    controls();
    try{
      const d=await getJSON('/settings/gateway');
      switching=false;
      render(d);
    }catch(err){
      if(switching && Date.now()<until) return;
      switching=false;
      stale=true;
      text('State',tr('连接异常'));
      el('State').dataset.warn='1';
      text('Hint',tr('暂时无法读取内核状态，请刷新重试。'));
    }finally{reading=false;controls();schedule();}
  }
  async function save(apply){
    if(testing || !data || submitting || switching || stale) return;
    if(apply && !confirm(tr('确定重启网关内核？切换期间暂不接收新请求，超时后保留当前内核。'))) return;
    submitting=true;
    clearTimeout(timer);
    controls();
    try{
      const result=await postJSON('/settings/gateway',{mode:radios.find(r=>r.checked).value,
        fallback:el('Fallback').checked, generation:data.generation, apply});
      dirty=false;
      switching=result.switching;
      if(switching){
        until=Date.now()+50000;
        text('State',tr('切换中'));
        text('Hint',tr('正在等待在途请求完成，切换后将自动重新连接。'));
      }else{toast(tr('内核配置已保存'),'ok');}
    }catch(e){
      toast(tr(reasons[e.message] || '保存失败，请刷新后重试。'),'bad');
    }finally{
      submitting=false;
      controls();
      if(switching) schedule(); else refresh();
    }
  }
  el('Modes').addEventListener('change',()=>{dirty=true;text('Hint',tr('修改尚未保存'));controls();});
  el('Refresh').onclick=()=>{dirty=false;stale=false;refresh();};
  el('Save').onclick=()=>save(false);
  el('Apply').onclick=()=>save(true);
  const wake=()=>{if(visible())refresh();else if(!switching)clearTimeout(timer);};
  document.addEventListener('visibilitychange',wake);
  const observer=new MutationObserver(wake);
  for(const target of [panel,document.getElementById('pageSettings')]){
    observer.observe(target,{attributes:true,attributeFilter:['hidden','class','style']});
  }
  new MutationObserver(()=>{
    if(data && !switching && !stale){render(data);controls();}
  }).observe(document.documentElement,{attributes:true,attributeFilter:['data-lang']});
  window.addEventListener('load',wake);
  setTimeout(wake,500);
})();
