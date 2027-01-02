// Playwright run-code --filename after opening the synthetic loopback fixture.
async page => {
  const origin = page.url().match(/^http:\/\/127\.0\.0\.1:\d+\//)?.[0];
  if (!origin) throw Error('Open tests.ai_event_panel_fixture first');
  const sizes = [[320,640],[360,740],[390,844],[430,932],[768,1024],
                 [1024,768],[1040,800],[1280,720],[1440,900],[1920,1080]];
  const issues=[], errors=[], blocked=[], posts=[], screenshots=[];
  const allowedPosts=['radar-scan','tech-scan','radar-settings','settings/reset'];
  let checks=0, permitPosts=false;
  const onError=e=>errors.push(e.message);
  const onConsole=m=>{if(['warning','error'].includes(m.type())) errors.push(m.text());};
  const restrict=async route=>{
    const req=route.request();
    if (req.method()==='GET'&&req.url().startsWith(origin)) return route.continue();
    const endpoint=req.url().startsWith(`${origin}api/ai-event/`) ? req.url().slice(`${origin}api/ai-event/`.length):'';
    if (permitPosts&&req.method()==='POST'&&allowedPosts.includes(endpoint)) {
      posts.push({endpoint,body:req.postDataJSON(),csrf:req.headers()['x-csrf-token']});
      return route.fulfill({json:{ok:true}});
    }
    blocked.push(`${req.method()} ${req.url()}`);
    return route.abort();
  };
  const button=(id,name)=>page.locator(`#${id}`).getByRole('button',{name});
  const text=id=>page.locator(`#${id}`).textContent();
  const screenshot=async name=>{
    const path=`radar-${name}.png`;
    await page.screenshot({path,animations:'disabled'});
    screenshots.push(path);
  };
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
        const expect=(ok,what)=>{if(!ok) issues.push({theme,key,what});};
        const radar=['rich','broken','stress'].includes(key);
        const d=await page.evaluate(()=>{
          const $=id=>document.getElementById(id), area=$('view-ai-event');
          return {
            theme:document.documentElement.dataset.theme, mode:$('ai-mode').textContent,
            liveDisabled:$('ai-live-switch').disabled, active:!$('ai-radar-main').hidden,
            legacyOpen:$('ai-legacy-drawer').open, status:$('ai-status').textContent,
            badText:/FAKE_SCHEDULE|UNVERIFIED_VALUE|undefined|\[object Object\]|NaN|Invalid Date/.test(area.textContent),
            unsafe:!!area.querySelector('img,iframe,script,object,[style],[onclick],[onerror]') || !!window.radarXSS ||
              [...area.querySelectorAll('a[href]')].some(a=>a.protocol!=='https:' || a.username || a.password ||
                a.hostname.endsWith('.internal') || a.hostname==='127.0.0.1' || !a.rel.includes('noopener')),
            unsafeRadar:[...$('ai-radar-main').querySelectorAll('a[href]')].some(a=>/unverified|missing-citation/.test(a.href)),
            legacyActions:['ai-score-now','ai-premarket-scan','ai-scan','ai-backtest','ai-live-switch','ai-save-settings','ai-reset-settings'].every(id=>$(id).disabled),
            baseline:$('ai-research-baseline').querySelectorAll('tbody tr').length,
            profiles:$('ai-profile-summary').querySelectorAll('tbody tr').length,
            rr:$('ai-plans').textContent.includes('1.459 < 1.500'), funnel:$('ai-funnel').textContent
          };
        });
        expect(d.liveDisabled && d.theme===theme && !d.unsafe && !d.unsafeRadar && !d.badText,'safe mode, theme, links and text');
        expect(!d.status.includes('刷新失败')&&!d.status.includes('计分板暂不可用'),'render succeeds');
        expect(d.active===radar&&d.legacyOpen!==radar,'radar versus fallback');
        if (radar) expect(d.mode==='AI 语义雷达 · 纯研判不下单'&&d.legacyActions,'read-only mode disables all old writes');
        else expect(d.mode.includes('模拟'),'fallback retains legacy mode');
        if (key==='rich') {
          expect(d.baseline===7&&d.profiles===8&&d.rr&&d.funnel.includes('低分跳过 80'),'legacy content still rendered');
          expect(await page.locator('#ai-radar-alert').isVisible(),'major risk alert displayed');
          expect((await text('ai-radar-alert')).includes('通胀意外'),'major headline');
          const metrics=await text('ai-radar-metrics');
          expect(['美东盘中','ET','北京','下次 AI 扫描','2 / 12','9 / 80'].every(s=>metrics.includes(s)),'session, time zones, next scan and quota');
          const tiles=page.locator('#ai-radar-stock-grid > button');
          for (const [filter,want] of [[/^多头排列/,1],[/^空头排列/,1],[/^回踩·反抽/,2],[/^暂缓/,1],[/^有事件催化/,2],[/^全部/,4]]) {
            const choice=button('ai-radar-stock-filters',filter);
            await choice.click();
            expect(await tiles.count()===want&&await choice.getAttribute('aria-pressed')==='true',`stock filter ${filter}`);
          }
          const changes=await text('ai-radar-trend-changes');
          expect(['新进多头：AAPL','新进空头：NVDA','退出多头：TSLA'].every(x=>changes.includes(x)),'trend-change strip');
          const tile=button('ai-radar-stock-grid','查看股票详情：AAPL'), modal=page.getByRole('dialog',{name:/AAPL/});
          const tileText=await tile.textContent();
          expect(['$254.18','+1.42%','4H','数据新鲜','AAPU（仅供参考）','苹果更新'].every(x=>tileText.includes(x)),'stock tile pricing and catalyst');
          await tile.focus(); await tile.press('Enter');
          expect(await modal.isVisible(),'native dialog opens with keyboard');
          const detail=await modal.textContent();
          expect(['EMA 快线','ATR(14)','RSI(14)','Alpaca SIP','宏观核查','个股核查','影响分析','请核对原文','不构成投资建议'].every(s=>detail.includes(s)),
            'stock dialog indicators, timestamps and disclaimer');
          expect(await page.evaluate(()=>document.activeElement.id==='ai-stock-modal-close'),'focus inside dialog');
          await page.keyboard.press('Tab');
          expect(await page.evaluate(()=>!document.activeElement.closest('#ai-radar-stock-grid')),'dialog keeps tab focus away from background');
          await page.keyboard.press('Escape');
          expect(!await modal.isVisible()&&await tile.evaluate(el=>document.activeElement===el),'Escape closes and restores focus');
          await tile.click();
          await page.mouse.click(1,1);
          expect(!await modal.isVisible()&&await tile.evaluate(el=>document.activeElement===el),'backdrop closes and restores focus');
          await tile.click();
          await modal.getByRole('button',{name:'关闭'}).click();
          expect(!await modal.isVisible(),'explicit close');
          const calendar=page.locator('#ai-radar-calendar article');
          await button('ai-radar-calendar-filters',/^即将公布/).click();
          expect(await calendar.count()===1&&(await calendar.textContent()).includes('18 万')&&!(await calendar.textContent()).includes('UNVERIFIED_VALUE'),
            'upcoming result suppressed');
          await button('ai-radar-calendar-filters',/^有关联研判/).click();
          expect(await calendar.count()===2,'linked calendar filter');
          await button('ai-radar-calendar','见分析：美国 CPI 通胀数据高于预期').click();
          expect(await page.evaluate(()=>document.activeElement.matches('#ai-radar-macro-events article.is-highlight')&&
            document.activeElement.textContent.includes('CPI')&&document.activeElement.getBoundingClientRect().top>=document.querySelector('header').offsetHeight),
            'calendar jump highlights and focuses linked macro card');
          await button('ai-radar-macro-events','查看关联股票：AAPL').click();
          expect(await modal.isVisible(),'macro linked stock opens dialog');
          await modal.getByRole('button',{name:'关闭'}).click();
          await button('ai-radar-calendar-filters',/^全部/).click();
          const settings=page.locator('#ai-radar-settings-drawer');
          await settings.locator('summary').click();
          const watch=settings.locator('[name=watchlist_symbols]');
          expect((await watch.inputValue())==='AAPL, NVDA, TSLA, MSFT','settings populated');
          if (theme==='light') {
            permitPosts=true;
            const scan=async (id,receipt)=>{
              await page.locator(`#${id}`).click();
              await page.waitForFunction(t=>document.getElementById('ai-radar-action-status').textContent.includes(t),receipt);
            };
            await scan('ai-radar-scan','AI 扫描请求已处理');
            await scan('ai-tech-scan','技术面扫描请求已处理');
            await watch.fill('aapl, nvda TSLA aapl');
            await settings.locator('[name=intraday_interval_minutes]').fill('25');
            await settings.locator('[name=notify_trend_changes]').check();
            await page.locator('#ai-radar-save-settings').click();
            await page.waitForFunction(()=>document.getElementById('ai-radar-settings-result').textContent.includes('已保存雷达设置'));
            page.once('dialog',dialog=>dialog.accept());
            await page.locator('#ai-radar-reset-settings').click();
            await page.waitForFunction(()=>document.getElementById('ai-radar-settings-result').textContent.includes('已恢复默认设置'));
            permitPosts=false;
            expect(posts.map(p=>p.endpoint).join(',')===allowedPosts.join(',')&&posts.every(p=>p.csrf),'only allowed same-origin CSRF POSTs');
            const body=posts.find(p=>p.endpoint==='radar-settings')?.body;
            expect(body&&Object.keys(body).length===9&&body.watchlist_symbols.join('/')==='AAPL/NVDA/TSLA'&&
              body.intraday_interval_minutes===25&&body.notify_major_risk===true&&body.notify_trend_changes===true,'settings body normalized');
          }
          await settings.locator('summary').click();
          expect((await text('ai-radar-runs')).includes('配额受限'),'recent runs');
        }
        if (radar) {
          const last=page.locator('#ai-radar-last-success time');
          const expectedAt={rich:'2026-12-31T14:35:00.000Z',broken:'2026-12-31T13:50:00.000Z',stress:'2026-12-30T20:00:00.000Z'}[key];
          expect(await last.isVisible()&&await last.getAttribute('datetime')===expectedAt&&
            /ET .*北京/.test(await last.textContent()),'last success retained as separate dual time');
          const scanCell=page.locator('#ai-radar-ai-freshness').locator('..').locator('..');
          expect((await scanCell.textContent()).includes(key==='broken'?'失败':'完成'),'attempt status remains separate from result freshness');
          expect(await page.locator('#ai-radar-alert').isVisible(),'active risk remains visible even when stale');
        }
        if (key==='broken') {
          expect(d.baseline===0&&d.profiles===0&&(await text('ai-radar-alert')).includes('<img'),'malformed data rendered as text');
          await button('ai-radar-stock-grid','查看股票详情：AAPL').click();
          expect(!await page.locator('#ai-stock-modal img,#ai-stock-modal a[href^="javascript"]').count()&&!await page.evaluate(()=>window.radarXSS),
            'dialog XSS content handled inertly');
          await page.keyboard.press('Escape');
          expect(await page.locator('#ai-radar-save-settings').isDisabled(),'unavailable settings cannot be saved');
        }
        if (key==='legacy') expect(d.baseline===7&&d.profiles===0,'legacy report present');
        if (key==='empty') expect(!d.baseline&&!d.profiles&&!d.rr,'empty report fallback');
        if (key==='stress') expect(await page.locator('#ai-radar-stock-grid > button').count()===40,'large watchlist rendered');
        await page.evaluate(()=>{
          for(const el of document.querySelectorAll('#view-ai-event details')) el.open=true;
        });
        for (const [width,height] of sizes) {
          await page.setViewportSize({width,height});
          const layout=await page.evaluate(async()=>{
            await new Promise(done=>requestAnimationFrame(()=>requestAnimationFrame(done)));
            const doc=document.documentElement, area=document.getElementById('view-ai-event');
            const selector='section,article,.ai-asset-tile,.ai-calendar-event,.ai-obs-grid,.ai-desk-grid,.ai-exp-bar,'+
              'details,summary,.statline,.stats,.ai-radar-tile,.ai-radar-card,.ai-radar-facts,.ai-radar-metrics,.ai-radar-layout';
            const over=[...area.querySelectorAll(selector)].filter(el=>el.clientWidth&&el.scrollWidth>el.clientWidth+2&&
              !el.closest('.scroll')).map(el=>el.id||el.className||el.tagName);
            const cal=document.querySelector('#ai-catalysts .scroll');
            return {page:doc.scrollWidth-doc.clientWidth,over,calendar:cal?cal.scrollWidth-cal.clientWidth:0};
          });
          checks++;
          if (layout.page>1||layout.over.length||layout.calendar>2) issues.push({theme,key,width,layout});
          if (radar) {
            const freshness={rich:'当前周期结果',broken:'沿用上次结果',stress:'结果已过时'}[key];
            const observed=await page.locator('#ai-radar-ai-freshness').evaluate(el=>({text:el.textContent,visible:!!el.getClientRects().length}));
            const review=await page.locator('#ai-radar-alert-freshness').isVisible();
            if (!observed.visible||observed.text!==freshness||review!==(key!=='rich')) issues.push({theme,key,width,what:'visible AI and alert freshness'});
          }
          if (key!=='rich'||![390,1440].includes(width)) continue;
          await page.evaluate(()=>{document.querySelector('#ai-legacy-drawer').open=false;window.scrollTo(0,0);});
          await screenshot(`${theme}-${width}`);
          if (theme==='dark'&&width===1440) {
            await page.locator('#ai-radar-macro-heading').evaluate(el=>el.scrollIntoView({block:'center'}));
            await screenshot('dark-1440-macro');
          }
          if (theme==='light'&&width===390) {
            await page.locator('#ai-radar-stocks-section').evaluate(el=>el.scrollIntoView({block:'start'}));
            await screenshot('light-390-stocks');
            await button('ai-radar-stock-grid','查看股票详情：AAPL').click();
            await screenshot('light-390-modal');
            await page.keyboard.press('Escape');
          }
          await page.evaluate(()=>{document.querySelector('#ai-legacy-drawer').open=true;});
        }
      }
      await page.goto(`${origin}?case=unknown#ai-event`,{waitUntil:'networkidle'});
      if ((await text('ai-radar-ai-freshness'))!=='新鲜度未知'||(await text('ai-radar-last-success'))!=='上次成功：时间待定')
        issues.push({theme,key:'unknown',what:'unknown freshness and absent success time'});
    }
  } finally {
    await page.unroute('**/*',restrict);
    page.off('pageerror',onError);
    page.off('console',onConsole);
  }
  const result={checks,issues,errors,blocked,posts:posts.map(p=>p.endpoint),screenshots};
  if(checks!==100||issues.length||errors.length||blocked.length||posts.length!==4) throw Error(JSON.stringify(result));
  return result;
};
