"""Whole-instance upgrade for an Odoo.sh project.

The module pipeline in :mod:`app.pipeline` migrates one module's *code*. An
instance upgrade has three more parts, and this package owns them:

* **inventory** -- what is installed, and who is responsible for upgrading each
  module (Odoo's upgrade service, us, OCA, or a paid-app vendor);
* **code** -- run the module pipeline over every module whose code we own and
  lay the results out as an Odoo.sh branch for the target version;
* **verification** -- snapshot business totals on the source database and
  compare them with the upgraded staging database.

The database itself is upgraded by Odoo.sh (Upgrade tab on a staging branch).
Odoo publishes no API for that button, so the platform prepares everything
around it and checks the result, rather than pretending to press it.
"""
