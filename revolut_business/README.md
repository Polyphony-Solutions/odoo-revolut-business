# Revolut Business for Odoo 20

**Beta — for controlled testing with production data.** Use a read-only Revolut credential and a dedicated validation journal. Compare each import with the bank statement before using it for accounting. For a draft-only trial, grant Payment drafts write and keep direct transfers disabled.

Open-source integration for self-hosted Odoo 20, Community or Enterprise. Each business operates its own Revolut API connection. The app sends requests directly from its Odoo workers to Revolut. Installation leaves the Treasury scheduler inactive.

[On-premises setup, cutover, security and operating SOP](ON-PREM-SOP.md)

## Configure a company

Each customer creates its own Business API key in the Revolut API Console. For a feed, grant **Accounts read** and **Transactions read** only. Register an Ed25519 public key if required for the selected permissions. Keep the matching PEM private. Use a different key for each environment. Odoo checks that the required reads succeed. The customer verifies the effective permissions in Revolut.

The hosting administrator sets `ODOO_REVOLUT_CONFIG` to a private, service-readable JSON file outside the addons directory, database, backups of the database and filestore. Provision a distinct Fernet key for each company and environment, generated using `cryptography.fernet.Fernet.generate_key()`. Keep a protected backup of this host key. Losing it requires re-entering the credentials. Replace these placeholders:

```json
{
  "database": "YOUR_DATABASE",
  "uuid": "YOUR_DATABASE_UUID",
  "companies": {
    "1": {
      "environment": "sandbox",
      "vault_key": "YOUR_COMPANY_FERNET_KEY"
    }
  }
}
```

On Odoo.sh, when the host variable is unset, version 20.0.0.8.1 also checks `.config/revolut-business.json` at the connected customer repository root. A configured host path takes precedence even if it is broken. Test this option using an inert marker. Staging running the same code revision may receive a copy. Keep production secrets outside Git.

From version 20.0.0.12.0 the connector refuses a **production** environment in this project file. Sandbox still works. If you have no other option and accept that everyone with repository or staging access can read the vault key, a Settings administrator can create the system parameter `revolut_business.allow_production_project_profile` with the Boolean value true.

 See the [full Odoo.sh rebuild and staging test SOP](../README.md#odoosh-project-profile-test-sop).

In the appropriate Odoo company, a Settings administrator with Accounting access opens **Accounting → Configuration → Revolut Business setup**. Select **Connect read-only feeds**, enter the API key and, for a signing-enabled key, its signing private PEM. After Odoo tests both read endpoints, select a bank journal, the matching current account or a verified Treasury interest credit, and the first uncovered statement day. Activating the shared schedule starts all journals already mapped to that schedule. During parallel operation with Salt Edge, use a separate validation journal or an isolated copy. The two providers have different transaction identifiers.

To add another journal, choose **Map another bank journal**. This reuses the saved feed connection.

For draft payments, map a trusted funding journal and beneficiary as described below. Select **Enable payment drafts** and use an account-scoped key with Accounts read, Counterparties read and Payment drafts write. Production draft keys need a signing key. Select **Prepare in Revolut** on a registered outgoing manual payment. Review the draft under **Transfers → Draft** in Revolut. The draft action records the bank ID and leaves the Odoo payment unsent. If the outcome is uncertain, find the draft by its Odoo request ID before proceeding. Enabling drafts replaces any stored direct-payment key. Disabling outgoing payments removes both modes.

For direct payments, reopen setup and select **Enable direct outgoing payments**. Use a distinct key for the same business with Accounts read, Counterparties read and Transfers to counterparties write, and its signing PEM. Production payment keys without a signing key are refused. Setup checks for a common account using read requests. The bank controls transfer authority and any required approvals. **Disable outgoing payments** removes the saved payment credential. Status lookup uses the feed key. Replacing the feed credential clears payment and webhook setup. Older host-file feed credentials still work, but that key is unencrypted. Settings shows a reminder until you reconnect the feed. On upgrade, recreate any previously combined credential as a read-only key and explicitly opt in again before sending payments.

### Feed modes in Settings

Use a public HTTPS hostname routed to this Odoo database. In setup choose **Enable webhook delivery**, copy its callback URL and register a Revolut Business v2 webhook for `TransactionCreated` and `TransactionStateChanged`. Use a separate credential with webhook management permission to register it. Paste the returned webhook signing secret into Odoo and apply. After secret rotation, save the new secret here. To stop delivery, remove the subscription at Revolut and choose **Return to scheduled polling** in Odoo.

Go to **Settings → Revolut Business** in the selected company. Choose **Scheduled polling** or **Webhook then retrieve**. Configure the current-account and Treasury schedules here. Their activation and intervals apply across the database; feed mode and credentials belong to the selected company.

In webhook mode, a signed, timestamp-checked event queues the provider transaction ID and requests an immediate Odoo scheduled-action run independently of the polling interval. The HTTP response acknowledges queueing. The worker fetches the transaction with the company’s feed key and imports completed legs only for mapped accounts in the configured date range. Pending transactions and temporary failures are retried. Workers, bank availability and webhook delivery affect latency. For a Treasury-only connection select **Treasury feeds only** under **Settings → Revolut Business**. The native signed callback then looks up the notified ID only in account-filtered transaction lists for the company’s mapped savings journals. The worker shares a lookup per journal across its batch. Unrelated notifications create no statement line. Map only the authorised accounts and currencies. Mixed/current-account delivery continues to use direct transaction retrieval.

For the date-only legacy configuration, enable the Treasury recovery schedule and set it to **1 day** for an independent missed-delivery check. Webhook reads cover today and the previous UTC day. The daily job follows its own closed-day cursor from the first uncovered day, including older notifications and late completions on pending days. Both paths use the same statement-line identity. A full 1,000-row result requires review. The schedule is shared across mapped Treasury journals in the database.

An imported statement line is evidence of a completed bank transaction. Match the amount, currency and customer reference before using it for invoice reconciliation or order fulfilment. Repeated notifications and scheduled recovery use the same unique leg identifier. Keep scheduled recovery enabled to cover missed events. In webhook mode, current-account polling catches up after six quiet hours; Treasury recovery reads closed UTC days. Switching to scheduled polling stops event-based retrieval for the company. The connection wizard also supports removing the webhook secret.

[Revolut webhook registration](https://developer.revolut.com/docs/guides/manage-accounts/webhooks/manage-webhooks) · [Signature verification](https://developer.revolut.com/docs/guides/manage-accounts/webhooks/verify-the-payload-signature)

In Accounting, open each bank journal and select the **Revolut** tab. On the outgoing journal select **Current account**, enter its Revolut account ID and verify the currency. For each payee, verify the bank details in both systems before mapping the trusted Odoo bank account to its Revolut counterparty and destination account IDs. This release supports same-currency payments to existing counterparties.

On a registered unsent manual payment, an Accounting administrator selects **Prepare Revolut payment**, checks the amount and recipient. A different Accounting administrator then selects **Send via Revolut** within one hour. **Check Revolut status** reads back the provider result. If submission is uncertain, investigate the original request ID before making any further payment. Check settlement through ordinary Odoo reconciliation.

For a current-account feed, tick **Import current-account transactions** on the mapped journal and set **First day to import**. In **Settings → Revolut Business**, enable the current-account schedule. The interval defaults to 15 minutes and is shared by the opted-in journals. The action runs separately from the hourly Treasury import. Allow a full last day for the previous feed, reconcile its closing balance, then start the direct feed on the first uncovered UTC day. Avoid overlapping imports from another provider for the same journal.

The feed tracks pending transaction IDs across runs and imports completed legs. Re-reading the same completed leg keeps its existing bank transaction. Fees and previously imported legs with conflicting amounts or dates require review.

For Treasury, select **Treasury savings**, enter a verified interest transaction ID from a credit matched to the savings statement (or the account ID for a listed savings account), and choose the first day after the last reconciled import. Independently compare a known credited interest row and closing balance with the actual savings statement before activating the scheduled action. For a verified credit, the feed obtains and records the savings account ID from the positive transaction leg in the journal currency. A mismatch with an existing account binding stops the import. The feed reads closed UTC days, up to seven per hourly run. It creates signed bank transaction amounts using the completed date and the selected account leg. Pending items hold the cursor. Fees and a full 1,000-row day require review. The initial version does not detect later revisions to closed imported days. Reconcile against the monthly statement, including transfers previously entered by hand.

## Customer consent and OAuth

The current connector uses customer-owned Business API keys. Revolut documents the earlier Business API access-token flow as legacy. Its separate Open Banking API supports customer consent for regulated third-party providers. Before offering that option, confirm the production onboarding route for the intended countries, the certificate and registration requirements, and whether the authorised API covers Business GBP savings interest, transaction notifications and supplier payments. Use separate consents for account information and payment initiation. Keep partner credentials out of the distributed addon. No certified OAuth connection is included in this build.

[Business API authentication](https://developer.revolut.com/docs/guides/manage-accounts/get-started/make-your-first-api-request) · [Open Banking production access](https://developer.revolut.com/docs/guides/build-banking-apps/introduction-to-the-open-banking-api/who-can-access-the-api)

### Protecting the public callback

The addon works on the existing public HTTPS address of your Odoo database. Webhook setup displays a company-specific callback URL with an unguessable final segment. Copy the whole URL to Revolut. Odoo also requires a fresh Revolut signature for each notification. The URL alone grants no access to bank data or payments.

Existing subscriptions can continue using their previous URL after upgrade. To switch, open **Enable webhook delivery**, copy the new URL to the existing Revolut subscription and apply setup with its signing secret. Applying setup disables the old URL for that company. Changing the Odoo database name or rotating its database secret also changes the displayed URL. Scheduled polling needs no public callback.

The addon accepts JSON POST deliveries up to 256 KiB. Unrecognised callback tokens and callbacks for companies in polling mode are rejected before opening the Revolut credential. On the new URL each Odoo worker allows an immediate burst of 100 correctly addressed requests per company, replenishing at 10 per second. Excess requests receive HTTP 429 with Retry-After before Odoo opens the signing credential. The original URL has no unguessable segment, so its allowance is counted per sender address. Enable Odoo proxy mode behind a reverse proxy so that senders are told apart. This limit operates independently in each worker and resets on restart. Customer proxy configuration is optional. Application checks run after the hosting platform has accepted the connection, so network bandwidth and worker availability still depend on the host.

Version 20.0.0.6.0 validates the timestamp and signature-header format before loading the signing secret or consuming the body. It authenticates the raw body with HMAC before parsing the event. An identical authenticated payload receives HTTP 204 on retry, even after its original retrieval job has completed. A private per-company receipt holds the payload digest and receipt time. Odoo's scheduled cleanup removes receipts older than two days. Upgrade the module to initialise the receipt table.


### Separate read-only access for savings

A single read-only feed credential is sufficient when it can read transactions on every mapped account. To use two, configure the current-account feed first, map the verified savings account on its journal, then choose **Connect separate Treasury feed** in connection setup. The wizard checks an account-filtered transaction read. Treasury recovery and webhook lookups use the separate credential. With both kinds of journal enabled, webhooks look for the notified transaction in recent lists scoped to each mapped account. Keep scheduled recovery active for older or delayed transactions.

On the Enterprise Accounting dashboard, a healthy Revolut feed suppresses the native **Connect bank** invitation for its journal. Health uses the scheduled job and actual feed cursor, including successful empty reads. A funding mapping for drafts alone is insufficient. Existing native provider reconnect controls are preserved.

### Beneficiary check

Before a draft is created, and both when a direct payment is prepared and when it is sent, the connector reads the mapped counterparty from Revolut. It continues only if the counterparty is active and the mapped account has the payment currency and the same bank account as the trusted Odoo bank account. Nothing is submitted if the check fails or Revolut is unavailable.

Odoo needs either the IBAN, or the account number with its clearing number (the sort code in the UK). If Revolut holds neither a sort code nor another routing code for the account, the BIC is compared instead. Counterparties known only by Revtag have no bank details to compare, so pay them in Revolut Business.

### Key expiry and vault key rotation

Enter the key's expiry date when you save it. **Settings → Revolut Business** lists the saved credentials and their dates. A daily job logs a warning from 30 days before expiry.

To change the vault key of a company:

1. In the host profile, move the current `vault_key` to `vault_key_previous` and set a new `vault_key`.
2. In connection setup choose **Re-encrypt saved credentials** and apply.
3. Remove `vault_key_previous` from the host profile. Old database backups still need the old key, so keep or destroy it according to your backup policy.

This replaces the encryption key only. If a Revolut API key may have been exposed, revoke it in Revolut.

### Security log

Security events are written to the Odoo server log on lines containing `revolut_security`. They cover rejected webhooks, connection and feed mode changes, beneficiary mappings, payment actions, failed beneficiary checks and expiring keys. They hold record and user IDs and, for webhooks, the sender address. They never hold keys, tokens or bank account numbers. Repeated webhook rejections are sampled. Collect these lines centrally, alert on `WARNING` entries and keep them for at least six months, as the [NCSC recommends](https://www.ncsc.gov.uk/guidance/introduction-logging-security-purposes).

### Community and Enterprise

The same module runs on Odoo 20 Community and Enterprise. It detects which rules apply when it runs, so there is no setting to change.

| | Community | Enterprise with Accounting |
|---|---|---|
| Bank feeds, webhooks and payments | Yes | Yes |
| Paying a bill in full | Odoo marks the payment **Reconciled** at once. It can be sent to Revolut until it is matched or marked as sent. | Odoo marks the payment **Paid**. It can be sent to Revolut until it is reconciled, matched or marked as sent. |
| Payments reconciled by hand | Cannot be sent, unless they pay a bill | Cannot be sent |

On Community, set an outstanding payments account on the journal's **Manual** payment method. Without one, Odoo may treat a bill payment as already matched, and the connector then refuses to send it.

### Upgrading to 20.0.0.12.0

Before upgrading a database that sends drafts or direct payments:

- Add **Counterparties read** to the draft and payment keys.
- Add a signing key to production draft and payment keys in Revolut, then save the API key and its PEM again in connection setup.
- Make sure two Accounting administrators are available for direct payments. Payments already prepared but not sent must be prepared again on a new payment.
- Check that supplier bank accounts in Odoo have an IBAN or a clearing number.
- If production uses the Git project profile, move it to `ODOO_REVOLUT_CONFIG` or set the system parameter described above.

The connector needs `requests` 2.31.0 and `cryptography` 41.0.7 or later. Check this with `pip install -r requirements.txt` from the repository root, or use your operating system packages. Install security updates for both.

### Run the tests

With Docker available, run `sh .github/run-tests.sh` from the repository root.
