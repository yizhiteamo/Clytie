"""Tool parameter schemas that constrain the same argument object."""

from jsonschema import Draft202012Validator
from referencing import Registry
from referencing.jsonschema import specification_with

_DRAFT = specification_with(Draft202012Validator.META_SCHEMA["$id"])


def parameter_nodes(schema):
    """Walk same-instance applicators, including local references, once per node."""
    resource = _DRAFT.create_resource(schema)
    pending = [(schema, Registry().resolver_with_root(resource))]
    seen = set()
    while pending:
        node, resolver = pending.pop()
        if not isinstance(node, dict) or id(node) in seen:
            continue
        seen.add(id(node))
        yield node

        for keyword in ("$ref", "$dynamicRef"):
            if keyword in node:
                resolved = resolver.lookup(node[keyword])
                pending.append((resolved.contents, resolved.resolver))
        children = [node[key] for key in ("not", "if", "then", "else") if key in node]
        children.extend(node.get("dependentSchemas", {}).values())
        for keyword in ("allOf", "anyOf", "oneOf"):
            children.extend(node.get(keyword, ()))
        for child in children:
            if isinstance(child, dict):
                pending.append((child, resolver.in_subresource(_DRAFT.create_resource(child))))
