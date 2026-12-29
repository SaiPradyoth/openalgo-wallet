from marshmallow import Schema, fields, validate


class WalletViewSchema(Schema):
    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))


class WalletReleaseSchema(Schema):
    """Called by a strategy right after it confirms an exit fill, to release
    the capital reservation the wallet guard made when the entry was placed
    and true up today's realized P&L.
    """

    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    wallet_tier = fields.Str(required=True)
    capital_amount = fields.Float(required=True, validate=validate.Range(min=0))
    realized_pnl = fields.Float(missing=0.0)
    symbol = fields.Str(missing=None, allow_none=True)
    exchange = fields.Str(missing=None, allow_none=True)
    broker_order_id = fields.Str(missing=None, allow_none=True)
    reason = fields.Str(missing=None, allow_none=True)
    strategy = fields.Str(missing=None, allow_none=True)


class WalletKillSwitchSchema(Schema):
    apikey = fields.Str(required=True, validate=validate.Length(min=1, max=256))
    active = fields.Bool(required=True)
    reason = fields.Str(missing=None, allow_none=True)
