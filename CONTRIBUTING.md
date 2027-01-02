# Contributing

Open a pull request against the supported Odoo branch. Before a change can merge, its submitter and commit authors need coverage under the [Polyphony contributor agreement](https://github.com/Polyphony-Solutions/contributors#signing-process). Individuals and companies can register there once for all participating addons.

For Odoo 20, Polyphony runs the addon tests on a disposable local runner. The **Polyphony Odoo tests** status appears on the pull request after the runner tests its proposed merge with `20.0`. Resolve any merge conflicts first. You can run the suite yourself with `sh .github/run-tests.sh` on a machine with Docker.
