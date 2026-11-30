from . import contract, selectors


def normalize(base, layers):
    return contract.fields(base), selectors.normalize_layers(layers, contract.fields)


def merge(base, layers):
    value = base.copy()
    for layer in layers:
        for field, replacement in layer["patch"].items():
            if replacement is None:
                value.pop(field, None)
            else:
                value[field] = replacement
    contract.enforce(value)
    value.setdefault("compression", "off")
    return value


def resolve(base, layers, tags):
    matched = [layer for layer in layers if selectors.matches(layer["when"], tags)]
    return merge(base, matched), [layer["id"] for layer in matched]
