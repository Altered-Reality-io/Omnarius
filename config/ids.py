def is_id(value):
    """A string that can be a primary key: ASCII digits, 1 .. 2**63-1. str.isdigit() alone
    also accepts "\u00b2" and numbers Postgres can't store, which 500 instead of matching nothing."""
    return isinstance(value, str) and value.isascii() and value.isdigit() and 0 < int(value) < 2**63


def id_list(values, limit):
    return [v for v in values if is_id(v)][:limit]
