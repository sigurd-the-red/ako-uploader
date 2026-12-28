/* The upload form: what each destination needs, how its answers are checked, the activity they
   become (settings: ../README.md, "Configuration") and where that activity goes in the file. */
(function (root, factory) {
  if (typeof module === 'object' && module.exports) module.exports = factory(require('./vendor/yaml.js'), require('./workflow.js'));
  else root.AkoUpload = factory(root.YAML, root.AkoWorkflow);
})(typeof self !== 'undefined' ? self : this, function (YAML, workflows) {
  'use strict';

  const { readWorkflow, identifier, upTo, uploadClash } = workflows;

  const IMAGE = 'akoflow-uploader:local';
  const HUB_ADDRESS = 'http://host.docker.internal:8787';
  const MASK = '••••••••';
  const NEEDED = 'This is needed';

  // ---------------------------------------------------------------- checks of single answers
  const address = (example) => (value) => {
    let url = null;
    try {
      url = new URL(value);
    } catch { /* not an address */ }
    if (!url || !/^https?:$/.test(url.protocol)) return `Start with http:// or https://, like ${example}`;
    if (url.username || url.password) return 'Leave user names and passwords out of the address';
    if (url.search || url.hash) return `Give only the address of the site, like ${example}`;
    return /^(localhost|127\..*|0\.0\.0\.0|\[::1\])$/.test(url.hostname)
      ? 'An activity runs in a container, where localhost is the container itself. Use host.docker.internal instead.' : null;
  };
  const pattern = (expression, message) => (value) => (expression.test(value) ? null : message);

  const VARIABLES = ['workflow_id', 'workflow_version', 'run_id', 'activity_id', 'upload_id', 'date'];
  const AVAILABLE = ['workflow_id', 'upload_id', 'date']; // the others need AkôFlow to pass them on
  function folder(value) {
    for (const [, names] of value.matchAll(/\{([a-z_|]+)\}/g)) {
      const unknown = names.split('|').find((name) => !VARIABLES.includes(name));
      if (unknown !== undefined) return `{${unknown}} means nothing here. You can use {upload_id}, {workflow_id} and {date}.`;
      if (!names.split('|').some((name) => AVAILABLE.includes(name))) return `AkôFlow doesn't tell activities their ${names} yet. Use {upload_id} instead.`;
    }
    return value.includes('\\') || value.split('/').some((part) => ['', '.', '..'].includes(part)) ? 'Write it like results/{upload_id}' : null;
  }
  const DATAVERSE_FOLDER = 'Dataverse only takes letters, digits, spaces and _ - . in folder names';
  const dataverseFolder = (path) => (/^[\p{L}\p{N}_\-. /]*$/u.test(path) ? null : DATAVERSE_FOLDER);

  function serviceAccount(value) {
    let key = null;
    try {
      key = JSON.parse(value);
    } catch { /* not JSON */ }
    if (!key || key.type !== 'service_account') return 'This isn\'t the JSON key file that Google gives for a service account';
    const missing = ['client_email', 'private_key', 'token_uri', 'project_id'].find((name) => !key[name]);
    return missing ? `This key has no ${missing}: download it again from Google` : null;
  }

  const trimSlashes = (value) => value.replace(/^\/+|\/+$/g, '');
  const trimEnd = (value) => value.replace(/\/+$/, '');

  // ---------------------------------------------------------------- what each destination needs
  const FOLDER = {
    key: 'folder', label: 'Folder', optional: true, clean: trimSlashes, check: folder, initial: '{workflow_id}/{upload_id}',
    hint: '{upload_id} gives every run its own folder. Without it, a run whose files changed fails: stored files are never replaced.',
  };
  const LOCAL_ADDRESS = 'host.docker.internal is this computer, as an activity sees it.';
  const FIELDS = {
    s3: [
      { key: 'service', label: 'Service', choices: [['amazon', 'Amazon S3'], ['other', 'S3-compatible (Silo, MinIO…)']] },
      { key: 'endpoint', label: 'Address', example: 'http://host.docker.internal:9000', hint: `${LOCAL_ADDRESS} Silo takes files at port 9000; port 9001 is only its web page.`, when: (v) => v.service === 'other',
        clean: trimEnd, check: address('http://host.docker.internal:9000') },
      { key: 'region', label: 'Region', example: 'us-east-1', optional: (v) => v.service === 'other', check: pattern(/^[a-z0-9]+(-[a-z0-9]+)*$/, 'Write it like us-east-1') },
      { key: 'bucket', label: 'Bucket', hint: 'It must exist already.',
        check: pattern(/^[A-Za-z0-9][A-Za-z0-9._-]{1,253}[A-Za-z0-9]$/, 'Give only its name (3 or more letters, digits, dots and hyphens), without s3:// or folders') },
      FOLDER,
      { key: 'accessKey', label: 'Access key ID' },
      { key: 'secretKey', label: 'Secret access key', secret: true },
      { key: 'sessionToken', label: 'Session token', secret: true, when: (v) => v.accessKey.startsWith('ASIA'),
        hint: 'Keys that start with ASIA are temporary: they need this token and stop working after some hours.' },
    ],
    gcs: [
      { key: 'service', label: 'Service', choices: [['google', 'Google Cloud'], ['emulator', 'Test server (fake-gcs-server)']] },
      { key: 'endpoint', label: 'Address', example: 'http://host.docker.internal:4443', hint: LOCAL_ADDRESS, when: (v) => v.service === 'emulator',
        clean: trimEnd, check: address('http://host.docker.internal:4443') },
      { key: 'bucket', label: 'Bucket', hint: 'It must exist already.', // a test server creates it
        check: pattern(/^[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]$/, 'Give only its name (3 or more lowercase letters, digits, dots, _ and -), without gs:// or folders') },
      FOLDER,
      { key: 'key', label: 'Key of a service account', file: '.json', secret: true, when: (v) => v.service === 'google', check: serviceAccount,
        hint: 'The JSON file that Google Cloud gives when you create a key for a service account.' },
    ],
    dataverse: [
      { key: 'url', label: 'Address', example: 'https://demo.dataverse.org', clean: trimEnd, check: address('https://demo.dataverse.org') },
      { key: 'token', label: 'API token', secret: true, hint: 'In Dataverse, open the menu with your name and choose API Token.',
        check: (value) => (/^PASTE-/.test(value) ? 'Paste your own API token' : null) },
      { key: 'dataset', label: 'Dataset', choices: [['new', 'Create one in every run'], ['existing', 'Add to an existing one']] },
      { key: 'pid', label: 'Persistent identifier', example: 'doi:10.70122/FK2/ABCDEF', when: (v) => v.dataset === 'existing',
        clean: (value) => value.replace(/^https?:\/\/(dx\.)?doi\.org\//i, '').replace(/^10\./, 'doi:10.'),
        check: pattern(/^(doi|hdl|perma):\S+$/, 'Write it like doi:10.70122/FK2/ABCDEF') },
      { ...FOLDER, initial: '{upload_id}', when: (v) => v.dataset === 'existing', check: (value) => folder(value) || dataverseFolder(value.replace(/\{[a-z_|]+\}/g, '')) },
      { key: 'collection', label: 'Collection', example: 'my-collection', when: (v) => v.dataset === 'new', hint: 'Its short name: the last part of its address, …/dataverse/my-collection.' },
      { key: 'title', label: 'Title', when: (v) => v.dataset === 'new', hint: 'Each run adds its own number to the title.' },
      { key: 'author', label: 'Author', when: (v) => v.dataset === 'new' },
      { key: 'affiliation', label: 'Affiliation of the author', optional: true, when: (v) => v.dataset === 'new' },
      { key: 'contactName', label: 'Contact', when: (v) => v.dataset === 'new' },
      { key: 'contactEmail', label: 'E-mail of the contact', when: (v) => v.dataset === 'new', hint: 'Dataverse sends questions about the dataset here.',
        check: pattern(/^[^\s@]+@[^\s@]+\.[^\s@]+$/, 'This isn\'t an e-mail address') },
      { key: 'description', label: 'Description', lines: true, when: (v) => v.dataset === 'new' },
    ],
  };

  const DRIVERS = Object.keys(FIELDS);

  /** The answers for the chosen destination, without stray spaces and slashes. */
  function answers(upload) {
    const given = upload[upload.driver];
    return Object.fromEntries(FIELDS[upload.driver].map(({ key, clean = (value) => value }) => [key, clean((given[key] || '').trim())]));
  }

  const isShown = (field, values) => !field.when || field.when(values);

  function checkField(field, value, values) {
    if (field.choices) return null;
    if (!value) return (typeof field.optional === 'function' ? field.optional(values) : field.optional) ? null : NEEDED;
    if ((field.lines ? /[\0-\x08\x0b\x0c\x0e-\x1f]/ : /[\0-\x08\n-\x1f]/).test(field.file ? '' : value) || /\p{Cs}/u.test(value)) {
      return 'It has an invisible character that can\'t be saved. Type it again.';
    }
    return field.check ? field.check(value) : null;
  }

  // ---------------------------------------------------------------- choosing files
  const cleanPath = (entry) => entry.trim().replaceAll('\\', '/').replace(/^(\.\/)+/, '').replace(/\/+$/, '');
  const isPattern = (path) => /[*?]/.test(path);
  const literalBrackets = (path) => path.replaceAll('[', '[[]'); // the uploader reads [ab] as "a or b"

  function checkPaths(paths, upload) {
    for (const entry of paths) {
      const path = cleanPath(entry);
      if (/^[A-Za-z]:/.test(path) || /[\0-\x1f\p{Cs}]/u.test(path) || path.split('/').some((part) => ['', '.', '..'].includes(part))) {
        return `"${entry}" must be a path inside the workspace, like output/results.csv`;
      }
      if (upload.driver !== 'dataverse') continue;
      if (/\.zip$/i.test(path)) return `Dataverse unpacks .zip files, so it can't store "${entry}"`;
      if (!isPattern(path) && dataverseFolder(path.split('/').slice(0, -1).join('/'))) return `${DATAVERSE_FOLDER}: "${entry}"`;
    }
    return null;
  }

  /** The files known to exist after the given activities: [{file, by}], by the activity that names them. */
  function filesBefore(workflow, after) {
    const before = upTo(workflow, after), found = new Map();
    const add = (names, by) => {
      for (const name of Array.isArray(names) ? names : []) {
        const path = typeof name === 'string' ? cleanPath(name) : '';
        if (path && !found.has(path)) found.set(path, by);
      }
    };
    for (const { name, upload, expectedOutputs } of workflow.activities) if (before.has(name) && !upload) add(expectedOutputs, name);
    for (const { producer, name } of workflow.dataDependencies) if (before.has(producer)) add([name], producer);
    for (const { name, upload, dependsOn } of workflow.activities) {
      if (!upload || !dependsOn.every((other) => before.has(other))) continue;
      add(group(upload.config.selection).files, name);
      add(group(upload.config.selection).include, name);
    }
    return [...found].map(([file, by]) => ({ file, by }));
  }

  /** `selection` of the uploader's settings; undefined selects everything. */
  function selection(upload, workflow) {
    const before = upTo(workflow, upload.after);
    const chosen = upload.everything ? [] : upload.files.map(cleanPath);
    const files = chosen.filter((path) => !/[*?[]/.test(path));
    const include = chosen.filter((path) => /[*?[]/.test(path)).map(literalBrackets);
    const exclude = upload.everything ? upload.exclude.map(cleanPath) : [];
    if (upload.everything || include.length) { // what earlier uploads wrote about themselves isn't data
      const written = workflow.activities.filter((a) => a.upload && before.has(a.name)).flatMap((a) => a.upload.leaves);
      exclude.push(...written.filter((file) => !file.includes('/') && file !== 'metadata_uploads.json' && !files.includes(file)));
    }
    const rules = { files, include, exclude: [...new Set(exclude)].map(literalBrackets) };
    const used = Object.entries(rules).filter(([, paths]) => paths.length);
    return used.length ? Object.fromEntries(used) : undefined;
  }

  // ---------------------------------------------------------------- a new form
  const text = (value) => (typeof value === 'string' ? value : '');
  const group = (value) => (value && typeof value === 'object' && !Array.isArray(value) ? value : {});

  function suggestName(workflow, driver, others = []) {
    const taken = new Set([...workflow.activities, ...others].map((activity) => identifier(activity.name)));
    for (let number = 1; ; number++) {
      const name = `upload-to-${driver}${number > 1 ? `-${number}` : ''}`;
      if (!taken.has(name)) return name;
    }
  }

  /** The activities that nothing but uploads waits for. */
  function finalActivities(workflow) {
    const work = workflow.activities.filter((activity) => !activity.upload);
    const needed = new Set(work.flatMap((activity) => [...upTo(workflow, activity.dependsOn)]));
    return work.map((activity) => activity.name).filter((name) => !needed.has(name));
  }

  /** What an upload that is already in the workflow says about each destination. */
  const KNOWN = {
    s3: ({ environment }, destination) => {
      const endpoint = text(destination.endpoint_url) || text(environment.AWS_ENDPOINT_URL);
      return { service: endpoint ? 'other' : 'amazon', endpoint, region: text(destination.region) || text(environment.AWS_DEFAULT_REGION) || text(environment.AWS_REGION),
        bucket: text(destination.bucket), accessKey: text(environment.AWS_ACCESS_KEY_ID), secretKey: text(environment.AWS_SECRET_ACCESS_KEY),
        sessionToken: text(environment.AWS_SESSION_TOKEN) };
    },
    gcs: ({ environment }, destination) => {
      const endpoint = text(destination.emulator_host) || text(environment.GCS_EMULATOR_HOST);
      return { service: endpoint ? 'emulator' : 'google', endpoint, bucket: text(destination.bucket),
        key: text(environment.GCS_CREDENTIALS_JSON) || fromBase64(text(environment.GCS_CREDENTIALS_B64)) };
    },
    dataverse: ({ environment }, destination) => {
      const dataset = group(destination.create_dataset);
      const [author, contact] = [dataset.authors, dataset.contacts].map((people) => group(Array.isArray(people) ? people[0] : null));
      const token = text(environment.DATAVERSE_API_TOKEN);
      return { url: text(destination.base_url), token: /^PASTE-/.test(token) ? '' : token, dataset: destination.dataset_pid ? 'existing' : 'new',
        pid: text(destination.dataset_pid), collection: text(dataset.dataverse), author: text(author.name), affiliation: text(author.affiliation),
        contactName: text(contact.name), contactEmail: text(contact.email) };
    },
  };

  /** A form filled in with what the workflow's own uploads already say. */
  function newUpload(workflow, { driver = 's3', after, others = [] } = {}) {
    const uploads = workflow.activities.filter((activity) => activity.upload);
    const last = uploads.at(-1), hub = last ? group(last.upload.config.hub) : { url: HUB_ADDRESS };
    const form = {
      name: suggestName(workflow, driver, others), after: after || finalActivities(workflow), zip: false, driver,
      everything: true, files: [], exclude: [],
      hub: !text(hub.url) ? 'off' : hub.reuse === false ? 'register' : 'reuse', hubUrl: text(hub.url) || HUB_ADDRESS,
      image: (last && last.image) || IMAGE,
    };
    for (const name of DRIVERS) {
      const known = uploads.filter((activity) => activity.upload.driver === name).at(-1);
      const initial = FIELDS[name].map((field) => [field.key, field.initial || (field.choices ? field.choices[0][0] : '')]);
      form[name] = { ...Object.fromEntries(initial), ...(known && KNOWN[name](known, group(known.upload.config.destination))) };
    }
    return form;
  }

  // ---------------------------------------------------------------- checking the form
  function checkName(name, workflow, others) {
    if (!name) return 'Give the activity a name';
    if (!/^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$/i.test(name)) return 'Use letters, digits and hyphens, like upload-to-s3';
    const taken = [...workflow.activities, ...others].find((activity) => identifier(activity.name) === identifier(name));
    return taken ? `The workflow already has an activity called "${taken.name}"` : null;
  }

  function checkAfter(after, workflow) {
    if (!after.length) return 'Choose what the upload waits for';
    const clash = uploadClash(workflow, after);
    return clash && `AkôFlow can't start an activity after both "${clash.uploads[0]}" and "${clash.uploads[1]}": each leaves its own ${clash.file}`;
  }

  /** {field: what is wrong with it}; empty when the activity can be added. `others` are the uploads added besides this one. */
  function checkUpload(upload, workflow, others = []) {
    const problems = {};
    const say = (field, message) => {
      if (message) problems[field] = message;
    };
    say('name', checkName(upload.name.trim(), workflow, others));
    say('after', checkAfter(upload.after, workflow));
    if (upload.zip && upload.driver === 'dataverse') say('zip', 'Dataverse unpacks .zip files, so it can\'t store a zipped upload. Choose a normal upload.');
    const values = answers(upload);
    for (const field of FIELDS[upload.driver]) if (isShown(field, values)) say(`${upload.driver}.${field.key}`, checkField(field, values[field.key], values));
    if (!upload.everything) say('files', upload.files.length ? checkPaths(upload.files, upload) : 'Choose at least one file');
    else say('exclude', checkPaths(upload.exclude, { ...upload, driver: '' }));
    if (upload.hub !== 'off') say('hubUrl', checkField({ check: address(HUB_ADDRESS) }, trimEnd(upload.hubUrl.trim())));
    return problems;
  }

  /** Part of the workflow's text without the secrets of its activities, to show it on the screen. */
  function hideSecrets(part, workflow) {
    const secrets = workflow.activities.flatMap(({ environment }) => Object.entries(environment))
      .filter(([name]) => /SECRET|TOKEN|PASSW|CREDENTIAL|PRIVATE/i.test(name))
      .flatMap(([, value]) => value.split('\n').map((line) => line.trim())).filter(Boolean);
    return secrets.sort((a, b) => b.length - a.length)
      .reduce((shown, secret) => shown.replaceAll(secret, MASK).replaceAll(quote(secret).slice(1, -1), MASK), part);
  }

  // ---------------------------------------------------------------- the activity
  const toBase64 = (value) => btoa(String.fromCharCode(...new TextEncoder().encode(value)));
  const fromBase64 = (value) => {
    try {
      return new TextDecoder().decode(Uint8Array.from(atob(value), (c) => c.charCodeAt(0)));
    } catch {
      return '';
    }
  };
  /** Only the fields that have a value. */
  const given = (fields) => Object.fromEntries(Object.entries(fields).filter(([, value]) => value !== '' && value !== undefined));

  const CREDENTIALS = {
    s3: (v) => given({ AWS_ACCESS_KEY_ID: v.accessKey, AWS_SECRET_ACCESS_KEY: v.secretKey, AWS_SESSION_TOKEN: v.accessKey.startsWith('ASIA') ? v.sessionToken : '',
      AWS_ENDPOINT_URL: v.service === 'other' ? v.endpoint : '', AWS_DEFAULT_REGION: v.region || 'us-east-1' }),
    gcs: (v) => (v.service === 'emulator' ? { GCS_EMULATOR_HOST: v.endpoint }
      : { GCS_CREDENTIALS_B64: toBase64(JSON.stringify(JSON.parse(v.key))) }),
    dataverse: (v) => ({ DATAVERSE_API_TOKEN: v.token }),
  };
  const DESTINATION = {
    s3: (v) => given({ driver: 's3', bucket: v.bucket, prefix: v.folder }),
    gcs: (v) => given({ driver: 'gcs', bucket: v.bucket, prefix: v.folder }),
    dataverse: (v) => given({ driver: 'dataverse', base_url: v.url, publish: false, // publishing gives a permanent DOI: never by itself
      ...(v.dataset === 'existing' ? { dataset_pid: v.pid, prefix: v.folder } : { create_dataset: {
        dataverse: v.collection, title: v.title, authors: [given({ name: v.author, affiliation: v.affiliation })],
        contacts: [{ name: v.contactName, email: v.contactEmail }], description: v.description } }) }),
  };

  /** A name for the hub, which keeps the uploads of one workflow together and only takes plain letters. */
  function workflowId(workflow, name) {
    const used = workflow.activities.map(({ upload }) => (upload ? text(group(upload.config.provenance).workflow_id) : '')).filter(Boolean);
    const plain = identifier(name.normalize('NFKD').replace(/\p{M}/gu, '')).replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
    return used.at(-1) || plain.slice(0, 100) || 'workflow';
  }

  function buildActivity(upload, workflow, id) {
    const values = answers(upload), name = upload.name.trim();
    const settings = given({
      destination: DESTINATION[upload.driver](values),
      selection: selection(upload, workflow),
      packaging: upload.zip ? { archive: 'zip', compression: 'auto', name: id.replace(/[^A-Za-z0-9._-]/g, '-') } : undefined,
      transfer: { state_dir: `.akoflow-upload-state/${name}` },
      provenance: { manifest: `${name}-manifest.json`, workflow_id: id, activity_name: name },
      hub: upload.hub === 'off' ? undefined : { url: trimEnd(upload.hubUrl.trim()), ...(upload.hub === 'register' && { reuse: false }) },
    });
    return {
      name, cpuLimit: '1', memoryLimit: '512Mi', dependsOn: upload.after, expectedOutputs: [`${name}-manifest.json`],
      command: {
        entrypoint: 'akoflow-upload',
        environment: { ...CREDENTIALS[upload.driver](values), AKOFLOW_UPLOAD_CONFIG: `${yaml(settings).join('\n')}\n` },
        executable: { delivery: { strategy: 'auto' }, source: { type: 'oci', reference: upload.image } },
      },
    };
  }

  // ---------------------------------------------------------------- writing YAML
  // Without quotes only what no YAML reader can take for something else.
  const PLAIN = /^\.?[a-z](?:[\w./-]|[ :](?=[\w./-]))*$/i, RESERVED = /^(y|n|yes|no|on|off|true|false|null|\.inf|\.nan)$/i;
  const escapeInvisible = (json) => json.replace(/[\x7f-\x9f\u2028\u2029\ufeff\ufffe\uffff]/g, (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, '0')}`);
  const quote = (value) => escapeInvisible(JSON.stringify(value));
  const scalar = (value) => (typeof value !== 'string' || (PLAIN.test(value) && !RESERVED.test(value)) ? String(value) : quote(value));

  /** The lines of a group of fields or a list. Text that ends in a line break is written as it is, below "|". */
  function yaml(value) {
    const indented = (lines) => lines.map((line) => `  ${line}`);
    if (Array.isArray(value)) {
      return value.flatMap((item) => (typeof item === 'object' ? indented(yaml(item)).map((line, i) => (i ? line : `-${line.slice(1)}`)) : [`- ${scalar(item)}`]));
    }
    return Object.entries(value).flatMap(([key, item]) => {
      if (typeof item === 'object') return [`${key}:`, ...indented(yaml(item))];
      if (typeof item === 'string' && item.endsWith('\n')) return [`${key}: |`, ...indented(item.trimEnd().split('\n'))];
      return [`${key}: ${scalar(item)}`];
    });
  }

  /** Where the activities go, and their text: {start, end, text}. `spaced` puts an empty line before each. */
  function insertion(source, list, activities, lineBreak, spaced) {
    const last = list.items.at(-1), lineOf = (offset) => source.lastIndexOf('\n', offset - 1) + 1;
    let at = last.range[1];
    if (list.flow) { // [...], also in JSON
      const indent = source.slice(lineOf(last.range[0]), last.range[0]), ownLine = /^[ \t]*$/.test(indent);
      const json = activities.map((activity) => escapeInvisible(JSON.stringify(activity, null, 2)).replace(/\n( *)/g, ownLine ? `${lineBreak}${indent}$1` : ' '));
      return { start: at, end: at, text: json.map((activity) => `,${ownLine ? lineBreak + indent : ' '}${activity}`).join('') };
    }
    const column = list.range[0] - lineOf(list.range[0]), nextLine = (offset) => source.indexOf('\n', offset) + 1;
    if (source[at - 1] !== '\n') at = nextLine(at);
    for (;;) { // comments that belong to the last activity stay with it
      const [, indent] = /^([ \t]*)#/.exec(source.slice(at, nextLine(at))) || [];
      if (indent === undefined || indent.length <= column) break;
      at = nextLine(at);
    }
    const lines = activities.flatMap((activity) => [...(spaced ? [''] : []), ...yaml([activity]).map((line) => ' '.repeat(column) + line)]);
    return { start: at, end: at, text: lines.map((line) => line + lineBreak).join('') };
  }

  const same = (a, b) => a === b || Boolean(a && b && typeof a === 'object' && typeof b === 'object' && Array.isArray(a) === Array.isArray(b)
    && Object.keys(a).length === Object.keys(b).length && Object.keys(a).every((key) => same(a[key], b[key])));

  /** The workflow with the uploads added and a new name; everything else stays exactly as it is written.
      Gives {text, added}, where `added` holds the {start, end} of each new part of the text. */
  function modify(original, uploads, name) {
    const lineBreak = original.includes('\r\n') ? '\r\n' : '\n', complete = original.endsWith('\n');
    const source = complete ? original : original + lineBreak;
    const workflow = readWorkflow(source);
    if (workflow.problems.length) throw new Error(`AkôFlow would refuse this workflow: ${workflow.problems[0].message}`);
    const { activities: list, name: title } = workflow.nodes, { spec } = workflow.content;
    if (!workflow.activities.length) throw new Error('This workflow has no activities, so there is nothing to upload yet');
    if (!YAML.isSeq(list)) throw new Error('The list of activities is an alias (*), so nothing can be added to it');

    const id = workflowId(workflow, name);
    const activities = uploads.map((upload) => buildActivity(upload, workflow, id));
    const expected = { ...workflow.content, name, spec: { ...spec, activities: [...spec.activities, ...activities] } };
    const [start, end] = title.range;
    const rename = { start, end, text: (title.type === 'QUOTE_DOUBLE' ? quote(name) : scalar(name)) + (source[end - 1] === '\n' ? lineBreak : '') };
    const above = source.slice(0, source.lastIndexOf('\n', list.items.at(-1).range[0]) + 1);
    const apart = list.items.length > 1 && /\n[ \t]*\r?\n([ \t]*#[^\n]*\n)*$/.test(above); // activities have empty lines between them
    for (const spaced of apart ? [true, false] : [false]) {
      const edits = [insertion(source, list, activities, lineBreak, spaced), ...(name === workflow.name ? [] : [rename])];
      const added = [];
      let text = '', done = 0;
      for (const edit of edits.sort((a, b) => a.start - b.start)) {
        text += source.slice(done, edit.start);
        added.push({ start: text.length, end: text.length + edit.text.length });
        text += edit.text;
        done = edit.end;
      }
      text += source.slice(done);
      const result = readWorkflow(text);
      if (!result.problems.length && same(result.content, expected)) return { text: complete ? text : text.slice(0, -lineBreak.length), added };
    }
    throw new Error('The upload couldn\'t be added without changing something else in this file');
  }

  const addUploads = (original, uploads, name) => modify(original, uploads, name).text;

  /** AkôFlow refuses a workflow whose name it already has. */
  function newName(name) {
    const [, base, number] = /^(.*-with-upload)(?:-(\d+))?$/s.exec(name) || [];
    return base ? `${base}-${Number(number || 1) + 1}` : `${name}-with-upload`;
  }

  return { FIELDS, newUpload, suggestName, checkUpload, isShown, answers, modify, addUploads, cleanPath, filesBefore, newName, hideSecrets, MASK };
});
