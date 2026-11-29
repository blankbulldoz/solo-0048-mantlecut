from . import contract, selectors


def normalize(base, layers):
    return contract.fields(base), selectors.normalize_layers(layers, contract.fields)


def normalize_patch(patch):
    return contract.fields(patch, patch=True)


def resolve(base, layers, tags):
    value = base.copy()
    matched = []
    for layer in layers:
        if selectors.matches(layer["when"], tags):
            matched.append(layer["id"])
            for field, replacement in layer["patch"].items():
                if replacement is None:
                    value.pop(field, None)
                else:
                    value[field] = replacement
    contract.enforce(value)
    value.setdefault("compression", "off")
    return value, matched


def apply_patch(value, patch):
    result = value.copy()
    for field, replacement in patch.items():
        if replacement is None:
            result.pop(field, None)
        else:
            result[field] = replacement
    contract.enforce(result)
    result.setdefault("compression", "off")
    return result
