import fs from 'node:fs/promises';
import path from 'node:path';
import http from 'node:http';
import crypto from 'node:crypto';
import assert from 'node:assert/strict';
import { pathToFileURL } from 'node:url';
const cfg=JSON.parse(await fs.readFile(process.argv[2],'utf8'));
const {chromium}=await import(pathToFileURL(process.env.DTW_PLAYWRIGHT_MODULE));
await fs.mkdir(cfg.shots,{recursive:true});
const mime={'.html':'text/html','.js':'application/javascript','.css':'text/css','.woff2':'font/woff2','.png':'image/png'};
const server=http.createServer(async(req,res)=>{
  const pathname=new URL(req.url,'http://localhost').pathname;
  const target=path.join(cfg.static,pathname==='/'?'index.html':pathname.replace(/^\/static\//,''));
  try{res.writeHead(200,{'Content-Type':mime[path.extname(target)]||'application/octet-stream','Content-Security-Policy':cfg.csp});res.end(await fs.readFile(target));}
  catch{res.writeHead(404);res.end();}
});
await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
const origin=`http://127.0.0.1:${server.address().port}`;
const browser=await chromium.launch({headless:true});
const context=await browser.newContext({viewport:{width:1280,height:720},permissions:['clipboard-read','clipboard-write']});
const page=await context.newPage(), errors=[], sessions=new Map(), messages=[], requests=[];
page.on('pageerror',error=>errors.push(error.message));
const topic={tid:'123.7',chat_id:123,topic_id:7,name:'Attachment checks',preview:'',group:'telegram',count:0,unread:0,imported_count:0,read_only:false,renamable:true,deletable:true,busy:false,seen:0};
let settings={max_file_bytes:2*1024**3,max_files_per_message:10,chunk_bytes:1024**2,server_max_file_bytes:2*1024**3,server_max_files_per_message:10}, failPut=false;
const draftTopic={...topic,tid:'123.8',topic_id:8,name:'Other draft'};
const composerDraft='Send this\nmultiline draft\nnow';
let composerCheck=false;
let queuedTurns=[];
let emptyHistoryEnabled=false,historyEnabled=false,dropAfterAck=false,holdPut=false,releasePut=null,settingsPuts=0;
let chunkError=null, completeError=null;
const putOffsets=[];
let wsPeer=null,backgroundReady=false,expiredPhoto=false;
const incoming='[INCOMING FILE]\nThe user sent you a file via Telegram.\nPath: telegram_files/2026-11-18/photo.png\nType: image/png\nOriginal filename: photo.png\n\nCheck tools/media_tools/CLAUDE.md for file handling instructions.\n\nUser message: Please check the photo.';
const longName='project-'+ 'f'.repeat(220)+'report.pdf';
const entries=[{id:'aaaaaaaaaaaa',seq:1,role:'user',source:'telegram',text:incoming,ts:'2026-11-18T10:00:00Z'}, {id:'bbbbbbbbbbbb',seq:2,role:'bot',source:'web',text:`Project specification. <file:/safe/${longName}>`,ts:'2026-11-18T10:01:00Z'}, {id:'cccccccccccc',seq:3,role:'user',source:'web',text:'<file:/outside/'+ 'p'.repeat(320)+'/secret.txt>',ts:'2026-11-18T10:02:00Z'}, {id:'dddddddddddd',seq:4,role:'user',source:'web',text:'Web attachment caption',ts:'2026-11-18T10:03:00Z'}, {id:'eeeeeeeeeeee',seq:5,role:'user',source:'web',text:'',ts:'2026-11-18T10:04:00Z'}, {id:'ffffffffffff',seq:6,role:'event',source:'system',kind:'background',text:'Background <file:/safe/background.txt>',ts:'2026-11-18T10:05:00Z'}];
entries.find(entry=>entry.id==='eeeeeeeeeeee').text='[INCOMING FILE]\nThe user sent you a file via Web.\nPath: webchat_files/2026-11-19/attachment-only.txt\nType: text/plain\nOriginal filename: attachment-only.txt\n\nCheck tools/media_tools/CLAUDE.md for file handling instructions.\nWeb attachments are in a temporary folder (may be deleted after 30 days (cleanup.media_files_days)); if the user asks to keep them, copy them to a workspace location outside cleanup-managed directories.';
const cardMeta=(entry,id,name,mime,inline)=>{const base=`/api/topics/123.7/messages/${entry}/attachments/${id}`;return{id,name,mime,size:2048,path:name,inline_allowed:inline,download_url:base,original_url:inline?base+'?inline=1':null,preview_url:inline?base+'/preview':null};};
const response=(route,data,status=200)=>route.fulfill({status,contentType:'application/json',body:JSON.stringify(data)});
await page.routeWebSocket('**/api/ws',peer=>{wsPeer=peer;});
await page.route('**/api/**',async route=>{
  const request=route.request(),url=new URL(request.url()),p=url.pathname.slice(4),method=request.method();
  requests.push({p,method});
  if(p==='/i18n')return response(route,{lang:'ko',strings:cfg.strings});
  if(p==='/auth/state')return response(route,{authenticated:true,csrf:'fixture-csrf',bridge_up:true,password_configured:true,totp_configured:true});
  if(p==='/topics')return response(route,{topics:composerCheck?[topic,draftTopic]:[{...topic,turns:queuedTurns}]});
  if(p==='/state')return response(route,{telegram:{state:'up'},outbox:{pending:0},bot:{up:true},web_sessions:1});
  if(p==='/outbox')return response(route,{items:[]});
  if(p==='/commands')return response(route,{commands:[]});
  if(p==='/files')return response(route,{files:[]});
  if(p==='/cli-login/status')return response(route,{providers:{claude:'installed',codex:'installed'},claude_slots:[],running:false});
  if(p==='/masterkey/status')return response(route,{configured:true,state:'locked',remaining_seconds:null});
  if(p==='/attach-settings'){
    if(method==='PUT'){const value=request.postDataJSON();assert(value.max_file_bytes<=settings.server_max_file_bytes);assert(value.max_files_per_message<=settings.server_max_files_per_message);settingsPuts++;settings={...settings,...value};}
    return response(route,settings);
  }
  if(p.endsWith('/seen')&&method==='PUT')return response(route,{seen:request.postDataJSON().seq});
  const attachmentPath=p.match(/^\/topics\/123\.7\/messages\/([^/]+)\/attachments(?:\/([a-f0-9]{32})(?:\/preview)?)?$/);
  if(attachmentPath){
    if(attachmentPath[2]){
      const imageFile = url.searchParams.get('inline') === '1' ? 'scale-small.png' : 'sample.png';
      return route.fulfill({contentType:attachmentPath[1]==='bbbbbbbbbbbb'?'application/pdf':'image/png',body:await fs.readFile(path.join(cfg.directory,imageFile))});
    }
    return response(route,{attachments:attachmentPath[1]==='aaaaaaaaaaaa'?[{...cardMeta(attachmentPath[1],'a'.repeat(32),'photo.png','image/png',true),...(expiredPhoto?{status:'expired',inline_allowed:false,original_url:null,preview_url:null}:{})}]:attachmentPath[1]==='bbbbbbbbbbbb'?[cardMeta(attachmentPath[1],'b'.repeat(32),longName,'application/pdf',false)]:attachmentPath[1]==='dddddddddddd'?[cardMeta(attachmentPath[1],'d'.repeat(32),'web-notes.txt','text/plain',false)]:attachmentPath[1]==='eeeeeeeeeeee'?[cardMeta(attachmentPath[1],'e'.repeat(32),'attachment-only.txt','text/plain',false)]:attachmentPath[1]==='ffffffffffff'&&backgroundReady?[cardMeta(attachmentPath[1],'f'.repeat(32),'background.txt','text/plain',false)]:[]});
  }
  if(p.endsWith('/messages') && method==='GET')return response(route,{entries:emptyHistoryEnabled?Array.from({length:100},(_,i)=>({id:i.toString(16).padStart(12,'0'),seq:i+1,role:'bot',source:'web',text:'Plain message '+i,has_attachments:false,ts:'2026-11-18T10:00:00Z'})):historyEnabled?entries.map(entry=>({...entry,has_attachments:['aaaaaaaaaaaa','bbbbbbbbbbbb','dddddddddddd','eeeeeeeeeeee'].includes(entry.id)||(entry.id==='ffffffffffff'&&backgroundReady)})):[],has_more:false});
  if(p.includes('/uploads')){
    const suffix=p.split('/uploads')[1];
    if(method==='POST' && suffix===''){
      assert.equal(request.headers()['x-dtw-csrf'],'fixture-csrf');
      const metadata=request.postDataJSON(),id=crypto.randomBytes(16).toString('hex');
      const state={...metadata,id,offset:0,state:'uploading',parts:[],puts:0};sessions.set(id,state);
      return response(route,{id,offset:0,state:'uploading'});
    }
    const id=suffix.split('/')[1],state=sessions.get(id);assert(state);
    if(method==='GET')return response(route,{id,offset:state.offset,state:state.state});
    if(method==='DELETE'){sessions.delete(id);return response(route,{ok:true});}
    if(method==='PUT'){
      if(failPut){failPut=false;return response(route,{error:'upload_timeout'},408);}
      if(chunkError){
        const {status,code}=chunkError;chunkError=null;
        if(code)return response(route,{error:code},status);
        return route.fulfill({status,contentType:'text/html',body:'<p>Forbidden</p>'});
      }
      assert.equal(request.headers()['content-type'],'application/octet-stream');
      assert.equal(request.headers()['x-dtw-client'],'web');
      assert.equal(request.headers()['x-dtw-csrf'],'fixture-csrf');
      assert.equal(Number(request.headers()['upload-offset']),state.offset);
      const bytes=request.postDataBuffer();assert(bytes.length<=settings.chunk_bytes);putOffsets.push({id,offset:state.offset});
      if(holdPut){holdPut=false;await new Promise(resolve=>{releasePut=resolve;});releasePut=null;}
      state.parts.push(bytes);state.offset+=bytes.length;state.puts++;
      if(dropAfterAck&&state.offset>=2*settings.chunk_bytes){dropAfterAck=false;return route.abort('connectionreset');}
      return response(route,{id,offset:state.offset,state:'uploading'});
    }
    if(suffix.endsWith('/complete')){
      state.bytes=Buffer.concat(state.parts);assert.equal(state.bytes.length,state.size);
      assert.equal(request.postDataJSON().sha256,crypto.createHash('sha256').update(state.bytes).digest('hex'));
      if(completeError){
        const {status,code}=completeError;completeError=null;
        return response(route,{error:code},status);
      }
      state.state='complete';
      return response(route,{id,offset:state.offset,state:'complete',name:state.name,size:state.size,mime:state.mime||'text/plain'});
    }
  }
  if(p.endsWith('/messages') && method==='POST'){
    const data=request.postDataJSON();
    if(composerCheck){assert.equal(data.text,composerDraft);return response(route,{ok:true});}
    assert(data.attachment_ids.length);assert(data.attachment_ids.every(id=>sessions.get(id).state==='complete'));
    messages.push(data);return response(route,{turn_id:crypto.randomBytes(6).toString('hex')});
  }
  return response(route,{seen:0,keys:[]});
});
const results={screens:[],uploads:[],checks:[]};
async function reset(){await page.goto(origin);await page.waitForSelector('#app:not(.hidden)');await page.waitForFunction(()=>!document.querySelector('#attachBtn').disabled);assert.deepEqual(errors,[]);}
async function addFile(name='sample.png'){await page.locator('#filePick').setInputFiles(path.join(cfg.directory,name));await page.waitForFunction(()=>document.querySelectorAll('.attach-draft').length>0);}
async function popup(){await page.locator('[data-options]').first().click();await page.waitForSelector('#imageOptions:not([hidden])');}
async function selectMode(mode){await page.locator(`[data-mode="${mode}"]`).click();await page.waitForFunction(()=>!document.querySelector('[data-apply]').disabled);assert.equal(await page.evaluate(()=>document.activeElement.dataset.mode),mode);}
async function checkQueuedAttachments() {
  const report = {name:'report.md',size:12698,mime:'text/markdown'};
  const screenshot = {name:'screenshot-2026-12-12-very-long-file-name-for-wrapping-test.png',size:1258291,mime:'image/png'};
  const snapshotTurn = {turn_id:'queued-snapshot',phase:'queued',text:'',attachments:[report]};
  const eventTurn = {turn_id:'queued-event',phase:'queued',text:'Read this',attachments:[
    screenshot, {name:'data.csv',size:3072,mime:'text/csv'}, {name:'notes.pdf',size:225280,mime:'application/pdf'},
    {name:'negative.txt',size:-1,mime:'text/plain'}, {name:123,size:1,mime:'text/plain'},
  ]};
  const readBubble = async row => {
    await row.locator('.queue-status').waitFor();
    return row.locator('.bubble').evaluate(bubble => ({
      files: [...bubble.querySelectorAll('.message-attachment')].map(card => [
        card.querySelector('.attachment-filename').textContent,
        card.querySelector('.attachment-meta').textContent,
      ]),
      caption: bubble.querySelector('p')?.textContent || '',
      controls: bubble.querySelectorAll('a, button, img').length,
    }));
  };

  await page.setViewportSize({width:375,height:812});
  queuedTurns = [snapshotTurn];
  await reset();
  const snapshot = await readBubble(page.locator('[data-queue-turn="queued-snapshot"]'));
  queuedTurns = [snapshotTurn, eventTurn];
  await page.evaluate(async turnId => {
    const {handleEvent} = await import('/static/js/chat.js');
    await handleEvent({type:'turn',tid:document.querySelector('#tlist [data-tid]').dataset.tid,turn_id:turnId,phase:'queued'});
  }, eventTurn.turn_id);
  const fromEvent = await readBubble(page.locator('[data-queue-turn="queued-event"]'));
  const scrollWidth = await page.evaluate(() => document.documentElement.scrollWidth);

  queuedTurns = [];
  await reset();
  await addFile('notes.txt');
  await page.locator('#sendBtn').click();
  const sent = await readBubble(page.locator('[data-queue-turn]'));
  assert.equal(messages.at(-1).text,'');

  await reset();
  await page.evaluate(() => {
    const data = new DataTransfer();
    data.items.add(new File(['This is a plain file\n'], 'notes'));
    document.querySelector('#msgIn').dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true,cancelable:true}));
  });
  await page.locator('.attach-draft').waitFor();
  await page.locator('#sendBtn').click();
  const sentWithoutType = await readBubble(page.locator('[data-queue-turn]'));
  assert.equal(sessions.get(messages.at(-1).attachment_ids[0]).mime,'');
  assert.deepEqual(errors,[]);
  assert.deepEqual({snapshot,sent,sentWithoutType,fromEvent,scrollWidth}, {
    snapshot:{files:[['report.md','12.4 KiB · text/markdown']],caption:'',controls:0},
    sent:{files:[['notes.txt','15 B · text/plain']],caption:'',controls:0},
    sentWithoutType:{files:[['notes','21 B · text/plain']],caption:'',controls:0},
    fromEvent:{files:[
      [screenshot.name,'1.2 MiB · image/png'], ['data.csv','3.0 KiB · text/csv'],
      ['notes.pdf','220.0 KiB · application/pdf'],
    ],caption:'Read this',controls:0},
    scrollWidth:375,
  }, 'Queued attachments from the topics snapshot, local send, and queued event');

  queuedTurns = [snapshotTurn, eventTurn];
  await reset();
  for (const [width,height] of [[375,812],[768,960],[1280,900]]) {
    await page.setViewportSize({width,height});
    await page.locator('[data-queue-turn="queued-event"] .message-attachment').last().scrollIntoViewIfNeeded();
    await page.screenshot({path:path.join(cfg.shots,`queued-attachments-${width}.png`),animations:'disabled'});
  }
  queuedTurns = [];
  await page.setViewportSize({width:1280,height:720});
  results.checks.push('queued snapshots, queued events, and file-only local sends show metadata without controls or mobile overflow');
}

async function checkComposerResize() {
  composerCheck = true;
  await reset();
  const input = page.locator('#msgIn');
  const sample = async name => {
    const box = await input.evaluate(element => ({
      height: element.getBoundingClientRect().height,
      overflow: element.style.overflowY,
    }));
    results.composer[name] = box;
    return box.height;
  };
  results.composer = {};
  const empty = await sample('empty');
  await input.fill('First line');
  await input.press('End');
  await input.press('Shift+Enter');
  await page.keyboard.insertText('Second line');
  const twoLines = await sample('newline');
  assert(twoLines > empty);

  const pasted = 'First line\nSecond line\nPasted third\nPasted fourth';
  await page.evaluate(() => navigator.clipboard.writeText('\nPasted third\nPasted fourth'));
  await input.press('End');
  await input.press('Control+V');
  await page.waitForFunction(expected => document.querySelector('#msgIn').value === expected, pasted);
  const fourLines = await sample('paste');
  assert(fourLines > twoLines);

  await input.evaluate(element => element.setSelectionRange('First line'.length, element.value.length));
  await input.press('Backspace');
  assert.equal(await input.inputValue(), 'First line');
  assert.equal(await sample('delete'), empty);

  await input.fill(composerDraft);
  const draftHeight = await sample('draftBeforeSwitch');
  await page.locator(`#tlist [data-tid="${draftTopic.tid}"]`).click();
  assert.equal(await input.inputValue(), '');
  await page.locator(`#tlist [data-tid="${topic.tid}"]`).click();
  assert.equal(await input.inputValue(), composerDraft);
  assert.equal(await sample('draftRestored'), draftHeight);

  await addFile('notes.txt');
  assert.equal(await sample('trayAdded'), draftHeight);
  await page.locator('[data-remove]').click();
  await page.locator('#attachmentWrap').waitFor({ state: 'hidden' });
  assert.equal(await sample('trayRemoved'), draftHeight);
  await page.locator('#sendBtn').click();
  await page.waitForFunction(() => !document.querySelector('#msgIn').value);
  assert.equal(await sample('sent'), empty);

  const multiline = 'line\n'.repeat(5);
  await input.fill(multiline);
  assert(await sample('beforeReplacement') > empty);
  await input.fill('a'.repeat(multiline.length));
  assert.equal(await sample('sameLengthReplacement'), empty);

  const resize = async (width, height) => {
    await page.setViewportSize({ width, height });
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  };
  await input.fill('wrapped text '.repeat(28));
  const wide = await sample('wide');
  await resize(780, 720);
  assert(await sample('narrow') > wide);
  await resize(1280, 720);
  assert.equal(await sample('wideAgain'), wide);

  await input.fill('line\n'.repeat(19));
  assert.equal(await sample('capped'), 288);
  assert.equal(results.composer.capped.overflow, 'auto');
  results.composer.capped.scrollTop = await input.evaluate(element => {
    element.scrollTop = element.scrollHeight;
    return element.scrollTop;
  });
  assert(results.composer.capped.scrollTop > 0);
  await resize(1280, 540);
  assert.equal(await sample('shorterViewport'), 216);
  await resize(1280, 1200);
  const uncapped = await sample('tallerViewport');
  assert(uncapped > 288 && uncapped < 480);
  assert.equal(results.composer.tallerViewport.overflow, 'hidden');
  await resize(1280, 720);
  await input.fill('');
  assert.equal(await sample('emptyAgain'), empty);
  composerCheck = false;
}

async function checkImageScale() {
  const dimensions = page.locator('[data-dimensions]');
  const scale = page.locator('[data-scale]');
  const apply = page.locator('[data-apply]');
  const records = [];
  const displayed = async expected => {
    await page.waitForFunction(expected =>
      document.querySelector('[data-dimensions]').textContent === expected
        && !document.querySelector('[data-apply]').disabled, expected);
    return dimensions.textContent();
  };
  const output = async () => {
    await apply.click();
    await page.locator('#imageOptions').waitFor({ state: 'hidden' });
    const preview = page.locator('.attach-thumb');
    return preview.evaluate(async image => {
      await image.decode();
      return [image.naturalWidth, image.naturalHeight];
    });
  };

  await reset();
  await addFile('scale-large.png');
  await popup();
  assert.equal(await displayed('3840×2160'), '3840×2160');
  assert(await scale.isHidden());
  await selectMode('compress');
  assert.equal(await displayed('3840×2160'), '3840×2160');
  assert(await scale.isHidden());
  await selectMode('resize');
  assert.equal(await scale.getAttribute('aria-label'), cfg.strings['attach.scale']);
  assert.equal(await scale.inputValue(), '80');
  assert.deepEqual(await scale.locator('option').allTextContents(), ['80%', '50%', '25%']);
  await fs.mkdir(cfg.scaleShots, { recursive: true });
  for (const width of [1280, 375]) {
    await page.setViewportSize({ width, height: 812 });
    await displayed('3840×2160 → 3072×1728');
    const overflow = await page.locator('#imageOptions').evaluate(panel => {
      const { left, right } = panel.getBoundingClientRect();
      return Math.max(0, -left, right - innerWidth, panel.scrollWidth - panel.clientWidth,
        document.documentElement.scrollWidth - innerWidth);
    });
    assert.equal(overflow, 0, `Image options overflow at ${width}px`);
    await page.screenshot({ path: path.join(cfg.scaleShots, `scale-${width}.png`), animations: 'disabled' });
    records.push({ width, overflow });
  }
  await page.setViewportSize({ width: 1280, height: 720 });
  for (const [percent, width, height] of [[80, 3072, 1728], [50, 1920, 1080], [25, 960, 540]]) {
    await scale.selectOption(String(percent));
    const label = await displayed(`3840×2160 → ${width}×${height}`);
    const actual = await output();
    assert.deepEqual(actual, [width, height]);
    records.push({ percent, label, actual });
    await popup();
  }
  await selectMode('resize-compress');
  assert.equal(await displayed('3840×2160 → 960×540'), '3840×2160 → 960×540');
  assert.deepEqual(await output(), [960, 540]);

  await reset();
  await addFile('scale-small.png');
  await popup();
  await selectMode('resize');
  assert.equal(await scale.inputValue(), '80');
  const label = await displayed('500×200 → 400×160');
  const actual = await output();
  assert.deepEqual(actual, [400, 160]);
  records.push({ percent: 80, label, actual });

  await reset();
  await page.locator('#filePick').setInputFiles({
    name: 'unreadable.png', mimeType: 'image/png', buffer: Buffer.from('not an image'),
  });
  await popup();
  assert.equal(await displayed(''), '');
  results.scale = records;
}

async function checkOriginalDimensionsCache() {
  const bitmapCalls = () => page.evaluate(() => window.bitmapCalls);
  const expectDimensions = async expected => {
    await page.waitForFunction(expected =>
      document.querySelector('[data-dimensions]').textContent === expected
        && !document.querySelector('[data-apply]').disabled, expected);
  };

  for (const [valid, expected] of [[true, '200×400'], [false, '']]) {
    await reset();
    await page.evaluate(() => {
      const decode = window.createImageBitmap.bind(window);
      const encode = HTMLCanvasElement.prototype.toBlob;
      window.encodedTypes = [];
      HTMLCanvasElement.prototype.toBlob = function (callback, type, quality) {
        window.encodedTypes.push(type);
        return encode.call(this, callback, type, quality);
      };
      window.bitmapCalls = 0;
      window.createImageBitmap = (...args) => {
        window.bitmapCalls++;
        return decode(...args);
      };
    });
    if (valid) {
      await addFile('rotated.jpg');
    } else {
      await page.locator('#filePick').setInputFiles({
        name: 'unreadable.png', mimeType: 'image/png', buffer: Buffer.from('not an image'),
      });
    }

    for (let open = 0; open < 3; open++) {
      await popup();
      await expectDimensions(expected);
      await page.locator('[data-cancel]').click();
    }
    assert.equal(await bitmapCalls(), 1, 'Three original previews must share one decode');
    if (!valid) continue;

    await popup();
    await selectMode('resize');
    await expectDimensions('200×400 → 160×320');
    await selectMode('original');
    await expectDimensions('200×400');
    assert.equal(await bitmapCalls(), 2, 'Returning to original must reuse its dimensions');
    await selectMode('resize');
    await expectDimensions('200×400 → 160×320');
    assert.equal(await bitmapCalls(), 3, 'Resize must still run again');
    await page.locator('[data-apply]').click();
    await page.locator('#imageOptions').waitFor({ state: 'hidden' });
    const size = await page.locator('.attach-thumb').evaluate(async image => {
      await image.decode();
      return [image.naturalWidth, image.naturalHeight];
    });
    assert.deepEqual(size, [160, 320]);
    assert((await page.locator('.attach-sub').textContent()).endsWith(' · image/jpeg'));
    assert.deepEqual(await page.evaluate(() => window.encodedTypes), ['image/jpeg', 'image/jpeg']);
  }
}

async function checkImageSizeFallback() {
  const dimensions = page.locator('[data-dimensions]');
  const estimate = page.locator('[data-estimate-text]');
  const notice = page.locator('[data-kept-original]');
  const records = [];
  for (const [name, mode, originalSize, kept] of [
    ['capture.png', 'resize', '1600×900', true],
    ['low-quality.jpg', 'resize', '1600×1200', true],
    ['low-quality.jpg', 'compress', '1600×1200', true],
    ['low-quality.jpg', 'resize-compress', '1600×1200', true],
    ['scale-small.png', 'resize', '500×200', false],
  ]) {
    await reset();
    const source = await fs.readFile(path.join(cfg.directory, name));
    await addFile(name);
    const originalTrayEstimate = await page.locator('.attach-estimate').textContent();
    const originalTrayDetails = await page.locator('.attach-sub').textContent();
    await popup();
    await selectMode('original');
    const originalEstimate = await estimate.textContent();
    assert.equal(await notice.isHidden(), true);
    await selectMode(mode);
    const selectedEstimate = await estimate.textContent();
    const selectedDimensions = await dimensions.textContent();
    if (kept) {
      assert.equal(await notice.isVisible(), true);
      assert.equal(await notice.textContent(), cfg.strings['attach.kept_original']);
      assert.equal(selectedDimensions, originalSize);
      assert.equal(selectedEstimate, originalEstimate);
    } else {
      assert.equal(await notice.isHidden(), true);
      assert.equal(selectedDimensions, '500×200 → 400×160');
    }

    const pngSize = kept ? null : await page.locator('.attach-thumb').evaluate(async image => {
      await image.decode();
      const canvas = document.createElement('canvas');
      canvas.width = 400;
      canvas.height = 160;
      canvas.getContext('2d').drawImage(image, 0, 0, 400, 160);
      const blob = await new Promise(resolve => canvas.toBlob(resolve, 'image/png', 0.92));
      return blob.size;
    });
    await page.locator('[data-apply]').click();
    await page.locator('#imageOptions').waitFor({ state: 'hidden' });
    assert.equal((await page.locator('.attach-chip').textContent()).trim(), cfg.strings['attach.' + mode]);
    if (kept) {
      assert.equal(await page.locator('.attach-estimate').textContent(), originalTrayEstimate);
      assert.equal(await page.locator('.attach-sub').textContent(), originalTrayDetails);
    }
    const before = messages.length;
    await page.locator('#sendBtn').click();
    await page.waitForFunction(() => document.querySelectorAll('.attach-draft').length === 0);
    assert.equal(messages.length, before + 1);
    const uploaded = sessions.get(messages.at(-1).attachment_ids[0]);
    if (kept) {
      assert.equal(uploaded.name, name);
      assert.equal(uploaded.size, source.length);
      assert.equal(uploaded.mime, name.endsWith('.png') ? 'image/png' : 'image/jpeg');
      assert.deepEqual(uploaded.bytes, source);
    } else {
      assert.equal(uploaded.name, 'scale-small.webp');
      assert.equal(uploaded.mime, 'image/webp');
      assert(uploaded.size < Math.min(source.length, pngSize));
      const chunks = [];
      for (let offset = 12; offset + 8 <= uploaded.size;) {
        chunks.push(uploaded.bytes.toString('ascii', offset, offset + 4));
        const length = uploaded.bytes.readUInt32LE(offset + 4);
        offset += 8 + length + length % 2;
      }
      assert(chunks.includes('VP8L'), 'The browser must produce lossless WebP');
    }
    records.push({ name, mode, source: source.length, output: uploaded.size, mime: uploaded.mime, pngSize });
  }
  results.imageSize = records;
}

try{
  await checkQueuedAttachments();
  emptyHistoryEnabled=true;
  await page.goto(origin+'/?empty-page=1');
  await page.waitForSelector('#app:not(.hidden)');
  await page.waitForFunction(()=>document.querySelectorAll('[data-entry-seq]').length===100);
  await page.waitForTimeout(100);
  results.emptyPage={entries:100,attachmentRequests:requests.filter(item=>/\/messages\/[^/]+\/attachments$/.test(item.p)).length};
  assert.equal(results.emptyPage.attachmentRequests,0);
  results.checks.push('100 attachment-free messages issue zero attachment requests');
  await page.screenshot({path:path.join(cfg.shots,'attachment-free-100.png')});
  const event = detail => wsPeer.send(JSON.stringify(detail));
  const queueItem = {id:'queue-part',tid:topic.tid,state:'sent'};
  const historyRequests = () => requests.filter(item=>item.method==='GET'&&item.p.endsWith('/messages')).length;
  const readCount = historyRequests();
  await page.evaluate(()=>{
    const thread=document.querySelector('#thread');
    thread.scrollTop=120;
    window.initialEntry=thread.querySelector('[data-entry-seq="1"]');
  });
  event({type:'busy',tid:'123.8',busy:true});
  event({type:'outbox',pending:1,item:queueItem,history_id:'000000000000',mirror:'pending'});
  await page.locator('[data-entry-seq="1"] .dirty').waitFor({state:'attached'});
  event({type:'outbox',pending:0,item:queueItem,history_id:'000000000000',mirror:'sent'});
  await page.locator('[data-entry-seq="1"] .deliv').waitFor({state:'attached'});
  assert.equal(historyRequests(),readCount);
  await page.evaluate(()=>{window.initialTop=document.querySelector('#thread').scrollTop;});
  const newEntry = seq => ({type:'entry',tid:topic.tid,entry:{
    id:`live-${seq}`,seq,role:'bot',source:'web',text:`Live message ${seq}`,ts:'2026-11-18T10:00:00Z',
  }});
  await page.evaluate(async entry=>{
    const {handleEvent}=await import('/static/js/chat.js');
    await handleEvent(entry);
  },newEntry(101));
  assert.equal(await page.locator('[data-entry-seq="101"]').count(),0);
  assert(await page.evaluate(()=>{
    const thread=document.querySelector('#thread');
    return window.initialEntry.isConnected&&Math.abs(thread.scrollTop-window.initialTop)<1;
  }));
  await page.locator('#threadBottom').click();
  await page.locator('[data-entry-seq="101"]').waitFor({state:'attached'});
  event(newEntry(102));
  await page.locator('[data-entry-seq="102"]').waitFor({state:'attached'});
  assert(await page.evaluate(()=>{
    const thread=document.querySelector('#thread');
    return thread.scrollHeight-thread.clientHeight-thread.scrollTop<2;
  }));
  await page.evaluate(async item=>{
    const entry=document.querySelector('[data-entry-seq="102"]');
    const text=entry.querySelector('.md p').firstChild;
    window.getSelection().setBaseAndExtent(text,0,text,4);
    const {handleEvent}=await import('/static/js/chat.js');
    await handleEvent({type:'outbox',pending:0,item});
    if (!entry.isConnected || window.getSelection().toString()!=='Live') {
      throw new Error('Legacy receipt reload replaced the unchanged message or cleared its selection');
    }
    window.getSelection().removeAllRanges();
  },queueItem);
  assert.equal(historyRequests(),readCount+1);
  results.checks.push('mirror, entry and legacy receipt events preserve unchanged message nodes');
  emptyHistoryEnabled=false;
  await checkComposerResize();
  await checkImageScale();
  await checkOriginalDimensionsCache();
  await checkImageSizeFallback();
  await reset();
  const other={};for(const extension of ['gif','bmp'])other[extension]=(await fs.readFile(path.join(cfg.directory,'sample.'+extension))).toString('base64');
  results.formatMatrix=await page.evaluate(async other=>{
    const {processImage}=await import('/static/js/attachments.js'),output=[];
    const canvas=document.createElement('canvas');canvas.width=48;canvas.height=36;canvas.getContext('2d').fillRect(0,0,48,36);
    const files=[];
    for(const type of ['image/jpeg','image/png','image/webp']){const blob=await new Promise(resolve=>canvas.toBlob(resolve,type));files.push(new File([blob],'image.bin',{type}));}
    for(const extension of ['gif','bmp'])files.push(new File([Uint8Array.from(atob(other[extension]),c=>c.charCodeAt(0))],'image.'+extension,{type:'image/'+extension}));
    for(const file of files){
      const original=await processImage(file,{mode:'original'});
      const converted=await processImage(file,{mode:'resize',scale:50,quality:80});
      const bitmap=await createImageBitmap(converted);
      output.push({source:file.type,inputSize:file.size,size:converted.size,type:converted.type,
        width:bitmap.width,height:bitmap.height,originalSame:original===file,kept:converted===file});
      bitmap.close();
    }
    const big=new File([new Uint8Array(32*1024*1024+1)],'big.png',{type:'image/png'});
    let code=null;try{await processImage(big,{mode:'resize',scale:80,quality:80});}catch(error){code=error.attachmentKey;}
    if(code!=='attach.processing_limit'||await processImage(big,{mode:'original'})!==big)throw Error('processing cap');
    return output;
  },other);
  for(const item of results.formatMatrix){
    assert(item.originalSame);
    if(item.source==='image/jpeg') assert.equal(item.type,'image/jpeg');
    if(item.kept){
      assert.deepEqual([item.width,item.height,item.type,item.size],[48,36,item.source,item.inputSize]);
    } else {
      const base=['image/jpeg','image/png','image/webp'].includes(item.source)?item.source:'image/png';
      assert.deepEqual([item.width,item.height],[24,18]);
      assert([base,'image/webp'].includes(item.type));
      assert(item.size<item.inputSize);
    }
  }
  // Clipboard image and ordinary file, plus a real DataTransfer drop.
  await page.evaluate(async png=>{
    const blob=new Blob([Uint8Array.from(atob(png),c=>c.charCodeAt(0))],{type:'image/png'});
    await navigator.clipboard.write([new ClipboardItem({'image/png':blob})]);
  },(await fs.readFile(path.join(cfg.directory,'sample.png'))).toString('base64'));
  await page.evaluate(()=>{window.pasted=[];document.addEventListener('paste',event=>{for(const file of event.clipboardData.files){window.pasted.push((async()=>({name:file.name,hash:[...new Uint8Array(await crypto.subtle.digest('SHA-256',await file.arrayBuffer()))].map(byte=>byte.toString(16).padStart(2,'0')).join('')}))());}},true);});
  await page.locator('#msgIn').focus();await page.keyboard.press('Control+V');
  await page.waitForFunction(()=>document.querySelectorAll('.attach-draft').length===1);
  await page.evaluate(()=>{const data=new DataTransfer();data.items.add(new File(['clipboard file\n'],'notes.txt',{type:'text/plain'}));document.querySelector('#msgIn').dispatchEvent(new ClipboardEvent('paste',{clipboardData:data,bubbles:true,cancelable:true}));});
  await page.waitForFunction(()=>document.querySelectorAll('.attach-draft').length===2);
  await page.evaluate(()=>{const data=new DataTransfer();data.items.add(new File(['dropped file'],'dropped.txt',{type:'text/plain'}));const pane=document.querySelector('[data-view="chat"]');pane.dispatchEvent(new DragEvent('dragenter',{dataTransfer:data,bubbles:true,cancelable:true}));pane.dispatchEvent(new DragEvent('drop',{dataTransfer:data,bubbles:true,cancelable:true}));});
  await page.waitForFunction(()=>document.querySelectorAll('.attach-draft').length===3);
  assert(await page.locator('#attachmentDrop').isHidden());results.checks.push('native PNG clipboard','file ClipboardEvent','DataTransfer drop');
  const draft=Array(24).fill('Please review the attached screenshot and notes.').join('\n');
  await page.locator('#msgIn').fill(draft);
  for(const [width,height] of [[375,667],[768,960],[1280,720]]){
    await page.setViewportSize({width,height});
    for(const theme of ['light','dark']){
      await page.evaluate(theme=>{document.documentElement.dataset.theme=theme;},theme);
      await page.waitForTimeout(150);
      const geometry=await page.evaluate(()=>{const b=document.querySelector('#sendBtn').getBoundingClientRect(),i=document.querySelector('#msgIn').getBoundingClientRect();return{overflow:Math.max(document.documentElement.scrollWidth,document.body.scrollWidth)-innerWidth,bottom:b.bottom,input:i.height,height:innerHeight,tray:document.querySelector('#attachmentWrap').clientHeight};});
      assert(geometry.overflow<=0,JSON.stringify(geometry));assert(geometry.bottom<=height,JSON.stringify(geometry));assert(geometry.input<=height*.4+1,JSON.stringify(geometry));
      const name=`4a-${width}-${theme}.png`;await page.screenshot({path:path.join(cfg.shots,name)});results.screens.push({name,width,height,theme,...geometry});
    }
  }
  await page.setViewportSize({width:390,height:844});
  results.extraViewport=await page.evaluate(()=>({width:innerWidth,height:innerHeight,overflow:Math.max(document.documentElement.scrollWidth,document.body.scrollWidth)-innerWidth,bottom:document.querySelector('#sendBtn').getBoundingClientRect().bottom}));
  assert.equal(results.extraViewport.overflow,0);assert(results.extraViewport.bottom<=844);
  await page.locator('[data-remove]').last().click();assert.equal(await page.locator('#msgIn').inputValue(),draft);results.checks.push('remove preserves draft');
  await popup();await selectMode('compress');await page.locator('[data-cancel]').click();assert((await page.locator('.attach-chip').first().innerText()).includes(cfg.strings['attach.original']));results.checks.push('cancel preserves mode');
  await page.evaluate(()=>{const data=new DataTransfer();data.items.add(new File(['dropped file'],'dropped-again.txt',{type:'text/plain'}));document.querySelector('[data-view="chat"]').dispatchEvent(new DragEvent('drop',{dataTransfer:data,bubbles:true,cancelable:true}));});
  await page.waitForFunction(()=>document.querySelectorAll('.attach-draft').length===3);
  const pasted=await page.evaluate(()=>Promise.all(window.pasted));
  await page.locator('#sendBtn').click();await page.waitForFunction(()=>document.querySelectorAll('.attach-draft').length===0);
  const first=messages.at(-1);assert.equal(first.text,draft);assert.equal(first.attachment_ids.length,3);
  const firstFiles=first.attachment_ids.map(id=>sessions.get(id));
  for(const file of pasted){const stored=firstFiles.find(value=>value.name===file.name);assert(stored);assert.equal(crypto.createHash('sha256').update(stored.bytes).digest('hex'),file.hash);}
  assert.equal(firstFiles.find(file=>file.name==='dropped-again.txt').bytes.toString(),'dropped file');
  results.checks.push('clipboard and dropped bytes preserved through upload');
  // Every selected representation goes through binary PUT and verified SHA completion.
  for(const mode of ['original','resize','compress','resize-compress']){
    await reset();await addFile(mode==='resize'?'sample.jpg':'sample.png');
    if(mode!=='original'){
      await popup();await selectMode(mode);
      if(['resize','resize-compress'].includes(mode))await page.locator('[data-scale]').selectOption('50');
      if(['compress','resize-compress'].includes(mode)){
        await page.locator('[data-quality]').focus();
        await page.locator('[data-quality]').evaluate(node=>{node.value='55';node.dispatchEvent(new Event('input',{bubbles:true}));});
      }
      await page.waitForFunction(()=>!document.querySelector('[data-apply]').disabled);
      await page.locator('[data-apply]').click();await page.waitForSelector('#imageOptions[hidden]',{state:'attached'});
    }
    const before=messages.length;
    await page.locator('#sendBtn').click();await page.waitForFunction(()=>document.querySelectorAll('.attach-draft').length===0);
    assert.equal(messages.length,before+1);assert.equal(messages.at(-1).text,'');
    const state=sessions.get(messages.at(-1).attachment_ids[0]);
    const filename=`uploaded-${mode}.${state.mime.split('/')[1]}`;await fs.writeFile(path.join(cfg.directory,filename),state.bytes);
    if(mode==='original')assert.deepEqual(state.bytes,await fs.readFile(path.join(cfg.directory,'sample.png')));
    if(mode==='resize')assert.equal(state.mime,'image/jpeg');
    if(mode.includes('compress'))assert.equal(state.mime,'image/webp');
    results.uploads.push({mode,name:state.name,size:state.size,mime:state.mime,puts:state.puts,filename});
  }
  // Caps come from the API and prevent selecting files or starting uploads.
  settings={...settings,max_files_per_message:1};await reset();
  await page.locator('#filePick').setInputFiles([path.join(cfg.directory,'notes.txt'),path.join(cfg.directory,'sample.png')]);
  await page.waitForSelector('#toasts [role="alert"]');assert.equal(await page.locator('.attach-draft').count(),0);
  settings={...settings,max_file_bytes:5};await reset();await page.locator('#filePick').setInputFiles(path.join(cfg.directory,'notes.txt'));await page.waitForSelector('#toasts [role="alert"]');assert.equal(await page.locator('.attach-draft').count(),0);results.checks.push('count cap','size cap');
  settings={...settings,max_file_bytes:2*1024**3,max_files_per_message:10};await reset();await addFile();
  await page.locator('#msgIn').fill('Draft after transfer failure');failPut=true;await page.locator('#sendBtn').click();await page.waitForSelector('#toasts [role="alert"]');assert.equal(await page.locator('.attach-draft').count(),1);assert.equal(await page.locator('#msgIn').inputValue(),'Draft after transfer failure');results.checks.push('transfer failure preserves draft');
  const failureCases=[
    {phase:'complete',status:415,code:'mime_mismatch',key:'attach.type_rejected',resume:false},
    {phase:'complete',status:415,code:'invalid_type',key:'attach.type_rejected',resume:false},
    {phase:'complete',status:415,code:'invalid_image',key:'attach.type_rejected',resume:false},
    {phase:'complete',status:413,code:'image_too_large',key:'attach.image_too_large',resume:false},
    {phase:'chunk',status:403,code:null,key:'attach.failed',resume:true},
    {phase:'chunk',status:413,code:'too_large',key:'attach.failed',resume:true},
    {phase:'complete',status:500,code:'internal_error',key:'attach.failed',resume:true},
  ];
  results.failures=[];
  for(const [width,height] of [[1280,720],[375,667]]){
    await page.setViewportSize({width,height});
    for(const {phase,status,code,key,resume} of failureCases){
      await reset();
      const queued=code==='invalid_type';
      const files=queued?['sample.gif','notes.txt']:['sample.gif'];
      await page.locator('#filePick').setInputFiles(files.map(name=>path.join(cfg.directory,name)));
      await page.waitForFunction(count=>document.querySelectorAll('.attach-draft').length===count,files.length);
      await page.locator('#msgIn').fill('Draft after upload failure');
      const before=messages.length;
      if(phase==='chunk')chunkError={status,code};
      else completeError={status,code};
      const failure=page.waitForResponse(reply=>reply.status()===status&&(
        phase==='chunk'?reply.request().method()==='PUT'&&reply.url().includes('/uploads/'):
          reply.request().method()==='POST'&&reply.url().endsWith('/complete')
      ));
      await page.locator('#sendBtn').click();
      await failure;
      const rejected=page.locator('.attach-draft').first();
      await rejected.locator('[data-upload-state="failed"]').waitFor();
      await page.locator('#attachBtn:not(:disabled)').waitFor();
      const error=await rejected.locator('[data-transfer-error]').textContent();
      assert.equal(error,cfg.strings[key],JSON.stringify({width,phase,status,code}));
      const toast=page.locator('#toasts [role="alert"] span');
      await toast.waitFor();
      assert.equal(await toast.textContent(),cfg.strings[key],JSON.stringify({width,phase,status,code}));
      assert.equal(await rejected.locator('[data-resume]').isVisible(),resume);
      assert(await rejected.locator('[data-remove]').isEnabled());
      assert(await rejected.locator('[data-cancel-upload]').isHidden());
      assert.equal(await page.locator('#msgIn').inputValue(),'Draft after upload failure');
      assert.equal(messages.length,before);
      if(queued){
        const waiting=page.locator('.attach-draft').last();
        assert.equal(await waiting.locator('[data-transfer]').getAttribute('data-upload-state'),'paused');
        assert(await waiting.locator('[data-resume]').isVisible());
      }
      if(code==='mime_mismatch'){
        await page.evaluate(()=>document.documentElement.dataset.theme='light');
        await page.screenshot({path:path.join(cfg.shots,`upload-type-rejected-${width}.png`)});
      }
      const state=[...sessions.values()].at(-1);
      const deleted=page.waitForResponse(reply=>
        reply.request().method()==='DELETE'&&reply.url().endsWith('/uploads/'+state.id));
      await rejected.locator('[data-remove]').click();
      await deleted;
      assert(!sessions.has(state.id));
      assert.equal(await page.locator('.attach-draft').count(),files.length-1);
      results.failures.push({width,phase,status,code,key,resume});
    }
  }
  await page.setViewportSize({width:1280,height:720});
  if(cfg.scenario==='4b'){
    await reset();await addFile();await page.locator('#msgIn').fill('Resume upload check');dropAfterAck=true;
    await page.locator('#sendBtn').click();await page.waitForSelector('[data-upload-state="failed"]');
    const failed=[...sessions.values()].at(-1);assert(failed.offset>=2*settings.chunk_bytes);
    const accepted=failed.offset;await page.locator('[data-resume]').click();await page.waitForFunction(()=>document.querySelectorAll('.attach-draft').length===0);
    assert.equal(messages.at(-1).text,'Resume upload check');
    const offsets=putOffsets.filter(value=>value.id===failed.id);assert.equal(offsets[2].offset,accepted);assert.equal(failed.bytes.length,failed.size);
    results.checks.push('lost chunk acknowledgement resumes at server offset and SHA matches');
    await reset();await addFile();await page.locator('#msgIn').fill('Draft after cancellation');holdPut=true;
    await page.locator('#sendBtn').click();
    for(let i=0;!releasePut&&i<300;i++)await new Promise(resolve=>setTimeout(resolve,10));assert(releasePut);
    for(const [width,height] of [[375,667],[768,960],[1280,720]]){await page.setViewportSize({width,height});for(const theme of ['light','dark']){await page.evaluate(value=>document.documentElement.dataset.theme=value,theme);const metrics=await page.evaluate(()=>({overflow:Math.max(document.documentElement.scrollWidth,document.body.scrollWidth)-innerWidth,bottom:document.querySelector('#sendBtn').getBoundingClientRect().bottom}));assert(metrics.overflow<=0);assert(metrics.bottom<=height);await page.screenshot({path:path.join(cfg.shots,`4b-progress-${width}-${theme}.png`)});}}
    await page.locator('[data-cancel-upload]:visible').click();await page.waitForSelector('[data-upload-state="cancelled"]');
    assert.equal(await page.locator('#msgIn').inputValue(),'Draft after cancellation');
    const cancelled=[...sessions.values()].at(-1);releasePut();await page.locator('[data-remove]').click();await page.waitForFunction(()=>document.querySelectorAll('.attach-draft').length===0);
    for(let i=0;sessions.has(cancelled.id)&&i<100;i++)await new Promise(resolve=>setTimeout(resolve,10));assert(!sessions.has(cancelled.id));results.checks.push('cancel retains draft; remove cancels unfinished session');
    await reset();await page.locator('#accountButton').click();await page.locator('#openAttachSettings').click();await page.waitForFunction(()=>!document.querySelector('#attachmentMaxSize').disabled);
    const previous=settingsPuts;await page.locator('#attachmentMaxSize').fill('2049');await page.locator('#attachmentMaxCount').fill('11');await page.locator('#saveAttachmentLimits').click();
    assert.equal(settingsPuts,previous);assert.equal(await page.locator('#attachmentMaxSize').getAttribute('aria-invalid'),'true');
    await page.locator('#attachmentMaxSize').fill('1');await page.locator('#attachmentMaxCount').fill('2');await page.locator('#saveAttachmentLimits').click();await page.waitForFunction(expected=>document.querySelector('#attachmentLimitsNotice').textContent===expected,cfg.strings['attach.limits_saved']);
    assert.equal(settings.max_file_bytes,1024**2);assert.equal(settings.max_files_per_message,2);await page.keyboard.press('Escape');await page.waitForFunction(()=>document.activeElement.id==='accountButton');
    await page.locator('#filePick').setInputFiles(path.join(cfg.directory,'sample.png'));await page.waitForSelector('#toasts [role="alert"]');assert.equal(await page.locator('.attach-draft').count(),0);
    await page.locator('#accountButton').click();await page.locator('#openAttachSettings').click();await page.waitForFunction(()=>!document.querySelector('#attachmentMaxSize').disabled);assert.equal(await page.locator('#attachmentMaxSize').inputValue(),'1');
    await page.locator('#attachmentMaxSize').fill('2048');await page.locator('#attachmentMaxCount').fill('10');await page.locator('#saveAttachmentLimits').click();await page.waitForFunction(expected=>document.querySelector('#attachmentLimitsNotice').textContent===expected,cfg.strings['attach.limits_saved']);await page.keyboard.press('Escape');
    results.checks.push('settings persist; maximum rejected before PUT; next selection uses new cap');
    historyEnabled=true;await reset();await page.waitForSelector('.message-attachment');await page.waitForFunction(()=>document.querySelectorAll('.message-attachment').length===4);
    backgroundReady=true;wsPeer.send(JSON.stringify({type:'attachments_changed',tid:'123.7',entry_id:'ffffffffffff'}));
    await page.waitForFunction(()=>document.querySelectorAll('.message-attachment').length===5);
    assert.equal(await page.locator('.attachment-filename').allTextContents().then(value=>value.sort()).then(value=>value.join(',')),['attachment-only.txt','photo.png',longName,'web-notes.txt','background.txt'].sort().join(','));
    assert(!await page.locator('#thread').innerText().then(value=>value.includes('[INCOMING FILE]')));assert(!await page.locator('#thread').innerText().then(value=>value.includes('Web attachments are in a temporary folder')));assert(await page.locator('#thread').innerText().then(value=>value.includes('Please check the photo.')));
    assert.equal(await page.locator('.message-attachment').filter({hasText:'secret.txt'}).count(),0);assert(await page.locator('#thread').innerText().then(value=>value.includes('Web attachment caption')));
    assert(!await page.locator('#thread').innerText().then(value=>value.includes('<file:/safe/background.txt>')));
    const selectedEntry=await page.locator('[data-entry-seq="1"]').elementHandle();
    await selectedEntry.evaluate(entry=>{
      const text=entry.querySelector('.md p').firstChild;
      window.getSelection().setBaseAndExtent(text,0,text,6);
    });
    const photoRefresh=page.waitForResponse(response=>new URL(response.url()).pathname.endsWith('/messages/aaaaaaaaaaaa/attachments'));
    await page.evaluate(()=>document.dispatchEvent(new Event('visibilitychange')));
    await (await photoRefresh).finished();
    await page.evaluate(()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve))));
    assert(await selectedEntry.evaluate(entry=>entry.isConnected&&window.getSelection().toString()==='Please'));
    await page.evaluate(()=>window.getSelection().removeAllRanges());
    results.checks.push('visibility refresh preserves unchanged attachment messages and their selection');
    for(const [width,height] of [[375,667],[768,960],[1280,720]]){
      await page.setViewportSize({width,height});
      for(const theme of ['light','dark']){
        await page.evaluate(theme=>document.documentElement.dataset.theme=theme,theme);await page.waitForTimeout(100);
        assert(await page.evaluate(()=>Math.max(document.documentElement.scrollWidth,document.body.scrollWidth)<=innerWidth));
        await page.waitForFunction(()=>innerWidth>1180||getComputedStyle(document.querySelector('.info')).visibility==='hidden');
        const bounds=await page.evaluate(()=>({viewport:innerWidth,bodyClass:document.body.className,info:{visibility:getComputedStyle(document.querySelector('.info')).visibility,left:document.querySelector('.info').getBoundingClientRect().left},elements:[...document.querySelectorAll('#thread .bubble,#thread .message-attachment,#thread .attachment-download')].map(node=>({kind:node.className,left:node.getBoundingClientRect().left,right:node.getBoundingClientRect().right,width:node.getBoundingClientRect().width,scroll:node.scrollWidth,containerRight:(node.closest('.bubble')||node).getBoundingClientRect().right}))}));
        results.layouts??=[];results.layouts.push({width,theme,...bounds});
        assert(bounds.elements.every(node=>node.left>=0&&node.right<=width+0.5&&node.right<=node.containerRight+0.5&&node.scroll<=Math.ceil(node.width)),JSON.stringify(bounds));
        await page.locator('.message-attachment').filter({hasText:'photo.png'}).evaluate(node=>node.scrollIntoView({block:'start'}));
        await page.screenshot({path:path.join(cfg.shots,`4b-photo-${width}-${theme}.png`)});
        await page.locator('.message-attachment').filter({hasText:longName}).evaluate(node=>node.scrollIntoView({block:'center'}));
        await page.screenshot({path:path.join(cfg.shots,`4b-cards-${width}-${theme}.png`)});
        const trigger=page.locator('[data-open-attachment]').first();await trigger.click();await page.waitForSelector('#attachmentViewer[open]');
        const viewer = await page.locator('#attachmentViewer').boundingBox();
        assert.deepEqual([viewer.width, viewer.height], [width - 24, height - 24]);
        const original = page.locator('#attachmentOriginal');
        await original.evaluate(image => image.decode());
        await page.locator('#attachmentZoom').click();
        assert.equal(await page.locator('#attachmentZoom').getAttribute('aria-pressed'),'true');
        const zoomed = await original.evaluate(image => ({
          width: image.getBoundingClientRect().width,
          originalWidth: image.naturalWidth,
        }));
        assert(zoomed.width <= zoomed.originalWidth * 2);
        await page.locator('#attachmentZoom').click();
        await page.screenshot({path:path.join(cfg.shots,`4b-viewer-${width}-${theme}.png`)});
        await page.keyboard.press('Escape');await page.waitForFunction(()=>document.activeElement.hasAttribute('data-open-attachment'));
        await page.locator('#accountButton').click();await page.locator('#openAttachSettings').click();await page.waitForFunction(()=>!document.querySelector('#attachmentMaxSize').disabled);await page.screenshot({path:path.join(cfg.shots,`4b-settings-${width}-${theme}.png`)});await page.keyboard.press('Escape');
      }
    }
    results.checks.push('Web text-only history and attachment-only message cards; Telegram photo and bot file cards; outside user path has no card; native overlay focus/Escape/zoom');
    expiredPhoto=true;wsPeer.send(JSON.stringify({type:'attachments_changed',tid:'123.7',entry_id:'aaaaaaaaaaaa'}));
    const expiredCard=page.locator('.message-attachment').filter({hasText:'photo.png'});
    await page.waitForFunction(message=>[...document.querySelectorAll('.message-attachment')].some(node=>node.textContent.includes('photo.png')&&node.textContent.includes(message)),cfg.strings['attach.expired']);
    assert.equal(await expiredCard.locator('a,button,img').count(),0);
    await page.evaluate(()=>location.hash='chat');
    await page.waitForFunction(()=>!document.body.classList.contains('info-open'));
    for(const width of [375,1280]){
      await page.setViewportSize({width,height:width===375?667:720});
      await page.waitForFunction(()=>innerWidth>1180||getComputedStyle(document.querySelector('.info')).visibility==='hidden');
      await expiredCard.scrollIntoViewIfNeeded();
      const bounds=await expiredCard.boundingBox();assert(bounds.x>=0&&bounds.x+bounds.width<=width);
      await page.screenshot({path:path.join(cfg.shots,`expired-${width}.png`)});
    }
    results.checks.push('expired receipt shows retention notice without download or original controls');
  }
  // Exercise the completed draft state before message admission using the public controller.
  await page.route('**/static/js/main.js',route=>route.fulfill({contentType:'application/javascript',body:''}));
  await page.goto(origin);
  await page.evaluate(async()=>{
    const {setCsrf}=await import('/static/js/api.js');setCsrf('fixture-csrf');
    const {initAttachments}=await import('/static/js/attachments.js');
    document.querySelector('#app').classList.remove('hidden');
    window.draftController=initAttachments({getTopic:()=>({tid:'123.7'}),changed:()=>{},resume:()=>{}});
    window.draftController.render();
  });
  await addFile('notes.txt');
  const completedDraft=await page.evaluate(async()=>{
    const result=await window.draftController.upload('123.7');
    window.draftController.finish(result.run);return result.ids[0];
  });
  assert.equal(sessions.get(completedDraft).state,'complete');
  const deleted=page.waitForResponse(response=>response.request().method()==='DELETE'&&response.url().endsWith('/uploads/'+completedDraft));
  await page.locator('[data-remove]').click();await deleted;
  assert(!sessions.has(completedDraft));assert.equal(await page.locator('.attach-draft').count(),0);
  results.checks.push('removing a completed unused draft sends DELETE');
  assert.deepEqual(errors,[]);console.log(JSON.stringify(results));
}finally{await browser.close();await new Promise(resolve=>server.close(resolve));}
