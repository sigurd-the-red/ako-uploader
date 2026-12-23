// All layouts of the tests, and random workflows, each with uploads added: text + what the editor reads in it.
const fs = require('node:fs'), path = require('node:path');
const ed = '/home/user/akoflow-handoff/akoflow-driver-uploader/workflow-editor';
const { readWorkflow } = require(ed + '/workflow.js'), U = require(ed + '/upload.js');
const source = fs.readFileSync(ed + '/tests/upload.test.js', 'utf8');
const LAYOUTS = eval(`(() => { ${source.match(/const BASE = `[^]*?`;/)[0]} return (${source.match(/const LAYOUTS = (\{[^]*?\n\});/)[1]}); })()`);
const KEY = JSON.stringify({ type: 'service_account', project_id: 'p', client_email: 'a@p', private_key: 'k', token_uri: 't' });
let seed = 20261223; const random = (n) => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return seed % n; };
const pick = (list) => list[random(list.length)];
const NASTY = ['# no comment', 'a: b', '- x', 'yes', 'null', '1e3', '2026-01-31', '"q" \\ \'s\'', 'é 日本 🎉', '{upload_id}', '%x', '@x', '`x`', '!!int 3', '&a *b', '\u0085\u2028\u2029\ufeff\u007fx', '| x', 'x  #y', '[a, b]', '~', '=', '<<', '.inf', 'a\tb', '$HOME `ls`', '0x1F', '1_000', '12:30:45', 'a:b', ': x', 'x:', '>', '?', '? x', '\\n', '---', '...', '\ue000x', 'x\ufffd'];
function form(workflow, name, after) {
  const driver = pick(['s3', 'gcs', 'dataverse']), upload = U.newUpload(workflow, { driver, after });
  Object.assign(upload, { name, zip: driver !== 'dataverse' && random(2) === 1, hub: pick(['reuse', 'register', 'off']), everything: random(2) === 1, files: ['a.csv', 'x[1].csv', 'out/**', pick(NASTY).replace(/[\t\u0085]/g, '') + '.csv'].slice(random(3)), exclude: random(2) ? ['*.tmp'] : [] });
  Object.assign(upload.s3, { service: pick(['amazon', 'other']), endpoint: 'http://host.docker.internal:9000', region: 'us-east-1', bucket: '2026', accessKey: pick(NASTY).trim() || 'k', secretKey: pick(NASTY) });
  Object.assign(upload.gcs, { service: pick(['google', 'emulator']), endpoint: 'http://host.docker.internal:4443', bucket: 'b-1', key: KEY });
  Object.assign(upload.dataverse, { url: 'https://d.example', token: 'tok', dataset: pick(['new', 'existing']), pid: 'doi:10.7/X', collection: 'root', title: pick(NASTY), author: pick(NASTY), affiliation: pick(NASTY), contactName: pick(NASTY), contactEmail: 'a@b.c', description: `${pick(NASTY)}\n\n  ${pick(NASTY)}\n` });
  const problems = U.checkUpload(upload, workflow);
  delete problems.files; // names like "..." are refused; not the point here
  if (upload.files.some((f) => U.checkUpload({ ...upload, everything: false, files: [f] }, workflow).files)) upload.everything = true;
  if (Object.keys(problems).length) throw new Error(JSON.stringify(problems) + JSON.stringify(upload));
  return upload;
}
/** A random workflow in block style, with varied indentation, comments, blank lines and scripts. */
function randomText() {
  const eol = pick(['\n', '\n', '\r\n']), base = ' '.repeat(pick([1, 2, 4])), dash = base + ' '.repeat(pick([0, 0, 2, 3])), gap = ' '.repeat(pick([1, 1, 3]));
  const inner = dash + ' ' + gap, lines = [`name: w${random(1000)}`, 'spec:', `${base}namespace: n`, `${base}image: i`, `${base}activities:`];
  const count = 1 + random(4);
  for (let i = 0; i < count; i++) {
    if (random(3) === 0) lines.push('');
    if (random(4) === 0) lines.push(`${dash}# about ${i}`);
    lines.push(`${dash}-${gap}name: a${i}`);
    const script = pick([['run: ls'], ['run: |', '  ls', '  # in the script', '', '  pwd'], ['run: |-', '  ls', '', ''], ['run: |+', '  ls', '', ''], ['run: >', '  ls', '  pwd', '', '  x'], ['run: "ls', '  -l"'], ['run: ls # why'], ["run: 'a: b'"], ['command: {entrypoint: ls, arguments: [-l,', '  "-a"]}']]);
    const rest = [...script.map((l) => (l ? inner + l : l)), ...(random(2) ? [`${inner}memoryLimit: 1Gi`] : []), ...(i && random(2) ? [`${inner}dependsOn: [a${i - 1}]`] : []), ...(random(4) === 0 ? [`${inner}# end of ${i}`] : [])];
    lines.push(...rest);
  }
  const tail = pick([[], [`${base}mountPath: /x`], ['', `${base}# other`, `${base}mountPath: /x`], ['...'], ['---', 'name: other'], ['# end']]);
  return [...lines, ...tail].join(eol) + (random(3) ? eol : '');
}
const cases = [], add = (label, text) => {
  const before = readWorkflow(text);
  if (before.problems.length) return void cases.push({ label, skipped: before.problems[0].message, text });
  const last = pick(before.activities).name, uploads = [form(before, 'up-one', [last]), form(before, 'up-two', [last])];
  const name = `e2e ${pick(NASTY)} ${cases.length}`, result = U.addUploads(text, uploads, name), after = readWorkflow(result);
  cases.push({ label, original: text, text: result, id: after.id, name: after.name, activities: after.activities.map((a) => ({ id: `${after.id}-${a.id}`, name: a.name, cpu: a.cpu, memoryBytes: a.memoryBytes, entrypoint: a.entrypoint, environment: a.environment, arguments: a.arguments })),
    dependencies: after.activities.flatMap((a) => a.dependsOn.map((b) => [b, a.name])) });
};
for (const [label, text] of Object.entries(LAYOUTS)) for (let i = 0; i < 4; i++) add(label, text);
for (let i = 0; i < 300; i++) add(`random ${i}`, randomText());
fs.writeFileSync('cases.json', JSON.stringify(cases));
console.log(cases.length, 'cases,', cases.filter((c) => c.skipped).length, 'skipped', [...new Set(cases.filter((c) => c.skipped).map((c) => c.skipped))].slice(0, 5));
