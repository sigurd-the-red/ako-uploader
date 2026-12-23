'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { readWorkflow } = require('../workflow.js');
const { FIELDS, newUpload, checkUpload, addUploads, modify, filesBefore, newName, hideSecrets } = require('../upload.js');

const read = (name) => fs.readFileSync(path.join(__dirname, name), 'utf8');
const BASE = `name: demo
spec:
  namespace: akoflow
  image: alpine
  activities:
    - name: simulate
      run: ./simulate.sh
      memoryLimit: 1Gi
      expectedOutputs: [output/data.csv, output/metrics.json]
    - name: plot
      run: ./plot.sh
      memoryLimit: 1Gi
      dependsOn: [simulate]
      expectedOutputs: [plot.png]
`;
const workflow = readWorkflow(BASE);
const KEY = JSON.stringify({ type: 'service_account', project_id: 'p', client_email: 'a@p.iam.example', private_key: 'not a real key', token_uri: 'https://t.example' });

/** A form that is filled in correctly, with some answers changed. */
function form(driver, answers = {}, common = {}) {
  const filled = {
    s3: { service: 'other', endpoint: 'http://host.docker.internal:9000', region: '', bucket: 'test-bucket', folder: '{workflow_id}/{upload_id}', accessKey: 'akoflowtest', secretKey: 'akoflowtest123' },
    gcs: { service: 'google', bucket: 'test-bucket', folder: '{workflow_id}/{upload_id}', key: KEY },
    dataverse: { url: 'https://demo.dataverse.org', token: 'not-a-real-token', dataset: 'new', collection: 'root', title: 'A title', author: 'Someone', contactName: 'Someone', contactEmail: 'someone@example.org', description: 'What it is' },
  }[driver];
  const upload = newUpload(workflow, { driver });
  return { ...upload, ...common, [driver]: { ...upload[driver], ...filled, ...answers } };
}
const problems = (...args) => checkUpload(form(...args), workflow);
/** The uploader's settings inside the added activity. */
const settings = (upload, text = BASE) => {
  const added = readWorkflow(addUploads(text, [upload], 'demo-2')).activities.at(-1);
  return { activity: added, config: added.upload.config, environment: added.environment };
};

// ------------------------------------------------------------------ what each destination needs
test('a correctly filled form has no problems', () => {
  for (const driver of ['s3', 'gcs', 'dataverse']) assert.deepEqual(problems(driver), {});
});

test('an empty form asks for everything the destination needs', () => {
  const missing = (driver, answers = {}) => {
    const upload = newUpload(workflow, { driver });
    return Object.keys(checkUpload({ ...upload, [driver]: { ...upload[driver], ...answers } }, workflow));
  };
  assert.deepEqual(missing('s3'), ['s3.region', 's3.bucket', 's3.accessKey', 's3.secretKey']);
  assert.deepEqual(missing('s3', { service: 'other' }), ['s3.endpoint', 's3.bucket', 's3.accessKey', 's3.secretKey']);
  assert.deepEqual(missing('gcs'), ['gcs.bucket', 'gcs.key']);
  assert.deepEqual(missing('gcs', { service: 'emulator' }), ['gcs.endpoint', 'gcs.bucket']);
  assert.deepEqual(missing('dataverse'), ['dataverse.url', 'dataverse.token', 'dataverse.collection', 'dataverse.title',
    'dataverse.author', 'dataverse.contactName', 'dataverse.contactEmail', 'dataverse.description']);
  assert.deepEqual(missing('dataverse', { dataset: 'existing' }), ['dataverse.url', 'dataverse.token', 'dataverse.pid']);
});

test('Dataverse cannot take a zipped upload, nor .zip files', () => {
  assert.deepEqual(problems('dataverse', {}, { zip: true }), {
    zip: 'Dataverse unpacks .zip files, so it can\'t store a zipped upload. Choose a normal upload.',
  });
  assert.deepEqual(problems('dataverse', {}, { everything: false, files: ['plot.png', 'raw.ZIP'] }), {
    files: 'Dataverse unpacks .zip files, so it can\'t store "raw.ZIP"',
  });
  assert.deepEqual(problems('s3', {}, { zip: true, everything: false, files: ['raw.zip'] }), {});
});

test('localhost is refused, because it is the container itself', () => {
  const message = 'An activity runs in a container, where localhost is the container itself. Use host.docker.internal instead.';
  for (const address of ['http://localhost:9000', 'http://127.0.0.1:9000', 'http://[::1]:9000', 'https://0.0.0.0']) {
    assert.deepEqual(problems('s3', { endpoint: address }), { 's3.endpoint': message }, address);
  }
  assert.deepEqual(problems('gcs', { service: 'emulator', endpoint: 'http://localhost:4443' }), { 'gcs.endpoint': message });
  assert.deepEqual(problems('dataverse', { url: 'http://localhost:8080' }), { 'dataverse.url': message });
  assert.deepEqual(problems('s3', {}, { hubUrl: 'http://localhost:8787' }), { hubUrl: message });
});

test('an address must be complete and hold no password', () => {
  const start = 'Start with http:// or https://, like http://host.docker.internal:9000';
  for (const address of ['host.docker.internal:9000', 'ftp://x', 'http://', 'http:// x']) {
    assert.deepEqual(problems('s3', { endpoint: address }), { 's3.endpoint': start }, address);
  }
  assert.deepEqual(problems('s3', { endpoint: 'http://me:pw@host:9000' }), { 's3.endpoint': 'Leave user names and passwords out of the address' });
  assert.deepEqual(problems('dataverse', { url: 'https://demo.dataverse.org/dataset.xhtml?persistentId=doi:10.7/X' }), {
    'dataverse.url': 'Give only the address of the site, like https://demo.dataverse.org',
  });
});

test('buckets are names, not addresses', () => {
  for (const bucket of ['s3://test-bucket', 'test-bucket/folder', 'my bucket', 'ab', '-abc']) {
    assert.ok(problems('s3', { bucket })['s3.bucket'], bucket);
    assert.ok(problems('gcs', { bucket })['gcs.bucket'], bucket);
  }
  assert.deepEqual(problems('gcs', { bucket: '2026' }), {});
  assert.equal(settings(form('s3', { bucket: '2026' })).config.destination.bucket, '2026'); // text, not a number
});

test('a folder can only use what an activity knows about its run', () => {
  assert.deepEqual(problems('s3', { folder: '' }), {});
  assert.deepEqual(problems('s3', { folder: 'x/{run_id|upload_id}/{date}' }), {});
  assert.equal(problems('s3', { folder: 'x/{run_id}' })['s3.folder'], 'AkôFlow doesn\'t tell activities their run_id yet. Use {upload_id} instead.');
  assert.equal(problems('s3', { folder: 'x/{upload}' })['s3.folder'], '{upload} means nothing here. You can use {upload_id}, {workflow_id} and {date}.');
  for (const folder of ['a/../b', 'a\\b', 'a//b']) assert.equal(problems('s3', { folder })['s3.folder'], 'Write it like results/{upload_id}');
  assert.deepEqual(problems('dataverse', { dataset: 'existing', pid: 'doi:10.70122/FK2/ABC', folder: 'run (1)' }), {
    'dataverse.folder': 'Dataverse only takes letters, digits, spaces and _ - . in folder names',
  });
  assert.deepEqual(problems('dataverse', {}, { everything: false, files: ['ação 1/x.csv', 'run (1)/x.csv'] }), {
    files: 'Dataverse only takes letters, digits, spaces and _ - . in folder names: "run (1)/x.csv"',
  });
});

test('a Google key must be the key of a service account', () => {
  assert.equal(problems('gcs', { key: 'abc' })['gcs.key'], 'This isn\'t the JSON key file that Google gives for a service account');
  assert.equal(problems('gcs', { key: '{"installed": {}}' })['gcs.key'], 'This isn\'t the JSON key file that Google gives for a service account');
  assert.equal(problems('gcs', { key: '{"type": "service_account", "client_email": "a"}' })['gcs.key'], 'This key has no private_key: download it again from Google');
});

test('the placeholder of the example workflows is not a token', () => {
  assert.equal(problems('dataverse', { token: 'PASTE-YOUR-API-TOKEN-HERE' })['dataverse.token'], 'Paste your own API token');
});

test('a dataset can be given as Dataverse shows it', () => {
  const given = (pid) => settings(form('dataverse', { dataset: 'existing', pid })).config.destination.dataset_pid;
  for (const pid of ['doi:10.70122/FK2/ABC', 'https://doi.org/10.70122/FK2/ABC', ' 10.70122/FK2/ABC ']) assert.equal(given(pid), 'doi:10.70122/FK2/ABC');
  assert.equal(given('hdl:1902.1/111'), 'hdl:1902.1/111');
  assert.equal(problems('dataverse', { dataset: 'existing', pid: 'my dataset' })['dataverse.pid'], 'Write it like doi:10.70122/FK2/ABCDEF');
});

test('temporary Amazon keys also need their session token', () => {
  const amazon = { service: 'amazon', region: 'sa-east-1', accessKey: 'ASIAEXAMPLE' };
  assert.deepEqual(Object.keys(problems('s3', amazon)), ['s3.sessionToken']);
  const { environment, config } = settings(form('s3', { ...amazon, sessionToken: 'tok' }));
  assert.deepEqual({ ...environment, AKOFLOW_UPLOAD_CONFIG: undefined }, { AWS_ACCESS_KEY_ID: 'ASIAEXAMPLE', AWS_SECRET_ACCESS_KEY: 'akoflowtest123',
    AWS_SESSION_TOKEN: 'tok', AWS_DEFAULT_REGION: 'sa-east-1', AKOFLOW_UPLOAD_CONFIG: undefined });
  assert.equal(config.destination.driver, 's3');
});

// ------------------------------------------------------------------ the activity's name and place
test('the name must be new to AkôFlow and usable as a file name', () => {
  assert.equal(problems('s3', {}, { name: 'Plot' }).name, 'The workflow already has an activity called "plot"');
  assert.equal(problems('s3', {}, { name: 'a b' }).name, 'Use letters, digits and hyphens, like upload-to-s3');
  assert.equal(problems('s3', {}, { name: '' }).name, 'Give the activity a name');
  assert.equal(checkUpload(form('s3', {}, { name: 'mine' }), workflow, [form('gcs', {}, { name: 'Mine' })]).name, 'The workflow already has an activity called "Mine"');
});

test('suggested names are free', () => {
  assert.equal(newUpload(workflow, { driver: 'dataverse' }).name, 'upload-to-dataverse');
  assert.equal(newUpload(workflow, { driver: 's3', others: [{ name: 'upload-to-s3' }] }).name, 'upload-to-s3-2');
});

test('an upload waits for the last activities unless told otherwise', () => {
  assert.deepEqual(newUpload(workflow, { driver: 's3' }).after, ['plot']);
  assert.deepEqual(newUpload(workflow, { driver: 's3', after: ['simulate'] }).after, ['simulate']);
  assert.equal(problems('s3', {}, { after: [] }).after, 'Choose what the upload waits for');
  assert.deepEqual(settings(form('s3', {}, { after: ['simulate', 'plot'] })).activity.dependsOn, ['simulate', 'plot']);
});

test('an upload cannot wait for two different uploads', () => {
  const two = readWorkflow(addUploads(BASE, [form('s3', {}, { name: 'one' }), form('gcs', {}, { name: 'two' })], 'b'));
  assert.equal(checkUpload(form('s3', {}, { after: ['one', 'two'] }), two).after,
    'AkôFlow can\'t start an activity after both "one" and "two": each leaves its own metadata_uploads.json');
});

// ------------------------------------------------------------------ choosing files
test('the files that activities announce are suggested, with where they come from', () => {
  assert.deepEqual(filesBefore(workflow, ['plot']), [
    { file: 'output/data.csv', by: 'simulate' }, { file: 'output/metrics.json', by: 'simulate' }, { file: 'plot.png', by: 'plot' },
  ]);
  assert.deepEqual(filesBefore(workflow, ['simulate']).map((f) => f.file), ['output/data.csv', 'output/metrics.json']);
});

test('names in data dependencies and in earlier uploads are suggested too', () => {
  const text = `${BASE}    - name: checkpoint
      memoryLimit: 1Gi
      dependsOn: [simulate]
      expectedOutputs: [m.json]
      command:
        entrypoint: akoflow-upload
        environment: {AKOFLOW_UPLOAD_CONFIG: "{selection: {files: [catalog.csv, plot.png], include: [logs/**]}}"}
  dataDependencies:
    - {producerActivity: simulate, consumerActivity: plot, logicalName: grid.nc, sizeBytes: 5}
`;
  const names = (after) => filesBefore(readWorkflow(text), after).map((f) => `${f.file} ${f.by}`);
  assert.deepEqual(names(['plot']), ['output/data.csv simulate', 'output/metrics.json simulate', 'plot.png plot', 'grid.nc simulate', 'catalog.csv checkpoint', 'logs/** checkpoint']);
});

test('chosen files must exist, patterns may match nothing', () => {
  const { config } = settings(form('s3', {}, { everything: false, files: ['output/data.csv', 'maps/', '*.png', 'logs/**'] }));
  assert.deepEqual(config.selection, { files: ['output/data.csv', 'maps'], include: ['*.png', 'logs/**'] });
});

test('brackets in a file name are taken literally', () => {
  const { config } = settings(form('s3', {}, { everything: false, files: ['results[1].csv', 'run[2]/*.csv'] }));
  assert.deepEqual(config.selection, { include: ['results[[]1].csv', 'run[[]2]/*.csv'] });
});

test('files must be inside the workspace', () => {
  const chosen = (...files) => problems('s3', {}, { everything: false, files }).files;
  assert.equal(chosen(), 'Choose at least one file');
  for (const file of ['/data/x.csv', '../x.csv', 'C:\\x.csv', 'a/../../b']) {
    assert.equal(chosen(file), `"${file}" must be a path inside the workspace, like output/results.csv`);
  }
  assert.equal(chosen('output\\x.csv'), undefined);
  assert.deepEqual(settings(form('s3', {}, { everything: false, files: ['output\\x.csv', './y.csv'] })).config.selection.files, ['output/x.csv', 'y.csv']);
});

test('everything leaves out what the person excludes and what earlier uploads wrote', () => {
  assert.equal(settings(form('s3')).config.selection, undefined);
  assert.deepEqual(settings(form('s3', {}, { exclude: ['*.tmp', 'cache/'] })).config.selection, { exclude: ['*.tmp', 'cache'] });
  const checkpoint = addUploads(BASE, [form('s3', {}, { name: 'checkpoint' })], 'b');
  const later = (common) => settings(form('s3', {}, { after: ['checkpoint'], ...common }), checkpoint).config.selection;
  assert.deepEqual(later({}), { exclude: ['checkpoint-manifest.json'] });
  assert.deepEqual(later({ everything: false, files: ['*.json'] }), { include: ['*.json'], exclude: ['checkpoint-manifest.json'] });
  assert.deepEqual(later({ everything: false, files: ['plot.png'] }), { files: ['plot.png'] });
  assert.deepEqual(later({ everything: false, files: ['checkpoint-manifest.json'] }), { files: ['checkpoint-manifest.json'] });
});

// ------------------------------------------------------------------ the generated activity
test('the generated activities are the recorded ones, which the uploader and AkôFlow accept', () => {
  const uploads = [
    form('s3', {}, { name: 's3-normal', everything: false, files: ['output/data.csv', 'plots/**'] }),
    form('s3', { service: 'amazon', region: 'sa-east-1', accessKey: 'AKIAEXAMPLE', secretKey: 'not/a+real=key' }, { name: 's3-zip', zip: true, hub: 'off' }),
    form('gcs', {}, { name: 'gcs-zip', zip: true, exclude: ['*.tmp'] }),
    form('gcs', { service: 'emulator', endpoint: 'http://host.docker.internal:4443' }, { name: 'gcs-normal', hub: 'register' }),
    form('dataverse', { title: 'Ação: "results" #1', affiliation: 'A university', description: 'First line\nSecond: line' }, { name: 'dataverse-new' }),
    form('dataverse', { dataset: 'existing', pid: 'doi:10.70122/FK2/ABC' }, { name: 'dataverse-existing' }),
  ];
  // to record them again on purpose, delete the file and run the tests
  const result = addUploads(BASE, uploads, 'demo-with-upload'), recorded = path.join(__dirname, 'all-uploads.yaml');
  if (!fs.existsSync(recorded)) fs.writeFileSync(recorded, result);
  assert.equal(result, read('all-uploads.yaml'));
  assert.deepEqual(readWorkflow(result).warnings, []);
});

test('nothing is ever published by itself', () => {
  assert.equal(settings(form('dataverse')).config.destination.publish, false);
  assert.equal(settings(form('dataverse', { dataset: 'existing', pid: 'doi:10.7/X' })).config.destination.publish, false);
});

test('whatever is typed arrives unchanged', () => {
  for (const value of ['# no comment', 'a: b', '- x', 'yes', 'null', '1e3', '2026-01-31', '"q" \\ \'s\'', 'é 日本 🎉', '{upload_id}', '%x', '@x', '`x`', '!!int 3',
    '&a *b', '\u0085\u2028\u2029\ufeff\u007fx', '| x', 'x  #y', '[a, b]', '~', '=', '<<', '.inf', 'a\tb', '$HOME `ls`']) {
    const { config } = settings(form('dataverse', { title: value, description: `${value}\n\n  ${value}` }));
    assert.equal(config.destination.create_dataset.title, value.trim());
    assert.equal(config.destination.create_dataset.description, `${value}\n\n  ${value}`.trim());
  }
});

test('values that no YAML can hold are refused', () => {
  assert.equal(problems('dataverse', { title: 'a\u0007b' })['dataverse.title'], 'It has an invisible character that can\'t be saved. Type it again.');
  assert.equal(problems('dataverse', { title: 'a\ud800b' })['dataverse.title'], 'It has an invisible character that can\'t be saved. Type it again.');
  assert.equal(problems('dataverse', { title: 'a\nb' })['dataverse.title'], 'It has an invisible character that can\'t be saved. Type it again.');
});

test('the choices about AkôHub', () => {
  const hub = (common) => settings(form('s3', {}, common)).config.hub;
  assert.deepEqual(hub({}), { url: 'http://host.docker.internal:8787' });
  assert.deepEqual(hub({ hub: 'register', hubUrl: 'https://hub.example/' }), { url: 'https://hub.example', reuse: false });
  assert.equal(hub({ hub: 'off', hubUrl: '' }), undefined);
  assert.equal(problems('s3', {}, { hubUrl: '' }).hubUrl, 'This is needed');
});

test('uploads of one workflow share the workflow_id, so that the hub keeps them together', () => {
  assert.equal(settings(form('s3')).config.provenance.workflow_id, 'demo-2');
  const accents = readWorkflow(addUploads(BASE, [form('s3')], 'Análise de dados')).activities.at(-1).upload.config;
  assert.equal(accents.provenance.workflow_id, 'analise-de-dados');
  const other = readWorkflow(addUploads(BASE, [form('s3')], '日本')).activities.at(-1).upload.config;
  assert.equal(other.provenance.workflow_id, 'workflow');
  const first = addUploads(BASE, [form('s3', {}, { name: 'one' })], 'first');
  assert.equal(settings(form('s3'), first).config.provenance.workflow_id, 'first');
});

test('an upload that is already there fills in the form', () => {
  const text = addUploads(BASE, [form('s3', {}, { name: 'a' }), form('dataverse', { affiliation: 'UFF' }, { name: 'b', hub: 'register', hubUrl: 'http://hub:1' }),
    form('gcs', {}, { name: 'c' })], 'x').replaceAll('akoflow-uploader:local', 'akoflow-uploader:2');
  const upload = newUpload(readWorkflow(text), { driver: 's3' });
  assert.deepEqual(upload.s3, { service: 'other', endpoint: 'http://host.docker.internal:9000', region: 'us-east-1', bucket: 'test-bucket', folder: '{workflow_id}/{upload_id}',
    accessKey: 'akoflowtest', secretKey: 'akoflowtest123', sessionToken: '' });
  const { title, description, ...dataverse } = upload.dataverse;
  assert.deepEqual([title, description], ['', '']); // these describe one dataset, not the next
  assert.deepEqual(dataverse, { url: 'https://demo.dataverse.org', token: 'not-a-real-token', dataset: 'new', pid: '', folder: '{upload_id}', collection: 'root',
    author: 'Someone', affiliation: 'UFF', contactName: 'Someone', contactEmail: 'someone@example.org' });
  assert.deepEqual([upload.gcs.service, upload.gcs.bucket, JSON.parse(upload.gcs.key).type], ['google', 'test-bucket', 'service_account']);
  assert.deepEqual([upload.hub, upload.hubUrl, upload.image], ['reuse', 'http://host.docker.internal:8787', 'akoflow-uploader:2']);
});

test('strange settings in an existing upload do not break the form', () => {
  const text = `${BASE}    - name: odd
      memoryLimit: 1Gi
      command:
        entrypoint: akoflow-upload
        environment:
          DATAVERSE_API_TOKEN: PASTE-YOUR-API-TOKEN-HERE
          AKOFLOW_UPLOAD_CONFIG: "{destination: {driver: dataverse, base_url: 5, create_dataset: {authors: x, contacts: [1]}}, selection: {files: 3, include: [7]}, hub: no, provenance: [a]}"
`;
  const upload = newUpload(readWorkflow(text), { driver: 'dataverse' });
  assert.deepEqual([upload.dataverse.token, upload.dataverse.url, upload.dataverse.author, upload.hub], ['', '', '', 'off']);
  assert.deepEqual(filesBefore(readWorkflow(text), ['odd', 'plot']).length, 3);
});

test('secrets are hidden on the screen, also those that were already in the file', () => {
  const own = `${BASE}    - name: old
      memoryLimit: 1Gi
      command:
        entrypoint: akoflow-upload
        environment:
          DATAVERSE_API_TOKEN: old-token
          GCS_CREDENTIALS_JSON: |
            {"type": "service_account",
             "private_key": "old key"}
          MODE: visible
`;
  const uploads = [form('s3', { service: 'amazon', region: 'sa-east-1', accessKey: 'ASIAEXAMPLE', secretKey: 'with "quotes"', sessionToken: 'session-secret' }, { name: 'a' }),
    form('gcs', {}, { name: 'b' }), form('dataverse', {}, { name: 'c' })];
  const text = addUploads(own, uploads, 'x'), shown = hideSecrets(text, readWorkflow(text));
  for (const secret of ['old-token', 'old key', 'quotes', 'session-secret', 'not-a-real-token', btoa(KEY).slice(0, 20)]) {
    assert.ok(text.includes(secret) && !shown.includes(secret), secret);
  }
  assert.ok(shown.includes('MODE: visible') && shown.includes('ASIAEXAMPLE'));
});

test('the added parts of the text can be pointed out', () => {
  const { text, added } = modify(BASE, [form('s3')], 'demo-2');
  assert.equal(text, addUploads(BASE, [form('s3')], 'demo-2'));
  const [name, activity] = added.map(({ start, end }) => text.slice(start, end));
  assert.equal(name, 'demo-2');
  assert.match(activity, /^ {4}- name: upload-to-s3\n[^]*local\n$/);
  assert.equal(modify(BASE, [form('s3')], 'demo').added.length, 1);
});

test('every field of the form has a label', () => {
  for (const fields of Object.values(FIELDS)) for (const field of fields) assert.ok(field.label && field.key, JSON.stringify(field));
});

// ------------------------------------------------------------------ the file itself
test('the new name differs from the old one, which AkôFlow would refuse', () => {
  assert.equal(newName('demo'), 'demo-with-upload');
  assert.equal(newName('demo-with-upload'), 'demo-with-upload-2');
  assert.equal(newName('demo-with-upload-9'), 'demo-with-upload-10');
});

/** Every way of laying out a file: the text around the new activity must stay as it was. */
const LAYOUTS = {
  'two spaces': BASE,
  'items in the column of "activities"': 'name: d\nspec:\n  namespace: n\n  image: i\n  activities:\n  - name: a\n    run: ls\n',
  'keys after the activities': 'spec:\n  activities:\n    - name: a\n      run: ls\n\n  # the rest\n  namespace: n\n  image: i\nname: d\n',
  'comments': '# top\nname: d # the name\nspec:\n  namespace: n\n  image: i\n  activities: # steps\n    # first\n    - name: a # one\n      run: ls # list\n      # memoryLimit: 1Gi\n  # end\n# bottom\n',
  'no line break at the end': 'name: d\nspec:\n  namespace: n\n  image: i\n  activities:\n    - name: a\n      run: ls',
  'a script at the end': 'name: d\nspec:\n  namespace: n\n  image: i\n  activities:\n    - name: a\n      run: |\n        ls\n        # not a comment\n\n        pwd\n',
  'a script at the end without a line break': 'name: d\nspec:\n  namespace: n\n  image: i\n  activities:\n    - name: a\n      run: |\n        ls',
  'a script that keeps its blank lines': 'name: d\nspec:\n  namespace: n\n  image: i\n  activities:\n    - name: a\n      run: |+\n        ls\n\n\n  mountPath: /x\n',
  'a folded script before other keys': 'name: d\nspec:\n  namespace: n\n  image: i\n  activities:\n    - name: a\n      run: >-\n        ls\n        pwd\n\n  mountPath: /x\n',
  'text over several lines': 'name: d\nspec:\n  namespace: n\n  image: i\n  activities:\n    - name: a\n      run: ls\n        and more\n  mountPath: /x\n',
  'Windows line breaks': BASE.replaceAll('\n', '\r\n'),
  'a byte order mark': `\ufeff${BASE}`,
  'document marks': `---\n${BASE}...\n`,
  'a second document': `${BASE}---\nname: other\n`,
  'a quoted name': BASE.replace('name: demo', 'name: "demo"'),
  'a name over two lines': BASE.replace('name: demo', 'name: "demo\n  x"'),
  'blank lines between activities': BASE.replace('    - name: plot', '\n    - name: plot'),
  'a list in brackets': 'name: d\nspec:\n  namespace: n\n  image: i\n  activities: [{name: a, run: ls}, {name: b, run: ls}]\n',
  'a list in brackets over several lines': 'name: d\nspec:\n  namespace: n\n  image: i\n  activities: [\n    {name: a, run: ls}, # one\n    {name: b, run: ls}, # two\n  ]\n  mountPath: /x\n',
  'activities in braces': 'name: d\nspec:\n  namespace: n\n  image: i\n  activities:\n    - {name: a, run: ls}\n    - {name: b,\n       run: ls}\n',
  JSON: JSON.stringify({ name: 'd', spec: { namespace: 'n', image: 'i', activities: [{ name: 'a', run: 'ls' }] } }, null, 2),
  'JSON on one line': JSON.stringify({ name: 'd', spec: { namespace: 'n', image: 'i', activities: [{ name: 'a', run: 'ls' }] } }),
  'anchors': 'name: d\nspec:\n  namespace: n\n  image: i\n  activities:\n    - &a\n      name: a\n      run: ls\n    - <<: *a\n      name: b\n',
  'other cases': 'NAME: d\nSpec:\n  namespace: n\n  image: i\n  ACTIVITIES:\n    - Name: a\n      run: ls\n',
};
const changed = (before, after) => {
  let start = 0, end = 0;
  while (start < before.length && before[start] === after[start]) start++;
  while (end < before.length - start && before.at(-1 - end) === after.at(-1 - end)) end++;
  return before.slice(start, before.length - end); // what is no longer there
};

for (const [layout, text] of Object.entries(LAYOUTS)) {
  test(`only the new activity is added: ${layout}`, () => {
    const before = readWorkflow(text);
    assert.deepEqual(before.problems, []);
    const last = before.activities.at(-1).name;
    const uploads = [form('s3', {}, { name: 'one', after: [last] }), form('dataverse', {}, { name: 'two', after: [last] })];
    const plain = (activities) => activities.map(({ offset, ...activity }) => activity);
    const result = addUploads(text, uploads, before.name), after = readWorkflow(result);
    assert.deepEqual(after.problems, []);
    assert.deepEqual(plain(after.activities.slice(0, -2)), plain(readWorkflow(text.replace(/([^\n])$/, '$1\n')).activities));
    assert.deepEqual(after.activities.slice(-2).map((a) => a.name), ['one', 'two']);
    assert.equal(changed(text, result), '');
    const renamed = addUploads(text, uploads, 'a "new": name');
    assert.equal(readWorkflow(renamed).name, 'a "new": name');
    // besides the name itself, only the workflow_id that is made from it differs
    const old = after.activities.at(-1).upload.config.provenance.workflow_id;
    const gone = changed(result, renamed.replaceAll('workflow_id: a-new-name', `workflow_id: ${old}`));
    assert.ok(before.name.replace(/\s+/g, ' ').includes(gone.replace(/["\s]+/g, ' ').trim()), gone);
    if (text.includes('\r\n')) assert.ok(!/[^\r]\n/.test(result));
  });
}

test('new activities look like the ones above them', () => {
  assert.match(addUploads(LAYOUTS['blank lines between activities'], [form('s3')], 'x'), /plot\.png\]\n\n {4}- name: upload-to-s3\n {6}cpuLimit/);
  assert.match(addUploads(BASE, [form('s3')], 'x'), /plot\.png\]\n {4}- name: upload-to-s3\n/);
  assert.match(addUploads(LAYOUTS.comments, [form('s3', {}, { after: ['a'] })], 'x'), /# memoryLimit: 1Gi\n {4}- name: upload-to-s3\n[^]*local\n {2}# end\n# bottom\n$/);
});

test('activities that are written elsewhere in the file are refused, not guessed', () => {
  const text = 'name: d\nspec:\n  namespace: n\n  image: i\n  Activities: &all [{name: a, run: ls}]\n  activities: *all\n';
  assert.deepEqual(readWorkflow(text).problems, []);
  assert.throws(() => addUploads(text, [form('s3', {}, { after: ['a'] })], 'x'), /is an alias/);
  assert.throws(() => addUploads('name: d\nspec: {namespace: n}\n', [], 'x'), /has no activities/);
  assert.throws(() => addUploads('name: d\n', [], 'x'), /AkôFlow would refuse this workflow/);
});
