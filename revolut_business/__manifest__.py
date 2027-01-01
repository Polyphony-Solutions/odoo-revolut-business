{
    "name": "Revolut Business Payments and Treasury",
    "version": "19.0.0.12.0",
    "depends": ["account"],
    "author": "Polyphony Solutions",
    "website": "https://polyphony.solutions/",
    "category": "Accounting/Accounting",
    "summary": "Send supplier payments and import savings transactions with Revolut Business",
    "description": "Synchronise bank journals and initiate payments through Revolut Business.",
    "license": "LGPL-3",
    "external_dependencies": {"python": ["requests", "cryptography"]},
    "data": ["security/ir.model.access.csv", "security/rules.xml", "views/connect.xml", "views/settings.xml", "views/journal.xml", "views/payment.xml", "data/cron.xml"],
    "installable": True,
}
