/* atomicSwaps — Main-sim dashboard (hosted).
   The engine no longer runs in the browser. We fetch the precomputed result
   from /api/result (a Vercel serverless proxy → your server's token API) and
   render KPIs + inventory charts + the per-asset table. The render functions
   below are ports of hedge.js renderVol / drawInv / drawTable. */

const COLORS = { ETH:'#7c8cf8', BTC:'#f7931a', USDC:'#14b8a6', good:'#22c55e', bad:'#ef4444', warn:'#f59e0b', mid:'#64748b' };
const ASSETS = ['ETH','BTC','USDC'];
const gridClr = '#2a3240', tickClr = '#8b97a7';
const charts = {};

const fUSD  = v => (v<0?'-':'')+'$'+Math.abs(v).toLocaleString('en-US',{maximumFractionDigits:0});
const fUSDk = v => { const a=Math.abs(v); if(a>=1e6) return (v<0?'-':'')+'$'+(a/1e6).toFixed(2)+'M'; if(a>=1e3) return (v<0?'-':'')+'$'+(a/1e3).toFixed(1)+'k'; return (v<0?'-':'')+'$'+a.toFixed(0); };
const fN    = n => n.toLocaleString('en-US');
const fPct  = v => v.toFixed(2)+'%';
const dayLabel = ts => { const d=new Date(ts*1000); return (d.getUTCMonth()+1)+'/'+d.getUTCDate()+'/'+String(d.getUTCFullYear()).slice(2); };

async function boot(){
  try{
    const res = await fetch('/api/result');
    if(!res.ok){
      const msg = res.status===404 ? 'No result computed yet — run simulate.py on the server.'
                                   : 'API returned '+res.status;
      throw new Error(msg);
    }
    const payload = await res.json();
    const R = payload.result;
    R.P = R.params;                       // renderers expect R.P (like the local tool)

    const when = payload.computed_at ? new Date(payload.computed_at) : null;
    const w = R.window || {};
    const range = (w.startTs && w.lastTs) ? `${dayLabel(w.startTs)} → ${dayLabel(w.lastTs)}` : '';
    document.getElementById('dataPill').textContent =
      `${fN(payload.n_trades||0)} Base trades · ${range}` +
      (when ? ` · computed ${when.toISOString().slice(0,16).replace('T',' ')}Z` : '');

    document.getElementById('qDelayB2E').textContent = R.P.delayB2E;
    document.getElementById('qDelayE2B').textContent = R.P.delayE2B;

    renderParams(R.P);
    renderVol(R);
    for(const a of ASSETS) drawInv(a, R);
    drawTable(R);

    document.getElementById('loadingOverlay').classList.add('hidden');
  }catch(e){
    document.getElementById('loadingOverlay').innerHTML =
      '<p style="color:#ef4444;max-width:32rem;text-align:center">Failed to load data:<br>'+e.message+'</p>';
  }
}

function renderParams(P){
  const cap=P.capital;
  const startUsd = a => (a==='USDC'?P.pUSDC:a==='ETH'?P.pETH:P.pBTC)/100*cap;
  const rows = [
    ['Capital / chain', fUSD(cap)],
    ['Inventory split', `${P.pUSDC}% USDC · ${P.pETH}% ETH · ${P.pBTC}% BTC`],
    ['Trade size band', `$${fN(P.minTrade)} – $${fN(P.maxTrade)}`],
    ['Net fee', `${P.feeBps} bps`],
    ['Bridge delay', `${P.delayB2E} min Base→Eth · ${P.delayE2B} min Eth→Base`],
    ['Bridge cost', `${P.bridgeBps} bps + $${P.bridgeFixed}`],
    ['ETH floor', `${P.min.ETH}% (${fUSD(P.min.ETH/100*startUsd('ETH'))})`],
    ['BTC floor', `${P.min.BTC}% (${fUSD(P.min.BTC/100*startUsd('BTC'))})`],
    ['USDC floor', `${P.min.USDC}% (${fUSD(P.min.USDC/100*startUsd('USDC'))})`],
  ];
  document.getElementById('paramBox').innerHTML =
    '<table class="param-table">' +
    rows.map(([k,v])=>`<tr><td class="pk">${k}</td><td class="pv">${v}</td></tr>`).join('') +
    '</table>';
}

function card(label,val,sub,cls=''){ return `<div class="kpi ${cls}"><div class="label">${label}</div>
  <div class="val">${val}</div><div class="sub">${sub||''}</div></div>`; }

function renderVol(R){
  const k=R.kpis, P=R.P;
  const capPct=k.capUsdPct, missPct=k.addrVol>0?k.missVol/k.addrVol*100:0;
  document.getElementById('volBox').innerHTML =
    card('Total Base volume', fUSD(k.totalVol), fN(k.totalN)+' trades (whole period, any size)') +
    card('In our size range', fUSD(k.addrVol), fN(k.addrN)+` trades · $${P.minTrade}–$${fN(P.maxTrade)}`) +
    card('Volume captured', fUSD(k.capVol), fN(k.capN)+` trades · ${fPct(capPct)} of range`, capPct>=99?'good':capPct>=95?'warn':'bad') +
    card('Volume missed', fUSD(k.missVol), fN(k.missN)+` trades · ${fPct(missPct)} of range`, k.missVol>0?'bad':'') +
    card('Spread captured', fUSD(k.spread), `@ ${P.feeBps} bps on captured volume`, 'good') +
    card('Bridge cost', '-'+fUSD(k.bridgeCost), fN(k.bridges)+` bridges (${fN(k.bridgesIn)} in / ${fN(k.bridgesOut)} out)`, k.bridgeCost>0?'bad':'') +
    card('Net profit', fUSD(k.netProfit), 'spread − bridge cost', k.netProfit>=0?'good':'bad') +
    card('Inventory bridged', fUSD(k.bridgedUsd), 'value moved Base↔Ethereum');
  const note=document.getElementById('missNote');
  if(k.missVol>0){ const usdcShare=k.missUsdc/k.missVol*100;
    note.innerHTML = `Of the ${fUSD(k.missVol)} missed, <b>${fUSD(k.missAsset)}</b> was the asset running dry on Base and `+
      `<b>${fUSD(k.missUsdc)}</b> (${usdcShare.toFixed(0)}%) was <b>USDC</b> running dry on a chain — the USDC floor matters too.`;
  } else note.innerHTML = `Nothing missed — your min floors kept every chain funded (including USDC).`;
}

function fresh(id){ if(charts[id]) charts[id].destroy(); return document.getElementById(id).getContext('2d'); }

function drawInv(a, R){
  const id = a==='ETH'?'invETH':a==='BTC'?'invBTC':'invUSDC';
  const L = R.frames.map(f=>dayLabel(f.ts)), p=R.per[a];
  charts[id]=new Chart(fresh(id),{type:'line',
    data:{labels:L,datasets:[
      {label:'Base '+a+' ($)',data:R.frames.map(f=>f[a]),borderColor:COLORS[a],backgroundColor:COLORS[a]+'18',fill:true,tension:.15,pointRadius:0,borderWidth:1.6},
      {label:'start',data:L.map(()=>p['start$']),borderColor:COLORS.mid,borderDash:[4,4],borderWidth:1,pointRadius:0},
      {label:'min floor (bridge in ↓)',data:L.map(()=>p['floor$']),borderColor:COLORS.bad,borderDash:[6,4],borderWidth:1,pointRadius:0},
    ]},
    options:{responsive:true,interaction:{mode:'index',intersect:false},
      plugins:{legend:{labels:{color:tickClr,boxWidth:12,font:{size:10}}},
        title:{display:true,text:'Base '+a+' inventory vs min floor',color:tickClr,font:{size:12}},
        tooltip:{callbacks:{label:c=>c.dataset.label+': '+fUSD(c.parsed.y)}}},
      scales:{x:{ticks:{color:tickClr,maxTicksLimit:10},grid:{color:gridClr}},
        y:{min:0,ticks:{color:tickClr,callback:fUSDk},grid:{color:gridClr}}}}});
}

function drawTable(R){
  const P=R.P;
  let rows='';
  for(const a of ASSETS){ const p=R.per[a], traded=a!=='USDC';
    rows+=`<tr><td><span class="adot" style="background:${COLORS[a]}"></span><b>${a}</b></td>
      <td class="num">${traded?fUSD(p.capVol):'—'}</td><td class="num">${traded?fN(p.capN):'—'}</td>
      <td class="num">${traded?fUSD(p.missVol):'—'}</td><td class="num">${traded?fN(p.missN):'—'}</td>
      <td class="num">${fUSD(p['floor$'])} (${P.min[a]}%)</td>
      <td class="num">${fUSD(p['start$'])}</td><td class="num">${fUSD(p['end$'])}</td>
      <td class="num ${p.minUsd<p['floor$']*0.5?'neg':''}">${fUSD(p.minUsd)}</td>
      <td class="num">${fN(p.bridgesIn)} / ${fN(p.bridgesOut)}</td><td class="num">${fUSD(p.bridgedUsd)}</td></tr>`;
  }
  document.getElementById('sumTable').innerHTML =
    `<table><thead><tr><th>Asset</th><th class="num">Captured $</th><th class="num"># cap</th>
       <th class="num">Missed $</th><th class="num"># miss</th><th class="num">Min floor (Base $)</th>
       <th class="num">Start $</th><th class="num">End $</th><th class="num">Min reached</th>
       <th class="num">Bridges in/out</th><th class="num">$ bridged</th></tr></thead><tbody>${rows}</tbody></table>
     <p class="muted" style="font-size:.78rem;margin:.6rem 0 0">Captured/missed apply to ETH &amp; BTC; USDC is the cash leg.
     A bridge fires when a chain's balance drops below its min floor and tops it back up from the other chain
     (Base→Eth: ${P.delayB2E} min · Eth→Base: ${P.delayE2B} min).</p>`;
}

boot();
