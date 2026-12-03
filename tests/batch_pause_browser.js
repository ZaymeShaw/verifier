const {chromium}=require(process.env.PLAYWRIGHT_MODULE);
const assert=require('node:assert/strict');
const base=process.env.BATCH_TEST_URL;
(async()=>{
  const browser=await chromium.launch({channel:'chrome',headless:true});
  try{
    const context=await browser.newContext();
    const page=await context.newPage();
    const errors=[];
    page.on('pageerror',e=>errors.push(e.message));
    await page.goto(base+'/frontend/summary.html');
    await page.waitForFunction(()=>workspaceReady && !workspaceBusy);
    await page.fill('#batchConcurrency','2');
    await page.click('#batchRunButton');
    await page.waitForFunction(()=>activeBatch?.running===2);
    const job=await page.evaluate(()=>activeBatch.job_id);
    const calls=async()=> (await (await page.request.get(base+'/test/calls')).json()).indexes;
    const release=async i=>{assert((await page.request.post(base+'/test/release/'+i)).ok());};
    assert.deepEqual((await calls()).sort(),[0,1]);

    // 查询断线只影响连接提示，不能伪造案例失败或释放工作区。
    await page.route('**/api/batch_status',route=>route.abort());
    await page.waitForFunction(()=>document.querySelector('#progressText').textContent.includes('连接异常'));
    assert.equal(await page.evaluate(()=>casePool.filter(c=>c.status==='error').length),0);
    assert(await page.isDisabled('#clearPoolButton'));
    await page.unroute('**/api/batch_status');
    await page.waitForFunction(()=>!document.querySelector('#progressText').textContent.includes('连接异常'));

    await page.click('#batchPauseButton');
    await page.waitForFunction(()=>activeBatch?.status==='pausing');
    assert.equal(await page.textContent('#batchPauseButton'),'暂停中…');
    assert(await page.isDisabled('#batchPauseButton'));
    await page.reload();
    await page.waitForFunction(()=>workspaceReady && activeBatch?.status==='pausing');
    await release(1);
    await page.waitForFunction(()=>activeBatch?.done===1);
    assert.deepEqual((await calls()).sort(),[0,1]);
    await release(0);
    await page.waitForFunction(()=>activeBatch?.status==='paused');
    assert.equal(await page.textContent('#batchPauseButton'),'继续');
    assert.equal(await page.evaluate(()=>Object.keys(caseResults).length),2);
    const firstResults=await page.evaluate(()=>caseResults);
    assert(await page.isDisabled('#batchRunButton'));
    await page.reload();
    await page.waitForFunction(()=>workspaceReady && activeBatch?.status==='paused');
    assert.equal(await page.evaluate(()=>activeBatch.job_id),job);
    assert.equal(await page.inputValue('#batchConcurrency'),'2');
    assert(await page.isDisabled('#batchConcurrency'));
    assert.deepEqual(await page.evaluate(()=>caseResults),firstResults);
    if(process.env.BATCH_SCREENSHOT){await page.screenshot({path:process.env.BATCH_SCREENSHOT});}

    // 第二页继续同一任务，第一页无需刷新就看到状态变化。
    const other=await context.newPage();
    other.on('pageerror',e=>errors.push(e.message));
    await other.goto(base+'/frontend/summary.html');
    await other.waitForFunction(()=>workspaceReady && activeBatch?.status==='paused');
    await other.click('#batchPauseButton');
    await page.waitForFunction(()=>activeBatch?.status==='running' && activeBatch.running===2);
    assert.deepEqual((await calls()).sort(),[0,1,2,3]);
    await page.click('#batchPauseButton');
    await page.waitForFunction(()=>activeBatch?.status==='pausing');
    await release(2);await release(3);
    await page.waitForFunction(()=>activeBatch?.status==='paused' && activeBatch.done===4);
    await release(4);await release(5);
    await page.click('#batchPauseButton');
    await page.waitForFunction(()=>!activeBatch && !workspaceBusy && Object.keys(caseResults).length===6);
    await other.waitForFunction(()=>!activeBatch && !workspaceBusy && Object.keys(caseResults).length===6);
    assert.deepEqual((await calls()).sort(),[0,1,2,3,4,5]);
    assert.equal(await page.isDisabled('#batchRunButton'),false);
    assert.equal(await page.isDisabled('#batchPauseButton'),true);
    assert.deepEqual(await page.evaluate(()=>casePool.map(c=>c.request_key)),Array.from({length:6},(_,i)=>job+':'+i));
    // 冷却等待必须能从同一控件停止，不再进入下一轮。
    await page.evaluate(()=>{
      stopFailureReruns=false;window.cooldownResult=null;
      waitForLlmCooldown(180,'测试补跑冷却').then(result=>{window.cooldownResult=result;});
    });
    await page.waitForFunction(()=>document.querySelector('#batchPauseButton').textContent==='停止后续补跑');
    await page.click('#batchPauseButton');
    await page.waitForFunction(()=>window.cooldownResult===false);
    assert.deepEqual((await calls()).sort(),[0,1,2,3,4,5]);
    assert.deepEqual(errors,[]);
    console.log('pause, refresh, network recovery, cross-tab resume and final merge passed');
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
