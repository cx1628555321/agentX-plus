(() => {
  const all = s => Array.from(document.querySelectorAll(s));
  const metrics = all('.metric'), filters = all('[data-filter]');
  const change = (buttons, selected) => buttons.forEach(b=> b.setAttribute('aria-pressed', String(b===selected)));
  const charts = all('.series'), tabs = all('.tabs button');
  const showChart = i => {
    if(!tabs.length) return;
    change(tabs, tabs[i]);
    charts.forEach((p,n)=>p.hidden=n!==i);
  };
  tabs.forEach((b,i)=>b.addEventListener('click',()=>showChart(i)));
  const toggle = document.getElementById('fold');
  const shown = () => metrics.filter(d=>!d.hidden);
  function sync(){
    const items=shown(), expanded=items.every(d=>d.open);
    toggle.textContent=expanded?'全部收起':'全部展开';
    toggle.setAttribute('aria-expanded', String(expanded));
    toggle.hidden=!items.length;
    document.getElementById('hits').textContent=items.length+' 项指标';
    document.getElementById('none').hidden=!!items.length;
  }
  function select(b){
    const f=b.dataset.filter;
    change(filters,b);
    metrics.forEach(d=>d.hidden=!(f==='all'||f===d.dataset.family||(f==='missing'&&d.dataset.covered==='0')));
    sync();
  }
  filters.forEach(b=>b.addEventListener('click',()=>select(b)));
  metrics.forEach(d=>d.addEventListener('toggle',sync));
  toggle.addEventListener('click',()=>{
    const open=shown().some(d=>!d.open);
    shown().forEach(d=>d.open=open);
    sync();
  });
  const anchors=all('nav a');
  const sections=anchors.map(a=>document.querySelector(a.hash));
  function active(){
    let focused=0;
    sections.forEach((s,i)=>{if(s.getBoundingClientRect().top<=150) focused=i;});
    anchors.forEach((a,i)=>{
      a.classList.toggle('selected',i===focused);
      if(i===focused) a.setAttribute('aria-current','location');
      else a.removeAttribute('aria-current');
    });
  }
  function go(hash){
    const d=document.getElementById(hash.slice(1));
    if(!d || !d.matches('.metric')) return;
    if(d.hidden) select(filters[0]);
    d.open=true;
    requestAnimationFrame(()=>d.scrollIntoView({block:'start'}));
  }
  all('a[href^="#m-"]').forEach(a=>a.addEventListener('click',()=>go(a.hash)));
  window.addEventListener('hashchange',()=>go(location.hash));
  window.addEventListener('scroll',active,{passive:true});
  let previous=null;
  window.addEventListener('beforeprint',()=>{
    if(previous) return;
    previous=metrics.map(d=>[d.hidden,d.open]);
    metrics.forEach(d=>{d.hidden=false; d.open=true;});
    charts.forEach(c=>c.hidden=false);
  });
  window.addEventListener('afterprint',()=>{
    if(!previous) return;
    metrics.forEach((d,i)=>{[d.hidden,d.open]=previous[i];});
    previous=null;
    showChart(Math.max(0,tabs.findIndex(b=>b.getAttribute('aria-pressed')==='true')));
    sync();
  });
  document.getElementById('print').addEventListener('click',()=>window.print());
  document.documentElement.classList.add('js');
  select(filters[0]); showChart(0); active(); go(location.hash);
})();
