# On-premises operator SOP · Revolut Business for Odoo 19

**Applies to connector 19.0.0.12.0 with timed cutover enabled.** Use this runbook for current accounts, savings and optional supplier drafts. Qualify a new version on a matched restore before activating it. Keep production approval, rehearsal and first live delivery as separate records.

## 1. Assign access before installing

| Role | Needs access to | Control |
|---|---|---|
| Deployment operator | Reviewed addon, service configuration and private host profile | Restrict shell, container administration and deploy rights. Exclude production database-backup export rights from this identity. |
| Backup operator | Encrypted database and filestore backups | Exclude production host profiles, their recovery copies and secret-manager access from this identity. |
| Odoo Settings administrator | Company connection wizard, journal mapping and schedules | Use individual accounts and restrict elevation. Provision scoped keys through a private channel. |
| Accounting administrator | Trusted supplier mappings, payment preparation and reconciliation | Independently verify bank account changes before trusting a payee. |
| Revolut approver | Review and release in Revolut Business | Use a separate bank login and review beneficiary account, currency, amount and execution date. Apply the business's approval rules. |

The wizard seals the API key and its signing private key in the database using the company vault key from the host profile. A database dump together with that profile can expose the bank credentials. Someone holding both could use a separate environment or API client to create genuine, potentially future-dated drafts. Those drafts still need submission in Revolut Business. A credential authorised for direct transfers carries greater risk. The application also checks database name, UUID, environment and neutralisation. These checks help prevent accidental use on a restored clone. Someone controlling the clone and the secrets could bypass them.

Review effective access through groups, CI runners, support accounts, hypervisors, service identities and break-glass credentials. Separate backup-download rights from deployment and secret access. A production root user or someone able to deploy arbitrary Odoo code can often reach both the runtime and its database directly. Separate logins alone cannot constrain that operator. Require reviewed deployments, tightly controlled privileged access, independent bank approval and audit of backup export, secret access and bank activity. Exercise emergency recovery under dual control. [OWASP secrets management guidance](https://cheatsheetseries.owasp.org/cheatsheets/Secrets_Management_Cheat_Sheet.html)

## 2. Install and establish custody

1. Record the Odoo major version, addon commit, database, company and prior configuration. Take a matched database/filestore backup and prove restore with the prior code. Keep the host key's recovery copy under separate custody.
2. Add the repository directory to the Odoo addons path, install its declared Python dependencies in the Odoo runtime, update the Apps list and install **Revolut Business Payments and Treasury**. For upgrades, update the module with the normal maintenance procedure.
3. Generate a unique Fernet vault key per company and environment. Set the Odoo service's `ODOO_REVOLUT_CONFIG` to a private JSON profile following the example in the [configuration guide](README.md). Restrict its directory and file to the service and designated custodian, mount it read-only, and restart the affected workers. Keep it out of Git, the filestore, database-backup bundles and logs.
4. For restored staging, neutralise the database, block production bank egress, use Sandbox keys and a different host profile, and verify the public callback targets the intended database. Odoo’s database neutralisation removes saved Revolut credentials and key expiry dates for every company, including encrypted keys in unfinished setup wizards. Existing clones need to be neutralised again using the updated addon. Keep the original backup and production host profile under separate access controls.

## 3. Provision the bank connections

| Purpose | Request from Revolut | Acceptance check |
|---|---|---|
| Current feeds | Accounts read and Transactions read on the intended current accounts | List the accounts and run an account-filtered transaction read for every currency. A successful empty list is valid. |
| Treasury | A read-only key with access to the savings account, separately if needed | Match a known statement credit to its specific positive savings leg. Verify an account-filtered read against that account ID. |
| Supplier drafts | Accounts read, Counterparties read and Payment drafts write, restricted to the intended funding accounts | Check each funding account is visible. In Sandbox create a draft and verify the same bank key is denied a direct transfer. |
| Webhook registration | Authority to register/manage the subscription; its signing secret verifies incoming deliveries | Use the callback and events below. Keep subscription management separate from ordinary feed and draft credentials. |

Register the appropriate public signing key for each API credential. Deliver the matching private PEM and API key privately to the setup operator. Keep counterparty-transfer write, internal-transfer write and unrelated scopes off the draft credential. Use a single read-only feed credential if it passes the required reads for every account. [Revolut API key setup](https://developer.revolut.com/docs/guides/api-console/create-key) · [Payment drafts](https://developer.revolut.com/docs/guides/manage-accounts/transfers/payment-drafts)

## 4. Configure the selected Odoo company

1. Open **Settings → Revolut Business**. Keep import schedules paused while configuring. The intervals and next execution times are shared database-wide. Review other mapped companies before changing them.
2. Open **Open connection setup → Connect read-only feeds**. Enter the current feed credentials. Use **Map another bank journal** or **Open journals → Revolut** to set each current journal's verified account ID, currency, first day and current-feed flag. For savings, set the verified savings account ID and first day on its journal. Use **Connect separate Treasury feed** when the savings key differs. Configure the feed before the draft and webhook credentials; reconnecting the principal feed clears those bindings.
3. Use **Enable payment drafts** for the draft key. On each funding journal's **Revolut** tab map each approved supplier's trusted Odoo bank account to independently verified Revolut counterparty and destination IDs. The connector supports same-currency outgoing payments. Perform savings withdrawals in Revolut Business.
4. In **Enable webhook delivery**, copy the full company callback URL. Register it at Revolut over public HTTPS for **TransactionCreated** and **TransactionStateChanged**. Store the subscription signing secret in the wizard. Choose **Webhook then retrieve**. For a combined current-and-savings deployment leave **Treasury feeds only** unticked. Verify the event worker is active and the URL reaches the intended Odoo company.

## 5. Rehearse and switch feeds

1. For every journal, reconcile the old provider through the intended boundary. Record statement balance, last imported rows and outstanding pre-cutover items. A transfer created before cutover but completed after it belongs to the handover exception list. Assign it to the old feed or reconcile it manually.
2. Record the actual cutover instant to the second in UTC. Set **Feed cutover** in the company's Settings before activating imports, taking the Odoo user's display timezone into account. Use the cutover date as each journal's first day. The later of the timestamp and journal start applies. Eligibility uses Revolut's **creation time**; the statement line uses its completion date. An item created exactly at cutover is eligible. Changing the cutover later changes cursor identity; treat that as a new controlled handover.
3. Set both scheduled checks to **6 hours**. Set the next execution to the next chosen slot, for example 00:15, 06:15, 12:15 or 18:15 UTC, then enable both. The event worker runs independently. Verify configured interval, units, active flags and next runs after saving.
4. On an isolated restore exercise a signed event, an unrelated event, a pre-cutover item that completes later, an item at the boundary, a missed intraday event on savings and a repeated retrieval. Confirm account, amount, dates, one matching line per leg and unchanged balances on replay. Check the dashboard as an ordinary Accounting user.
5. At production cutoff verify the same source, restore point, bank permissions and rollback time. Coordinate the old provider's last import and the new feed's first import per journal. Salt Edge and Revolut use different identities. Overlapping them in the live ledger can double-count cash. Only disconnect the old connection after verifying all journals it serves and keeping an agreed route for outstanding items.

## 6. Run, monitor and recover

A signed callback queues work. The Odoo worker reads Revolut and imports completed mapped legs; delivery and worker availability determine latency. The timed recovery queries the bank independently, including the current UTC day. A quiet successful poll counts as coverage. Check per-journal cursors, scheduled jobs, webhook retries, row identities and statement balances. The Enterprise Accounting dashboard hides **Connect bank** for a healthy mapped feed. Failures, stale coverage or disabled schedules require investigation. Keep real native reconnect/error controls available for other connections.

For a supplier payment open the registered unsent manual payment in Accounting, select **Prepare in Revolut**, then review the bank draft ID. The approver opens **Transfers → Draft** in Revolut Business, verifies the details and submits the draft there. Reconcile using the completed bank transaction. If the response is uncertain, search Revolut by the original Odoo request ID before any further action. Never infer settlement from draft creation.

For feed errors inspect credential scope, expiry, account mapping, callback signature/time, worker retries, and incomplete or unsupported transactions. Preserve the cursor and compare with bank statements before replay. If credentials may have escaped, revoke the affected bank key promptly, review pending/scheduled drafts at the bank, rotate the signing material and re-establish the bindings. Review who accessed the profile and exports. For an operational rollback pause affected jobs and webhook processing, preserve bank-side events/drafts and restore matched code, database and filestore under the release procedure. Verify balances and reconcile the outage window before resuming either provider. Restoring Odoo does not remove a draft from Revolut.
