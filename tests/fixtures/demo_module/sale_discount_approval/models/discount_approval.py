# -*- coding: utf-8 -*-
"""Approval record for a discounted sales order.

Deliberately dated: uses ``@api.one`` / ``@api.model_cr``, a ``name_get``
override, and ``states=`` on a field definition.
"""

from odoo import api, fields, models
from odoo.exceptions import UserError


class SaleDiscountApproval(models.Model):
    _name = "sale.discount.approval"
    _description = "Sale Discount Approval"
    _order = "create_date desc"

    name = fields.Char(string="Reference", required=True, copy=False, default="/")
    state = fields.Selection(
        [
            ("draft", "Draft"),
            ("submitted", "Submitted"),
            ("approved", "Approved"),
            ("refused", "Refused"),
        ],
        string="Status",
        default="draft",
        required=True,
        tracking=True,
    )
    order_id = fields.Many2one("sale.order", string="Sales Order", ondelete="cascade")
    requested_by_id = fields.Many2one(
        "res.users",
        string="Requested By",
        default=lambda self: self.env.user,
        states={"approved": [("readonly", True)], "refused": [("readonly", True)]},
    )
    approver_id = fields.Many2one("res.users", string="Approver")
    discount_percent = fields.Float(string="Discount (%)", digits=(5, 2))
    reason = fields.Text(string="Reason")

    _sql_constraints = [
        (
            "discount_percent_range",
            "CHECK(discount_percent >= 0 AND discount_percent <= 100)",
            "The discount percentage must be between 0 and 100.",
        ),
    ]

    @api.model_cr
    def init(self):
        """Legacy hook: ``@api.model_cr`` was removed from the ORM."""
        self.env.cr.execute(
            """
            CREATE INDEX IF NOT EXISTS sale_discount_approval_order_idx
            ON sale_discount_approval (order_id)
            """
        )

    @api.model
    def create(self, vals):
        if vals.get("name", "/") == "/":
            vals["name"] = self.env["ir.sequence"].next_by_code(
                "sale.discount.approval"
            ) or "/"
        return super(SaleDiscountApproval, self).create(vals)

    def name_get(self):
        """Legacy display-name hook, replaced by ``_compute_display_name``."""
        result = []
        for approval in self:
            label = approval.name
            if approval.order_id:
                label = "%s - %s" % (label, approval.order_id.name)
            if approval.discount_percent:
                label = "%s (%.2f%%)" % (label, approval.discount_percent)
            result.append((approval.id, label))
        return result

    @api.one
    def action_submit(self):
        """``@api.one`` changes the calling convention -- needs review."""
        if self.state != "draft":
            raise UserError("Only draft approvals can be submitted.")
        self.write({"state": "submitted"})
        return True

    @api.multi
    def action_approve(self):
        """``@api.multi`` is a no-op on modern Odoo and can be dropped."""
        for approval in self:
            if approval.state != "submitted":
                raise UserError("Only submitted approvals can be approved.")
            approval.write(
                {"state": "approved", "approver_id": self.env.user.id}
            )
        return True

    @api.multi
    def action_refuse(self):
        self.write({"state": "refused", "approver_id": self.env.user.id})
        return True
