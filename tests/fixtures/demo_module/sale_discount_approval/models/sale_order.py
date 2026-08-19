# -*- coding: utf-8 -*-
"""Sales order extension: discount total and approval gate."""

from odoo import api, fields, models
from odoo.exceptions import UserError

DEFAULT_APPROVAL_THRESHOLD = 15.0


class SaleOrder(models.Model):
    _inherit = "sale.order"

    discount_approval_id = fields.Many2one(
        "sale.discount.approval",
        string="Discount Approval",
        copy=False,
        readonly=True,
        states={"done": [("readonly", True)], "cancel": [("readonly", True)]},
    )
    discount_total = fields.Monetary(
        string="Total Discount",
        compute="_compute_discount_total",
        store=True,
        currency_field="currency_id",
    )
    discount_percent = fields.Float(
        string="Discount (%)",
        compute="_compute_discount_total",
        store=True,
        digits=(5, 2),
    )
    needs_discount_approval = fields.Boolean(
        string="Needs Approval",
        compute="_compute_needs_discount_approval",
        store=True,
    )

    @api.depends(
        "order_line.price_unit",
        "order_line.discount",
        "order_line.product_uom_qty",
        "amount_untaxed",
    )
    def _compute_discount_total(self):
        for order in self:
            gross = 0.0
            for line in order.order_line:
                gross += line.price_unit * line.product_uom_qty
            order.discount_total = gross - order.amount_untaxed
            order.discount_percent = (
                (order.discount_total / gross) * 100.0 if gross else 0.0
            )

    @api.depends("discount_percent")
    def _compute_needs_discount_approval(self):
        threshold = self._get_approval_threshold()
        for order in self:
            order.needs_discount_approval = order.discount_percent > threshold

    @api.model
    def _get_approval_threshold(self):
        param = self.env["ir.config_parameter"].sudo().get_param(
            "sale_discount_approval.threshold"
        )
        try:
            return float(param) if param else DEFAULT_APPROVAL_THRESHOLD
        except (TypeError, ValueError):
            return DEFAULT_APPROVAL_THRESHOLD

    @api.multi
    def action_request_discount_approval(self):
        """``@api.multi`` is redundant -- the body already iterates ``self``."""
        approvals = self.env["sale.discount.approval"]
        for order in self:
            if not order.needs_discount_approval:
                raise UserError(
                    "Order %s does not exceed the discount threshold." % order.name
                )
            if order.discount_approval_id:
                raise UserError(
                    "Order %s already has a pending approval." % order.name
                )
            approval = approvals.create(
                {
                    "order_id": order.id,
                    "discount_percent": order.discount_percent,
                    "state": "submitted",
                }
            )
            order.discount_approval_id = approval.id
        return True

    def name_get(self):
        """Legacy display-name hook, replaced by ``_compute_display_name``."""
        result = []
        for order in self:
            name = order.name
            if order.needs_discount_approval:
                name = "%s [approval required]" % name
            result.append((order.id, name))
        return result

    @api.multi
    def action_confirm(self):
        for order in self:
            approval = order.discount_approval_id
            if order.needs_discount_approval and (
                not approval or approval.state != "approved"
            ):
                raise UserError(
                    "Order %s requires an approved discount approval." % order.name
                )
        return super(SaleOrder, self).action_confirm()
