'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const YAML = require('../vendor/yaml.js');
const { readWorkflow } = require('../workflow.js');

const here = (name) => fs.readFileSync(path.join(__dirname, name), 'utf8');

// ------------------------------------------------------------------ the same answers as AkôFlow
const answers = JSON.parse(here('akoflow-answers.json'));
const cases = {};
for (const pair of YAML.parseAllDocuments(here('akoflow-cases.yaml'), { schema: 'failsafe' })[0].contents.items) {
  cases[pair.key.value] = pair.value.value.replaceAll('␍', '\r').replaceAll('␉', '\t').replaceAll('␀BOM', '\ufeff');
}
here('akoflow-scalars.txt').trimEnd().split('\n').forEach((scalar, number) => {
  cases[`scalar ${scalar}`] = `name: scalar-${number}\nspec:\n  namespace: ${scalar}\n  image: alpine\n`
    + '  activities: [{name: a, run: ls}]\n';
});

test('every recorded case is here', () => {
  assert.deepEqual(Object.keys(cases).sort(), Object.keys(answers).sort());
});

for (const [name, text] of Object.entries(cases)) {
  const answer = answers[name];
  test(`AkôFlow ${answer.accepted ? 'accepts' : 'refuses'}: ${name}`, () => {
    const workflow = readWorkflow(text);
    if (!answer.accepted) {
      assert.notEqual(workflow.problems.length, 0, `AkôFlow says: ${answer.error}`);
      return;
    }
    assert.deepEqual(workflow.problems, []);
    assert.equal(workflow.id, answer.id);
    assert.equal(workflow.name, answer.name);
    assert.equal(workflow.namespace, answer.namespace);
    assert.deepEqual(workflow.activities.map((a) => ({
      id: `${workflow.id}-${a.id}`, name: a.name, cpu: a.cpu, memoryBytes: a.memoryBytes,
      entrypoint: a.entrypoint, environment: a.environment,
    })), answer.activities);
    assert.deepEqual(workflow.activities.flatMap((a) => a.dependsOn.map((before) => [before, a.name])).sort(),
      [...answer.dependencies].sort());
  });
}

// ------------------------------------------------------------------ what the person reads
const lines = (...text) => `${text.join('\n')}\n`;
const activity = (extra) => lines('name: w', 'spec:', '  namespace: n', '  image: alpine', '  activities:',
  '    - name: a', '      run: ls', '      memoryLimit: 64Mi', ...extra);

test('an unknown field is named with its line and the field it probably means', () => {
  assert.deepEqual(readWorkflow(activity(['      memory: 1Gi'])).problems, [{
    message: 'AkôFlow doesn\'t know the field "memory" in activity "a". Did you mean "memoryLimit"?', line: 9,
  }]);
  assert.equal(readWorkflow(activity(['      depends_on: [b]'])).problems[0].message,
    'AkôFlow doesn\'t know the field "depends_on" in activity "a". Did you mean "dependsOn"?');
  assert.equal(readWorkflow(lines('nme: w', 'spec: {}')).problems[0].message,
    'AkôFlow doesn\'t know the field "nme". Did you mean "name"?');
});

test('a number where AkôFlow needs text says to add quotes', () => {
  assert.deepEqual(readWorkflow(activity(['      cpuLimit: 1'])).problems, [{
    message: 'cpuLimit in activity "a" must be text: write it in quotes, like "1"', line: 9,
  }]);
  assert.deepEqual(readWorkflow(activity(['      command:', '        environment:', '          PORT: 9000'])).problems, [{
    message: 'environment.PORT in activity "a" must be text: write it in quotes, like "9000"', line: 11,
  }]);
  assert.deepEqual(readWorkflow(activity(['      command: {arguments: [-n, 10]}'])).problems, [{
    message: 'arguments, item 2, in activity "a" must be text: write it in quotes, like "10"', line: 9,
  }]);
});

test('text where AkôFlow needs a list shows the list', () => {
  assert.deepEqual(readWorkflow(activity(['      dependsOn: b'])).problems, [{
    message: 'dependsOn in activity "a" must be a list, like [b]', line: 9,
  }]);
});

test('every problem is listed at once', () => {
  assert.deepEqual(readWorkflow(activity(['      cpuLimit: 1', '      memory: 1Gi'])).problems.map((p) => p.line), [9, 10]);
  assert.deepEqual(readWorkflow(lines('name: w', 'spec:', '  namespace: n', '  activities:', '    - {name: a, run: ls}',
    '    - {name: b, image: alpine}', '    - {name: c, image: alpine, run: ls, dependsOn: [z]}')).problems, [
    { message: 'activity "a" has no image: it needs command.executable, or image', line: 5 },
    { message: 'activity "b" has nothing to run: it needs command.entrypoint or run', line: 6 },
    { message: 'activity "c" depends on "z", which isn\'t in the workflow', line: 7 },
  ]);
});

test('a YAML mistake gives its line', () => {
  const [problem] = readWorkflow(lines('name: w', 'spec:', '\tnamespace: n')).problems;
  assert.deepEqual(problem, { message: 'this isn\'t valid YAML: Tabs are not allowed as indentation', line: 3 });
});

test('names that AkôFlow cannot tell apart are explained', () => {
  assert.equal(readWorkflow(activity(['    - {name: A, run: ls}'])).problems[0].message,
    'the names "a" and "A" are the same to AkôFlow (a)');
});

const warnings = (text) => readWorkflow(text).warnings.map((w) => w.message);

test('a missing memoryLimit is a warning, because AkôFlow then gives 16 MiB', () => {
  assert.deepEqual(warnings(activity([])), []);
  assert.deepEqual(readWorkflow(activity(['    - name: b', '      run: ls'])).warnings, [{
    message: 'activity "b" has no memoryLimit, so AkôFlow gives it 16 MiB: most programs fail with exit code 137', line: 9, activity: 'b',
  }]);
  assert.deepEqual(warnings(lines('name: w', 'spec: {namespace: n, activities: [{name: a, simulation: {}}]}')), []);
});

test('activities that wait for each other are a warning: AkôFlow imports them but cannot plan them', () => {
  assert.deepEqual(warnings(activity(['      dependsOn: [c]', '    - {name: b, run: ls, memoryLimit: 1Gi, dependsOn: [a]}',
    '    - {name: c, run: ls, memoryLimit: 1Gi, dependsOn: [b]}', '    - {name: d, run: ls, memoryLimit: 1Gi, dependsOn: [c]}'])),
  ['these activities wait for each other, so AkôFlow can\'t run them: a → c → b → a']);
});

test('further documents are a warning, because AkôFlow ignores them', () => {
  assert.deepEqual(warnings(`${activity([])}---\nname: other\n`), ['AkôFlow only reads the part before "---" on line 9']);
  assert.deepEqual(warnings(`---\n${activity([])}...\n`), []);
});

const upload = (name, after, config) => [`    - name: ${name}`, '      memoryLimit: 512Mi', `      dependsOn: [${after}]`,
  '      command:', '        entrypoint: akoflow-upload', '        environment:', '          AKOFLOW_UPLOAD_CONFIG: |',
  ...config.map((line) => `            ${line}`)];
const S3 = ['destination: {driver: s3, bucket: b}'];

test('upload activities are recognised, with their configuration', () => {
  const text = activity([...upload('u', 'a', ['destination: {driver: s3, bucket: b, prefix: "x/{upload_id}"}',
    'packaging: {archive: zip}', 'provenance: {workflow_id: w}'])]);
  const [a, u] = readWorkflow(text).activities;
  assert.equal(a.upload, null);
  assert.deepEqual(u.upload, { driver: 's3', zip: true, config: {
    destination: { driver: 's3', bucket: 'b', prefix: 'x/{upload_id}' }, packaging: { archive: 'zip' }, provenance: { workflow_id: 'w' },
  }, leaves: ['akoflow-upload-manifest.json', 'metadata_uploads.json'] });
});

test('an upload configured with arguments, or with a file, is recognised too', () => {
  const by = (args) => readWorkflow(activity(['    - name: u', '      memoryLimit: 1Gi',
    `      command: {entrypoint: akoflow-upload, arguments: ${args}}`])).activities[1].upload;
  const leaves = ['akoflow-upload-manifest.json', 'metadata_uploads.json'];
  assert.deepEqual(by('["--destination=s3://b/x"]'), { driver: 's3', zip: false, config: {}, leaves });
  assert.deepEqual(by('[--config, upload.yaml]'), { driver: null, zip: false, config: {}, leaves });
  // a dry run stores nothing and leaves only its plan
  assert.deepEqual(by('[--dry-run, --destination, "gs://b/x"]'), { driver: 'gcs', zip: false, config: {},
    leaves: ['akoflow-upload-manifest.plan.json'] });
});

test('joining two uploads is a warning: AkôFlow cannot merge the files they leave', () => {
  const two = [...upload('u1', 'a', S3), ...upload('u2', 'a', S3)];
  assert.deepEqual(warnings(activity([...two, '    - {name: j, run: ls, memoryLimit: 1Gi, dependsOn: [u1, u2]}'])),
    ['"j" can\'t start after both "u1" and "u2": each upload leaves its own akoflow-upload-manifest.json, and AkôFlow refuses to merge them']);
  // names of their own for both files avoid it (checked with AkôFlow's workspace merge)
  const own = (name) => upload(name, 'a', [...S3, `provenance: {manifest: ${name}.json, metadata_uploads: ${name}-view.json}`]);
  assert.deepEqual(warnings(activity([...own('u1'), ...own('u2'), '    - {name: j, run: ls, memoryLimit: 1Gi, dependsOn: [u1, u2]}'])), []);
  // with only a manifest name of their own, the run view still clashes
  const manifest = (name) => upload(name, 'a', [...S3, `provenance: {manifest: ${name}.json}`]);
  assert.match(warnings(activity([...manifest('u1'), ...manifest('u2'), '    - {name: j, run: ls, memoryLimit: 1Gi, dependsOn: [u1, u2]}']))[0], /its own metadata_uploads\.json/);
  // a second upload after the first one replaces the file: one branch still has the old one
  assert.equal(warnings(activity([...upload('u1', 'a', S3), ...upload('u2', 'u1', S3), '    - {name: j, run: ls, memoryLimit: 1Gi, dependsOn: [u1, u2]}'])).length, 1);
  // one upload upstream of every branch is the same file everywhere
  assert.deepEqual(warnings(activity([...upload('u1', 'a', S3), '    - {name: b, run: ls, memoryLimit: 1Gi, dependsOn: [u1]}',
    '    - {name: j, run: ls, memoryLimit: 1Gi, dependsOn: [a, u1, b]}'])), []);
});

test('the workflows of this project are read without problems', () => {
  const project = path.join(__dirname, '..', '..');
  const files = [path.join(project, 'activity', 'example-workflow.yaml')];
  const folder = path.join(project, '..', 'workflows'); // next to the project in the hand-off
  if (fs.existsSync(folder)) files.push(...fs.readdirSync(folder).filter((f) => f.endsWith('.yaml')).map((f) => path.join(folder, f)));
  for (const file of files) {
    const workflow = readWorkflow(fs.readFileSync(file, 'utf8'));
    assert.deepEqual(workflow.problems, [], file);
    const uploads = path.basename(file) === 'small-example.yaml' ? 0 : 2; // that one is there to add an upload to
    assert.equal(workflow.activities.filter((a) => a.upload).length, uploads, file);
  }
});
