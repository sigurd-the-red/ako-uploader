'use strict';
// Uses the page in a real browser. Needs Playwright (npm install playwright) and is skipped without it.
const { describe, test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { pathToFileURL } = require('node:url');
const { readWorkflow } = require('../workflow.js');

let playwright = null;
try {
  playwright = require('playwright');
} catch { /* optional */ }
const steps = [];
const browserTest = (name, run) => steps.push([name, run]);
const clipboardSteps = [];
const clipboardTest = (name, run) => clipboardSteps.push([name, run]);

const EXAMPLE = path.join(__dirname, '..', '..', 'activity', 'example-workflow.yaml');
let browser;
before(async () => {
  if (playwright) browser = await playwright.chromium.launch();
});
after(() => browser && browser.close());

/** The page with a workflow open: a path, {name, buffer} or text to paste. */
async function open(workflow) {
  const page = await browser.newPage({ viewport: { width: 1440, height: 1000 }, acceptDownloads: true });
  page.setDefaultTimeout(5000);
  const trouble = [];
  page.on('pageerror', (error) => trouble.push(`error: ${error.message}`));
  page.on('console', (message) => message.type() === 'error' && trouble.push(`console: ${message.text()}`));
  page.on('request', (request) => /^(file|data|blob):/.test(request.url()) || trouble.push(`request: ${request.url()}`));
  page.trouble = trouble;
  await page.goto(pathToFileURL(path.join(__dirname, '..', 'index.html')).href);
  if (typeof workflow === 'string' && workflow.includes('\n')) {
    await page.getByLabel('Paste it here').fill(workflow);
    await page.getByRole('button', { name: 'Open', exact: true }).click();
  } else if (workflow) {
    await page.locator('#file').setInputFiles(typeof workflow === 'string' ? workflow : { mimeType: 'text/yaml', ...workflow });
    await page.locator('h1[tabindex], [role=alert]').first().waitFor(); // the page reads a file in its own time
  }
  return page;
}
const closing = async (page) => {
  assert.deepEqual(page.trouble, []);
  await page.close({ runBeforeUnload: false });
};
const button = (page, name) => page.getByRole('button', { name, exact: true });
const names = (page) => page.locator('.node b').allTextContents();

/** Fills in the form for the local Silo. */
async function fillS3(page) {
  await page.getByRole('radio', { name: 'S3', exact: true }).check();
  await page.getByRole('radio', { name: /S3-compatible/ }).check();
  await page.getByLabel('Address', { exact: true }).fill('http://host.docker.internal:9000');
  await page.getByLabel('Bucket').fill('test-bucket');
  await page.getByLabel('Access key ID').fill('akoflowtest');
  await page.getByLabel('Secret access key').fill('akoflowtest123');
}
async function downloaded(page) {
  const [download] = await Promise.all([page.waitForEvent('download'), button(page, 'Download YAML').click()]);
  return { name: download.suggestedFilename(), text: fs.readFileSync(await download.path(), 'utf8') };
}

browserTest('a workflow is drawn, listed and can be inspected', async () => {
  const page = await open(EXAMPLE);
  assert.equal(await page.getByRole('heading', { level: 1 }).textContent(), 'upload-demo');
  assert.deepEqual((await names(page)).sort(), ['analyse', 'checkpoint upload', 'publish', 'simulate']);
  assert.equal(await page.locator('path.edge').count(), 3);
  assert.ok(await page.getByText('4 activities').isVisible());
  await page.getByPlaceholder('Find activity…').fill('publ');
  assert.equal(await page.locator('.activities button:visible').count(), 1);
  await page.locator('.activities button:visible').click();
  assert.ok(await page.locator('.details').getByText('akoflow-uploader:local').isVisible());
  assert.equal(await page.locator('.node.selected b').textContent(), 'publish');
  await closing(page);
});

browserTest('Dataverse switches the zipped upload off and says why', async () => {
  const page = await open(EXAMPLE);
  await button(page, 'Add upload').click();
  const zipped = page.getByRole('radio', { name: 'Zipped' }), normal = page.getByRole('radio', { name: 'Normal' });
  await zipped.check();
  await page.getByRole('radio', { name: 'Google Cloud Storage' }).check();
  assert.ok(await zipped.isChecked());
  await page.getByRole('radio', { name: 'Dataverse' }).check();
  assert.ok(await zipped.isDisabled());
  assert.ok(await normal.isChecked());
  assert.ok(await page.getByText('Dataverse unpacks .zip files').isVisible());
  await page.getByRole('radio', { name: 'S3', exact: true }).check();
  assert.ok(await zipped.isEnabled());
  await closing(page);
});

browserTest('what a destination needs is asked for before anything is added', async () => {
  const page = await open(EXAMPLE);
  await button(page, 'Add upload').click();
  await page.getByRole('radio', { name: 'Dataverse' }).check();
  assert.equal(await page.locator('.error:visible').count(), 0); // nothing is wrong yet
  await button(page, 'Add to workflow').click();
  assert.equal(await page.locator('.error:visible').count(), 8);
  assert.equal(await page.evaluate(() => document.activeElement.id), 'dataverse.url');
  const description = await page.getByLabel('API token').evaluate((input) => input.getAttribute('aria-describedby').split(' ').map((id) => document.getElementById(id).textContent).join(' '));
  assert.match(description, /choose API Token.* This is needed$/); // a screen reader says both
  await page.getByLabel('Address', { exact: true }).fill('http://localhost:8080');
  assert.match(await page.locator('[data-field="dataverse.url"] .error').textContent(), /localhost is the container itself/);
  await page.getByLabel('Address', { exact: true }).fill('https://demo.dataverse.org');
  assert.equal(await page.locator('.error:visible').count(), 7);
  assert.equal((await names(page)).length, 5); // four activities and the one being added
  await button(page, 'Cancel').click();
  assert.equal((await names(page)).length, 4);
  await closing(page);
});

browserTest('an upload is added, shown without secrets and downloaded', async () => {
  const page = await open(EXAMPLE);
  await button(page, 'Add upload').click();
  await page.getByRole('radio', { name: 'Zipped' }).check();
  await fillS3(page);
  await button(page, 'Add to workflow').click();
  assert.ok((await names(page)).includes('upload-to-s3'));
  const shown = await page.locator('pre').textContent();
  assert.ok(shown.includes('AWS_SECRET_ACCESS_KEY') && !shown.includes('akoflowtest123'));
  assert.match(await page.locator('pre mark').last().textContent(), /- name: upload-to-s3/);
  const { name, text } = await downloaded(page);
  assert.equal(name, 'upload-demo-with-upload.yaml');
  const workflow = readWorkflow(text), upload = workflow.activities.at(-1);
  assert.deepEqual(workflow.problems, []);
  assert.equal(workflow.name, 'upload-demo-with-upload');
  assert.deepEqual([upload.name, upload.upload.zip, upload.environment.AWS_SECRET_ACCESS_KEY], ['upload-to-s3', true, 'akoflowtest123']);
  await closing(page);
});

browserTest('files are chosen from the suggestions or typed', async () => {
  const page = await open(EXAMPLE);
  await button(page, 'Add upload').click();
  await fillS3(page);
  await page.getByRole('radio', { name: 'Only some files' }).check();
  await button(page, 'Add to workflow').click();
  assert.equal(await page.locator('[data-field="files"] .error').textContent(), 'Choose at least one file');
  await page.locator('[data-field="files"] input[type=checkbox]').first().check();
  const first = await page.locator('[data-field="files"] input[type=checkbox]').first().getAttribute('value');
  await page.getByLabel('Another file, folder or pattern').fill('maps/*.png');
  await page.getByLabel('Another file, folder or pattern').press('Enter'); // adds the pattern, not the upload
  await page.getByLabel('Another file, folder or pattern').fill('notes.txt'); // typed and forgotten: still counts
  await button(page, 'Add to workflow').click();
  const { selection } = readWorkflow((await downloaded(page)).text).activities.at(-1).upload.config;
  const chosen = [...(selection.files || []), ...(selection.include || [])];
  assert.deepEqual(chosen.sort(), [first, 'maps/*.png', 'notes.txt'].sort());
  await closing(page);
});

browserTest('a path is taken as it is meant, or explained', async () => {
  const page = await open(EXAMPLE);
  await button(page, 'Add upload').click();
  await fillS3(page);
  await page.getByRole('radio', { name: /Only some files/ }).check();
  for (const path of ['.\\output\\plots\\', 'output/plots', '/']) {
    await page.locator('#files-typed').fill(path);
    await button(page, 'Add').click();
  }
  assert.deepEqual(await page.locator('[data-field="files"] input:checked').evaluateAll((boxes) => boxes.map((box) => box.value)), ['output/plots', '/']);
  await button(page, 'Add to workflow').click();
  assert.match(await page.locator('[data-field="files"] .error').textContent(), /"\/" must be a path inside the workspace/);
  await closing(page);
});

browserTest('the graph chooses what the upload waits for', async () => {
  const page = await open(EXAMPLE);
  await button(page, 'Add upload').click();
  await fillS3(page);
  await page.locator('.node', { hasText: 'simulate' }).click();
  await page.locator('.node', { hasText: 'analyse' }).click();
  await button(page, 'Add to workflow').click();
  const after = readWorkflow((await downloaded(page)).text).activities.at(-1).dependsOn;
  assert.deepEqual(after, ['simulate']); // "analyse" was chosen at first, being the last one
  await closing(page);
});

browserTest('an added upload can be changed and removed', async () => {
  const page = await open(EXAMPLE);
  await button(page, 'Add upload').click();
  await fillS3(page);
  await button(page, 'Add to workflow').click();
  await button(page, 'Edit').click();
  assert.equal(await page.getByLabel('Bucket').inputValue(), 'test-bucket');
  await page.getByLabel('Bucket').fill('other-bucket');
  await page.getByLabel('Name of the activity').fill('results');
  await button(page, 'Save changes').click();
  const upload = readWorkflow((await downloaded(page)).text).activities.at(-1);
  assert.deepEqual([upload.name, upload.upload.config.destination.bucket], ['results', 'other-bucket']);
  await button(page, 'Remove').click();
  assert.equal((await names(page)).length, 4);
  assert.equal(await page.locator('pre').count(), 0);
  await closing(page);
});

browserTest('a workflow that AkôFlow would refuse is explained and can be corrected', async () => {
  const page = await open('name: w\nspec:\n  namespace: n\n  activities:\n    - {name: a, run: ls, image: i, cpuLimit: 1}\n');
  assert.ok(await page.getByText('cpuLimit in activity "a" must be text: write it in quotes, like "1"').isVisible());
  assert.ok(await page.getByText('Line 5').isVisible());
  await page.getByLabel('Paste it here').fill('name: w\nspec:\n  namespace: n\n  activities:\n    - {name: a, run: ls, image: i, cpuLimit: "1"}\n');
  await button(page, 'Open').click();
  assert.equal(await page.getByRole('heading', { level: 1 }).textContent(), 'w');
  assert.ok(await page.getByText('has no memoryLimit').isVisible()); // a warning, not a refusal
  await closing(page);
});

browserTest('files that Windows tools write in UTF-16 can be opened', async () => {
  const text = fs.readFileSync(EXAMPLE, 'utf8');
  const page = await open({ name: 'w.yaml', buffer: Buffer.concat([Buffer.from([0xff, 0xfe]), Buffer.from(text, 'utf16le')]) });
  assert.equal(await page.getByRole('heading', { level: 1 }).textContent(), 'upload-demo');
  await closing(page);
  const other = await open({ name: 'w.zip', buffer: Buffer.from([0x50, 0x4b, 3, 4, 0xff, 0xfe, 0, 0]) });
  assert.ok(await other.getByText('This isn\'t a text file').isVisible());
  await closing(other);
});

browserTest('names are shown as text, never as HTML', async () => {
  const name = '<img src=x onerror=alert(1)>';
  const page = await open(JSON.stringify({ name, spec: { namespace: 'n', image: 'i', activities: [{ name, run: name, memoryLimit: '1Gi', expectedOutputs: [name] }] } }, null, 1));
  assert.equal(await page.getByRole('heading', { level: 1 }).textContent(), name);
  assert.deepEqual(await names(page), [name]);
  assert.equal(await page.locator('img').count(), 0);
  await closing(page);
});

const activities = (count, extra = '') => `name: w\nspec:\n  namespace: n\n  image: i\n  activities:\n${Array.from({ length: count },
  (_, i) => `    - {name: step-${i}, run: ls, memoryLimit: 1Gi${i ? `, dependsOn: [step-${i - 1}]` : ''}${extra}}\n`).join('')}`;

browserTest('choosing an activity keeps the place in a long list', async () => {
  const page = await open(activities(40));
  await page.locator('.activities [title="step-35"]').click();
  assert.equal(await page.evaluate(() => document.activeElement.textContent.startsWith('step-35')), true);
  assert.ok(await page.locator('.activities').evaluate((list) => list.scrollTop > 500));
  await page.locator('.node[title="step-2"]').dispatchEvent('click'); // from the graph: the list follows
  assert.ok(await page.locator('.activities').evaluate((list) => {
    const [box, chosen] = [list, list.querySelector('.selected')].map((element) => element.getBoundingClientRect());
    return chosen.top >= box.top && chosen.bottom <= box.bottom;
  }));
  await closing(page);
});

browserTest('the keyboard can choose what the upload waits for', async () => {
  const page = await open(EXAMPLE);
  await button(page, 'Add upload').click();
  await page.locator('.node[title="simulate"]').focus();
  await page.keyboard.press('Enter');
  await page.keyboard.press('Enter'); // on and off again: the cursor is still there
  assert.equal(await page.evaluate(() => document.activeElement.title), 'simulate');
  assert.deepEqual(await page.locator('[data-field="after"] input:checked').evaluateAll((boxes) => boxes.map((box) => box.value)), ['analyse']);
  await closing(page);
});

browserTest('the details of an upload say which files it takes', async () => {
  const page = await open(EXAMPLE);
  await page.locator('.node', { hasText: 'publish' }).click();
  assert.match(await page.locator('.details').textContent(), /Filesoutput\/\*\*\nwithout output\/temporary\/\*\*\nwithout output\/keep\.txt/);
  await closing(page);
});

browserTest('after adding an upload the new workflow comes next', async () => {
  const page = await open(EXAMPLE);
  await button(page, 'Add upload').click();
  await fillS3(page);
  await button(page, 'Add to workflow').click();
  assert.equal(await page.evaluate(() => document.activeElement.textContent), 'New workflow');
  const seen = (locator) => locator.evaluate((element) => {
    const { top, bottom } = element.getBoundingClientRect();
    return top >= 0 && bottom <= window.innerHeight;
  });
  assert.ok(await seen(page.locator('.node.selected')));
  await button(page, 'Get the new YAML').click();
  assert.ok(await seen(button(page, 'Download YAML')));
  assert.ok(await seen(page.getByText('The file holds your credentials')));
  await closing(page);
});

browserTest('a workflow without activities, or with a loop, is still shown', async () => {
  const empty = await open('name: w\nspec:\n  namespace: n\n');
  assert.ok(await empty.getByText('This workflow has no activities yet').isVisible());
  assert.equal(await button(empty, 'Add upload').count(), 0);
  await closing(empty);
  const loop = await open('name: w\nspec:\n  namespace: n\n  image: i\n  activities:\n    - {name: __proto__, run: ls, dependsOn: [b]}\n    - {name: b, run: ls, dependsOn: [__proto__]}\n');
  assert.ok(await loop.getByText('these activities wait for each other').isVisible());
  assert.equal(await loop.locator('.node').count(), 2);
  await closing(loop);
});

async function drop(page, text) {
  const dataTransfer = await page.evaluateHandle((content) => {
    const data = new DataTransfer();
    data.items.add(new File([content], 'w.yaml'));
    return data;
  }, text);
  await page.dispatchEvent('main', 'drop', { dataTransfer });
}

browserTest('a file can be dropped on the page', async () => {
  const page = await open();
  await drop(page, activities(2));
  await page.locator('.node').first().waitFor();
  assert.equal((await names(page)).length, 2);
  await closing(page);
});

clipboardTest('a new upload that was not downloaded is not lost by accident', async () => {
  const page = await open(EXAMPLE);
  await button(page, 'Add upload').click();
  await fillS3(page);
  await button(page, 'Add to workflow').click();
  const asked = [];
  page.on('dialog', (dialog) => asked.push(dialog.message()) && dialog.dismiss());
  await button(page, 'Open another').click();
  await drop(page, activities(2));
  await drop(page, 'not text\0');
  await page.waitForTimeout(100);
  assert.equal(asked.length, 3);
  assert.ok((await names(page)).includes('upload-to-s3'));
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  await button(page, 'Copy YAML').click();
  await button(page, 'Copied').waitFor();
  assert.match(await page.evaluate(() => navigator.clipboard.readText()), /AWS_SECRET_ACCESS_KEY: akoflowtest123/); // whole, unlike on the screen
  await button(page, 'Open another').click(); // nothing to lose any more: no question
  assert.equal(await page.getByRole('heading', { level: 1 }).textContent(), 'Open a workflow');
  assert.equal(asked.length, 3);
  await closing(page);
});

clipboardTest('says so when the shown text, with dots for the keys, is copied by hand', async () => {
  const page = await open(EXAMPLE);
  await button(page, 'Add upload').click();
  await fillS3(page);
  await button(page, 'Add to workflow').click();
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  const warning = page.getByRole('alert').filter({ hasText: 'dots instead of your keys' });
  const byHand = async (select) => {
    await select();
    await page.keyboard.press('Control+C');
    return page.evaluate(() => navigator.clipboard.readText());
  };
  const box = page.getByLabel('The new workflow', { exact: true });
  const selecting = [() => box.evaluate((element) => getSelection().selectAllChildren(element)), async () => { await box.click(); await page.keyboard.press('Control+A'); }];
  for (const select of selecting) {
    assert.equal(await warning.count(), 0);
    assert.doesNotMatch(await byHand(select), /akoflowtest123/);
    await warning.waitFor({ timeout: 1000 });
    await button(page, 'Copy YAML').click(); // the whole text: nothing to warn about any more
    await warning.waitFor({ state: 'hidden', timeout: 1000 });
  }
  assert.match(await byHand(() => box.locator('mark').first().evaluate((element) => getSelection().setBaseAndExtent(element.firstChild, 0, element.firstChild, 20))), /upload/);
  assert.equal(await warning.count(), 0); // a piece without a key
  await closing(page);
});

describe('the page', { concurrency: 4, skip: !playwright && 'Playwright is not installed' }, () => {
  for (const [name, run] of steps) test(name, run);
});

// The browser has only one clipboard, so these run one after another.
describe('the page and the clipboard', { concurrency: 1, skip: !playwright && 'Playwright is not installed' }, () => {
  for (const [name, run] of clipboardSteps) test(name, run);
});
