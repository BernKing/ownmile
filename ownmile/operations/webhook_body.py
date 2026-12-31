"""Decode a signed webhook only after its raw bytes have been authenticated."""
import json


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Repeated webhook field")
    return result


def _invalid_constant(_):
    raise ValueError("Invalid JSON number")


def decode_event(raw):
    return json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields, parse_constant=_invalid_constant)
