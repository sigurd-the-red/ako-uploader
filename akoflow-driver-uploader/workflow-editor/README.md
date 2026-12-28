# Workflow editor

A page that adds uploads to an AkôFlow workflow. Open a YAML, see its activities as a graph, add an
upload (normal or zipped; to S3, Google Cloud Storage or Dataverse), choose its files, and download
the new YAML to import into AkôFlow.

**Open `index.html` in a browser** (double-click it). There is nothing to install, and nothing is
sent anywhere: the page is not allowed to open connections.

## What it adds

* **A last step.** The upload waits for the activities you choose; nothing waits for the upload. Every
  upload leaves files of its own, and AkôFlow refuses to start an activity after two of them. The page
  doesn't let you make such a workflow, and warns when you open one.
* **Only that.** Comments, order and layout of your file stay as they are; the only other change is the
  new name, because AkôFlow refuses a name that it already has.
* **Your credentials, as plain text**, because that is how AkôFlow gives them to an activity. The page
  hides them on the screen, and warns you when you copy that text by hand. Don't commit the file and don't
  publish the workflow.
* **For Dataverse: never zipped**, because it unpacks .zip files, **and never published**
  (`publish: false`), because that gives a permanent DOI.

It uses the image of the uploads that are already in the workflow, or `akoflow-uploader:local`. All
other settings are explained in the [uploader's README](../README.md#configuration).

## For developers

There is no build step. `workflow.js` reads a workflow the way AkôFlow does, `upload.js` knows what each
destination needs and writes the activity, `app.js` is the page.

Run the tests here with Node 20 or later. The ones that use the page need Playwright
(`npm install playwright`) and are skipped without it.

```bash
node --test
```

Or in Docker, from `akoflow-driver-uploader`:

```bash
docker run --rm -v "${PWD}:/app" -w /app/workflow-editor node:22-slim node --test
```

* `tests/akoflow-answers.json` holds what a real AkôFlow server answered to the workflows in
  `akoflow-cases.yaml` and `akoflow-scalars.txt`; the editor must accept and refuse the same ones. When
  AkôFlow changes its rules, record them again with `record-akoflow-answers.py`.
* `tests/all-uploads.yaml` holds one upload of every kind, as the editor writes it.
  `../tests/test_workflow_editor.py` checks that the uploader accepts them. After a wanted change, delete
  the file and run the tests: they write it again.

`vendor/` holds [yaml](https://github.com/eemeli/yaml) 2.9.1 (ISC) and
[@dagrejs/dagre](https://github.com/dagrejs/dagre) 3.1.5 (MIT, places the activities in the graph),
each bundled into one file so that the page works without a server:

```bash
npm install yaml@2.9.1 @dagrejs/dagre@3.1.5 esbuild@0.28.2
echo "export { parseAllDocuments, isAlias, isMap, isScalar, isSeq } from 'yaml';" > yaml.mjs
echo "import dagre from '@dagrejs/dagre'; export const layout = dagre.layout; export const Graph = dagre.graphlib.Graph;" > dagre.mjs
npx esbuild yaml.mjs --bundle --format=iife --global-name=YAML --legal-comments=none --footer:js="if (typeof module === 'object') module.exports = YAML;" --outfile=vendor/yaml.js
npx esbuild dagre.mjs --bundle --format=iife --global-name=dagre --legal-comments=none --footer:js="if (typeof module === 'object') module.exports = dagre;" --outfile=vendor/dagre.js
```
