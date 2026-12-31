<img src="brand/polyphony-navy.gif" alt="Polyphony Solutions" width="180" height="180">

# Revolut Business for Odoo 20

**Beta — for controlled testing with production data.** Use a read-only Revolut credential and a dedicated validation journal. Compare each import with the bank statement before using it for accounting. For a draft-only trial, grant Payment drafts write and keep direct transfers disabled.

Polyphony Solutions maintains this independent integration for self-hosted Odoo Accounting. Import current-account and Treasury transactions by scheduled polling or signed webhook. Businesses use their own Revolut credentials. Outgoing payments require a separate opt-in.

Add the repository directory to the Odoo addons path, update the apps list, then install **Revolut Business Payments and Treasury** (`revolut_business`). Configure one company and bank journal at a time. The host administrator supplies the credential vault configuration.

[Installation, setup and operating limits](revolut_business/README.md) · [GNU LGPL version 3](LICENSE)

[On-premises setup, cutover, security and operating SOP](revolut_business/ON-PREM-SOP.md)

## Odoo.sh project-profile test SOP

**Status:** Qualification procedure for Odoo 20 and connector 20.0.0.8.1 or later. An Odoo.sh customer result is still needed. The published beta 2 ZIP (20.0.0.8.0) predates this option.

**Purpose and scope.** Establish whether Odoo can read a harmless marker from the connected project's checkout, whether the same marker is available after a rebuild, and which staging builds receive it. This procedure tests file deployment and lookup. Bank requests, posted transactions, real credentials and enabled payment or feed jobs are unnecessary.

### 1. Prepare an isolated project

The operator needs commit access to a **private disposable Odoo.sh project**, permission to rebuild it, create a staging branch and open the build's Shell. Use an empty test database and a clean working tree (check `git status --short` before starting). If you exercise the production-to-staging copy workflow, use the production branch of this disposable project. Record the original commit, operator, UTC time and Odoo version. Keep evidence private if it identifies your project.

Include this addon revision in the project, directly or as a pinned Git submodule. Update the apps list and install **Revolut Business Payments and Treasury** in the disposable database. Leave its connection wizard, payment opt-in and feed schedules alone. Verify the branch uses this README's connector version in Apps.

The lookup order is:

1. If the Odoo service has `ODOO_REVOLUT_CONFIG` set, its host-file setting is authoritative. An empty or broken override is a configuration error.
2. Otherwise the addon looks for **`.config/revolut-business.json` in the connected customer repository**, at `/home/odoo/src/user/.config/revolut-business.json` on Odoo.sh. The addon's own submodule folder and the shell working directory do not determine the path.

Use a project without an existing Revolut profile or override. Stop if either already exists. Choose another disposable project instead of moving a real file, changing a service variable or printing a profile.

### 2. Commit a unique, harmless marker

In a **local checkout of the customer project**, at its Git root, run the following. It refuses to overwrite an existing file. It prints a random, non-secret marker. Save that value as the expected marker for every check.

```sh
python3 - <<'PY'
import json
from pathlib import Path
from uuid import uuid4

path = Path(".config/revolut-business.json")
path.parent.mkdir(exist_ok=True)
marker = "odoosh-profile-probe-" + uuid4().hex
with path.open("x", encoding="utf-8") as stream:
    json.dump({"probe": marker, "database": "__probe_only__",
               "uuid": "__probe_only__", "companies": {}}, stream)
    stream.write("\n")
print(marker)
PY
git add -- .config/revolut-business.json
git diff --cached --stat
git commit -m "Test Odoo.sh project profile with an inert marker"
git rev-parse HEAD
```

Push this commit to the disposable project's source branch and wait for a successful build. Record the commit and build ID. The marker contains no vault key, signing material, API token, webhook secret or usable company profile. **Keep live key material out of Git.** Anyone with repository or build access may read tracked files and their history.

### 3. Check the initial build from Odoo

Open **Shell** on that specific Odoo.sh build. Run `git -C /home/odoo/src/user rev-parse HEAD` and record the result. Open `odoo-bin shell` for the build database (use the build's displayed database name with `-d` if needed). Paste the block below after substituting the marker saved in step 2. Reuse the **same block and marker** for every subsequent build.

```python
import json
import os
from pathlib import Path
from odoo.addons.revolut_business.vault import config_path

expected_marker = "PASTE_THE_NON_SECRET_MARKER_HERE"
assert expected_marker.startswith("odoosh-profile-probe-")
assert "ODOO_REVOLUT_CONFIG" not in os.environ, "Host override present: stop this test"
expected_path = Path("/home/odoo/src/user/.config/revolut-business.json")
path = config_path()
if path is None:
    print("ABSENT")
else:
    assert path == expected_path, "Unexpected profile location"
    with path.open(encoding="utf-8") as stream:
        matches = json.load(stream) == {
            "probe": expected_marker, "database": "__probe_only__",
            "uuid": "__probe_only__", "companies": {}}
    print("MATCH" if matches else "DIFFERENT")
```

Exit the Odoo shell with `exit()`. Expect **MATCH**. This exercises the addon's own resolver and file access in an Odoo shell process. A successful `ls` alone proves less. Neither check establishes that a live bank connection works.

### 4. Rebuild the same source branch

Use the branch's Odoo.sh **Rebuild** action. Wait for a successful **new build ID** at the **same Git commit**. Open the new build's Shell and repeat step 3. **MATCH** means the file was available again from the deployed commit. Editing a running container by hand does not test this behaviour.

### 5. Check staging with and without the tracked file

1. Create a staging branch in the disposable project from the marker commit. Use the normal Odoo.sh staging database copy from the disposable production branch. Verify the source commit and record the staging build ID. Repeat step 3. **MATCH** demonstrates that staging with that checkout can read the same marker.
2. For a negative control, make a separate **staging-only** branch from that commit. Remove only the disposable marker, commit the removal and push that branch. Use a copy of the same disposable source database for this build too. Check the deployed commit. From the build's regular shell, run `git -C /home/odoo/src/user ls-tree --name-only HEAD -- .config/revolut-business.json`; expect no output. Repeat step 3 in the Odoo shell; expect **ABSENT**.
3. Interpret these observations together. **MATCH** on the marker branch and **ABSENT** on the marker-free branch show that availability follows the deployed Git tree in this experiment. A staging match on its own cannot tell you whether a database restore carried the file.

| Observation | Expected result | Record |
| --- | --- | --- |
| Initial build | MATCH | UTC time, branch, commit, build ID |
| Rebuild | MATCH | Same commit, different build ID |
| Staging with marker | MATCH | Staging commit, build ID, disposable copy source |
| Staging without marker | ABSENT | Marker-free commit, build ID, disposable copy source |

### 6. Resolve unexpected results and clean up

- **ABSENT where MATCH was expected:** check the deployed commit and `git ls-tree` as above. The marker belongs at the customer repository root, outside any addon submodule. Confirm the build completed and the installed revision provides `config_path`.
- **DIFFERENT, an unexpected file in the negative control, a host override, or an access error:** stop. Record the result or error type and build identity. Check source selection and path permissions with the project administrator. Do not print file contents, dump the environment, broaden permissions or switch to real keys to diagnose it.
- Remove the marker from the disposable source branch with a cleanup commit. Rebuild and repeat step 3; expect **ABSENT**. Remove the disposable staging branches/builds according to the project retention policy. The harmless marker remains in Git history.
- The operator records pass, fail or inconclusive for each row. If sharing a test report, include the connector revision, Odoo version, build roles and outcomes; omit project URLs, database identifiers, backups and configuration contents. Repeat after changes to checkout layout, hosting or the resolver.

A pass confirms only the behaviour measured on that project. In particular, a tracked file readable by staging is **unsuitable as a production-only vault key**. Odoo.sh webhook delivery, credential isolation and daily recovery require separate qualification.

[Odoo.sh containers and project layout](https://www.odoo.com/documentation/20.0/administration/odoo_sh/advanced/containers.html) · [Odoo.sh branches, builds and backups](https://www.odoo.com/documentation/20.0/administration/odoo_sh/getting_started/branches.html)
