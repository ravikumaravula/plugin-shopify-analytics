"""
demo/update_schema.py: refresh demo/admin_schema.graphql from Shopify.

Downloads the public schema of the Admin API version the plugin uses, checks
every query of the plugin against it (deprecated fields count as errors), and saves the part those queries touch.
The fake Shopify and the tests run on that file. Run it after changing a query
or API_VERSION:

    python demo/update_schema.py
"""

from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

import httpx
from graphql import (
    GraphQLEnumType, GraphQLInterfaceType, GraphQLObjectType, NoDeprecatedCustomRule, TypeInfo, TypeInfoVisitor, Visitor,
    build_client_schema,
    get_introspection_query, get_named_type, parse, print_ast, print_type, specified_rules, validate, visit)

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import shopify_analytics_queries as q  # noqa: E402

SCHEMA_URL = f"https://shopify.dev/admin-graphql-direct-proxy/{q.API_VERSION}"
OUTPUT = Path(__file__).resolve().parent / "admin_schema.graphql"


def documents() -> dict[str, str]:
    """Every query the plugin can send, by the name of its constant."""
    return {name: text for name, text in vars(q).items()
            if name.isupper() and not name.startswith("_") and isinstance(text, str) and "query " in text}


class DropDescriptions(Visitor):
    """Shopify's documentation texts would make the file twenty times longer."""

    @staticmethod
    def enter(node, *_):
        return replace(node, description=None) if getattr(node, "description", None) else None


def trim(schema, texts) -> str:
    """The types, fields and arguments used by `texts`, as SDL."""
    fields: dict[str, set[str]] = {}
    named: set[str] = set()

    class Collect(Visitor):
        def __init__(self, info: TypeInfo) -> None:
            super().__init__()
            self.info = info

        def enter_field(self, node, *_):
            parent, field = self.info.get_parent_type(), self.info.get_field_def()
            if parent and field and not node.name.value.startswith("__"):
                fields.setdefault(parent.name, set()).add(node.name.value)
                named.add(get_named_type(field.type).name)
                named.update(get_named_type(a.type).name for a in field.args.values())

    for text in texts:
        info = TypeInfo(schema)
        visit(parse(text), TypeInfoVisitor(info, Collect(info)))

    # An object behind an interface needs the interface's fields too.
    for name in list(fields):
        kind = schema.type_map[name]
        if isinstance(kind, GraphQLInterfaceType):
            for member in schema.get_possible_types(kind):
                fields.setdefault(member.name, set()).update(fields[name])
                named.add(member.name)
    parts = []
    for name in sorted(named | set(fields)):
        kind = schema.type_map[name]
        if name in ("String", "Int", "Float", "Boolean", "ID"):
            continue
        if isinstance(kind, (GraphQLObjectType, GraphQLInterfaceType)):
            config = kind.to_kwargs()
            config["fields"] = {n: f for n, f in kind.fields.items() if n in fields[name]}
            config["interfaces"] = [i for i in kind.interfaces if i.name in fields]
            kind = type(kind)(**config)
        else:
            assert isinstance(kind, GraphQLEnumType) or not hasattr(kind, "fields"), f"input type {name} is not trimmed"
        parts.append(print_type(kind))
    roots = f"schema {{ query: {schema.query_type.name} }}" if schema.query_type.name != "Query" else ""
    document = parse("\n\n".join(filter(None, [roots, *parts])))
    return print_ast(visit(document, DropDescriptions())) + "\n"


def main() -> None:
    reply = httpx.post(SCHEMA_URL, json={"query": get_introspection_query()}, timeout=120)
    reply.raise_for_status()
    schema = build_client_schema(reply.json()["data"], assume_valid=True)
    texts = documents()
    problems = [f"{name}: {e.message}" for name, text in texts.items()
                for e in validate(schema, parse(text), [*specified_rules, NoDeprecatedCustomRule])]
    if problems:
        sys.exit("\n".join(problems))
    header = (f"# Part of Shopify's Admin GraphQL schema, version {q.API_VERSION}: only what this plugin's queries use.\n"
              f"# Written by demo/update_schema.py from {SCHEMA_URL}. Do not edit.\n\n")
    OUTPUT.write_text(header + trim(schema, texts.values()), encoding="utf-8")
    print(f"{len(texts)} queries are valid for {q.API_VERSION}; wrote {OUTPUT.name}")


if __name__ == "__main__":
    main()
