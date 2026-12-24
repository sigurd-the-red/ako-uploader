/* Reads a workflow the way AkôFlow does when it imports one: the same plain-value rules as its YAML
   library (gopkg.in/yaml.v3), the same strict fields and types (internal/api/requests/workflow.go)
   and the same checks. tests/akoflow-answers.json holds the answers of a real AkôFlow server. */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory(require('./vendor/yaml.js'));
  else root.AkoWorkflow = factory(root.YAML);
})(typeof self !== 'undefined' ? self : this, function (YAML) {
  'use strict';

  const MiB = 1024 * 1024;
  const DEFAULT_MEMORY = 16 * MiB; // what AkôFlow gives an activity without memoryLimit
  const MAX_VALUES = 500000; // aliases can make a small file enormous

  // ---------------------------------------------------------------- fields AkôFlow knows
  const TEXT = { kind: 'text' }, FLAG = { kind: 'flag' }, WHOLE = { kind: 'whole' }, NUMBER = { kind: 'number' };
  const ANY = { kind: 'any' }, ANY_FIELDS = { kind: 'fields', of: ANY };
  const list = (of) => ({ kind: 'list', of });
  const fields = (known) => ({ kind: 'object', known });

  const SOURCE = fields({
    inspection: ANY, origin: ANY, type: TEXT, reference: TEXT, path: TEXT, uri: TEXT,
    artifactRef: fields({ id: TEXT, version: TEXT }), environmentRef: TEXT, resourceRef: TEXT,
    expectedDigest: TEXT, format: TEXT, artifactBuildRef: TEXT, credentialRef: TEXT,
  });
  const COMMAND = fields({
    image: TEXT, entrypoint: TEXT, arguments: list(TEXT), environment: { kind: 'fields', of: TEXT },
    workingDirectory: TEXT, resolvedExecutable: ANY,
    executable: fields({ source: SOURCE, delivery: fields({ strategy: TEXT, targetFormat: TEXT }) }),
  });
  const ACTIVITY = fields({
    name: TEXT, activityType: TEXT, metadata: ANY_FIELDS, command: COMMAND, image: TEXT, runtime: TEXT,
    run: TEXT, memoryLimit: TEXT, cpuLimit: TEXT, dependsOn: list(TEXT), resourceSelector: TEXT,
    keepDisk: FLAG, mountPath: TEXT, workspaceSeedPath: TEXT, expectedOutputs: list(TEXT),
    simulation: fields({ model: TEXT, durationSeconds: NUMBER, flops: NUMBER, parameters: ANY_FIELDS }),
  });
  const WORKFLOW = fields({
    name: TEXT,
    spec: fields({
      namespace: TEXT, image: TEXT, storageClassName: TEXT, storageSize: TEXT,
      storagePolicy: fields({ type: TEXT }), mountPath: TEXT, activities: list(ACTIVITY),
      dataDependencies: list(fields({
        producerActivity: TEXT, consumerActivity: TEXT, logicalName: TEXT, sizeBytes: WHOLE,
      })),
    }),
  });

  // ---------------------------------------------------------------- plain values, as yaml.v3 types them
  const NULLS = new Set(['', '~', 'null', 'Null', 'NULL']);
  const TRUES = new Set(['true', 'True', 'TRUE']), FALSES = new Set(['false', 'False', 'FALSE']);
  const WHOLE_NUMBER = /^[-+]?(0[bB][01]+|0[oO]?[0-7]+|0[xX][0-9a-fA-F]+|0|[1-9][0-9]*)$/;
  const ANY_NUMBER = /^[-+]?(\.[0-9]+|[0-9]+(\.[0-9]*)?)([eE][-+]?[0-9]+)?$/;

  function wholeNumber(text) {
    if (!WHOLE_NUMBER.test(text)) return null;
    const digits = text.replace(/^[-+]/, '').replace(/^0(?=[0-7])/, '0o').toLowerCase();
    const size = BigInt(digits);
    const limit = text.startsWith('-') ? 2n ** 63n : text.startsWith('+') ? 2n ** 63n - 1n : 2n ** 64n - 1n;
    return size <= limit ? Number(size) * (text.startsWith('-') ? -1 : 1) : null;
  }

  /** The text AkôFlow makes of an unquoted date (it becomes a Go time and then JSON), or null. */
  function date(text) {
    const match = /^(\d{4})-(\d{1,2})-(\d{1,2})(?:([Tt ])(\d{1,2}):(\d{1,2}):(\d{1,2})(?:\.(\d+))?(Z|[-+]\d\d:\d\d)?)?$/.exec(text);
    if (!match) return null;
    const [, year, month, day, separator, hour = '0', minute = '0', second = '0', fraction = '', zone] = match;
    if (separator && (separator === ' ') === Boolean(zone)) return null; // "T" needs a zone, " " refuses one
    if (+month < 1 || +month > 12 || +day < 1 || +day > new Date(Date.UTC(+year, +month, 0)).getUTCDate()) return null;
    if (+hour > 23 || +minute > 59 || +second > 59) return null;
    const two = (value) => String(+value).padStart(2, '0');
    const digits = fraction.slice(0, 9).replace(/0+$/, '');
    return `${year}-${two(month)}-${two(day)}T${two(hour)}:${two(minute)}:${two(second)}`
      + (digits ? `.${digits}` : '') + (zone && !/^[-+]00:00$/.test(zone) ? zone : 'Z');
  }

  /** [type, value] of an unquoted value; type is null, flag, number, infinite or text. */
  function plainValue(text) {
    if (NULLS.has(text)) return ['null', null];
    if (TRUES.has(text)) return ['flag', true];
    if (FALSES.has(text)) return ['flag', false];
    if (/^([-+]?\.(inf|Inf|INF)|\.(nan|NaN|NAN))$/.test(text)) return ['infinite', text];
    if (/^\./.test(text)) return ANY_NUMBER.test(text) ? ['number', Number(text)] : ['text', text];
    if (!/^[-+0-9]/.test(text)) return ['text', text];
    const time = date(text);
    if (time) return ['text', time];
    const digits = text.replaceAll('_', '');
    const whole = wholeNumber(digits);
    if (whole !== null) return ['number', whole];
    return ANY_NUMBER.test(digits) ? ['number', Number(digits)] : ['text', text];
  }

  const TAGS = { int: 'number', float: 'number', bool: 'flag', null: 'null' };

  function scalarValue(node) {
    const tag = (node.tag || '').replace('tag:yaml.org,2002:', '!!');
    if (typeof node.value !== 'string') return ['text', new TextDecoder().decode(node.value)]; // !!binary
    const found = node.type === 'PLAIN' || (tag.startsWith('!!') && tag !== '!!str') ? plainValue(node.value) : ['text', node.value];
    if (!tag.startsWith('!!')) return tag ? ['text', node.value] : found;
    if (tag === '!!str') return ['text', node.value];
    const wanted = TAGS[tag.slice(2)];
    if (wanted && wanted !== found[0]) throw new Problem(`"${node.value}" isn't a valid ${tag} value`, node);
    return found;
  }

  // ---------------------------------------------------------------- reading
  class Problem extends Error {
    constructor(message, node) {
      super(message);
      this.node = node;
    }
  }

  const describe = { null: 'empty', flag: 'true/false', number: 'a number', text: 'text', list: 'a list', object: 'a group of fields' };

  class Reader {
    constructor(document, problems) {
      this.document = document;
      this.problems = problems;
      this.count = 0;
    }

    problem(message, node) {
      this.problems.push({ message, offset: node && node.range ? node.range[0] : 0 });
    }

    /** The node itself, or what an alias stands for. */
    resolve(node) {
      if (++this.count > MAX_VALUES) throw new Problem('the file repeats so many aliases that AkôFlow would refuse it', node);
      if (!YAML.isAlias(node)) return node;
      const target = node.resolve(this.document);
      if (!target) throw new Problem(`*${node.source} refers to an anchor (&${node.source}) that isn't in the file`, node);
      return target;
    }

    /** [[key, key node, value node]] of a mapping, with "<<" merged in: explicit fields win. */
    entries(map) {
      const own = [], merged = [];
      for (const pair of map.items) {
        const key = this.resolve(pair.key);
        if (YAML.isScalar(key) && key.type === 'PLAIN' && key.value === '<<') {
          const from = this.resolve(pair.value);
          for (const node of YAML.isSeq(from) ? from.items : [from]) {
            const target = this.resolve(node);
            if (!YAML.isMap(target)) throw new Problem('"<<" must be followed by a group of fields, or a list of them', pair.key);
            merged.push(...this.entries(target));
          }
          continue;
        }
        if (!YAML.isScalar(key) || scalarValue(key)[0] !== 'text') {
          throw new Problem(`the field name ${YAML.isScalar(key) ? key.value || '(empty)' : ''} must be text: write it in quotes`, pair.key);
        }
        own.push([scalarValue(key)[1], pair.key, pair.value]);
      }
      const seen = new Set(own.map(([key]) => key));
      for (const entry of merged) if (!seen.has(entry[0]) && seen.add(entry[0])) own.push(entry);
      return own;
    }

    /** Any value, refusing only what JSON cannot hold (AkôFlow converts the file to JSON). */
    any(node, depth = 0) {
      node = this.resolve(node);
      if (depth > 1000) throw new Problem('the file is nested too deeply', node);
      if (YAML.isMap(node)) return Object.fromEntries(this.entries(node).map(([key, , value]) => [key, this.any(value, depth + 1)]));
      if (YAML.isSeq(node)) return node.items.map((item) => this.any(item, depth + 1));
      if (!node) return null;
      const [type, value] = scalarValue(node);
      if (type === 'infinite') this.problem(`${value} can't be used: AkôFlow only takes ordinary numbers`, node);
      return value;
    }

    /** The value of a field with a known type. `label` names the field, `where` the thing it is in. */
    read(raw, type, label, where) {
      if (type.kind === 'any') return this.any(raw);
      const node = this.resolve(raw);
      const found = YAML.isMap(node) ? ['object'] : YAML.isSeq(node) ? ['list'] : node ? scalarValue(node) : ['null'];
      const inside = where ? ` in ${where}` : '';
      if (found[0] === 'null') return null;
      const mismatch = (message) => this.problem(`${label}${inside} ${message}`, node);
      switch (type.kind) {
        case 'object': {
          if (found[0] !== 'object') return void mismatch(`must be a group of fields, not ${describe[found[0]] || 'a number'}`);
          return this.object(node, type.known, label, where);
        }
        case 'fields': {
          if (found[0] !== 'object') return void mismatch(`must be a group of fields, like {NAME: "value"}, not ${describe[found[0]] || 'a number'}`);
          return Object.fromEntries(this.entries(node).map(([key, , value]) => [key, type.of.kind === 'any'
            ? this.any(value) : this.read(value, type.of, `${label}.${key}`, where) ?? '']));
        }
        case 'list': {
          if (found[0] !== 'list') return void mismatch(`must be a list, like [${found[0] === 'text' ? found[1] : '…'}]`);
          return node.items.map((item, index) => {
            const of = type.of.kind === 'object' ? [`${label} ${index + 1}`, ''] : [`${label}, item ${index + 1},`, where];
            const value = this.read(item, type.of, ...of);
            return value === null && type.of.kind === 'text' ? '' : value;
          });
        }
        case 'text':
          if (found[0] === 'text') return found[1];
          if (found[0] === 'list' || found[0] === 'object') return void mismatch(`must be text, not ${describe[found[0]]}`);
          return void mismatch(`must be text: write it in quotes, like "${node.value}"`);
        case 'flag':
          return found[0] === 'flag' ? found[1] : void mismatch('must be true or false, without quotes');
        default: { // whole, number
          if (found[0] !== 'number') return void mismatch(`must be a number, not ${describe[found[0]] || 'infinity'}`);
          const fits = type.kind === 'number' || (Number.isInteger(found[1]) && Math.abs(found[1]) < 2 ** 63);
          return fits ? found[1] : void mismatch('must be a whole number');
        }
      }
    }

    /** Fields are matched without regard to case, like Go does; AkôFlow refuses unknown ones. */
    object(map, known, label, where) {
      const value = {}, nodes = {};
      const names = Object.keys(known);
      const activity = known === ACTIVITY.known ? this.entries(map).find(([key]) => key.toLowerCase() === 'name') : null;
      const named = activity && YAML.isScalar(this.resolve(activity[2])) ? `activity "${this.resolve(activity[2]).value}"` : label;
      const place = known === ACTIVITY.known ? named : where || (label === 'the workflow' || label === 'spec' ? '' : label);
      for (const [key, keyNode, raw] of this.entries(map).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0))) {
        const name = names.includes(key) ? key : names.find((n) => n.toLowerCase() === key.toLowerCase());
        if (!name) {
          const close = closest(key, names);
          this.problem(`AkôFlow doesn't know the field "${key}"${place ? ` in ${place}` : ''}.${close ? ` Did you mean "${close}"?` : ''}`, keyNode);
          continue;
        }
        const read = this.read(raw, known[name], name, place);
        if (read === null && name in value) continue; // the same field in two cases: null changes nothing
        value[name] = read;
        nodes[name] = raw || keyNode;
      }
      Object.defineProperty(value, 'nodes', { value: { ...nodes, self: map } });
      return value;
    }
  }

  /** The known field a mistyped one probably stands for. */
  function closest(key, names) {
    const wanted = key.toLowerCase().replace(/[^a-z]/g, '');
    if (!wanted) return null;
    return names.find((name) => name.toLowerCase().startsWith(wanted) || wanted.startsWith(name.toLowerCase()))
      || names.find((name) => distance(wanted, name.toLowerCase()) <= 2) || null;
  }

  function distance(a, b) {
    let row = Array.from({ length: b.length + 1 }, (_, i) => i);
    for (let i = 1; i <= a.length; i++) {
      const next = [i];
      for (let j = 1; j <= b.length; j++) next[j] = Math.min(row[j] + 1, next[j - 1] + 1, row[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1));
      row = next;
    }
    return row[b.length];
  }

  // ---------------------------------------------------------------- AkôFlow's own rules
  /** AkôFlow's identifier of a name: two names with the same one cannot live together. */
  function identifier(name) {
    return Array.from(name.trim().toLowerCase(), (c) => (/[\p{L}\p{Nd}-]/u.test(c) ? c : '-')).join('').replace(/^-+|-+$/g, '');
  }

  const DECIMAL = /^[-+]?([0-9]+\.?[0-9]*|\.[0-9]+)([eE][-+]?[0-9]+)?$/;

  function cpuCores(text) {
    if (!text) return 0.1;
    const number = text.endsWith('m') ? text.slice(0, -1) : text;
    if (!DECIMAL.test(number)) return null;
    return text.endsWith('m') ? Number(number) / 1000 : Number(number);
  }

  function memoryBytes(text) {
    if (!text) return DEFAULT_MEMORY;
    const unit = { Ki: 1024, Mi: MiB, Gi: 1024 * MiB }[text.slice(-2)];
    if (unit) return DECIMAL.test(text.slice(0, -2)) ? Math.trunc(Number(text.slice(0, -2)) * unit) : null;
    return /^[-+]?[0-9]+$/.test(text) ? Number(text) : null;
  }

  /** What is wrong with an activity's image source, or null. */
  function sourceProblem(source) {
    if (!source.type) return 'needs executable.source.type (for a container image: oci)';
    const needs = {
      catalog: () => source.origin || (source.artifactRef && source.artifactRef.id) ? null : 'artifactRef.id',
      oci: () => (source.reference ? null : 'reference (the image name)'),
      'local-container-image': () => (source.reference ? null : 'reference (the image name)'),
      build: () => (source.artifactBuildRef || source.origin ? null : 'artifactBuildRef'),
      'local-file': () => (source.path ? null : 'path'),
      'remote-file': () => (source.path && (source.environmentRef || source.resourceRef) ? null : 'path and environmentRef or resourceRef'),
      'object-storage': () => (source.uri ? null : 'uri'),
      http: () => (source.uri ? null : 'uri'),
    }[source.type];
    if (!needs) return `has an unknown executable.source.type "${source.type}" (for a container image: oci)`;
    const missing = needs();
    return missing ? `needs executable.source.${missing}` : null;
  }

  function retentionProblem(policy) {
    if (!policy || typeof policy !== 'object' || !['all', 'final', 'custom'].includes(policy.mode)) return 'fileRetention.mode must be all, final or custom';
    if (policy.mode !== 'custom') return null;
    const wrong = [...(policy.keep || []), ...(policy.exclude || [])].find((pattern) => typeof pattern !== 'string'
      || /[\\\0\r\n]/.test(pattern) || pattern.split('/').some((part) => part === '' || part === '.' || part === '..'));
    return wrong === undefined ? null : `fileRetention pattern "${wrong}" must be a path inside the workspace`;
  }

  function checkActivity(activity, spec, problem) {
    const { nodes } = activity, who = `activity "${activity.name}"`;
    for (const key of ['fileRetention', 'workflowFileRetention']) {
      const wrong = activity.metadata && key in activity.metadata ? retentionProblem(activity.metadata[key]) : null;
      if (wrong) problem(`${who}: ${wrong}`, nodes.metadata);
    }
    const cpu = cpuCores(activity.cpuLimit), memory = memoryBytes(activity.memoryLimit);
    if (cpu === null) problem(`cpuLimit "${activity.cpuLimit}" in ${who} isn't valid: write cores, like "0.5" or "2", or 250m`, nodes.cpuLimit);
    if (memory === null) problem(`memoryLimit "${activity.memoryLimit}" in ${who} isn't valid: AkôFlow takes Ki, Mi or Gi, like 512Mi or 2Gi`, nodes.memoryLimit);
    const command = activity.command || {};
    const entrypoint = command.entrypoint || (activity.run ? 'sh' : '');
    const image = activity.image || spec.image || '';
    const executable = command.executable || (image ? { source: { type: 'oci', reference: image } } : null);
    if (!activity.simulation && !entrypoint) problem(`${who} has nothing to run: it needs command.entrypoint or run`, nodes.self);
    else if (!activity.simulation && !executable) problem(`${who} has no image: it needs command.executable, or image`, nodes.self);
    if (executable) {
      const wrong = sourceProblem(executable.source || {});
      if (wrong) problem(`${who} ${wrong}`, nodes.command);
    }
    return {
      name: activity.name, id: identifier(activity.name), offset: nodes.self.range[0], dependsOn: activity.dependsOn || [],
      cpu, memoryBytes: memory, memoryGiven: Boolean(activity.memoryLimit || activity.simulation), entrypoint,
      arguments: command.entrypoint ? command.arguments || [] : activity.run ? ['-c', activity.run] : [],
      environment: command.environment || {}, expectedOutputs: activity.expectedOutputs || [],
      image: executable && executable.source ? executable.source.reference || executable.source.path || executable.source.uri || '' : '',
    };
  }

  function checkWorkflow(raw, problem) {
    const spec = raw.spec || {};
    const top = raw.nodes || {};
    if (!identifier(raw.name || '')) problem('the workflow needs a name with at least one letter or digit', top.name);
    if (!spec.namespace) problem('the workflow needs spec.namespace', spec.nodes && spec.nodes.self);
    const byName = new Map(), byId = new Map(), activities = [];
    for (const item of spec.activities || []) {
      const activity = item || {}, node = activity.nodes && (activity.nodes.name || activity.nodes.self);
      const id = identifier(activity.name || '');
      if (!id) {
        problem('every activity needs a name with at least one letter or digit', node || (spec.nodes && spec.nodes.activities));
        continue;
      }
      if (byName.has(activity.name)) problem(`two activities are called "${activity.name}"`, node);
      else if (byId.has(id)) problem(`the names "${byId.get(id)}" and "${activity.name}" are the same to AkôFlow (${id})`, node);
      byId.set(id, activity.name);
      byName.set(activity.name, activity);
      activities.push(checkActivity(activity, spec, problem));
    }
    for (const activity of activities) {
      const node = byName.get(activity.name).nodes.dependsOn;
      const seen = new Set();
      for (const before of activity.dependsOn) {
        if (!byName.has(before)) problem(`activity "${activity.name}" depends on "${before}", which isn't in the workflow`, node);
        else if (before === activity.name) problem(`activity "${activity.name}" depends on itself`, node);
        else if (seen.has(before)) problem(`activity "${activity.name}" lists "${before}" twice in dependsOn`, node);
        seen.add(before);
      }
    }
    const dependencies = [], seen = new Set();
    for (const item of spec.dataDependencies || []) {
      const { producerActivity: producer = '', consumerActivity: consumer = '', logicalName: name = '', sizeBytes: size = 0, nodes = {} } = item || {};
      const unknown = [producer, consumer].find((activity) => !byName.has(activity));
      const key = JSON.stringify([producer, consumer, name]);
      if (unknown !== undefined) problem(`data dependency "${name || ''}" refers to "${unknown || ''}", which isn't in the workflow`, nodes.self);
      else if (!name || !(size > 0)) problem(`the data dependency between "${producer}" and "${consumer}" needs a logicalName and a sizeBytes above 0`, nodes.self);
      else if (producer === consumer) problem(`activity "${producer}" can't have a data dependency on itself`, nodes.self);
      else if (seen.has(key)) problem(`the data dependency "${name}" between "${producer}" and "${consumer}" is listed twice`, nodes.self);
      seen.add(key);
      dependencies.push({ producer, consumer, name, size });
    }
    return {
      name: raw.name, id: identifier(raw.name || ''), namespace: spec.namespace, activities, dataDependencies: dependencies,
      content: raw, nodes: { name: top.name, activities: spec.nodes && spec.nodes.activities }, // for upload.js, to edit the text
    };
  }

  // ---------------------------------------------------------------- upload activities
  const DRIVERS = { s3: 's3', gs: 'gcs', file: 'local' };

  /** The uploader's settings of an activity, or null when it isn't an upload. */
  function uploadOf(activity) {
    const text = activity.environment.AKOFLOW_UPLOAD_CONFIG;
    if (activity.entrypoint.split('/').pop() !== 'akoflow-upload' && !text) return null;
    let config = {};
    try {
      const [document] = YAML.parseAllDocuments(text || '', { schema: 'failsafe' });
      if (document && document.contents && !document.errors.length) config = new Reader(document, []).any(document.contents) || {};
    } catch (error) {
      if (!(error instanceof Problem)) throw error;
    }
    if (typeof config !== 'object' || Array.isArray(config)) config = {};
    const words = activity.arguments.flatMap((word) => (word.startsWith('--') ? word.split(/=(.*)/s).slice(0, 2) : [word]));
    const uri = words[words.indexOf('--destination') + 1] || '';
    const given = words.includes('--destination') ? DRIVERS[uri.split('://')[0]] || 'local' : null;
    const section = (name) => (config[name] && typeof config[name] === 'object' ? config[name] : {});
    const driver = given || section('destination').driver || null;
    const { manifest = 'akoflow-upload-manifest.json', metadata_uploads: view = 'metadata_uploads.json' } = section('provenance');
    const leaves = words.includes('--dry-run') ? [manifest.replace(/\.json$/, '.plan.json')] : [manifest, view].filter(Boolean);
    if (driver === 'dataverse' && !words.includes('--dry-run') && !section('destination').dataset_pid) {
      leaves.push(`${section('transfer').state_dir || '.akoflow-upload-state'}/dataverse-dataset.json`);
    }
    return { driver, zip: section('packaging').archive === 'zip', config, leaves };
  }

  /** Every activity before the given ones, them included. */
  function upTo(workflow, names) {
    const byName = new Map(workflow.activities.map((a) => [a.name, a]));
    const found = new Set(), next = names.filter((name) => byName.has(name));
    while (next.length) {
      const name = next.pop();
      if (found.has(name)) continue;
      found.add(name);
      next.push(...byName.get(name).dependsOn);
    }
    return found;
  }

  /** The first two uploads whose files clash when an activity starts after `names`, or null.
      AkôFlow merges the whole folders of the activities before it and refuses to start it when
      two of them hold the same file with different content; every upload writes its own. */
  function uploadClash(workflow, names) {
    const byName = new Map(workflow.activities.map((a) => [a.name, a]));
    const left = new Map(); // activity -> {file: the upload that wrote it last}
    const filesAfter = (name) => {
      if (left.has(name)) return left.get(name);
      left.set(name, {}); // also ends the recursion in a cycle
      const activity = byName.get(name), files = Object.assign({}, ...activity.dependsOn.map(filesAfter));
      if (activity.upload) for (const file of activity.upload.leaves) files[file] = name;
      left.set(name, files);
      return files;
    };
    const writers = {};
    for (const name of names) {
      for (const [file, writer] of Object.entries(filesAfter(name))) {
        if (writers[file] && writers[file] !== writer) return { file, uploads: [writers[file], writer] };
        writers[file] = writer;
      }
    }
    return null;
  }

  /** One chain of activities that wait for each other, or null. */
  function cycle(activities) {
    const byName = new Map(activities.map((a) => [a.name, a])), state = new Map(), trail = [];
    const visit = (name) => {
      if (state.get(name) === 'done') return null;
      if (state.has(name)) return [...trail.slice(trail.indexOf(name)), name];
      state.set(name, 'open');
      trail.push(name);
      for (const before of byName.get(name).dependsOn) {
        const found = visit(before);
        if (found) return found;
      }
      trail.pop();
      state.set(name, 'done');
      return null;
    };
    for (const { name } of activities) {
      const found = visit(name);
      if (found) return found;
    }
    return null;
  }

  /** What AkôFlow imports but the person should know. */
  function check(workflow, warn) {
    const loop = cycle(workflow.activities);
    if (loop) warn(`these activities wait for each other, so AkôFlow can't run them: ${loop.join(' → ')}`, workflow.activities.find((a) => a.name === loop[0]));
    for (const activity of workflow.activities) {
      if (activity.memoryGiven === false) {
        warn(`activity "${activity.name}" has no memoryLimit, so AkôFlow gives it 16 MiB: most programs fail with exit code 137`, activity);
      }
      const clash = loop ? null : uploadClash(workflow, activity.dependsOn);
      if (clash) {
        const [first, second] = clash.uploads;
        warn(`"${activity.name}" can't start after both "${first}" and "${second}": each upload leaves its own ${clash.file}, and AkôFlow refuses to merge them`, activity);
      }
    }
  }

  // ---------------------------------------------------------------- the whole file
  /** Where a line starts with a tab outside texts, [ ] and { }, or -1: yaml.v3 refuses it there, even on an empty line.
      (It allows one rare place more: deeper than an unquoted value, on the empty lines right after it.) */
  function tabAsIndent(document, text) {
    const inside = [];
    const visit = (node) => {
      if (!node || !node.range) return;
      if (node.flow || !node.items) inside.push(node.range);
      else for (const item of node.items) [item.key, item.value, item].forEach(visit);
    };
    visit(document && document.contents);
    let next = 0; // both the tabs and the ranges come in the order of the text
    for (const { index, 0: indent } of text.matchAll(/^ *\t/gm)) {
      const tab = index + indent.length - 1;
      while (next < inside.length && inside[next][1] <= tab) next++;
      if (next === inside.length || inside[next][0] > tab) return tab;
    }
    return -1;
  }

  /** Reads a workflow. `problems` is empty exactly when AkôFlow would import it; `warnings` are
      things it accepts but that go wrong later. */
  function readWorkflow(text) {
    const problems = [], warnings = [];
    // yaml.v3 also ends lines at these characters. Replaced one for one, so places in the text stay the same.
    // (Inside quotes it keeps the last two, where this shows a space; what is accepted is the same.)
    const lines = text.replace(/\r(?!\n)|[\u0085\u2028\u2029]/g, '\n');
    const [document, second] = YAML.parseAllDocuments(lines, { schema: 'failsafe', strict: false });
    let workflow = { activities: [], dataDependencies: [] };
    const [error] = (document && document.errors) || [];
    const end = second && second.contents ? second.contents.range[0] : lines.length; // AkôFlow looks no further
    const tab = error ? -1 : tabAsIndent(document, lines.slice(0, end));
    if (error) {
      problems.push({ message: `this isn't valid YAML: ${error.message.split(' at line ')[0]}`, offset: error.pos[0] });
    } else if (tab >= 0) {
      problems.push({ message: 'this line starts with a tab, which AkôFlow refuses here: use spaces', offset: tab });
    } else {
      const reader = new Reader(document, problems);
      try {
        const raw = document && document.contents ? reader.read(document.contents, WORKFLOW, 'the workflow', '') : null;
        if (!problems.length) workflow = checkWorkflow(raw || {}, (message, node) => reader.problem(message, node));
      } catch (error) {
        if (!(error instanceof Problem)) throw error;
        reader.problem(error.message, error.node);
      }
    }
    if (!problems.length) {
      for (const activity of workflow.activities) activity.upload = uploadOf(activity);
      check(workflow, (message, activity) => warnings.push({ message, offset: activity.offset, activity: activity.name }));
      if (second) {
        const offset = document.range[2];
        warnings.push({ message: `AkôFlow only reads the part before "---" on line ${lineAt(text, offset)}`, offset });
      }
    }
    const placed = (items) => items.sort((a, b) => a.offset - b.offset).map(({ offset, ...item }) => ({ ...item, line: lineAt(text, offset) }));
    return { ...workflow, problems: placed(problems), warnings: placed(warnings) };
  }

  const lineAt = (text, offset) => text.slice(0, offset).split('\n').length;

  return { readWorkflow, identifier, upTo, uploadClash };
});
