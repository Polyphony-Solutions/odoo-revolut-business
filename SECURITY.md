# Security policy

## Report a vulnerability

Please report suspected vulnerabilities privately. Do not put details in a public issue or pull request.

1. Open the repository's **Security** tab and select **Report a vulnerability**.
2. If that button is missing, open an issue that only asks for a private security contact. Leave out the details.

Include the connector version, the Odoo version, the steps to reproduce and the likely impact. Never include live API keys, signing keys, vault keys, webhook secrets or customer bank data.

If a credential may have been exposed, revoke it in Revolut Business first. Then follow section 6 of the [operator SOP](revolut_business/ON-PREM-SOP.md).

## Supported versions

Security fixes are made on the `20.0` branch for Odoo 20 and the `19.0` branch for Odoo 19. Use the latest version for your Odoo release.
