/*
 * Legacy odoo.define() widget. Pre-OWL and pre-ES-module: detected and routed
 * to the AI, but always also marked needs_review because JS correctness is not
 * provable by a module install.
 */
odoo.define('sale_discount_approval.DiscountWidget', function (require) {
    'use strict';

    var AbstractField = require('web.AbstractField');
    var fieldRegistry = require('web.field_registry');
    var core = require('web.core');
    var _t = core._t;

    var DiscountWidget = AbstractField.extend({
        className: 'o_field_discount_approval',
        supportedFieldTypes: ['float'],
        events: {
            'click .o_discount_badge': '_onBadgeClicked',
        },

        _render: function () {
            var value = this.value || 0;
            var threshold = this.nodeOptions.threshold || 15;
            var cssClass = value > threshold ? 'text-danger' : 'text-muted';
            this.$el.empty();
            this.$el.append(
                $('<span/>', {
                    'class': 'o_discount_badge ' + cssClass,
                    text: value.toFixed(2) + '%',
                })
            );
        },

        _onBadgeClicked: function (ev) {
            ev.preventDefault();
            var value = this.value || 0;
            var threshold = this.nodeOptions.threshold || 15;
            if (value > threshold) {
                this.do_warn(
                    _t('Approval required'),
                    _t('This discount exceeds the configured threshold.')
                );
            }
        },
    });

    fieldRegistry.add('discount_approval', DiscountWidget);

    return DiscountWidget;
});
