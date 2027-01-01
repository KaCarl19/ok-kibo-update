// 手机上看的那个网页。约定见 docs/spec/phone.md。不用外面的库，不连外网。
// 软件给的每一句都用 textContent 放，一律当文字；要写在屏幕上的话都来自 /words.json。
'use strict';
(() => {
  const $ = id => document.getElementById(id);
  const KEPT = 'kibo-key', RETRY = [400, 800, 1500, 3000, 5000];
  const PATIENT = 2500, STUCK = 10, ARMED = 4000, FRESH = 700;       // 断开多久才说；电脑上几秒没动静才说；「再点一下」管多久；按钮刚换过，多久以内点了不算
  const DOTS = {ring: 'text3', dot: 'good', check: 'good', spin: 'accent', eye: 'accent', star: 'found', alert: 'bad', pause: 'warn', link: 'warn'};
  let words = {}, key = '', stores = true;

  const say = (name, fill = {}) => (words[name] || '').replace(/\{(\w+)\}/g, (_, one) => one in fill ? fill[one] : '');
  const sleep = ms => new Promise(done => setTimeout(done, ms));
  const make = (tag, kind, text) => {
    const node = document.createElement(tag);
    if (kind) node.className = kind;
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const write = (node, text) => { if (node.textContent !== text) node.textContent = text; };
  const show = (node, on) => { node.hidden = !on; };
  const tell = (id, text) => { write($(id), text || ''); show($(id), !!text); };

  // ---- 钥匙：只放在这台手机的浏览器里，只跟着请求头走 ----
  const keep = value => {
    key = value;
    try {
      value ? localStorage.setItem(KEPT, value) : localStorage.removeItem(KEPT);
      stores = !value || localStorage.getItem(KEPT) === value;
    } catch (_) { stores = false; }
  };
  try { key = localStorage.getItem(KEPT) || ''; } catch (_) { stores = false; }

  // ---- 请求。wait 毫秒没有回话就算断了，正文也算在里面 ----
  async function call(path, {body, wait = 12000, cut = new AbortController(), as = 'json'} = {}) {
    const timer = setTimeout(() => cut.abort(), wait);
    try {
      const got = await fetch(path, {
        method: body ? 'POST' : 'GET', body: body && JSON.stringify(body), headers: key ? {Authorization: 'Bearer ' + key} : {},
        cache: 'no-store', credentials: 'omit', redirect: 'error', signal: cut.signal});
      return {code: got.status, data: got.ok && as === 'blob' ? await got.blob() : await got.json()};
    } finally { clearTimeout(timer); }
  }

  let toasted = 0;
  function toast(text) {
    write($('toast'), text);
    show($('toast'), true);
    clearTimeout(toasted);
    toasted = setTimeout(() => show($('toast'), false), 3500);
  }

  // ---- 配对 ----
  let ticket = '', until = 0, asking = 0;
  function hello(said) {
    loop++;
    asking++;
    ticket = '';
    line.abort();
    show($('live'), false);
    show($('hello'), true);
    show($('code-box'), false);
    write($('pair'), say(said ? 'again' : 'pair'));
    show($('pair'), true);
    tell('hello-said', said);
    tell('no-store', stores ? '' : say('no_store'));
    document.title = say('name');
  }

  async function pair() {
    const turn = ++asking;
    $('pair').disabled = true;
    let got;
    try { got = await call('/api/pair', {body: {hello: 1}}); } catch (_) { got = null; }
    $('pair').disabled = false;
    if (turn !== asking) return;
    if (!got || got.code !== 200) {
      const why = got && got.data.why;
      hello(why === 'rest' ? say('pair_rest', {n: Math.ceil(got.data.left / 60)}) : why === 'full' ? say('pair_full') : got && got.data.text || say('pair_lost'));
      return;
    }
    ticket = got.data.ticket;
    until = Date.now() + got.data.left * 1000;
    write($('code'), got.data.code.slice(0, 3) + ' ' + got.data.code.slice(3));
    write($('code-line'), say('code_line'));
    tell('hello-said', '');
    show($('code-box'), true);
    show($('pair'), false);
    count();
    while (turn === asking) {
      await sleep(1200);
      if (turn !== asking || document.hidden) continue;
      let back;
      try { back = await call('/api/pair/wait', {body: {ticket}, wait: 6000}); } catch (_) { back = null; }
      if (turn !== asking) return;
      const state = back && back.data.state;
      if (state === 'yes') {
        keep(back.data.key);
        live();
        return;
      }
      if (!state && Date.now() > until + 5000) { hello(say('pair_lost')); return; }
      if (state && state !== 'wait') { hello(say('pair_' + state)); return; }
    }
  }
  const count = () => { if (ticket) write($('code-left'), say('code_left', {n: Math.max(0, Math.ceil((until - Date.now()) / 1000))})); };

  // ---- 一直连着：有新样子它就回一句，没有就过十几秒回一句 ----
  let loop = 0, number = -1, line = new AbortController(), state = null, link = 'linking', last = 0, age = 0, trouble = 0, wake = () => {};
  const linked = () => link === 'live' && age < STUCK;

  async function live() {
    const turn = ++loop;
    asking++;
    ticket = '';
    number = -1;
    link = 'linking';
    trouble = Date.now();
    show($('hello'), false);
    show($('live'), true);
    if (!stores) toast(say('no_store'));
    paint();
    let missed = 0;
    while (turn === loop) {
      if (document.hidden) {                               // 锁屏、切走了：不占着电脑，亮出来马上接上
        await new Promise(done => { wake = done; });
        trouble = Date.now();
        if (link === 'live') link = 'linking';
        paint();
        continue;
      }
      line = new AbortController();
      let got;
      const steady = link === 'live';                       // 刚断过的先要一份现成的：等「有新样子」的话，电脑上没变化就一直接不上
      try { got = await call('/api/now?after=' + (steady ? number : -1), {cut: line, wait: steady ? 22000 : 8000}); } catch (_) { got = null; }
      if (turn !== loop) return;
      if (got && got.code === 401) {
        keep('');
        state = null;
        hello(say('dropped'));
        return;
      }
      if (got && got.code === 200) {
        missed = 0;
        link = 'live';
        last = Date.now();
        age = got.data.age;
        number = got.data.n;
        if (got.data.state) state = got.data.state;
        paint();
        continue;
      }
      if (document.hidden) continue;
      if (link === 'live') trouble = Date.now();
      link = got && got.data.why === 'off' ? 'off' : link === 'off' ? 'off' : Date.now() - trouble > PATIENT ? 'lost' : 'linking';
      paint();
      await Promise.race([sleep(RETRY[Math.min(missed++, RETRY.length - 1)]), new Promise(done => { wake = done; })]);
    }
  }

  function kick() {                                        // 亮屏了、网又通了：别等，马上再连
    if (document.hidden) { line.abort(); return; }
    wake();
    if (link !== 'live' || Date.now() - last > 3000) line.abort();
  }

  // ---- 画。每一块和上回一样就不动它，手指正按着的按钮不能换掉 ----
  const drawn = {};
  function part(name, value, draw) {
    const now = JSON.stringify(value === undefined ? null : value);
    if (drawn[name] === now) return;
    drawn[name] = now;
    draw(value);
  }

  function ago() {
    const minutes = Math.floor((Date.now() - last) / 60000);
    return minutes < 1 ? say('ago_now') : ' ' + (minutes < 60 ? say('ago_min', {n: minutes}) : say('ago_hour', {n: Math.floor(minutes / 60)}));
  }

  function paintLink() {
    const stuck = link === 'live' && age >= STUCK;
    write($('net'), say(stuck || link === 'off' || link === 'lost' ? 'cut' : link));
    $('net').className = link === 'live' && !stuck ? '' : link === 'linking' ? '' : 'bad';
    const how = stuck ? 'stuck' : link;
    show($('gone'), stuck || link === 'lost' || link === 'off');
    write($('gone-title'), say(how));
    write($('gone-line'), (stuck ? say('stuck_line', {n: age}) : say(how + '_line')) + (last && state && !stuck ? say('old', {ago: ago()}) : ''));
  }

  function paint() {
    paintLink();
    show($('now'), !!state && !state.ask);                 // 在等他答的时候，标题和那句话都写在问的那一块里
    show($('map-card'), !!state);
    show($('finds-card'), !!state);
    if (!state) { write($('say'), say(link === 'live' ? 'linking' : link)); paintKeys(); return; }
    const s = state;
    write($('say'), s.say);
    document.title = s.say + ' · ' + say('name');
    part('dot', s.dot, dot => {
      $('dot').className = dot === 'spin' ? 'spin' : '';
      $('dot').style.background = 'var(--' + (DOTS[dot] || 'text3') + ')';
    });
    part('tells', s.tell, rows => $('tells').replaceChildren(...rows.map(row => {
      const box = make('div', 'tell');
      box.append(make('strong', '', row.title), make('div', '', row.line));
      return box;
    })));
    part('now', [s.title, s.line, s.tone, s.pct, s.steps, s.numbers, s.recent, !!s.hunt], () => {
      write($('title'), s.title);
      $('title').className = ['bad', 'found'].includes(s.tone) ? s.tone : '';
      write($('line'), s.line);
      show($('bar'), s.pct !== null);
      if (s.pct !== null) {
        $('done').style.width = s.pct + '%';
        $('bar').setAttribute('aria-valuenow', s.pct);
        write($('pct'), s.pct + '%');
      }
      $('steps').replaceChildren(...s.steps.map(text => make('li', '', text)));
      show($('steps'), s.steps.length > 0);
      $('numbers').replaceChildren(...(s.hunt ? [] : s.numbers).map(one => {      // 反复打奇波的，下面那一本账里都有
        const box = make('div');
        box.append(make('dt', '', one.name), make('dd', '', one.value));
        if (one.note) box.append(make('small', '', one.note));
        return box;
      }));
      write($('recent'), s.recent);
    });
    part('finds', [s.finds, s.at.region, !!s.at.box], () => paintFinds(s));
    part('hunt', s.hunt, paintHunt);
    paintKeys();
    chart.show(s.at, s.finds);
  }

  function paintFinds(s) {
    const mine = s.finds.filter(one => one.mine).length;
    write($('finds-count'), s.finds.length ? say('finds_count', {mine, all: s.finds.length}) : '');
    $('finds').replaceChildren(...s.finds.map(one => {
      const row = make('li', one.over ? 'over' : ''), text = make('div', 'words'), head = make('div', 'place', one.place);
      if (one.over || one.mine) head.append(make('span', 'tag', say(one.over ? 'find_over' : 'find_mine')));
      text.append(head, make('div', 'small', [one.map, one.time, one.kind].filter(Boolean).join('　')));
      row.append(make('span', 'star', '★'), text);
      if (s.at.box && one.region === s.at.region) {
        const see = make('button', 'see', say('see'));
        see.type = 'button';
        see.addEventListener('click', () => { chart.look(one.x, one.y); $('map-card').scrollIntoView({block: 'center'}); });
        row.append(see);
      }
      return row;
    }));
    if (!s.finds.length) $('finds').append(make('li', 'empty', say('finds_none')));
  }

  function paintHunt(h) {
    show($('hunt-card'), !!h);
    if (!h) return;
    const rows = [['hunt_names', h.names], ['hunt_at', h.all ? say('hunt_at_n', {n: h.nth, all: h.all}) : ''], ['hunt_kills', say('hunt_kills_n', {n: h.kills})],
      ['hunt_minutes', say('hunt_minutes_n', {n: h.minutes})], ['hunt_found', say('hunt_kills_n', {n: h.found})], ['hunt_chance', say('hunt_chance_n', {n: h.chance})],
      ['hunt_mean', h.mean], ['hunt_most', h.most], ['hunt_tier', h.tier]];
    $('hunt').replaceChildren(...rows.filter(row => row[1]).map(([name, value]) => {
      const box = make('div');
      box.append(make('dt', '', say(name)), make('dd', '', value));
      return box;
    }));
    $('hunt-more').replaceChildren(...[...h.each, h.lap].filter(Boolean).map(text => make('li', '', text)));
  }

  // ---- 按钮 ----
  let busy = false, armed = null;
  function button(one, sure, press) {
    const node = make('button', 'key ' + one.tone, one.text), since = Date.now();
    node.type = 'button';
    node.dataset.on = one.on ? '1' : '';
    node.dataset.do = one.do;
    node.addEventListener('click', () => {
      if (Date.now() - since < FRESH) return;              // 字刚换过：手冲着「开始」去，按下去已经是「停止」
      if (sure && (!armed || armed.node !== node)) {
        disarm();
        armed = {node, text: one.text, at: Date.now(), timer: setTimeout(disarm, ARMED)};
        write(node, sure);
        node.classList.add('armed');
        return;
      }
      if (armed && Date.now() - armed.at < 350) return;    // 手抖连着两下不算点了两回
      disarm();
      press();
    });
    return node;
  }
  function disarm() {
    if (!armed) return;
    clearTimeout(armed.timer);
    write(armed.node, armed.text);
    armed.node.classList.remove('armed');
    armed = null;
  }

  function paintKeys() {
    const keys = state ? state.keys : [], ask = state && state.ask;
    part('keys', keys, () => {
      if (armed && $('keys').contains(armed.node)) disarm();
      $('keys').replaceChildren(...keys.map(one => button(one, one.sure && say('sure', {what: one.text}), () => send({do: one.do, mark: one.mark}))));
    });
    const why = keys.find(one => !one.on && one.why);
    tell('keys-why', why ? say('pc') + '：' + why.why : '');
    tell('plan', state && state.plan);
    tell('desk', state && state.desk && keys.some(one => one.on && one.do !== 'stop') ? say('desk') : '');
    part('ask', ask, () => {
      if (armed && $('ask').contains(armed.node)) disarm();
      show($('ask'), !!ask);
      if (!ask) return;
      write($('ask-title'), ask.title);
      $('ask-title').className = ['bad', 'found'].includes(ask.tone) ? ask.tone : '';
      write($('ask-text'), ask.text);
      $('ask-options').replaceChildren(...ask.options.map((text, i) =>
        button({text, tone: 'plain', on: ask.on, do: 'answer'}, say('sure_pick', {what: text}), () => send({do: 'answer', mark: ask.mark, pick: i}))));
      tell('ask-why', ask.why ? say('pc') + '：' + ask.why : '');
    });
    for (const node of document.querySelectorAll('.key[data-do]')) {
      const stop = node.dataset.do === 'stop';
      node.disabled = !node.dataset.on || link !== 'live' || !stop && (busy || !linked());       // 停止只要还连着就点得了
    }
  }

  async function send(order) {
    const stop = order.do === 'stop';
    if (!stop) { busy = true; paintKeys(); }
    let got;
    try { got = await call('/api/do', {body: order}); } catch (_) { got = null; }
    if (!stop) { busy = false; paintKeys(); }
    toast(!got ? say('lost') : got.code === 503 && got.data.why !== 'off' ? say('busy') : got.data.text || say(got.data.ok ? 'did' : 'broken'));
  }

  // ---- 地图：底图、走过的线、特殊奇波的星、人 ----
  const chart = (() => {
    const canvas = $('map'), pen = canvas.getContext('2d'), MOST = 1.2, USUAL = .28, JUMP = 500, SLIDE = 700;
    let at = null, finds = [], image = null, rev = '', failed = 0, follow = true, zoom = USUAL, cx = 0, cy = 0, trail = [], due = 0, inks = {}, placed = false;
    let me = null, from = null, to = null, slid = 0;        // 现在画在哪，从哪滑到哪，几时开始滑

    const ink = name => inks[name] || (inks[name] = getComputedStyle(document.documentElement).getPropertyValue('--' + name).trim());
    const least = () => at && at.box ? Math.min(canvas.clientWidth / at.box[2], canvas.clientHeight / at.box[3]) : .04;
    const ask = () => { if (!due) due = requestAnimationFrame(draw); };

    async function fetchMap() {
      const want = at.rev, region = at.region;
      rev = want;
      try {
        const got = await call('/api/map/' + region, {as: 'blob', wait: 30000});
        if (got.code !== 200) throw 0;
        const url = URL.createObjectURL(got.data), picture = new Image();
        await new Promise((done, bad) => { picture.onload = done; picture.onerror = bad; picture.src = url; });
        URL.revokeObjectURL(url);
        if (rev !== want) return;
        image = picture;
      } catch (_) {
        if (rev === want) { rev = ''; failed = Date.now(); }
      }
      note();
      ask();
    }

    function note() {
      const text = !at || !at.box ? say('no_map') : !at.here ? say('no_place') : '';
      tell('map-note', text);
      $('map-note').className = at && at.box ? 'low' : '';
      show($('map-keys'), !!(at && at.box));
    }

    function show_(next, rows) {
      const moved = !at || at.region !== next.region;
      at = next;
      finds = rows.filter(one => one.region === at.region);
      write($('map-name'), at.name + (at.here && at.height !== null ? '　' + say('height', {n: at.height}) : ''));
      if (moved) { image = null; rev = ''; trail = []; me = null; follow = true; zoom = USUAL; failed = 0; placed = false; }
      if (at.box && at.rev !== rev && Date.now() - failed > 10000) fetchMap();
      if (at.here) {
        placed = true;
        const far = me && Math.hypot(at.x - me[0], at.y - me[1]);
        if (!trail.length || Math.hypot(at.x - trail[trail.length - 1][0], at.y - trail[trail.length - 1][1]) > 6) trail.push([at.x, at.y]);
        if (trail.length > 1500) trail.splice(0, 300);
        if (!me) zoom = Math.max(zoom, USUAL);             // 刚认出在哪：从整张图凑近到他身边
        if (!me || far > JUMP) me = to = from = [at.x, at.y];
        else if (!to || at.x !== to[0] || at.y !== to[1]) { from = me; to = [at.x, at.y]; slid = performance.now(); }
      } else if (at.box && !placed) {                       // 还没认出过在哪：先摆整张图
        placed = true;
        cx = at.box[0] + at.box[2] / 2;
        cy = at.box[1] + at.box[3] / 2;
        zoom = least();
      }
      note();
      ask();
    }

    function draw(now) {
      due = 0;
      const wide = canvas.clientWidth, high = canvas.clientHeight, ratio = Math.min(3, window.devicePixelRatio || 1);
      if (!at || !wide) return;
      if (canvas.width !== Math.round(wide * ratio) || canvas.height !== Math.round(high * ratio)) {
        canvas.width = Math.round(wide * ratio);
        canvas.height = Math.round(high * ratio);
      }
      if (from !== to && to) {
        const part = Math.max(0, Math.min(1, (now - slid) / SLIDE));
        me = [from[0] + (to[0] - from[0]) * part, from[1] + (to[1] - from[1]) * part];
        if (part < 1) ask(); else from = to;
      }
      if (follow && me && at.here) [cx, cy] = me;
      zoom = Math.max(least() * .9, Math.min(MOST, zoom));
      const X = x => (x - cx) * zoom + wide / 2, Y = y => (y - cy) * zoom + high / 2;
      pen.setTransform(ratio, 0, 0, ratio, 0, 0);
      pen.fillStyle = ink('scene');
      pen.fillRect(0, 0, wide, high);
      if (!at.box) return;                                 // 图还没有，光画箭头和星看不出在哪
      if (image) pen.drawImage(image, X(at.box[0]), Y(at.box[1]), at.box[2] * zoom, at.box[3] * zoom);
      pen.lineJoin = pen.lineCap = 'round';
      if (trail.length > 1) {
        pen.beginPath();
        trail.forEach(([x, y], i) => i && Math.hypot(x - trail[i - 1][0], y - trail[i - 1][1]) < JUMP ? pen.lineTo(X(x), Y(y)) : pen.moveTo(X(x), Y(y)));
        pen.strokeStyle = 'rgba(0,0,0,.45)';
        pen.lineWidth = 6;
        pen.stroke();
        pen.strokeStyle = '#38BDF8';                         // 压在底图上，深浅界面都用这一个
        pen.lineWidth = 3;
        pen.stroke();
      }
      for (const one of finds) star(X(one.x), Y(one.y), one.over);
      if (me && at.here) arrow(X(me[0]), Y(me[1]), at.heading);
    }

    function star(x, y, over) {
      pen.beginPath();
      for (let i = 0; i < 10; i++) {
        const far = i % 2 ? 5 : 12, turn = Math.PI * (i / 5 - .5);
        pen.lineTo(x + far * Math.cos(turn), y + far * Math.sin(turn));
      }
      pen.closePath();
      pen.fillStyle = over ? '#9A9AA5' : '#F5B83D';
      pen.strokeStyle = '#1B1405';
      pen.lineWidth = 2;
      pen.fill();
      pen.stroke();
    }

    function arrow(x, y, heading) {                         // 朝向：0 是正北，顺时针
      pen.save();
      pen.translate(x, y);
      pen.beginPath();
      if (heading === null) pen.arc(0, 0, 9, 0, 7);
      else {
        pen.rotate(heading * Math.PI / 180);
        [[0, -15], [11, 12], [0, 6], [-11, 12]].forEach(([a, b]) => pen.lineTo(a, b));
        pen.closePath();
      }
      pen.fillStyle = '#F2C46D';
      pen.strokeStyle = '#1B1405';
      pen.lineWidth = 2.5;
      pen.fill();
      pen.stroke();
      pen.restore();
    }

    function by(times, x = canvas.clientWidth / 2, y = canvas.clientHeight / 2) {        // 手指底下那一点不动
      const was = zoom;
      zoom = Math.max(least() * .9, Math.min(MOST, zoom * times));
      if (!follow) {
        cx += (x - canvas.clientWidth / 2) * (1 / was - 1 / zoom);
        cy += (y - canvas.clientHeight / 2) * (1 / was - 1 / zoom);
      }
      ask();
    }

    const fingers = new Map();
    canvas.addEventListener('pointerdown', event => {
      canvas.setPointerCapture(event.pointerId);
      fingers.set(event.pointerId, [event.offsetX, event.offsetY]);
    });
    canvas.addEventListener('pointermove', event => {
      if (!fingers.has(event.pointerId) || !at) return;
      const before = [...fingers.values()], old = fingers.get(event.pointerId), spot = [event.offsetX, event.offsetY];
      fingers.set(event.pointerId, spot);
      const after = [...fingers.values()];
      if (after.length === 2) {
        const gap = ([a, b]) => Math.hypot(a[0] - b[0], a[1] - b[1]);
        by(gap(after) / Math.max(1, gap(before)), (after[0][0] + after[1][0]) / 2, (after[0][1] + after[1][1]) / 2);
      }
      follow = follow && after.length === 2;
      if (!follow) {
        cx -= (spot[0] - old[0]) / zoom / after.length;
        cy -= (spot[1] - old[1]) / zoom / after.length;
      }
      ask();
    });
    for (const name of ['pointerup', 'pointercancel', 'lostpointercapture']) canvas.addEventListener(name, event => fingers.delete(event.pointerId));
    canvas.addEventListener('wheel', event => { event.preventDefault(); by(event.deltaY < 0 ? 1.2 : 1 / 1.2, event.offsetX, event.offsetY); }, {passive: false});
    $('near').addEventListener('click', () => by(1.5));
    $('far').addEventListener('click', () => by(1 / 1.5));
    $('me').addEventListener('click', () => { follow = true; zoom = Math.max(zoom, USUAL); ask(); });
    window.addEventListener('resize', ask);
    matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => { inks = {}; ask(); });
    return {show: show_, look(x, y) { follow = false; cx = x; cy = y; zoom = Math.max(zoom, USUAL); ask(); }};
  })();

  // ---- 开门 ----
  document.addEventListener('visibilitychange', kick);
  window.addEventListener('pageshow', kick);
  window.addEventListener('online', kick);
  $('pair').addEventListener('click', pair);
  setInterval(() => {
    count();
    if (!$('live').hidden) {
      if (link === 'linking' && Date.now() - trouble > PATIENT && !document.hidden) { link = 'lost'; paintKeys(); }
      paintLink();
    }
  }, 1000);

  (async () => {
    for (let i = 0; ; i++) {
      try {
        const got = await call('/words.json');
        if (got.code === 200) { words = got.data; break; }
      } catch (_) { /* 软件刚关掉，等它回来 */ }
      await sleep(RETRY[Math.min(i, RETRY.length - 1)]);
    }
    $('boot').remove();
    for (const [id, name] of [['hello-title', 'hello'], ['hello-line', 'hello_line'], ['map-title', 'map'], ['finds-title', 'finds'], ['hunt-title', 'hunt'], ['me', 'me']]) write($(id), say(name));
    $('near').setAttribute('aria-label', say('near'));
    $('far').setAttribute('aria-label', say('far'));
    key ? live() : hello('');
  })();
})();
