# How to upload a workflow's results

To **Silo**, to the **fake Google Cloud Storage** or to **Dataverse**. You need Docker Desktop and AkôFlow Desktop, both running.

## 1. Start the test services

Only once, and again after you update this repository. In PowerShell, in the folder of this repository:

```powershell
cd akoflow-driver-uploader\dev
docker compose --profile build build
docker compose up -d
```

## 2. Add the upload to your workflow

1. Double-click `akoflow-driver-uploader\workflow-editor\index.html`. It opens in your browser.
2. Click **Choose a file** and take your workflow's YAML. For a first try, take `workflows\small-example.yaml`.
3. Click **Add upload** and fill in **one** of these tables. Leave everything else as it is.

   **Silo**

   | Field | Value |
   |---|---|
   | Destination | S3 |
   | Service | S3-compatible (Silo, MinIO…) |
   | Address | `http://host.docker.internal:9000` |
   | Bucket | `test-bucket` |
   | Access key ID | `akoflowtest` |
   | Secret access key | `akoflowtest123` |
   | AkôHub | Upload every file and register it |

   **Fake Google Cloud Storage**

   | Field | Value |
   |---|---|
   | Destination | Google Cloud Storage |
   | Service | Test server (fake-gcs-server) |
   | Address | `http://host.docker.internal:4443` |
   | Bucket | `test-bucket` |
   | AkôHub | Upload every file and register it |

   **Dataverse**

   | Field | Value |
   |---|---|
   | Destination | Dataverse |
   | Address | `https://demo.dataverse.org` |
   | API token | yours: in Dataverse, click your name, then **API Token** |
   | Dataset | Create one in every run |
   | Collection | the last part of your collection's address, after `/dataverse/` |
   | Title, Author, Contact, E-mail of the contact, Description | your own words |
   | AkôHub | Upload every file and register it |

4. Click **Add to workflow**.
5. Under **Name of the workflow**, give a name that AkôFlow doesn't have yet, for example `small-example-silo`.
6. Click **Download YAML**. Don't copy the text from the screen: your key is hidden there.

## 3. Run it in AkôFlow

1. **Workflows → Definitions → Import YAML**: choose the file you downloaded.
2. Open the workflow, click **Generate plan**, then **Generate candidate plans**.
3. Click **Select** at one of the plans, then **Use selected plan**.
4. Click **▷** at the top right, then **Start execution**, then **Confirm and start**.
5. Wait until it says **completed**.

**If your workflow takes long**, do this before you click **Generate plan**: at the bottom of the workflow's page, click
**Configure retention**, **Keep all files**, **Save settings**. Without it, AkôFlow keeps only the files of the last step,
which is now the upload. If the upload then fails, your results are gone.

## 4. See your files

| Where | How |
|---|---|
| Silo | <http://localhost:9001>, user `akoflowtest`, password `akoflowtest123`, then **Buckets** → `test-bucket` |
| Fake Google Cloud Storage | <http://localhost:4443/storage/v1/b/test-bucket/o> lists every file |
| Dataverse | open your collection: there is a new dataset. It is a **draft**, so it isn't public |

## If something goes wrong

| You see | Do this |
|---|---|
| AkôFlow refuses to import the file | It has a workflow with that name. Give another name in step 2.5 |
| `pull access denied for akoflow-uploader` | The image isn't there: run the `build` command of step 1 |
| `container exited with code 1` (or 2, or 3) | Open the tab **Logs** of the run: the last lines say why. Usually one of the values in step 2 is different |
| The upload failed because Silo was off | Start it, open the failed run, click **Review recovery**, then **Continue execution**. If you had chosen "Keep all files" in step 3, only the upload runs again |
| AkôFlow shows your files as "Not preserved" | They are only in the storage. To have them in AkôFlow too, choose "Keep all files" in step 3 |
| `conflicting contents for workspace path` | Two last steps wrote different files with the same name. Under **Upload after**, tick only one of them, and add a second upload for the other |
| **completed**, but the files aren't there | AkôHub was on "Skip files it already knows", and it knew them from an earlier upload. Choose "Upload every file and register it" |
