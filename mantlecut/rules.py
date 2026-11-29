from . import contract, selectors


def normalize(base, layers):
    return contract.fields(base), selectors.normalize_layers(layers, contract.fields)


def trace(base, layers, tags):
    value = base.copy()
    matched = []
    writes = {field: [{"by": "base", "action": "set", "value": raw}] for field, raw in base.items()}
    for layer in layers:
        if selectors.matches(layer["when"], tags):
            matched.append(layer["id"])
            for field, replacement in layer["patch"].items():
                chain = writes.setdefault(field, [])
                if replacement is None:
                    chain.append({"by": layer["id"], "action": "delete"})
                    value.pop(field, None)
                else:
                    chain.append({"by": layer["id"], "action": "set", "value": replacement})
                    value[field] = replacement
    contract.enforce(value)
    if "compression" not in value:
        value["compression"] = "off"
        writes.setdefault("compression", []).append({"by": "default", "action": "set", "value": "off"})
    return value, matched, writes


def resolve(base, layers, tags):
    value, matched, _ = trace(base, layers, tags)
    return value, matched


def sources(value, writes):
    rows = []
    for field in contract.ORDER:
        chain = writes.get(field)
        if chain and field in value:
            rows.append({"field": field, "value": value[field], "source": chain[-1]["by"], "chain": chain})
    return rows
