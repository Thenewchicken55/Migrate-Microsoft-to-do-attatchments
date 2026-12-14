#!/usr/bin/env python3
"""Upload the files fetched by fetch_ms_attachments.py to their OpenTodo tasks.

Matches each Microsoft To Do task to the OpenTodo task the import created by the
origin the importer stores ("microsoft-todo:<task id>"), skips a file the task
already has, and posts the rest to POST /api/v1/tasks/{id}/attachments.

Needs OPENTODO_URL (your server, e.g. https://todo.example.com) and OPENTODO_TOKEN
(Settings -> API tokens; a "full" token, since uploads are writes).

The server allows 120 uploads an hour per account, so a large set takes several
runs: progress is kept in attachments/upload-progress.json and a rerun continues
where the last one stopped.
"""

import collections
import hashlib
import json
import mimetypes
import os
import sys
import time
import unicodedata
import urllib.error
import urllib.request
import uuid

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "attachments")
MANIFEST = os.path.join(OUT, "manifest.json")
PROGRESS = os.path.join(OUT, "upload-progress.json")


def log(msg):
    print(msg, file=sys.stderr, flush=True)


class Unreachable(Exception):
    pass


class Api:
    def __init__(self, base, token):
        self.base = base.rstrip("/")
        self.token = token

    def request(self, method, path, body=None, headers=None, tries=4, timeout=120):
        url = self.base + path
        hdrs = {"Authorization": f"Bearer {self.token}", "Accept": "application/json"}
        hdrs.update(headers or {})
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            hdrs.setdefault("Content-Type", "application/json")
        for attempt in range(tries):
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    raw = r.read()
                    payload = json.loads(raw) if raw else {}
                    return r.status, payload, dict(r.headers)
            except urllib.error.HTTPError as e:
                raw = e.read()
                try:
                    payload = json.loads(raw) if raw else {}
                except ValueError:
                    payload = {"error": raw.decode("utf-8", "replace")[:300]}
                if e.code in (502, 503, 504) and attempt < tries - 1:
                    time.sleep(5 * (attempt + 1))
                    continue
                return e.code, payload, dict(e.headers)
            except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
                if attempt == tries - 1:
                    raise Unreachable(f"cannot reach {self.base}: {getattr(e, 'reason', e)}")
                time.sleep(4 * (attempt + 1))
        return 0, {}, {}

    def get(self, path):
        return self.request("GET", path)

    def post_file(self, path, filename, content_type, blob, key):
        boundary = "----opentodo" + uuid.uuid4().hex
        disposition = f'form-data; name="file"; filename="{filename}"'
        head = (
            f"--{boundary}\r\n"
            f"Content-Disposition: {disposition}\r\n"
            f"Content-Type: {content_type}\r\n\r\n"
        ).encode()
        tail = f"\r\n--{boundary}--\r\n".encode()
        body = head + blob + tail
        return self.request(
            "POST",
            path,
            body=body,
            headers={
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Idempotency-Key": key,
            },
            tries=2,
        )


def load_progress():
    try:
        with open(PROGRESS) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"done": {}, "failed": {}}


def save_progress(p):
    tmp = PROGRESS + ".tmp"
    with open(tmp, "w") as f:
        json.dump(p, f, indent=2)
        f.write("\n")
    os.replace(tmp, PROGRESS)


def ascii_filename(name):
    """A plain-ASCII name for the multipart part; the real name is set afterwards."""
    stem, ext = os.path.splitext(name)
    flat = unicodedata.normalize("NFKD", stem).encode("ascii", "ignore").decode()
    flat = flat.replace('"', "_").strip(" .") or "attachment"
    return flat + ext.encode("ascii", "ignore").decode()


def task_index(tasks):
    """Every origin id a task can be found under, with the tasks themselves."""
    index, dupes = {}, set()
    for task in tasks:
        origin = task.get("origin") or {}
        oid = origin.get("id")
        if not oid:
            continue
        keys = {oid}
        provider = origin.get("provider")
        if provider and not oid.startswith(provider + ":"):
            keys.add(f"{provider}:{oid}")
        for key in keys:
            if key in index and index[key] is not task:
                dupes.add(key)
            index[key] = task
    return index, dupes


def find_task(index, entry):
    for key in (entry.get("ms_task_id"), entry.get("origin_id")):
        if key and key in index:
            return index[key]
        if key and "microsoft-todo:" + key in index:
            return index["microsoft-todo:" + key]
    return None


def main(argv):
    dry = "--dry-run" in argv
    limit = int(argv[argv.index("--limit") + 1]) if "--limit" in argv else None
    allow_encrypted = "--allow-encrypted" in argv

    base = os.environ.get("OPENTODO_URL", "").strip()
    token = os.environ.get("OPENTODO_TOKEN", "").strip()
    if not base or not token:
        raise SystemExit(
            "Set OPENTODO_URL (your server's address) and OPENTODO_TOKEN (an API token with write access)."
        )
    if not os.path.exists(MANIFEST):
        raise SystemExit("No attachments/manifest.json: run fetch_ms_attachments.py first.")

    with open(MANIFEST) as f:
        manifest = json.load(f)

    api = Api(base, token)

    def call(fn, *args):
        try:
            return fn(*args)
        except Unreachable as e:
            raise SystemExit(f"Lost the server ({e}). Nothing is lost; run the script again to continue.")

    status, me, _ = call(api.get, "/api/v1/me")
    if status != 200:
        raise SystemExit(f"{base} refused the token: {status} {me.get('error') or me}")
    scope = (me.get("auth") or {}).get("scope")
    if scope and scope not in ("full", "admin", "app") and not dry:
        raise SystemExit(
            f"This token is '{scope}'; the dry run works with it, but uploads need a full-access token."
        )
    caps = me.get("attachments") or {}
    if caps and caps.get("enabled") is False:
        raise SystemExit("Attachments are turned off on this server (Settings -> Server -> Attachments).")
    if (me.get("encryption") or {}).get("enabled") and not allow_encrypted and not dry:
        raise SystemExit(
            "This account has end-to-end encryption on: files must be encrypted on your device, so plain "
            "uploads from this script would leave them readable. Attach them in the app instead, or pass "
            "--allow-encrypted to upload them unencrypted anyway."
        )

    max_file = int(caps.get("max_file_bytes") or 0)
    quota = int(caps.get("quota_bytes") or 0)
    used = int(caps.get("used_bytes") or 0)
    room = (quota - used) if quota else None

    status, payload, _ = call(api.get, "/api/v1/tasks")
    if status != 200:
        raise SystemExit(f"Could not list tasks: {status} {payload.get('error') or payload}")
    tasks = payload.get("tasks") or []
    index, dupes = task_index(tasks)
    log(f"{len(tasks)} OpenTodo tasks, {len(index)} with an import origin.")
    if dupes:
        log(f"Warning: {len(dupes)} origin id(s) match more than one task; using the last one.")

    cache = {}

    def held(task_id):
        """How many attachments of each digest the task already carries."""
        if task_id not in cache:
            status, payload, _ = call(api.get, f"/api/v1/tasks/{task_id}/attachments")
            atts = (payload.get("attachments") or []) if status == 200 else []
            cache[task_id] = collections.Counter(a.get("sha256") for a in atts)
        return cache[task_id]

    progress = load_progress()
    planned, missing, too_big, already = [], [], [], []
    for entry in manifest.get("tasks", []):
        task = find_task(index, entry)
        if not task:
            if entry.get("files"):
                missing.append(entry)
            continue
        seen = collections.Counter()
        for f in entry.get("files", []):
            # A task may hold the same file twice (Microsoft To Do allows it), so the
            # key of each repeat carries its place in the run of identical digests.
            seen[f["sha256"]] += 1
            nth = seen[f["sha256"]]
            key = f"{task['id']}|{f['sha256']}" + (f"|{nth}" if nth > 1 else "")
            if key in progress["done"]:
                continue
            if max_file and f["size"] > max_file:
                too_big.append((entry, f))
                continue
            if held(task["id"])[f["sha256"]] >= nth:
                already.append((entry, f))
                continue
            planned.append((entry, task, f, key))

    over_quota = []
    planned_bytes = sum(f["size"] for _, _, f, _ in planned)
    if room is not None and planned_bytes > room and "--no-fit" not in argv:
        excess = planned_bytes - room
        order = sorted(range(len(planned)), key=lambda i: -planned[i][2]["size"])
        drop = set()
        for i in order:
            if excess <= 0:
                break
            drop.add(i)
            excess -= planned[i][2]["size"]
        over_quota = [planned[i] for i in sorted(drop)]
        planned = [p for i, p in enumerate(planned) if i not in drop]

    log(f"{len(planned)} file(s) to upload, {len(already)} already on their task, "
        f"{len(missing)} task(s) without a match, {len(too_big)} over the server's per-file limit.")
    if over_quota:
        log(f"{len(over_quota)} largest file(s) left out to fit the "
            f"{room} bytes free ({sum(f['size'] for _, _, f, _ in over_quota)} bytes); "
            "raise the account's attachment quota and rerun to add them:")
        for entry, _, f, _ in over_quota[:10]:
            log(f"  {f['size']} bytes  {entry['title'][:40]} / {f['name']}")
    if missing:
        for entry in missing[:10]:
            log(f"  no OpenTodo task for {entry['list_name']} / {entry['title'][:60]}")
        if len(missing) > 10:
            log(f"  ... and {len(missing) - 10} more")
    for entry, f in too_big[:5]:
        log(f"  too large ({f['size']} bytes): {entry['title'][:40]} / {f['name']}")
    if room is not None:
        log(f"Attachment room: {room} bytes free of {quota}.")

    if dry:
        log("Dry run: nothing was uploaded. Rerun without --dry-run to upload.")
        return

    uploaded = skipped = failed = 0
    stopped = None
    for i, (entry, task, f, key) in enumerate(planned, 1):
        if limit and uploaded + failed >= limit:
            stopped = "the --limit you passed"
            break
        path = os.path.join(OUT, f["path"])
        if not os.path.exists(path):
            log(f"  missing local file {f['path']}; skipping")
            failed += 1
            progress["failed"][key] = "local file missing"
            save_progress(progress)
            continue
        with open(path, "rb") as fh:
            blob = fh.read()
        if hashlib.sha256(blob).hexdigest() != f["sha256"]:
            log(f"  {f['name']} changed on disk since it was fetched; re-fetch it")
            failed += 1
            progress["failed"][key] = "digest mismatch"
            save_progress(progress)
            continue
        if room is not None and f["size"] > room:
            stopped = "the account's attachment quota"
            log(f"  no room left for {f['name']} ({f['size']} bytes)")
            break

        sent_name = ascii_filename(f["name"])
        log(f"  [{i}/{len(planned)}] {entry['list_name']} / {entry['title'][:40]}: {f['name']}")
        ik = hashlib.sha256(key.encode()).hexdigest()
        ctype = f.get("content_type") or mimetypes.guess_type(f["name"])[0] or "application/octet-stream"
        status = None
        for attempt in range(3):
            try:
                status, payload, headers = api.post_file(
                    f"/api/v1/tasks/{task['id']}/attachments", sent_name, ctype, blob, ik
                )
                break
            except Unreachable as e:
                # The server answers an upload over its hourly limit with 429 and
                # hangs up without reading the body, which reaches us as a broken
                # pipe. A cheap read tells the two apart.
                try:
                    probe, _, _ = api.get("/api/v1/me")
                except Unreachable:
                    probe = 0
                if probe == 200:
                    save_progress(progress)
                    stopped = "the server's 120 uploads an hour limit"
                    status = None
                    log("  stopped on the upload limit; it closed the connection mid-upload")
                    break
                if attempt == 2:
                    save_progress(progress)
                    stopped = str(e)
                    log(f"  {e}; stopping here")
                    status = None
                    break
                log(f"  connection dropped, retrying in {5 * (attempt + 1)}s")
                time.sleep(5 * (attempt + 1))
        if status is None:
            break

        if status in (200, 201):
            uploaded += 1
            if room is not None:
                room -= f["size"]
            att_id = (payload.get("attachment") or {}).get("id")
            if sent_name != f["name"] and att_id:
                rstatus, rpayload, _ = api.request(
                    "PATCH", f"/api/v1/attachments/{att_id}", body={"name": f["name"]}
                )
                if rstatus != 200:
                    log(f"  uploaded, but could not keep the name {f['name']}: {rstatus} {rpayload.get('error')}")
            progress["done"][key] = {"task_id": task["id"], "name": f["name"], "size": f["size"]}
            progress["failed"].pop(key, None)
            save_progress(progress)
            continue

        code = payload.get("error") or ""
        if status == 429 or code == "rate_limited":
            stopped = "the server's 120 uploads an hour limit"
            log("  reached the upload rate limit; the rest waits for the next run")
            break
        if status == 409 and code == "already_uploaded":
            skipped += 1
            progress["done"][key] = {"task_id": task["id"], "name": f["name"], "size": f["size"]}
            save_progress(progress)
            continue
        failed += 1
        progress["failed"][key] = f"{status} {code} {payload.get('message') or ''}".strip()
        save_progress(progress)
        log(f"  {status} {code} for {f['name']}: {payload.get('message') or payload}")

    save_progress(progress)
    log("")
    log(f"Uploaded {uploaded}, already there {skipped + len(already)}, failed {failed}.")
    if over_quota:
        log(f"{len(over_quota)} file(s) held back for the quota; raise it and rerun to upload them.")
    if stopped:
        log(f"Stopped on {stopped}. Run the script again to continue.")
    elif failed:
        log("Some files could not be uploaded; run the script again to retry them.")
    elif not over_quota and not missing:
        log("Everything in the manifest is on the server.")


if __name__ == "__main__":
    main(sys.argv[1:])
