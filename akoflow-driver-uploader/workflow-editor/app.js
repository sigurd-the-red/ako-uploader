/* The page: opens a workflow, draws it and adds uploads to it. Nothing leaves the browser. */
(function () {
  'use strict';

  const { readWorkflow, identifier } = AkoWorkflow;
  const { FIELDS, newUpload, suggestName, checkUpload, isShown, answers, modify, cleanPath, filesBefore, newName, hideSecrets, MASK } = AkoUpload;
  const MAX_FILE = 5 * 1024 * 1024;
  const DESTINATIONS = { dataverse: 'Dataverse', gcs: 'Google Cloud Storage', s3: 'S3' };
  const SHORT = { s3: 'S3', gcs: 'GCS', dataverse: 'Dataverse', local: 'folder' };

  const state = {};
  const main = document.querySelector('main');

  function start(problem = '', source = '') {
    Object.assign(state, {
      source, problem,      // the text that was opened, and why it could not be used
      workflow: null,       // what it says
      file: '',
      uploads: [],          // the forms of the uploads added to it
      name: '',             // the name of the new workflow
      result: null,         // {text, added, workflow} once there are uploads
      selected: null, find: '',
      form: null,           // the upload that is being filled in
      editing: null,        // its place in `uploads`, if it was added before
      tried: false,         // whether what is missing in the form is shown
      saved: true,
    });
  }

  // ---------------------------------------------------------------- building the page
  /** h('button', {class: 'primary', onclick: save}, 'Save') */
  function h(tag, attributes = {}, ...children) {
    const element = document.createElement(tag);
    for (const [name, value] of Object.entries(attributes)) {
      if (name.startsWith('on')) element.addEventListener(name.slice(2), value);
      else if (name === 'value' && tag !== 'button') element.value = value;
      else if (value !== false && value !== undefined) element.setAttribute(name, value === true ? '' : value);
    }
    element.append(...children.flat(Infinity).filter((child) => child || child === 0));
    return element;
  }
  function svg(tag, attributes, ...children) {
    const element = document.createElementNS('http://www.w3.org/2000/svg', tag);
    for (const [name, value] of Object.entries(attributes)) element.setAttribute(name, value);
    element.append(...children);
    return element;
  }
  const button = (text, onclick, attributes = {}) => h('button', { type: 'button', onclick, ...attributes }, text);

  function render() {
    view = null;
    main.replaceChildren(...(state.workflow ? workflowView() : startView()));
  }

  // ---------------------------------------------------------------- opening a file
  const mayLeave = () => state.saved || window.confirm('The new workflow isn\'t downloaded yet. Open another one anyway?');

  function open(text, file = '') {
    const workflow = readWorkflow(text);
    start('', text);
    if (workflow.problems.length) state.problem = workflow.problems;
    else Object.assign(state, { workflow, file, name: newName(workflow.name) });
    render();
    if (state.workflow) main.querySelector('h1').focus();
  }

  /** The text of a file in UTF-8, or in the UTF-16 that some Windows tools write; null when it isn't text. */
  function decode(bytes) {
    const encoding = bytes[0] === 0xff && bytes[1] === 0xfe ? 'utf-16le' : bytes[0] === 0xfe && bytes[1] === 0xff ? 'utf-16be' : 'utf-8';
    try {
      const text = new TextDecoder(encoding, { fatal: true, ignoreBOM: encoding === 'utf-8' }).decode(bytes);
      return text.includes('\0') ? null : text;
    } catch {
      return null;
    }
  }

  async function openFile(file) {
    if (!file || !mayLeave()) return;
    const text = file.size > MAX_FILE ? null : decode(new Uint8Array(await file.arrayBuffer()));
    if (text !== null) return void open(text, file.name);
    start(file.size > MAX_FILE ? 'This file is too large to be a workflow' : 'This isn\'t a text file');
    render();
  }

  const lineList = (items) => h('ul', {}, items.map(({ line, message }) => h('li', {}, h('b', {}, `Line ${line}`), ` ${message}`)));

  function startView() {
    const text = h('textarea', { id: 'paste', class: 'code', rows: 14, spellcheck: 'false', value: state.source });
    const file = h('input', { id: 'file', type: 'file', accept: '.yaml,.yml,.json', class: 'unseen', onchange: () => openFile(file.files[0]) });
    const { problem } = state;
    return [
      h('div', { class: 'heading' }, h('div', {}, h('h1', {}, 'Open a workflow'),
        h('p', { class: 'muted' }, 'Give the YAML that you import into AkôFlow. It is read in this page and sent nowhere.'))),
      problem && h('div', { class: 'notice refused', role: 'alert' }, typeof problem === 'string' ? problem
        : [h('b', {}, 'AkôFlow would refuse this workflow. Correct it below or in your file:'), lineList(problem)]),
      h('section', { class: 'card' },
        h('div', { class: 'drop' }, h('p', {}, 'Drop a file here, or'), file, h('label', { class: 'button primary', for: 'file' }, 'Choose a file')),
        h('div', { class: 'field' }, h('label', { for: 'paste' }, 'Paste it here'), text),
        h('div', { class: 'actions' }, button('Open', () => open(text.value)))),
    ].filter(Boolean);
  }

  // ---------------------------------------------------------------- the workflow
  const shown = () => (state.result ? state.result.workflow : state.workflow);
  const size = (bytes) => (bytes >= 1024 ** 3 ? `${+(bytes / 1024 ** 3).toFixed(1)} GiB` : `${+(bytes / 1024 ** 2).toFixed(1)} MiB`);
  const summary = ({ upload, cpu, memoryBytes }) => (upload
    ? ['upload', SHORT[upload.driver], upload.zip && 'zipped'].filter(Boolean).join(' · ') : `${cpu} CPU · ${size(memoryBytes)}`);
  const addedAt = (name) => state.uploads.findIndex((upload) => upload.name === name);

  function workflowView() {
    const { workflow, form, result } = state;
    return [
      h('div', { class: 'heading' },
        h('div', {}, h('b', {}, workflow.namespace), h('h1', { tabindex: -1 }, workflow.name)),
        button('Open another', () => {
          if (!mayLeave()) return;
          start();
          render();
        })),
      workflow.warnings.length > 0 && h('div', { class: 'notice' }, h('b', {}, 'AkôFlow accepts this workflow, but:'), lineList(workflow.warnings)),
      h('section', { class: 'card' },
        h('div', { class: 'title' },
          h('div', {}, h('h2', {}, 'Activity definition DAG'),
            h('p', { class: 'muted' }, form ? 'Click the activities that the upload waits for.' : 'Select an activity to inspect it, or to add an upload after it.')),
          !form && workflow.activities.length > 0 && h('div', { class: 'actions' }, button('Add upload', () => fillIn(), { class: result ? false : 'primary' }),
            result && button('Get the new YAML', () => document.getElementById('new-workflow').closest('.card').scrollIntoView(), { class: 'primary' }))),
        workflow.activities.length === 0 ? h('p', {}, 'This workflow has no activities yet, so there is nothing to upload.')
          : h('div', { class: form ? 'workspace filling' : 'workspace' }, graphView(), form ? formView() : activitiesView())),
      result && !form && resultView(),
    ].filter(Boolean);
  }

  function select(name) {
    if (state.form) return void toggleAfter(name);
    state.selected = name;
    for (const choice of main.querySelectorAll('.node, .activities button')) {
      choice.classList.toggle('selected', choice.title === name);
      choice.setAttribute('aria-pressed', String(choice.title === name));
    }
    main.querySelector('.details').replaceWith(detailsView());
    const list = main.querySelector('.activities'), row = list.querySelector('.selected');
    if (row.offsetTop < list.scrollTop || row.offsetTop + row.offsetHeight > list.scrollTop + list.clientHeight) list.scrollTop = row.offsetTop - list.clientHeight / 2;
  }

  /** Runs a change that builds parts of the page again; the cursor stays on the same input or activity. */
  function keepingFocus(change) {
    const { id, title } = document.activeElement, graph = document.activeElement.closest('.canvas');
    change();
    const same = id ? document.getElementById(id) : graph && [...main.querySelectorAll('.node')].find((node) => node.title === title);
    if (same) same.focus({ preventScroll: true });
  }

  // ---------------------------------------------------------------- the graph
  const NODE = { width: 176, height: 52 };
  let view = null; // {x, y, scale}: which part of the graph is seen, once the person has moved it

  /** From the right of one activity to the left of the next, around the ones in between. */
  function curve(from, points, to) {
    const between = points.length > 3 ? points.slice(1, -1) : [];
    const stops = [{ x: from.x + NODE.width / 2, y: from.y }, ...between, { x: to.x - NODE.width / 2 - 7, y: to.y }];
    return stops.slice(1).reduce((path, { x, y }, i) => {
      const middle = (stops[i].x + x) / 2;
      return `${path} C${middle},${stops[i].y} ${middle},${y} ${x},${y}`;
    }, `M${stops[0].x},${stops[0].y}`);
  }

  function graphView() {
    const { form, selected } = state;
    const nodes = shown().activities.filter((activity) => !form || addedAt(activity.name) !== state.editing || state.editing === null);
    if (form) nodes.push({ name: form.name.trim() || 'New upload', dependsOn: form.after, upload: form, adding: true });
    const graph = new dagre.Graph(), place = new Map(nodes.map((node, index) => [node.name, String(index)]));
    graph.setGraph({ rankdir: 'LR', ranksep: 76, nodesep: 22, marginx: 24, marginy: 24 }).setDefaultEdgeLabel(() => ({}));
    nodes.forEach((node, index) => graph.setNode(String(index), { ...NODE }));
    nodes.forEach((node, index) => node.dependsOn.forEach((before) => graph.setEdge(place.get(before), String(index))));
    dagre.layout(graph);
    const { width, height } = graph.graph();

    const edges = graph.edges().map((edge) => svg('path', { class: nodes[edge.w].adding ? 'edge adding' : 'edge', 'marker-end': 'url(#arrow)',
      d: curve(graph.node(edge.v), graph.edge(edge).points, graph.node(edge.w)) }));
    const stage = h('div', { class: 'stage' },
      svg('svg', { width, height, 'aria-hidden': 'true' },
        svg('defs', {}, svg('marker', { id: 'arrow', viewBox: '0 0 8 8', refX: 1, refY: 4, markerWidth: 6, markerHeight: 6, orient: 'auto' },
          svg('path', { class: 'arrow', d: 'M0,0 L8,4 L0,8 z' }))), ...edges),
      nodes.map((node, index) => {
        const chosen = form ? form.after.includes(node.name) : node.name === selected;
        const box = h('button', { type: 'button', title: node.name, disabled: Boolean(node.adding || (form && addedAt(node.name) >= 0)), 'aria-pressed': String(chosen),
          class: ['node', node.upload && 'upload', chosen && 'selected', node.adding && 'adding'].filter(Boolean).join(' '), onclick: () => select(node.name) },
        h('b', {}, node.name), h('small', {}, summary(node)));
        const { x, y } = graph.node(String(index));
        box.style.left = `${x - NODE.width / 2}px`;
        box.style.top = `${y - NODE.height / 2}px`;
        return box;
      }));
    const canvas = h('div', { class: 'canvas' }, stage, h('div', { class: 'zoom' },
      button('+', () => zoom(1.25), { 'aria-label': 'Zoom in' }), button('−', () => zoom(0.8), { 'aria-label': 'Zoom out' }),
      button('⛶', () => fit(), { 'aria-label': 'Show the whole graph' })));

    let now = view;
    const move = (next) => {
      now = next;
      stage.style.transform = `translate(${now.x}px, ${now.y}px) scale(${now.scale})`;
    };
    const fit = () => {
      const { clientWidth, clientHeight } = canvas, scale = Math.max(0.15, Math.min(1, clientWidth / width, clientHeight / height));
      move({ scale, x: (clientWidth - width * scale) / 2, y: (clientHeight - height * scale) / 2 });
      view = null;
    };
    const zoom = (factor, x = canvas.clientWidth / 2, y = canvas.clientHeight / 2) => {
      const scale = Math.max(0.15, Math.min(2, now.scale * factor)), change = scale / now.scale;
      move({ scale, x: x - (x - now.x) * change, y: y - (y - now.y) * change });
      view = now;
    };
    canvas.addEventListener('pointerdown', (down) => {
      if (down.target.closest('button')) return;
      const from = now, drag = (event) => {
        move({ ...from, x: from.x + event.clientX - down.clientX, y: from.y + event.clientY - down.clientY });
        view = now;
      };
      canvas.setPointerCapture(down.pointerId);
      canvas.addEventListener('pointermove', drag);
      canvas.addEventListener('lostpointercapture', () => canvas.removeEventListener('pointermove', drag), { once: true });
    });
    canvas.addEventListener('wheel', (event) => {
      if (!event.ctrlKey && !event.metaKey) return; // the page scrolls as usual
      event.preventDefault();
      const box = canvas.getBoundingClientRect();
      zoom(Math.exp(-event.deltaY / 200), event.clientX - box.left, event.clientY - box.top);
    }, { passive: false });
    if (view) move(view);
    new ResizeObserver(() => view || fit()).observe(canvas); // the whole graph is shown until the person moves it
    return canvas;
  }

  // ---------------------------------------------------------------- the list of activities
  function activitiesView() {
    const { activities } = shown();
    const rows = activities.map((activity) => button([h('b', {}, activity.name), h('small', {}, summary(activity))], () => select(activity.name),
      { title: activity.name, 'aria-pressed': String(activity.name === state.selected), class: activity.name === state.selected ? 'selected' : false }));
    const filter = () => {
      state.find = find.value;
      rows.forEach((row, index) => {
        row.hidden = !activities[index].name.toLowerCase().includes(find.value.trim().toLowerCase());
      });
    };
    const find = h('input', { type: 'search', placeholder: 'Find activity…', 'aria-label': 'Find activity', value: state.find, oninput: filter });
    filter();
    return h('div', { class: 'panel' }, h('h2', {}, 'Activities'), h('p', { class: 'muted' }, 'Select one to inspect it.'), find,
      h('small', {}, `${activities.length} ${activities.length === 1 ? 'activity' : 'activities'}`), h('div', { class: 'activities' }, rows),
      detailsView());
  }

  /** Where an upload stores its files, from its settings. */
  function destination({ driver, config }) {
    const { bucket, prefix = '', base_url: site, dataset_pid: pid, create_dataset: dataset, path } = config.destination || {};
    if (driver === 's3' || driver === 'gcs') return bucket ? `${driver === 's3' ? 's3' : 'gs'}://${bucket}/${prefix}` : DESTINATIONS[driver];
    return driver === 'dataverse' ? `${site || 'Dataverse'}: ${pid || (dataset && dataset.title) || 'new dataset'}` : path || 'given when it runs';
  }

  /** The files an upload takes, one rule per line. */
  function filesOf({ config, driver }) {
    const { files = [], include = [], exclude = [] } = config.selection || {}, chosen = [files, include].flat();
    if (!Object.keys(config).length && driver) return 'given in its command';
    return [...(chosen.length ? chosen : ['everything']), ...[exclude].flat().map((path) => `without ${path}`)].join('\n');
  }

  function detailsView() {
    const activity = shown().activities.find(({ name }) => name === state.selected);
    if (!activity) return h('div', { class: 'details', hidden: true });
    const added = addedAt(activity.name);
    const facts = [
      activity.upload && ['Stores in', destination(activity.upload)],
      activity.upload && ['Files', filesOf(activity.upload)],
      ['Image', activity.image || 'none'],
      ['Command', [activity.entrypoint, ...activity.arguments].join(' ') || 'none (simulation)'],
      ['Resources', `${activity.cpu} CPU, ${size(activity.memoryBytes)} of memory`],
      ['Waits for', activity.dependsOn.join(', ') || 'nothing'],
      activity.expectedOutputs.length > 0 && ['Announces', activity.expectedOutputs.join('\n')],
    ].filter(Boolean);
    return h('div', { class: 'details' }, h('b', {}, activity.name), h('dl', {}, facts.flatMap(([name, value]) => [h('dt', {}, name), h('dd', {}, value)])),
      added >= 0 && h('div', { class: 'actions' }, button('Edit', () => fillIn(added)), button('Remove', () => change(state.uploads.filter((upload, index) => index !== added)))));
  }

  // ---------------------------------------------------------------- the upload form
  const others = () => state.uploads.filter((upload, index) => index !== state.editing);

  /** Opens the form, empty or with an upload that was added before. */
  function fillIn(editing = null) {
    const { workflow, selected } = state, last = workflow.activities.filter((activity) => activity.upload && FIELDS[activity.upload.driver]).at(-1);
    state.form = editing === null ? newUpload(workflow, { driver: last ? last.upload.driver : 's3', others: state.uploads,
      after: workflow.activities.some((activity) => activity.name === selected) ? [selected] : undefined }) : structuredClone(state.uploads[editing]);
    Object.assign(state, { editing, tried: false });
    render();
    main.querySelector('form h2').focus();
  }

  function close(selected) {
    Object.assign(state, { form: null, editing: null, selected });
    render();
    main.querySelector('.card').scrollIntoView();
  }

  /** Makes the new workflow with these uploads; throws when that is impossible. */
  function build(uploads, name) {
    if (!uploads.length) return null;
    const { text, added } = modify(state.source, uploads, name);
    return { text, added, workflow: readWorkflow(text) };
  }

  function change(uploads, selected = null) {
    state.result = build(uploads, state.name);
    state.uploads = uploads;
    state.saved = !uploads.length;
    close(selected);
  }

  function submit(event) {
    event.preventDefault();
    for (const typed of event.target.querySelectorAll('.typed input')) addPath(typed); // typed but not added yet
    state.tried = true;
    showProblems();
    const invalid = event.target.querySelector('[data-field]:has(.error:not([hidden]))');
    if (invalid) return void invalid.querySelector('input, textarea').focus();
    const form = { ...state.form, name: state.form.name.trim() }, uploads = [...state.uploads];
    uploads[state.editing ?? uploads.length] = form;
    try {
      change(uploads, form.name);
    } catch (error) {
      const message = event.target.querySelector(':scope > .error');
      message.textContent = error.message;
      message.hidden = false;
      return;
    }
    document.getElementById('new-workflow').focus({ preventScroll: true });
  }

  function showProblems() {
    const problems = state.tried ? checkUpload(state.form, state.workflow, others()) : {};
    for (const field of main.querySelectorAll('form [data-field]')) {
      const message = problems[field.dataset.field] || '', error = field.querySelector('.error');
      error.textContent = message;
      error.hidden = !message;
      for (const input of field.querySelectorAll('input, textarea')) input.setAttribute('aria-invalid', String(Boolean(message)));
    }
  }

  /** Builds parts of the form again after an answer that changes them. */
  function refresh(...names) {
    keepingFocus(() => names.forEach((name) => {
      const old = main.querySelector(`form > [data-section="${name}"]`), scrolled = [...old.querySelectorAll('.checks')].map((list) => list.scrollTop);
      const section = sectionView(name);
      old.replaceWith(section);
      section.querySelectorAll('.checks').forEach((list, index) => list.scrollTo(0, scrolled[index] || 0));
    }));
    showProblems();
  }

  const redrawGraph = () => keepingFocus(() => main.querySelector('.canvas').replaceWith(graphView()));

  function formView() {
    return h('div', { class: 'panel' }, h('form', { novalidate: true, autocomplete: 'off', onsubmit: submit },
      h('h2', { tabindex: -1 }, state.editing === null ? 'Add an upload' : 'Change the upload'),
      Object.keys(SECTIONS).map(sectionView), h('p', { class: 'error', role: 'alert', hidden: true }),
      h('div', { class: 'actions' }, h('button', { class: 'primary' }, state.editing === null ? 'Add to workflow' : 'Save changes'), button('Cancel', () => close(state.selected)))));
  }
  const sectionView = (name) => h('section', { 'data-section': name }, SECTIONS[name](state.form));
  const problemLine = (id) => h('p', { class: 'error', id: `${id}-problem`, hidden: true });
  const describedBy = (id) => ({ 'aria-describedby': `${id}-hint ${id}-problem` });

  /** One answer out of a few: options are [value, title, explanation, whether it is off]. */
  function choice(field, legend, options, value, pick, wide = false) {
    return h('fieldset', { 'data-field': field, ...describedBy(field) }, h('legend', {}, legend), h('div', { class: wide ? 'choices wide' : 'choices' }, options.map(([key, title, text, off]) =>
      h('label', { class: 'choice' }, h('input', { type: 'radio', name: field, id: `${field}:${key}`, value: key, checked: key === value, disabled: Boolean(off), onchange: () => pick(key) }),
        h('span', {}, h('b', {}, title), text && h('small', {}, text))))), problemLine(field));
  }

  function textField({ id, label, hint, example, optional, secret, lines, value, input }) {
    return h('div', { class: 'field', 'data-field': id }, h('label', { for: id }, label, optional && h('span', { class: 'optional' }, ' optional')),
      h(lines ? 'textarea' : 'input', { id, ...describedBy(id), value, placeholder: example, spellcheck: 'false', autocomplete: 'off', rows: lines ? 3 : undefined,
        type: lines ? undefined : secret ? 'password' : 'text', oninput: (event) => {
          input(event.target.value);
          showProblems();
        } }),
      hint && h('p', { class: 'hint', id: `${id}-hint` }, hint), problemLine(id));
  }

  function fileField({ id, label, hint, accept, value, input }) {
    const name = () => {
      try {
        return JSON.parse(state.form.gcs.key).client_email;
      } catch {
        return state.form.gcs.key && 'a file that isn\'t a key';
      }
    };
    const chosen = h('small', {}, value ? ` ${name()}` : ' No file chosen');
    return h('div', { class: 'field', 'data-field': id }, h('label', { for: id }, label),
      h('input', { id, ...describedBy(id), type: 'file', accept, class: 'unseen', onchange: async (event) => {
        const [file] = event.target.files;
        if (!file) return;
        input(file.size > MAX_FILE ? 'too large' : await file.text());
        chosen.textContent = ` ${name()}`;
        showProblems();
      } }), h('label', { class: 'button', for: id }, 'Choose the file'), chosen, h('p', { class: 'hint', id: `${id}-hint` }, hint), problemLine(id));
  }

  // --- files
  function addPath(typed) {
    const list = state.form[typed.dataset.list], path = cleanPath(typed.value) || typed.value.trim();
    if (path && !list.includes(path)) list.push(path);
    typed.value = '';
    return path;
  }

  function pathPicker(list, label, known, hint) {
    const { form } = state, names = new Set(known.map(({ file }) => file));
    const rows = [...known.map(({ file, by }) => [file, by]), ...form[list].filter((file) => !names.has(file)).map((file) => [file, 'added by you'])];
    const typed = h('input', { id: `${list}-typed`, ...describedBy(list), 'data-list': list, spellcheck: 'false', onkeydown: (event) => {
      if (event.key !== 'Enter' || !typed.value.trim()) return;
      event.preventDefault();
      add();
    } });
    const add = () => addPath(typed) && refresh('files');
    return h('div', { class: 'field', 'data-field': list },
      rows.length > 0 && h('div', { class: 'checks' }, rows.map(([file, by]) => h('label', {},
        h('input', { type: 'checkbox', id: `${list}:${file}`, value: file, checked: form[list].includes(file), onchange: (event) => {
          form[list] = event.target.checked ? [...form[list], file] : form[list].filter((other) => other !== file);
          showProblems();
        } }), file, h('small', {}, by)))),
      h('div', { class: 'field' }, h('label', { for: `${list}-typed` }, label), h('div', { class: 'typed' }, typed, button('Add', add))),
      h('p', { class: 'hint', id: `${list}-hint` }, hint), problemLine(list));
  }

  function toggleAfter(name) {
    const { form, workflow } = state, known = () => filesBefore(workflow, form.after).map(({ file }) => file);
    const before = known();
    form.after = workflow.activities.map((activity) => activity.name).filter((other) => form.after.includes(other) !== (other === name));
    const left = known();
    form.files = form.files.filter((file) => !before.includes(file) || left.includes(file)); // no longer there at that point
    refresh('after', 'files');
    redrawGraph();
  }

  const PATTERNS = 'A folder means everything in it. * and ? stand for any characters, ** also for folders: *.png, output/**.';

  /** The parts of the form, in order. */
  const SECTIONS = {
    mode: (form) => [
      choice('zip', 'Upload', [['normal', 'Normal', 'Every file is stored on its own.'],
        ['zipped', 'Zipped', 'One .zip with all files. When one changes, the whole .zip is stored again.', form.driver === 'dataverse']],
      form.zip ? 'zipped' : 'normal', (mode) => {
        form.zip = mode === 'zipped';
        redrawGraph();
      }),
      form.driver === 'dataverse' && h('p', { class: 'hint', id: 'zip-hint' }, 'Dataverse unpacks .zip files, so uploads to it can\'t be zipped.'),
    ],

    destination: (form) => [
      choice('driver', 'Destination', Object.entries(DESTINATIONS), form.driver, (driver) => {
        if (form.name === suggestName(state.workflow, form.driver, others())) form.name = suggestName(state.workflow, driver, others());
        form.driver = driver;
        if (driver === 'dataverse') form.zip = false;
        refresh('mode', 'destination', 'name');
        redrawGraph();
      }),
      FIELDS[form.driver].filter((field) => isShown(field, answers(form))).map((field) => {
        const id = `${form.driver}.${field.key}`, values = form[form.driver], value = values[field.key];
        const optional = typeof field.optional === 'function' ? field.optional(answers(form)) : field.optional;
        const input = (text) => {
          const before = FIELDS[form.driver].filter((other) => isShown(other, answers(form))).length;
          values[field.key] = text;
          if (FIELDS[form.driver].filter((other) => isShown(other, answers(form))).length !== before) refresh('destination');
        };
        if (field.choices) {
          return h('div', { class: 'field' }, choice(id, field.label, field.choices, value, (key) => {
            values[field.key] = key;
            refresh('destination');
          }));
        }
        return field.file ? fileField({ id, label: field.label, hint: field.hint, accept: field.file, value, input }) : textField({ ...field, id, value, optional, input });
      }),
      form.driver === 'dataverse' && h('p', { class: 'hint' }, 'The dataset stays a draft. Publishing it gives it a permanent DOI, so that is left to you, in Dataverse.'),
    ],

    after: (form) => h('fieldset', { 'data-field': 'after', ...describedBy('after') }, h('legend', {}, 'Upload after'),
      h('div', { class: 'checks' }, state.workflow.activities.map(({ name }) => h('label', {},
        h('input', { type: 'checkbox', id: `after:${name}`, value: name, checked: form.after.includes(name), onchange: () => toggleAfter(name) }), name))),
      h('p', { class: 'hint', id: 'after-hint' }, 'The upload finds the files of these activities and of all the ones before them. Nothing waits for the upload.'), problemLine('after')),

    files: (form) => [
      choice('everything', 'Files', [['all', 'Everything', 'All files that are there by then.'], ['some', 'Only some files']], form.everything ? 'all' : 'some', (which) => {
        form.everything = which === 'all';
        refresh('files');
      }),
      form.everything ? pathPicker('exclude', 'Leave out a file, folder or pattern', [], PATTERNS)
        : pathPicker('files', 'Another file, folder or pattern', filesBefore(state.workflow, form.after), `${PATTERNS} The upload fails if a file you choose by name isn't there.`),
    ],

    hub: (form) => [
      choice('hub', 'AkôHub', [['reuse', 'Skip files it already knows', 'A file with the same content is only pointed to, also when it was stored somewhere else.'],
        ['register', 'Upload every file and register it'], ['off', 'Don\'t use it']], form.hub, (hub) => {
        form.hub = hub;
        refresh('hub');
      }, true),
      form.hub !== 'off' && textField({ id: 'hubUrl', label: 'Address of AkôHub', value: form.hubUrl, input: (value) => {
        form.hubUrl = value;
      } }),
    ],

    name: (form) => textField({ id: 'name', label: 'Name of the activity', value: form.name, input: (value) => {
      form.name = value;
      main.querySelector('.node.adding b').textContent = value.trim() || 'New upload';
    } }),
  };

  // ---------------------------------------------------------------- the new workflow
  const copiedDots = (yes) => document.querySelectorAll('#copied-dots').forEach((warning) => { warning.hidden = !yes; });
  function resultView() {
    const code = h('pre', { tabindex: 0, 'aria-label': 'The new workflow' }), problem = problemLine('workflow-name');
    const show = () => {
      const { text, added, workflow } = state.result, hidden = (part) => hideSecrets(part, workflow).replaceAll('\r', '');
      code.replaceChildren(...added.flatMap(({ start: from, end }, index) => [hidden(text.slice(index ? added[index - 1].end : 0, from)), h('mark', {}, hidden(text.slice(from, end)))]),
        hidden(text.slice(added.at(-1).end)));
    };
    show();
    requestAnimationFrame(() => code.scrollTo(0, code.querySelector('mark:last-of-type').offsetTop - 60));
    const name = h('input', { id: 'workflow-name', ...describedBy('workflow-name'), value: state.name, spellcheck: 'false', oninput: () => {
      const usable = identifier(name.value) !== '';
      problem.textContent = usable ? '' : 'A name needs at least one letter or digit';
      problem.hidden = usable;
      if (!usable) return;
      state.name = name.value.trim();
      state.result = build(state.uploads, state.name);
      state.saved = false;
      show();
    } });
    const download = () => {
      const file = `${identifier(state.name)}${/\.json$/i.test(state.file) ? '.json' : '.yaml'}`;
      const link = h('a', { href: URL.createObjectURL(new Blob([state.result.text], { type: 'application/yaml' })), download: file });
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 60000);
      state.saved = true;
    };
    const copy = button('Copy YAML', async () => {
      try {
        await navigator.clipboard.writeText(state.result.text);
        state.saved = true;
        copiedDots(false);
        copy.textContent = 'Copied';
      } catch {
        copy.textContent = 'Can\'t copy: download it';
      }
      setTimeout(() => { copy.textContent = 'Copy YAML'; }, 2500);
    });
    const secret = state.uploads.some((upload) => FIELDS[upload.driver].some((field) => field.secret && isShown(field, answers(upload))));
    return h('section', { class: 'card' }, h('div', { class: 'title' }, h('div', {}, h('h2', { id: 'new-workflow', tabindex: -1 }, 'New workflow'),
      h('p', { class: 'muted' }, 'Your file with the uploads added and a new name. Nothing else in it changed.'))),
    h('div', { class: 'result' }, h('div', {},
      h('div', { class: 'field' }, h('label', { for: 'workflow-name' }, 'Name of the workflow'), name,
        h('p', { class: 'hint', id: 'workflow-name-hint' }, 'AkôFlow refuses a name that it already has.'), problem),
      h('div', { class: 'actions' }, button('Download YAML', download, { class: 'primary' }), copy),
      h('p', { class: 'error', role: 'alert', id: 'copied-dots', hidden: true }, 'What you copied has dots instead of your keys, so the upload would fail. Use one of these buttons to get the whole YAML.'),
      secret && h('p', { class: 'hint' }, 'The file holds your credentials as plain text (hidden here), and AkôFlow stores them with the workflow. Don\'t commit it, and don\'t publish the workflow.')),
    code));
  }

  // ---------------------------------------------------------------- the whole page
  for (const type of ['dragenter', 'dragover', 'dragleave', 'drop']) {
    document.addEventListener(type, (event) => {
      event.preventDefault();
      document.body.classList.toggle('dragging', type === 'dragenter' || type === 'dragover');
      if (type === 'drop') openFile(event.dataTransfer.files[0]);
    });
  }
  // The YAML on the screen hides the keys. AkôFlow would import a copy of it, and only the upload would fail, with a message that doesn't say why.
  document.addEventListener('copy', () => copiedDots(getSelection().toString().includes(MASK)));
  window.addEventListener('beforeunload', (event) => state.saved || event.preventDefault());
  start();
  render();
})();
