// Run with Playwright CLI run-code --filename after opening the loopback fixture.
async page => {
  const origin = page.url().match(/^http:\/\/127\.0\.0\.1:\d+\//)?.[0];
  if (!origin) throw Error('Open the local ai_event_panel_fixture URL first');
  const sizes = [[320,640],[360,740],[390,844],[430,932],[768,1024],
                 [1024,768],[1040,800],[1280,720],[1440,900],[1920,1080]];
  const issues = [], errors = [], blocked = [], screenshots = [];
  let checks = 0;
  const onError = e => errors.push(e.message);
  const onConsole = m => { if (['warning','error'].includes(m.type())) errors.push(m.text()); };
  const restrict = route => {
    const req = route.request();
    if (req.method()==='GET' && req.url().startsWith(origin)) return route.continue();
    blocked.push(req.method());
    return route.abort();
  };
  const click = (id, name) => page.locator(`#${id} button`).filter({hasText:name}).click();
  const calendar = name => click('ai-catalyst-filters',name);
  const rows = page.locator('#ai-catalysts tbody tr');
  page.on('pageerror',onError);
  page.on('console',onConsole);
  await page.route('**/*',restrict);
  await page.emulateMedia({reducedMotion:'reduce'});
  try {
    for (const theme of ['light','dark']) {
      if (await page.locator('html').getAttribute('data-theme')!==theme)
        await page.getByRole('button',{name:'切换浅色或深色主题'}).click();
      for (const key of ['rich','broken','legacy','empty','stress']) {
        await page.goto(`${origin}?case=${key}#ai-event`,{waitUntil:'networkidle'});
        await page.evaluate(()=>document.fonts.ready);
        await calendar('全部');
        const expect = (ok,what) => { if(!ok) issues.push({theme,key,what}); };
        const d = await page.evaluate(()=>{
          const $ = id => document.getElementById(id), text = id => $(id).textContent;
          const area = $('view-ai-event');
          return {
            theme:document.documentElement.dataset.theme,
            paper:text('ai-mode').includes('模拟') && $('ai-live-switch').disabled,
            disabled:$('ai-save-settings').disabled, status:text('ai-status'),
            badText:/FAKE_SCHEDULE|UNVERIFIED_VALUE|undefined|\[object Object\]|NaN|Invalid Date/.test(area.textContent),
            unsafe:!!area.querySelector('img,iframe,script,object') ||
              [...area.querySelectorAll('a[href]')].some(a=>a.protocol!=='https:' ||
                a.hostname.endsWith('.internal') || a.hostname==='127.0.0.1'),
            baseline:$('ai-research-baseline').querySelectorAll('tbody tr').length,
            profiles:$('ai-profile-summary').querySelectorAll('tbody tr').length,
            fields:['ai-timing-mode','ai-confirm-min','ai-tp-pct','ai-sl-pct'].map(id=>$(id).value).join('/'),
            rr:text('ai-plans').includes('1.459 < 1.500'), funnel:text('ai-funnel'),
            cards:[...$('ai-watchlist').querySelectorAll('article')].map(x=>x.innerText)
          };
        });
        expect(d.paper && d.theme===theme && !d.unsafe && !d.badText,'paper, theme, links and text');
        expect(!d.status.includes('刷新失败') && !d.status.includes('计分板暂不可用'),'dashboard');
        if (key==='rich') {
          expect(!d.status && !d.disabled && d.fields==='auto/0/5/2.5' && d.rr,'settings and RR veto');
          expect(d.baseline===7 && d.profiles===8 && d.funnel.includes('低分跳过 80'),'scoreboard and funnel');
          expect(d.cards.some(s=>s.includes('GDP') && s.includes('2.4%') && !s.includes('0.4%')) &&
                 d.cards.some(s=>s.includes('PCE') && s.includes('0.4%') && !s.includes('2.4%')),'separate releases');
          const research=page.locator('#ai-research-analytics');
          expect((await research.textContent()).includes('不占正常模拟仓位与资金'),'shadow isolation label');
          await click('ai-research-windows','近 7 个交易日');
          expect((await page.locator('#ai-research-note').textContent()).includes('73'),'research range switch');
          expect(await research.locator('#ai-research-arms tbody tr').count()===7,'seven isolated arms');
          expect(await research.locator('#ai-research-curve svg polyline').count()===7,'seven equity lines');
          expect(await research.locator('#ai-research-rejections tbody tr').count()===1,'veto ranking');
          expect(await research.locator('#ai-research-sources tbody tr').count()===1,'source quality');
          await click('ai-research-windows','今日');
          expect(await rows.count()===12,'all catalysts');
          await calendar('官方 30 天');
          const values = await rows.evaluateAll(rs=>rs.map(r=>[...r.cells].slice(1).map(t=>t.innerText).join('')));
          expect(values.length===8 && values.every(v=>v==='———'),'scheduled data without published facts');
          await calendar('未来 1 周');
          expect(await rows.count()===1,'one week from fixture time');
          await calendar('近 2 天');
          expect(await rows.count()===4,'recent events');
          await click('ai-pool-filters','看多');
          await page.getByRole('button',{name:'查看研判：苹果业务展望更新'}).click();
          const jump = await page.evaluate(()=>document.activeElement.innerText.includes('苹果业务展望更新') &&
            document.activeElement.matches('.ai-event-card.is-highlight') &&
            document.activeElement.getBoundingClientRect().top>=document.querySelector('header').offsetHeight);
          expect(jump,'jump resets filter and focuses visible card');
          await calendar('全部');
        }
        if (key==='broken') expect(d.disabled && d.status.includes('官方排期暂不可用') &&
                                    d.baseline===0 && d.profiles===0,'malformed fallback');
        if (key==='legacy') expect(d.baseline===7 && d.profiles===0,'legacy report');
        if (key==='empty') expect(!d.baseline && !d.profiles && !d.rr,'empty report');
        await page.evaluate(()=>{ for(const x of document.querySelectorAll('#view-ai-event details')) x.open=true; });
        for (const [width,height] of sizes) {
          await page.setViewportSize({width,height});
          const layout = await page.evaluate(async()=>{
            await new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done)));
            const doc=document.documentElement, area=document.getElementById('view-ai-event');
            const boxes='section,article,.ai-asset-tile,.ai-calendar-event,.ai-obs-grid,.ai-desk-grid,'+
                        '.ai-exp-bar,details,summary,.statline,.stats';
            const over=[...area.querySelectorAll(boxes)].filter(e=>e.clientWidth &&
              e.scrollWidth>e.clientWidth+2 && !e.closest('.scroll')).map(e=>e.id||e.className||e.tagName);
            const cal=document.querySelector('#ai-catalysts .scroll');
            return {page:doc.scrollWidth-doc.clientWidth,over,calendar:cal?cal.scrollWidth-cal.clientWidth:0};
          });
          checks++;
          if (layout.page>1 || layout.over.length || layout.calendar>2) issues.push({theme,key,width,layout});
          if (key!=='rich' || ![320,390,768,1040,1440].includes(width)) continue;
          await page.evaluate(()=>{
            document.querySelector('.ai-desk-grid').scrollIntoView({block:'start'});
            window.scrollBy(0,-document.querySelector('header').offsetHeight-8);
          });
          const path=`desk-${theme}-${width}.png`;
          await page.screenshot({path});
          screenshots.push(path);
          if (width===390) {
            await page.evaluate(()=>document.getElementById('ai-catalysts-heading').scrollIntoView({block:'center'}));
            const path=`calendar-${theme}-${width}.png`;
            await page.screenshot({path});
            screenshots.push(path);
          }
        }
      }
    }
  } finally {
    await page.unroute('**/*',restrict);
    page.off('pageerror',onError);
    page.off('console',onConsole);
  }
  const result={checks,issues,errors,blocked,screenshots};
  if (checks!==100 || issues.length || errors.length || blocked.length) throw Error(JSON.stringify(result));
  return result;
}
