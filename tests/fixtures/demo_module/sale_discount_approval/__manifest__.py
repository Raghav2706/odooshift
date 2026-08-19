# -*- coding: utf-8 -*-
# Deliberately dated v18 manifest -- exercises the manifest rules:
#   * version string is 18.0.x.y.z and must be rewritten to 19.0.x.y.z
#   * 'qweb' was removed in favour of the 'assets' bundle
#   * 'active' was replaced by 'auto_install' long ago
{
    "name": "Sale Discount Approval",
    "summary": "Require manager approval for sales orders above a discount threshold.",
    "description": """
Sale Discount Approval
======================

Adds an approval workflow to sales orders whose total discount exceeds a
configurable threshold. Intentionally written against Odoo 18 idioms so it can
be used as a migration fixture.
""",
    "author": "OdooShift Demo",
    "website": "https://example.invalid/odooshift",
    "category": "Sales",
    "version": "18.0.1.0.0",
    "license": "LGPL-3",
    "depends": ["base", "sale_management"],
    "data": [
        "security/ir.model.access.csv",
        "views/discount_approval_views.xml",
        "views/sale_order_views.xml",
        "report/discount_report.xml",
    ],
    "qweb": [
        "static/src/xml/discount_widget.xml",
    ],
    "assets": {
        "web.assets_backend": [
            "sale_discount_approval/static/src/js/discount_widget.js",
        ],
    },
    "active": False,
    "installable": True,
    "application": False,
}
