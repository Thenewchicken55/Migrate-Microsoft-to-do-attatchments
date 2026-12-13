#!/usr/bin/env python3
"""Download the files attached to Microsoft To Do tasks.

Reads todo.json (the export the OpenTodo "Switch from Microsoft To Do" guide's
PowerShell script writes) to find the tasks that carry files, asks Microsoft Graph
for each task's attachments, downloads them into attachments/files/ and writes
attachments/manifest.json, which upload_to_opentodo.py reads.

Sign-in is Microsoft's device code flow: the script prints a code and a URL, you
enter the code in a browser once. Only Tasks.Read is requested, so nothing in
Microsoft To Do changes.
"""

import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

GRAPH = "https://graph.microsoft.com/v1.0"
CLIENT_ID = "14d82eec-204b-4c2f-b7e8-296a70dab67e"
# Microsoft's To Do attachment routes answer 401 to a read-only Tasks.Read token on
# personal accounts, which $expand=attachments papers over with an empty list, so the
# files need Tasks.ReadWrite. The script still only sends GET.
SCOPE = "https://graph.microsoft.com/Tasks.ReadWrite offline_access"
TOKEN_PATH = os.path.expanduser("~/.config/ms-todo-attachments/token.json")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TODO_JSON = os.path.join(ROOT, "todo.json")
OUT = os.path.join(ROOT, "attachments")
FILES = os.path.join(OUT, "files")
MANIFEST = os.path.join(OUT, "manifest.json")


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def tenant():
    return os.environ.get("MS_TENANT", "common")


def post_form(url, fields):
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"}
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            payload = json.loads(body)
        except ValueError:
            payload = {"error": "http_error", "error_description": body}
        payload["_status"] = e.code
        return payload


def load_token():
    try:
        with open(TOKEN_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def save_token(tok):
    os.makedirs(os.path.dirname(TOKEN_PATH), mode=0o700, exist_ok=True)
    tmp = TOKEN_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(tok, f)
    os.replace(tmp, TOKEN_PATH)


def from_response(resp):
    tok = {
        "access_token": resp["access_token"],
        "refresh_token": resp.get("refresh_token", ""),
        "expires_at": time.time() + int(resp.get("expires_in", 3600)) - 120,
        "scope": SCOPE,
    }
    return tok


def refresh(tok):
    if not tok.get("refresh_token"):
        return None
    resp = post_form(
        f"https://login.microsoftonline.com/{tenant()}/oauth2/v2.0/token",
        {
            "grant_type": "refresh_token",
            "client_id": CLIENT_ID,
            "refresh_token": tok["refresh_token"],
            "scope": SCOPE,
        },
    )
    if "access_token" not in resp:
        return None
    return from_response(resp)


def device_code():
    start = post_form(
        f"https://login.microsoftonline.com/{tenant()}/oauth2/v2.0/devicecode",
        {"client_id": CLIENT_ID, "scope": SCOPE},
    )
    if "device_code" not in start:
        raise SystemExit(
            "Microsoft refused the sign-in request: "
            + start.get("error_description", json.dumps(start))
        )
    log("")
    log("  Open  " + start["verification_uri"])
    log("  and enter the code  " + start["user_code"])
    log("")
    log("Signing in with the account you use in Microsoft To Do...")
    interval = int(start.get("interval", 5))
    deadline = time.time() + int(start.get("expires_in", 900))
    while time.time() < deadline:
        time.sleep(interval)
        resp = post_form(
            f"https://login.microsoftonline.com/{tenant()}/oauth2/v2.0/token",
            {
                "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                "client_id": CLIENT_ID,
                "device_code": start["device_code"],
            },
        )
        if "access_token" in resp:
            log("Signed in.")
            return from_response(resp)
        err = resp.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        raise SystemExit(
            "Sign-in failed: " + resp.get("error_description", json.dumps(resp))
        )
    raise SystemExit("The sign-in code expired. Run the script again.")


def access_token(relogin=False):
    tok = load_token()
    if relogin and tok:
        os.remove(TOKEN_PATH)
        tok = None
    if tok and tok.get("scope") != SCOPE:
        tok = None
    if tok and tok.get("access_token") and tok.get("expires_at", 0) > time.time():
        return tok["access_token"]
    if tok:
        fresh = refresh(tok)
        if fresh:
            save_token(fresh)
            return fresh["access_token"]
    tok = device_code()
    save_token(tok)
    return tok["access_token"]


def graph_get(url, token, raw=False, tries=4):
    for attempt in range(tries):
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {token}", "Accept": "*/*"},
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                data = r.read()
                if raw:
                    return data, r.headers.get("Content-Type", "")
                return json.loads(data.decode()) if data else {}, ""
        except urllib.error.HTTPError as e:
            if e.code == 403 or (e.code == 401 and "attachments" in url):
                raise RuntimeError(
                    "Microsoft refused the attachment route for this token. Sign in again with "
                    "--relogin so it asks for Tasks.ReadWrite; a read-only Tasks.Read token cannot "
                    "read To Do attachments on a personal account."
                )
            if e.code == 401 and attempt == 0:
                fresh = refresh(load_token() or {})
                if fresh:
                    save_token(fresh)
                    token = fresh["access_token"]
                    continue
            if e.code in (429, 503, 504) or 500 <= e.code < 600:
                wait = int(e.headers.get("Retry-After") or (2 ** attempt))
                log(f"  Graph answered {e.code}, waiting {wait}s")
                time.sleep(min(wait, 120))
                continue
            body = e.read().decode("utf-8", "replace")[:400]
            raise RuntimeError(f"Graph {e.code} for {url}: {body}")
        except urllib.error.URLError as e:
            if attempt == tries - 1:
                raise RuntimeError(f"Graph unreachable: {e.reason}")
            time.sleep(2 ** attempt)
    raise RuntimeError(f"Graph kept failing for {url}")


def q(s):
    return urllib.parse.quote(s, safe="")


def safe_name(name, fallback="file"):
    name = (name or "").replace("\x00", "").replace("/", "_").replace("\\", "_").strip()
    name = name.lstrip(".") or fallback
    if len(name) > 120:
        stem, ext = os.path.splitext(name)
        name = stem[: 120 - len(ext)] + ext
    return name


def targets(doc):
    lists = doc if isinstance(doc, list) else doc.get("value") or doc.get("lists") or []
    out = []
    for li, lst in enumerate(lists):
        if not isinstance(lst, dict):
            continue
        list_id = lst.get("id") or ""
        list_name = lst.get("displayName") or f"list {li + 1}"
        for task in lst.get("tasks") or []:
            if not isinstance(task, dict):
                continue
            if not (task.get("hasAttachments") or task.get("attachments")):
                continue
            if not task.get("id"):
                continue
            out.append(
                {
                    "list_id": list_id,
                    "list_name": list_name,
                    "ms_task_id": task["id"],
                    "title": task.get("title") or "",
                }
            )
    return out


def store(data, name, digest):
    folder = os.path.join(FILES, digest[:2])
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{digest}_{safe_name(name)}")
    if not (os.path.exists(path) and os.path.getsize(path) == len(data)):
        tmp = path + ".part"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    return os.path.relpath(path, OUT)


def write_manifest(manifest):
    os.makedirs(OUT, exist_ok=True)
    tmp = MANIFEST + ".tmp"
    with open(tmp, "w") as f:
        json.dump(manifest, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, MANIFEST)


def main(argv):
    limit = None
    if "--limit" in argv:
        limit = int(argv[argv.index("--limit") + 1])

    if not os.path.exists(TODO_JSON):
        raise SystemExit(f"No todo.json next to this script (looked in {ROOT}).")
    with open(TODO_JSON) as f:
        doc = json.load(f)

    todo = targets(doc)
    log(f"{len(todo)} Microsoft To Do tasks report attachments.")

    token = access_token(relogin="--relogin" in argv)

    old = {}
    if os.path.exists(MANIFEST):
        with open(MANIFEST) as f:
            for task in json.load(f).get("tasks", []):
                old[task.get("ms_task_id")] = task

    manifest = {"source": "microsoft-todo", "tasks": []}
    failed = 0
    files_total = 0
    for i, target in enumerate(todo, 1):
        if limit and i > limit:
            break
        tid = target["ms_task_id"]
        if tid in old and old[tid].get("files"):
            manifest["tasks"].append(old[tid])
            files_total += len(old[tid]["files"])
            continue
        entry = dict(target, files=[], links=[], errors=[])
        base = f"{GRAPH}/me/todo/lists/{q(target['list_id'])}/tasks/{q(tid)}/attachments"
        try:
            page, _ = graph_get(base, token)
        except RuntimeError as e:
            entry["errors"].append(str(e))
            failed += 1
            manifest["tasks"].append(entry)
            continue
        for att in page.get("value") or []:
            kind = att.get("@odata.type") or ""
            url = att.get("sourceUrl") or att.get("webUrl")
            if kind.endswith("taskExternalReference") or (not kind.endswith("taskFileAttachment") and url):
                entry["links"].append({"name": att.get("name") or url, "url": url})
                continue
            att_id = att.get("id")
            if not att_id:
                continue
            name = safe_name(att.get("name"), "attachment")
            try:
                data, ctype = graph_get(f"{base}/{q(att_id)}/$value", token, raw=True)
            except RuntimeError as e:
                entry["errors"].append(str(e))
                failed += 1
                continue
            digest = hashlib.sha256(data).hexdigest()
            rel = store(data, name, digest)
            entry["files"].append(
                {
                    "attachment_id": att_id,
                    "name": name,
                    "content_type": ctype or att.get("contentType") or "application/octet-stream",
                    "size": len(data),
                    "sha256": digest,
                    "path": rel,
                }
            )
            log(f"  [{i}/{len(todo)}] {target['list_name']} / {target['title'][:50]}: {name} ({len(data)} bytes)")
            time.sleep(0.05)
        manifest["tasks"].append(entry)
        files_total += len(entry["files"])
        if i % 25 == 0:
            write_manifest(manifest)
    write_manifest(manifest)

    with_files = [t for t in manifest["tasks"] if t["files"]]
    log("")
    log(f"{len(with_files)} tasks, {files_total} files downloaded into {OUT}")
    if failed:
        log(f"{failed} download(s) failed; run again to retry them.")
    empty = [t for t in manifest["tasks"] if not t["files"] and not t["errors"]]
    if empty:
        log(f"{len(empty)} task(s) reported attachments but Graph returned none.")
    links = sum(len(t["links"]) for t in manifest["tasks"])
    if links:
        log(f"{links} link attachment(s) seen; the OpenTodo import already brought these in.")
    log(f"Next: python3 {os.path.relpath(os.path.join(ROOT, 'scripts/upload_to_opentodo.py'), os.getcwd())} --dry-run")


if __name__ == "__main__":
    main(sys.argv[1:])
