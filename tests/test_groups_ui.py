#!/usr/bin/env python3
"""Groups section E2E (#184) — admin manages Linux groups through the UI.

Boots an isolated EthOS instance with a *stateful* stub for the root account
helper (ETHOS_USER_ACCOUNTS_HELPER), then drives the real Settings window:
create a group, add a member, remove a member and delete the group — every
step must come back from /api/groups (the stub stands in for /etc/group).
Also verifies the Groups section never appears for a non-admin.

Requires Playwright (`pip install -r requirements-dev.txt`). Skips when the
browser runtime is missing.

Run:  .venv/bin/python tests/test_groups_ui.py
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = tempfile.mkdtemp(prefix="ethos-groups-ui-")
STUB_DIR = Path(tempfile.mkdtemp(prefix="ethos-groups-ui-stub-"))
STUB_STATE = STUB_DIR / "state.json"
STUB = STUB_DIR / "ethos-user-accounts"
# Stateful stub: mutations persist so the re-rendered table reflects them,
# exactly like real /etc/group edits would.
STUB.write_text(
    """#!/usr/bin/env python3
import json, os, sys

STATE_PATH = os.environ["ETHOS_GROUPS_UI_STATE"]
request = json.loads(sys.stdin.read())
try:
    with open(STATE_PATH, encoding="utf-8") as fh:
        state = json.load(fh)
except Exception:
    state = {
        "next_gid": 1500,
        "groups": [
            {"name": "docker", "gid": 999, "members": [], "manageable": False},
            {"name": "staff", "gid": 1001, "members": ["alice"], "manageable": True},
        ],
    }

def save():
    with open(STATE_PATH, "w", encoding="utf-8") as fh:
        json.dump(state, fh)

action = request.get("action")
if action == "list_groups":
    print(json.dumps({"ok": True, "groups": state["groups"]}))
elif action == "create_group":
    name = str(request.get("name") or "")
    if any(group["name"] == name for group in state["groups"]):
        sys.stderr.write(f"Group '{name}' already exists\\n")
        sys.exit(1)
    gid = state["next_gid"]
    state["next_gid"] += 1
    state["groups"].append({"name": name, "gid": gid, "members": [], "manageable": True})
    state["groups"].sort(key=lambda group: group["name"])
    save()
    print(json.dumps({"ok": True, "name": name, "gid": gid}))
elif action == "delete_group":
    name = str(request.get("name") or "")
    state["groups"] = [group for group in state["groups"] if group["name"] != name]
    save()
    print(json.dumps({"ok": True, "name": name}))
elif action == "add_user_to_group":
    name = str(request.get("group") or "")
    username = str(request.get("username") or "")
    for group in state["groups"]:
        if group["name"] == name and username not in group["members"]:
            group["members"].append(username)
            group["members"].sort()
    save()
    print(json.dumps({"ok": True, "username": username, "group": name}))
elif action == "remove_user_from_group":
    name = str(request.get("group") or "")
    username = str(request.get("username") or "")
    for group in state["groups"]:
        if group["name"] == name and username in group["members"]:
            group["members"].remove(username)
    save()
    print(json.dumps({"ok": True, "username": username, "group": name}))
elif action == "create":
    # Account seeding for the member picker (POST /api/users); no Linux user.
    print(json.dumps({"ok": True, "username": request.get("username")}))
else:
    sys.stderr.write(f"unsupported action: {action}\\n")
    sys.exit(1)
""",
    encoding="utf-8",
)
STUB.chmod(0o755)
os.environ.update(
    {
        "ETHOS_DATA_DIR": DATA,
        "ETHOS_JWT_SECRET": "groups-ui-test",
        "ETHOS_PACKAGES_DEFAULT_SOURCE": "0",
        "ETHOS_USER_ACCOUNTS_HELPER": str(STUB),
        "ETHOS_GROUPS_UI_STATE": str(STUB_STATE),
    }
)
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from ui_wait import wait_for_js  # noqa: E402
from backend.routers.auth import _create_token  # noqa: E402

FAILURES = []


def check(name, ok, detail=""):
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
    if not ok:
        FAILURES.append(name)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_ready(base: str) -> bool:
    end = time.time() + 45
    while time.time() < end:
        try:
            urllib.request.urlopen(base + "/api/system/status", timeout=2)
        except urllib.error.HTTPError as exc:
            if exc.code == 401:
                return True
        except OSError:
            pass
        time.sleep(0.3)
    return False


def api(method: str, path: str, token: str, body: dict | None = None):
    request = urllib.request.Request(base_url + path, method=method)
    request.add_header("Authorization", f"Bearer {token}")
    data = json.dumps(body).encode() if body is not None else None
    if data is not None:
        request.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(request, data, timeout=15) as response:
        return json.loads(response.read() or b"{}")


def open_settings(page, base: str, token: str) -> None:
    page.add_init_script(f"localStorage.setItem('token', {json.dumps(token)});")
    page.goto(base)
    # CSP has no unsafe-eval: string wait_for_function would be rejected on the VM.
    wait_for_js(page, "() => typeof window.openApp === 'function'", timeout=20000)
    page.wait_for_timeout(1200)
    page.evaluate("window.openApp('settings')")
    page.wait_for_selector('[data-testid="settings-shell"]', timeout=15000)


base_url = ""


def main() -> int:
    global base_url
    port = free_port()
    base_url = f"http://127.0.0.1:{port}"
    base = base_url
    token = _create_token("admin", "admin", "admin")
    user_token = _create_token("viewer", "viewer", "user")

    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT,
        env=os.environ.copy(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        if not wait_ready(base):
            print((proc.stderr.read() if proc.stderr else "")[-2000:])
            return 1

        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            print("playwright is not installed — skipping")
            return 0

        # Seed one account so the add-member picker has a candidate.
        api("POST", "/api/users", token, {"username": "bob", "password": "Str0ngPass!23", "role": "user"})

        with sync_playwright() as playwright:
            try:
                browser = playwright.chromium.launch()
            except Exception as exc:  # browser binary missing
                print(f"chromium unavailable ({exc}) — skipping")
                return 0

            context = browser.new_context(viewport={"width": 1400, "height": 900})
            page = context.new_page()
            errors = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            open_settings(page, base, token)

            check("admin sees the Groups rail item", page.locator('[data-testid="settings-nav-groups"]').count() == 1)
            page.click('[data-testid="settings-nav-groups"]')
            page.wait_for_selector('[data-testid="settings-groups-panel"]', timeout=20000)
            page.wait_for_selector('[data-testid="settings-groups-row-staff"]', timeout=20000)

            check(
                "groups table lists the stub groups",
                page.locator('[data-testid="settings-groups-row-docker"]').count() == 1
                and page.locator('[data-testid="settings-groups-row-staff"]').count() == 1,
            )
            docker_row = page.locator('[data-testid="settings-groups-row-docker"]')
            check(
                "system group is read-only",
                docker_row.locator("text=system").count() == 1
                and docker_row.locator("[data-group-action]").count() == 0,
            )
            check(
                "manageable group offers mutations",
                page.locator('[data-testid="settings-groups-add-member-staff"]').count() == 1
                and page.locator('[data-testid="settings-groups-delete-staff"]').count() == 1
                and page.locator('[data-testid="settings-groups-remove-staff-alice"]').count() == 1,
            )

            # Create a group through the UI.
            page.click('[data-testid="settings-groups-new"]')
            page.wait_for_selector('[data-testid="settings-groups-name-input"]', timeout=10000)
            page.fill('[data-testid="settings-groups-name-input"]', "photographers")
            page.click('[data-testid="modal-form-ok"]')
            page.wait_for_selector('[data-testid="settings-groups-row-photographers"]', timeout=20000)
            check("created group appears in the table", True)

            # Add a member through the picker.
            page.click('[data-testid="settings-groups-add-member-photographers"]')
            page.wait_for_selector('[data-testid="settings-groups-member-select"]', timeout=10000)
            page.select_option('[data-testid="settings-groups-member-select"]', "bob")
            page.click('[data-testid="modal-form-ok"]')
            page.wait_for_selector('[data-testid="settings-groups-member-photographers-bob"]', timeout=20000)
            check("added member shows up on the group row", True)

            # Remove the member again.
            page.click('[data-testid="settings-groups-remove-photographers-bob"]')
            page.wait_for_selector('[data-testid="ethos-modal-ok"]', timeout=10000)
            page.click('[data-testid="ethos-modal-ok"]')
            page.wait_for_selector(
                '[data-testid="settings-groups-member-photographers-bob"]', state="detached", timeout=20000
            )
            check("removed member disappears from the group row", True)

            # Delete the group.
            page.click('[data-testid="settings-groups-delete-photographers"]')
            page.wait_for_selector('[data-testid="ethos-modal-ok"]', timeout=10000)
            page.click('[data-testid="ethos-modal-ok"]')
            page.wait_for_selector('[data-testid="settings-groups-row-photographers"]', state="detached", timeout=20000)
            check("deleted group disappears from the table", True)

            check("no page errors (admin)", not errors, "; ".join(errors[:3]))

            # Non-admin: the Groups section must not exist in the rail at all.
            user_context = browser.new_context(viewport={"width": 1280, "height": 900})
            user_page = user_context.new_page()
            user_errors = []
            user_page.on("pageerror", lambda exc: user_errors.append(str(exc)))
            open_settings(user_page, base, user_token)
            check(
                "non-admin has no Groups rail item",
                user_page.locator('[data-testid="settings-nav-groups"]').count() == 0,
            )
            check("no page errors (non-admin)", not user_errors, "; ".join(user_errors[:3]))

            browser.close()

        return 1 if FAILURES else 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        shutil.rmtree(DATA, ignore_errors=True)
        shutil.rmtree(STUB_DIR, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
