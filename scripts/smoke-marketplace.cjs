// Run with the local web server on port 3000 and Playwright installed.
// Isolate workspace navigation and logout from external accounts and paid services.
const assert = require('node:assert/strict');
const { chromium } = require('playwright');

(async () => {
  const browser = await chromium.launch({executablePath: process.env.CHROMIUM_PATH});
  try {
    const page = await browser.newPage({baseURL: 'http://127.0.0.1:3000', reducedMotion: 'reduce'});
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    const button = name => page.getByRole('button', {name, exact: true});
    const profession = {id: 'cashier', name: 'Продавец-кассир', description: 'Касса'};
    const job = {id: 'sample', title: 'Кассир', stack: [profession.name], status: 'draft'};
    let candidate;
    let approved = false;
    await page.route('**/api/market/**', route => {
      const request = route.request();
      const path = new URL(request.url()).pathname.slice('/api/market'.length);
      let json;
      switch (path) {
        case '/professions': json = [profession]; break;
        case '/candidates':
          candidate = {...request.postDataJSON(), role: profession.name, profession_id: profession.id};
          json = {token: 'fixture-candidate'};
          break;
        case '/me': json = {profile: candidate, interested_opportunity_ids: []}; break;
        case '/opportunities':
        case '/company/candidates': json = []; break;
        case '/companies/apply': json = {claim_token: 'fixture-claim'}; break;
        case '/companies/claim':
          json = request.method() === 'POST'
            ? {company_key: 'fixture-company'}
            : {name: 'Магазин', status: approved ? 'approved' : 'pending'};
          break;
        case '/company/opportunities': json = [job]; break;
        case '/company/opportunities/sample/template': return route.fulfill({status: 404, json: {}});
        default: errors.push('Unexpected request: ' + path); return route.abort();
      }
      return route.fulfill({json});
    });

    async function checkPage() {
      assert.match(await page.title(), /^aitne /i);
      assert.doesNotMatch(await page.locator('body').innerText(), /mimas/i);
      await page.getByRole('link', {name: /aitne/i}).first().waitFor();
      const missing = await page.locator('a[href^="#"]').evaluateAll(links =>
        links.filter(a => a.hash && !document.getElementById(a.hash.slice(1))).map(a => a.hash));
      assert.deepEqual(missing, []);
    }

    await page.goto('/');
    await page.locator('#hero-title').waitFor();
    await checkPage();
    await page.getByRole('link', {name: 'Найти вакансию'}).first().click();
    const name = page.getByLabel('Имя или псевдоним');
    await name.waitFor();
    await checkPage();
    for (const person of ['Первый', 'Второй']) {
      assert.equal(await name.inputValue(), '');
      await name.fill(person);
      await button('Найти вакансии').click();
      await page.getByRole('heading', {name: person}).waitFor();
      await checkPage();
      assert.equal(await page.locator('#general-consent-title').count(), 0);
      await button('Начать общее интервью').click();
      assert.ok(await button('Проверить устройства и продолжить').isDisabled());
      await page.getByRole('checkbox').first().check();
      await button('Выйти из профиля').click();
      await name.waitFor();
    }

    await page.getByRole('link', {name: 'Для компаний'}).click();
    await page.getByLabel('Название компании').fill('Магазин');
    await page.getByLabel('Контактный email').fill('qa@example.test');
    await button('Отправить заявку').click();
    await button('Проверить статус').waitFor();
    await checkPage();
    await page.getByRole('link', {name: /01 · Вход/}).click();
    assert.equal(new URL(page.url()).hash, '#claim=fixture-claim');
    approved = true;
    await page.reload();
    await button('Получить ключ компании один раз').click();
    await page.locator('.market-secret').waitFor();
    await button('Открыть кабинет').click();
    await button('Шаблон и кандидаты').click();
    await page.locator('#employer-workbench').waitFor();
    await checkPage();
    await page.getByRole('link', {name: /04 · Кандидаты/}).click();
    await page.locator('#employer-results').waitFor();
    await button('Выйти').click();
    await page.getByLabel('Название компании').waitFor();
    assert.equal(await page.locator('.market-secret').count(), 0);
    assert.equal(await page.getByLabel('Личный ключ компании').inputValue(), '');
    assert.deepEqual(errors, []);
    console.log('Passed branding, workspace links, consent reset, application reload and company logout');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
