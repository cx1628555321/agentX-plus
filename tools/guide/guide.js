(() => {
  const one = s => document.querySelector(s);
  const all = s => Array.from(document.querySelectorAll(s));
  const make = (tag, text) => {
    const n = document.createElement(tag);
    n.textContent = text;
    return n;
  };
  const plans = JSON.parse(one('#plans').textContent);
  const goal = one('#goal'), source = one('#source');
  function update() {
    const ref = source.value === 'reference', g = goal.value;
    const steps = plans[source.value][g], graph = one('#graph');
    const levels = new Map(), totals = new Set(), needs = new Set();
    const tiers = [];
    graph.replaceChildren();
    for (const [tool, deps, req, metrics] of steps) {
      const level = 1 + Math.max(0, ...deps.map(d => levels.get(d)));
      levels.set(tool, level);
      metrics.forEach(m => totals.add(m));
      req.forEach(r => needs.add(r));
      if (!tiers[level]) {
        const row = make('div','');
        row.append(make('b', '第 ' + level + ' 层'));
        tiers[level] = make('div','');
        row.append(tiers[level]);
        graph.append(row);
      }
      const tag = make('span',tool);
      if (!ref && tool === 'reference') tag.textContent += ' · 缺输入';
      if (deps.length) tag.append(make('small','依赖 ' + deps.join(' + ')));
      tiers[level].append(tag);
    }
    one('#summary').textContent = steps.length + ' 个工具　/　' + totals.size + ' 项相关指标';
    one('#tip').textContent = '工具声明的配置项　' + ([...needs].join('、') || '无额外配置项') + '。';
    one('#planCommand').textContent = '.venv/bin/python -B -m axplus plan ' + (ref ? '--config config/local.json ' : '') + '--goals ' + g;
  }
  goal.addEventListener('change', update);
  source.addEventListener('change', update);
  update();
  all('pre').forEach(pre => {
    const btn = make('button','复制');
    btn.className = 'copy enhanced';
    btn.addEventListener('click', async () => {
      const block = pre.querySelector('code');
      try {
        await navigator.clipboard.writeText(block.textContent);
        btn.textContent = '已复制';
      } catch {
        const selection = getSelection(), range = document.createRange();
        range.selectNodeContents(block);
        selection.removeAllRanges();
        selection.addRange(range);
        btn.textContent = '请手动复制';
      }
      setTimeout(() => btn.textContent = '复制',2000);
    });
    pre.append(btn);
  });
  const modal = one('dialog'), img = one('.viewport img');
  function zoom(factor) {
    const width = parseFloat(img.style.width) || 100;
    img.style.width = (factor ? Math.max(100,Math.min(500,width*factor)) : 100) + '%';
  }
  one('#plus').onclick = () => zoom(1.35);
  one('#minus').onclick = () => zoom(1/1.35);
  one('#reset').onclick = () => zoom(0);
  one('#close').onclick = () => modal.close();
  all('figure').forEach((figure,i) => {
    const svg = figure.querySelector('svg');
    const data = new Blob([new XMLSerializer().serializeToString(svg)],{type:'image/svg+xml;charset=utf-8'});
    const link = figure.querySelector('.download');
    link.href = URL.createObjectURL(data);
    function enlarge(){
      img.src = link.href;
      img.alt = svg.querySelector('desc').textContent;
      img.style.width = (window.innerWidth < 700 ? '265%' : '100%');
      one('.controls strong').textContent = '图 0' + (i+1);
      modal.showModal();
      one('.viewport').scrollTo(0,0);
    }
    figure.querySelector('.enlarge').onclick = enlarge;
    svg.addEventListener('click',enlarge);
  });
  const items = all('nav a');
  function active(){
    let current = items[0];
    for (const link of items)
      if (one(link.hash).getBoundingClientRect().top < 160) current = link;
    if (one('#start').getBoundingClientRect().top<160 && current.hash==='#deployment') current=null;
    items.forEach(a => a === current ? a.setAttribute('aria-current','location') : a.removeAttribute('aria-current'));
  }
  window.addEventListener('scroll',active,{passive:true});
  window.addEventListener('resize',active);
  let closed = [];
  window.addEventListener('beforeprint', () => {
    closed = all('details:not([open])');
    closed.forEach(node => node.open = true);
  });
  window.addEventListener('afterprint', () => {
    closed.forEach(node => node.open = false);
    closed = [];
  });
  document.documentElement.classList.add('js');
  active();
})();
