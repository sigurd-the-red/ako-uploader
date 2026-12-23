// Damages real workflows at random and records whether the editor would accept them.
const fs = require('node:fs');
const ed = '/home/user/akoflow-handoff/akoflow-driver-uploader/workflow-editor';
const { readWorkflow } = require(ed + '/workflow.js');
let seed = Number(process.argv[2]); const random = (n) => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return (seed >> 8) % n; };
const pick = (list) => list[random(list.length)];
const base = ['uploader-s3-demo', 'uploader-gcs-demo', 'earthquake-dataverse'].map((n) => fs.readFileSync(`/home/user/akoflow-handoff/workflows/${n}.yaml`, 'utf8')).concat(fs.readFileSync(ed + '/../activity/example-workflow.yaml', 'utf8'), fs.readFileSync(ed + '/tests/all-uploads.yaml', 'utf8'),
  require('/tmp/claude-0/s/268538578903/scratchpad/e2e/cases.json').slice(0, 96).map((c) => c.original).filter((t) => t.length < 600));
const VALUES = ['', '~', 'null', 'yes', 'true', '1', '0.5', '1e3', '"1"', '2026-01-31', '[]', '{}', '[a]', '{a: 1}', '- x', '*x', '&x y', '!!str 1', '!!int x', '|', '>-', '"', "'", '#', ': ', '0x1F', '.inf', '.nan', '500m', '1Gi', '1GB', 'ç', '\t', '%', '@', '`', '<<', '2001-1-1 1:2:3', '1_0', '!x y', '"\\u00e9"', '"\\x"', "'a''b'", '?', '-', '--- ', '...'];
function mutate(text) {
  const lines = text.split('\n');
  for (let n = 1 + random(3); n > 0; n--) {
    const i = random(lines.length), line = lines[i] || '';
    switch (random(12)) {
      case 0: lines.splice(i, 1); break;
      case 1: lines.splice(i, 0, line); break;
      case 2: lines[i] = ' '.repeat(random(3)) + line; break;
      case 3: lines[i] = line.replace(/^ {1,2}/, ''); break;
      case 4: case 5: case 6: lines[i] = line.replace(/:.*/, `: ${pick(VALUES)}`); break;
      case 7: { const p = random(line.length + 1); lines[i] = line.slice(0, p) + pick(VALUES) + line.slice(p); break; }
      case 8: { const p = random(line.length + 1); lines[i] = line.slice(0, p) + line.slice(p + 1); break; }
      case 9: lines[i] = line.replace(/(\w+)(:)/, (m, k, c) => pick([k.toUpperCase(), k + 's', k.slice(1), `"${k}"`, `? ${k}\n`]) + c); break;
      case 10: { const j = random(lines.length); [lines[i], lines[j]] = [lines[j], lines[i]]; break; }
      default: lines[i] = line + pick([' # c', '#c', ' ', ',', ']', '}', ' x', ':', '\r']);
    }
  }
  return lines.join('\n');
}
const out = [];
for (let i = 0; i < Number(process.argv[3]); i++) {
  const unique = `u${process.argv[2]}-${i}-${Date.now() % 1e6}`;
  const text = mutate(pick(base).replace(/^((?:\ufeff)?name: *"?)[\w-]+/mi, `$1${unique}`).replace(/("name": *")d"/, `$1${unique}"`));
  let r; try { r = readWorkflow(text); } catch (error) { r = { crash: String(error.stack).split('\n').slice(0, 3).join(' | ') }; }
  out.push({ text, crash: r.crash, problems: r.problems && r.problems.map((p) => p.message), name: r.name, id: r.id, activities: r.problems && !r.problems.length ? r.activities.map((a) => [a.name, a.cpu, a.memoryBytes, a.entrypoint, a.environment, a.dependsOn.length]) : null });
}
fs.writeFileSync(process.argv[4], JSON.stringify(out));
