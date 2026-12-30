# Revolut Business for Odoo 20

**Beta — for controlled testing with production data.** Use a read-only Revolut credential and a dedicated validation journal. Compare each import with the bank statement before using it for accounting. Keep outgoing payments disabled during the trial.

Polyphony Solutions maintains this independent integration for self-hosted Odoo Accounting. Import current-account and Treasury transactions by scheduled polling or signed webhook. Businesses use their own Revolut credentials. Outgoing payments require a separate opt-in.

Add the repository directory to the Odoo addons path, update the apps list, then install **Revolut Business Payments and Treasury** (`revolut_business`). Configure one company and bank journal at a time. The host administrator supplies the credential vault configuration.

[Installation, setup and operating limits](revolut_business/README.md) · [GNU LGPL version 3](LICENSE)
