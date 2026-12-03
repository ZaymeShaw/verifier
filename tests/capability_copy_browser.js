const assert = require('node:assert/strict');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE);

(async () => {
  const browser = await chromium.launch({channel: 'chrome', headless: true});
  try {
    const page = await browser.newPage({viewport: {width: 1440, height: 1000}});
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    const post = async (path, body) => {
      const response = await page.request.post(process.env.SCENE_TEST_URL + path, {data: {project: 'llm_probe_loop', ...body}});
      assert.equal(response.status(), 200, await response.text());
      return response.json();
    };
    const stored = async () => (await post('/api/capabilities', {})).capabilities;
    const cases = async () => (await post('/api/mock_datasets', {count: 500})).datasets.flatMap(d => d.cases);
    const select = name => page.locator('#sections .entry').filter({has: page.locator('b', {hasText: new RegExp('^' + name + '$')})}).click();
    const waitSaved = name => page.waitForFunction(name => !document.querySelector('#saveCapBtn').disabled && document.querySelector('#status').textContent.startsWith('已保存 ' + name), name);
    await page.goto(process.env.SCENE_TEST_URL + '/materials.html');
    await page.waitForFunction(() => document.querySelector('#axesSection').style.display === 'block' && document.querySelector('#businessTraceProvider').options.length > 1);
    const original = (await stored()).source;
    const originalCases = await cases();
    await select('source');
    await page.click('#copyCapBtn');
    assert.equal(await page.inputValue('#name'), 'source-copy');
    assert.equal(await page.isDisabled('#name'), false);
    assert.equal(await page.isChecked('#copyCases'), false);
    assert.equal(await page.locator('#deleteBtn').isVisible(), false);
    assert.equal(await page.inputValue('#businessTraceProvider'), 'trace-demo');
    await page.screenshot({path: process.env.SCENE_SCREENSHOT});
    await page.fill('#name', 'source');
    await page.click('#saveCapBtn');
    assert.match(await page.textContent('#status'), /已存在/);
    assert.deepEqual(await stored(), {source: original});
    await page.fill('#name', 'source-copy');
    await page.check('#copyCases');
    await page.click('#cancelCapCopyBtn');
    assert.equal(await page.inputValue('#name'), 'source');
    assert.deepEqual(await stored(), {source: original});
    assert.deepEqual(await cases(), originalCases);

    // Current unsaved edits go into the copy, without writing the source.
    await page.fill('#serviceUrl', 'http://127.0.0.1:18001/variant');
    await page.click('#copyCapBtn');
    assert.equal(await page.isChecked('#copyCases'), false);
    assert.equal(await page.inputValue('#serviceUrl'), 'http://127.0.0.1:18001/variant');
    await page.click('#saveCapBtn');
    await waitSaved('source-copy');
    assert.equal(await page.isDisabled('#name'), true);
    let copies = await stored();
    const expected = structuredClone(original);
    expected.service.url = 'http://127.0.0.1:18001/variant';
    assert.deepEqual(copies, {source: original, 'source-copy': expected});
    assert.deepEqual(await cases(), originalCases);

    // Reload and save again: headers, nulls, empty containers and hidden fields survive.
    await page.reload();
    await page.waitForFunction(() => document.querySelector('#axesSection').style.display === 'block' && document.querySelector('#businessTraceProvider').options.length > 1);
    await select('source-copy');
    await page.fill('#capability', 'Edited copy');
    await page.click('#saveCapBtn');
    await waitSaved('source-copy');
    expected.capability = 'Edited copy';
    assert.deepEqual((await stored())['source-copy'], expected);

    // A stale page must not overwrite a scene created by another client.
    await select('source');
    await page.click('#copyCapBtn');
    assert.equal(await page.inputValue('#name'), 'source-copy-2');
    await post('/api/capability/save', {name: 'source-copy-2', entry: original, create_only: true});
    await page.fill('#capability', 'Must not overwrite competing copy');
    await page.click('#saveCapBtn');
    await page.waitForFunction(() => document.querySelector('#status').textContent.includes('保存失败'));
    assert.match(await page.textContent('#status'), /已存在/);
    assert.equal(await page.isDisabled('#name'), false);
    assert.deepEqual((await stored())['source-copy-2'], original);
    await page.click('#cancelCapCopyBtn');

    // Opt-in copies fixed Mock inputs and reports the number created.
    await page.click('#copyCapBtn');
    await page.fill('#name', 'source-with-cases');
    await page.check('#copyCases');
    await page.click('#saveCapBtn');
    await waitSaved('source-with-cases');
    assert.match(await page.textContent('#status'), /已复制 3 条关联用例/);
    const afterCopy = await cases();
    const newCases = afterCopy.filter(c => c.scenario === 'source-with-cases');
    assert.equal(newCases.length, 3);
    assert(newCases.every(c => c.live_request.capability_ref === 'source-with-cases' && c.output === null));
    assert.deepEqual(afterCopy.filter(c => c.scenario !== 'source-with-cases'), originalCases);
    assert.equal(await page.locator('#copyCasesOptions').isVisible(), false);

    // Clearing editable fields removes them instead of resurrecting snapshot values.
    await select('source-copy');
    await page.fill('#serviceStartHint', '');
    await page.fill('#serviceTimeout', '');
    await page.selectOption('#serviceResponseMode', 'json');
    await page.fill('#mockBody', '');
    await page.selectOption('#businessTraceProvider', '');
    while (await page.locator('#axesList button').count()) {
      await page.locator('#axesList button').first().click();
    }
    await page.click('#saveCapBtn');
    await waitSaved('source-copy');
    copies = await stored();
    const edited = copies['source-copy'];
    assert(!('start_hint' in edited.service));
    assert(!('response_mode' in edited.service));
    assert.equal(edited.service.timeout_seconds, 60);
    assert.deepEqual(edited.service.headers, original.service.headers);
    for (const key of ['mock_body', 'business_trace', 'axes']) assert(!(key in edited), key);
    for (const key of ['criterion', 'description', 'downstream', 'business_failure']) assert.deepEqual(edited[key], original[key]);
    assert.deepEqual(copies.source, original);
    await page.fill('#serviceUrl', '');
    await page.click('#saveCapBtn');
    await waitSaved('source-copy');
    assert(!('service' in (await stored())['source-copy']));

    await page.getByRole('button', {name: '新建预设', exact: true}).click();
    assert.equal(await page.inputValue('#capability'), '');
    assert.equal(await page.locator('#copyCapBtn').isVisible(), false);
    assert.equal(await page.locator('#cancelCapCopyBtn').isVisible(), false);
    assert.equal(await page.locator('#copyCasesOptions').isVisible(), false);
    assert.deepEqual(errors, []);
    console.log('scene-copy: passed');
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
