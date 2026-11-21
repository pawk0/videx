"""Encoding contract models for the wire without losing PATCH omission semantics."""

from pydantic import BaseModel, JsonValue

from videx_contracts.common import Contract


def to_wire(model: BaseModel) -> dict[str, JsonValue]:
    """JSON-ready value keeping omitted fields omitted (the server materializes defaults)."""
    return model.model_dump(mode="json", exclude_unset=True)


def canonical_value(model: BaseModel) -> dict[str, JsonValue]:
    """JSON-ready value for canonical digests (docs/API.md section 3).

    Documented defaults are materialized, except in presence-sensitive models (PATCH-style
    commands, origin details, resolutions) where omission and explicit ``null`` differ.
    """
    keep_omission = isinstance(model, Contract) and model.presence_sensitive
    fields_set = model.model_fields_set
    names = [n for n in type(model).model_fields if not keep_omission or n in fields_set]
    # Scalars reuse the model's own serializers (timestamps, UUIDs).
    dumped = model.model_dump(mode="json", include=set(names))
    out: dict[str, JsonValue] = {}
    for name in names:
        value: object = getattr(model, name)
        if isinstance(value, BaseModel):
            out[name] = canonical_value(value)
        elif isinstance(value, list) and any(isinstance(i, BaseModel) for i in value):  # pyrefly: ignore[unknown-variable-type]
            out[name] = [
                canonical_value(i) if isinstance(i, BaseModel) else dumped[name]
                for i in value  # pyrefly: ignore[unknown-variable-type]
            ]
        else:
            out[name] = dumped[name]
    return out
