# Microsoft To Do attachments → OpenTodo

`todo.json` is the export from the [OpenTodo switch guide](https://open-todo.app/docs/switch/microsoft-todo/).
The importer brings across tasks, notes, dates and link attachments, but not the files
attached inside Microsoft To Do — the export never contains them, and the importer
says so with one warning per task. These scripts fetch those files from Microsoft
Graph and attach each one to the task the import created.

Nothing here touches OpenTodo's own data. The uploader signs in with an API token and
uses the same REST routes the app uses, so every attachment shows up in the task's
history and can be removed in the app.

## 1. Fetch the files

```
python3 scripts/fetch_ms_attachments.py
```

It prints a Microsoft code and a URL: open the URL, enter the code, and sign in with
the account you use in Microsoft To Do. Files land in `attachments/files/`, with a
manifest in `attachments/manifest.json`. Rerunning continues where it stopped and
skips files already downloaded.

Microsoft asks for `Tasks.ReadWrite`, not `Tasks.Read`: on personal accounts the To Do
attachment routes answer `401 access denied` to a read-only token, while the
`$expand=attachments` fallback answers `200` with an empty list, which looks like
"this task has no files". The script only ever sends `GET`s, so the broader grant is
asked for and nothing in To Do is written.

## 2. Attach them in OpenTodo

Create a token in OpenTodo under **Settings → API tokens** (full access — uploads are
writes), then:

```
export OPENTODO_URL=https://your-server.example
export OPENTODO_TOKEN=…
python3 scripts/upload_to_opentodo.py --dry-run   # what would happen
python3 scripts/upload_to_opentodo.py             # do it
```

Tasks are matched by the origin the import stored on each one, whose `id` is the
Microsoft task id and whose `provider` is `microsoft-todo`, so no fuzzy title matching
is involved. A file the task already has (same SHA-256, or same name and size) is
skipped, and progress is kept in `attachments/upload-progress.json`, so a rerun
resumes.

### The three server limits worth knowing

- **120 uploads an hour per account.** The window opens with the first upload and
  lasts an hour, and every attempt counts toward it, refused ones included. The server
  refuses an upload over the limit with `429 rate_limited` and hangs up *before*
  reading the file body, so a client halfway through a 6 MB photo sees a dropped
  connection instead of the error. The uploader probes `GET /api/v1/me` when a send
  dies and stops cleanly if the server is still answering.
  `scripts/upload_until_done.sh` loops the uploader and sleeps through each hour until
  every file is attached.
- **A per-file size limit** (25 MB unless the server owner changes it) and **a total
  per account** (1 GB unless changed; `0` means unlimited) in
  **Settings → Server → Attachments**. A run drops the largest files first when the
  account does not have room, and says which ones; raise the quota and rerun to add
  them.
- **End-to-end encryption.** On an encrypted account files must be encrypted on the
  device, so the uploader refuses to put plaintext there unless told
  `--allow-encrypted`.

## Layout

| Path | What it is |
| --- | --- |
| `todo.json` | the Microsoft Graph export the OpenTodo importer reads |
| `scripts/fetch_ms_attachments.py` | signs in, reads each flagged task's attachments, downloads them |
| `scripts/upload_to_opentodo.py` | matches tasks by origin and posts the files |
| `scripts/upload_until_done.sh` | repeats the uploader through the hourly limit |
| `attachments/manifest.json` | task → files, with names, types, sizes, SHA-256 |
| `attachments/files/` | the downloaded bytes, stored by digest |
| `attachments/upload-progress.json` | what has been attached so far (resumable) |

Both guides' token caches live outside the repo: `~/.config/ms-todo-attachments/` for
Microsoft, the environment for OpenTodo.
