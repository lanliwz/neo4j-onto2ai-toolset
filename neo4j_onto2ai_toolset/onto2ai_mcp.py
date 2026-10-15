import json
import sys
import os
import keyword
import re
from typing import List, Union, Optional, Dict, Any

# Add project root to sys.path to allow running as a script
project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if project_root not in sys.path:
    sys.path.insert(0, project_root)

from mcp.server.fastmcp import FastMCP
from neo4j_onto2ai_toolset.onto2ai_tool_config import (
    semanticdb,
    get_llm,
    get_staging_db,
    NEO4J_STAGING_DB_NAME,
)
from neo4j_onto2ai_toolset.onto2ai_core.prefixes import PREFIXES_CANON
from neo4j_onto2ai_toolset.onto2ai_logger_config import logger
from neo4j_onto2ai_toolset.onto2ai_core.schema_types import DataModel, Node, Relationship, Property
from neo4j_onto2ai_toolset.onto2ai_core.application_materializer import (
    materialize_application_relationships,
    project_data_model,
)
from neo4j_onto2ai_toolset.onto2ai_utility import get_full_schema, get_schema

mcp = FastMCP("Onto2AI")

# --- UTILITIES ---
def _open_staging_reader(database: Optional[str] = None):
    """Open the database used by Modeller-style browse tools."""
    return get_staging_db(database or NEO4J_STAGING_DB_NAME)


def to_camel_case(text):
    if not text: return text
    import re
    text_str = str(text)
    
    # Check for all caps
    if text_str.isupper():
        # Just split by underscore or non-word chars
        parts = [p.lower() for p in re.split(r'[^a-zA-Z0-9]+', text_str) if p]
    else:
        # Mixed case: Transition from lowercase/number to uppercase
        s = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', text_str)
        # Split and lowercase
        parts = [p.lower() for p in re.split(r'[^a-zA-Z0-9]+', s) if p]
        
    if not parts: return text_str
    # Return camelCase
    return parts[0] + ''.join(word.capitalize() for word in parts[1:])


def _decode_relationship_properties(value: Any) -> List[Property]:
    """Decode schema definitions stored on an application relationship."""
    if not value:
        return []
    try:
        items = json.loads(value) if isinstance(value, str) else value
    except (TypeError, json.JSONDecodeError):
        logger.warning("Ignoring invalid relationship property metadata: %r", value)
        return []
    if not isinstance(items, list):
        return []
    return [
        Property.model_validate(item)
        for item in items
        if isinstance(item, dict) and item.get("name")
    ]

def _to_pascal_case_label(label: str) -> str:
    """Convert ontology labels/predicates to valid PascalCase Python class names."""
    tokens = re.findall(r"[A-Za-z0-9]+", str(label or ""))
    if not tokens:
        return "Model"

    # If label starts with a numeric token, move it to a suffix for a valid identifier.
    if tokens and tokens[0].isdigit():
        suffix = tokens[0]
        head = "".join(t.capitalize() for t in tokens[1:]) or "Model"
        return f"{head}_{suffix}"

    name = "".join(t.capitalize() for t in tokens)
    if not name:
        return "Model"
    if name[0].isdigit():
        name = f"Model_{name}"
    return name

def _to_snake_case(name: str) -> str:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(name or ""))
    s = re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_").lower()
    if not s:
        s = "field"
    if s[0].isdigit():
        s = f"f_{s}"
    if keyword.iskeyword(s):
        s = f"{s}_"
    return s

def _to_enum_member_name(name: str) -> str:
    """Convert arbitrary labels to safe UPPER_SNAKE_CASE enum member names."""
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(name or ""))
    s = re.sub(r"[^A-Za-z0-9]+", "_", s).strip("_").upper()
    if not s:
        s = "UNKNOWN"
    if s[0].isdigit():
        s = f"VALUE_{s}"
    if keyword.iskeyword(s.lower()):
        s = f"{s}_"
    return s

def _neo4j_label_key_for_uri(uri: Optional[str]) -> Optional[str]:
    """Return the rdflib-neo4j label key used for resources typed by ``uri``."""
    if not uri:
        return None

    uri_str = str(uri)
    best_prefix: Optional[tuple[str, str]] = None
    for prefix, base in PREFIXES_CANON.items():
        if uri_str.startswith(base):
            if best_prefix is None or len(base) > len(best_prefix[1]):
                best_prefix = (prefix, base)

    if not best_prefix:
        return None

    prefix, base = best_prefix
    local = uri_str[len(base):].strip("#/")
    if not local:
        return None
    return f"{prefix}__{local}"

def _class_key_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Build Cypher parameter rows mapping class URIs to rdflib-neo4j type labels."""
    seen = set()
    keys: List[Dict[str, str]] = []
    for row in rows:
        uri = row.get("ClassURI") or row.get("SourceClassURI") or row.get("uri")
        label_key = _neo4j_label_key_for_uri(uri)
        if not uri or not label_key:
            continue
        item = (str(uri), label_key)
        if item in seen:
            continue
        seen.add(item)
        keys.append({"uri": str(uri), "label_key": label_key})
    return keys

def _map_type(type_name: str, class_by_norm: Dict[str, str]) -> str:
    """Map ontology/graph types to Python type names."""
    raw = str(type_name or "").strip()
    if not raw:
        return "str"

    norm = raw.lower().replace(" ", "").replace("_", "")
    if "xmlschema#" in norm:
        norm = norm.split("xmlschema#", 1)[1]
    elif "xmlschema/" in norm:
        norm = norm.rsplit("/", 1)[-1]
    if norm.startswith("xsd:"):
        norm = norm[4:]

    if norm in {"string", "str"}:
        return "str"
    if norm in {"integer", "int"}:
        return "int"
    if norm in {"decimal"}:
        return "Decimal"
    if norm in {"float", "double", "number"}:
        return "float"
    if norm in {"boolean", "bool"}:
        return "bool"
    if norm == "date":
        return "date"
    if norm in {"datetime", "datetimeoffset", "timestamp"}:
        return "datetime"

    return class_by_norm.get(norm, "str")

def _merge_cardinality(cards: List[str], has_duplicates: bool) -> str:
    """Conservative cardinality merge when same predicate appears multiple times."""
    normalized = [str(c or "").strip() for c in cards if c is not None]
    if has_duplicates:
        return "0..*"
    if "1..*" in normalized:
        return "1..*"
    if "0..*" in normalized:
        return "0..*"
    if "1" in normalized and "0..1" not in normalized and "optional" not in normalized:
        return "1"
    if "1" in normalized and ("0..1" in normalized or "optional" in normalized):
        return "0..1"
    if "0..1" in normalized:
        return "0..1"
    if "optional" in normalized:
        return "0..1"
    return "0..1"

def _render_field_line(
    field_name: str,
    alias: str,
    py_type: str,
    cardinality: str,
    description: Optional[str],
    unique: bool = False,
) -> str:
    desc = json.dumps(description if description is not None else "")
    field_args = [f'alias="{alias}"', f"description={desc}"]
    if unique:
        field_args.append('json_schema_extra={"unique": True}')
    field_args_str = ", ".join(field_args)
    if cardinality == "1":
        return f'    {field_name}: {py_type} = Field({field_args_str})'
    if cardinality == "1..*":
        return (
            f'    {field_name}: List[{py_type}] = Field('
            f'default_factory=list, min_length=1, {field_args_str})'
        )
    if cardinality == "0..*":
        return f'    {field_name}: List[{py_type}] = Field(default_factory=list, {field_args_str})'
    return f'    {field_name}: Optional[{py_type}] = Field(default=None, {field_args_str})'

def _generate_pydantic_strict(data_model: DataModel) -> str:
    """Deterministic strict-parity generator from DataModel to Pydantic v2 code.

    Supports class inheritance: rdfs__subClassOf relationships are used to
    emit proper Python class hierarchy (child(Parent)) and inherited fields
    are omitted from child classes to avoid redefinition.
    """
    nodes = data_model.nodes or []
    relationships = data_model.relationships or []

    class_nodes = [n for n in nodes if (n.type or "owl__Class") == "owl__Class"]
    named_individual_nodes = [n for n in nodes if n.type == "owl__NamedIndividual"]
    named_individual_labels = {n.label for n in named_individual_nodes}

    class_name_by_label = {n.label: _to_pascal_case_label(n.label) for n in class_nodes}
    class_label_by_name = {name: label for label, name in class_name_by_label.items()}
    class_by_norm = {
        re.sub(r"[^a-z0-9]+", "", n.label.lower()): class_name_by_label[n.label]
        for n in class_nodes
    }

    # --- Build subclass map from rdfs__subClassOf relationships ---
    # child_label -> parent_label  (single-inheritance; first parent wins)
    subclass_map: Dict[str, str] = {}
    parent_labels_by_class: Dict[str, set[str]] = {}
    for r in relationships:
        if r.type != "rdfs__subClassOf":
            continue
        child = r.start_node_label
        parent = r.end_node_label
        if child in class_name_by_label and parent in class_name_by_label:
            subclass_map.setdefault(child, parent)  # keep first parent only
            parent_labels_by_class.setdefault(child, set()).add(parent)

    def _is_ancestor_type(ancestor_type: str, descendant_type: str) -> bool:
        """Return whether one generated class type is an ancestor of another."""
        ancestor = class_label_by_name.get(ancestor_type)
        descendant = class_label_by_name.get(descendant_type)
        if not ancestor or not descendant or ancestor == descendant:
            return False
        pending = list(parent_labels_by_class.get(descendant, set()))
        visited: set[str] = set()
        while pending:
            current = pending.pop()
            if current == ancestor:
                return True
            if current in visited:
                continue
            visited.add(current)
            pending.extend(parent_labels_by_class.get(current, set()))
        return False

    # --- Topological sort: parents before children ---
    def _topo_sort(class_labels: List[str]) -> List[str]:
        visited: set = set()
        order: List[str] = []

        def visit(label: str) -> None:
            if label in visited:
                return
            visited.add(label)
            parent = subclass_map.get(label)
            if parent and parent in class_name_by_label:
                visit(parent)
            order.append(label)

        for lbl in class_labels:
            visit(lbl)
        return order

    # Build enum discovery from rdf__type links: NamedIndividual -> Class.
    enum_members_by_class: Dict[str, List[str]] = {}
    individual_to_enum_class: Dict[str, str] = {}
    for r in relationships:
        if r.type != "rdf__type":
            continue
        if r.start_node_label not in named_individual_labels:
            continue
        if r.end_node_label not in class_name_by_label:
            continue
        enum_members_by_class.setdefault(r.end_node_label, []).append(r.start_node_label)
        individual_to_enum_class[r.start_node_label] = r.end_node_label

    enum_class_labels = set(enum_members_by_class.keys())

    edge_type_by_key: Dict[tuple[str, str], str] = {}
    attributed_relationships: Dict[tuple[str, str], Relationship] = {}
    for relationship in relationships:
        if not relationship.properties:
            continue
        key = (relationship.type, relationship.end_node_label)
        edge_type_by_key[key] = (
            f"{_to_pascal_case_label(_to_snake_case(relationship.type))}To"
            f"{_to_pascal_case_label(relationship.end_node_label)}Edge"
        )
        attributed_relationships.setdefault(key, relationship)

    # Build per-class predicate entries from node properties and relationships.
    # own_fields[label] = {alias -> entries}  (only the class's OWN fields)
    own_fields: Dict[str, Dict[str, List[Dict[str, Any]]]] = {}
    for n in class_nodes:
        if n.label in enum_class_labels:
            continue
        own_fields[n.label] = {}

        for p in (n.properties or []):
            alias = p.name
            own_fields[n.label].setdefault(alias, []).append(
                {
                    "type": _map_type(p.type, class_by_norm),
                    "cardinality": p.cardinality or ("1" if p.mandatory else "0..1"),
                    "description": p.description,
                    "unique": getattr(p, "unique", False),
                }
            )

    for r in relationships:
        if r.type in ("rdf__type", "rdfs__subClassOf"):
            continue
        src = r.start_node_label
        if src not in own_fields:
            continue
        alias = r.type
        edge_type = edge_type_by_key.get((r.type, r.end_node_label))
        if edge_type:
            tgt_class = edge_type
        elif r.end_node_label in enum_class_labels:
            tgt_class = class_name_by_label[r.end_node_label]
        elif r.end_node_label in individual_to_enum_class:
            tgt_class = class_name_by_label[individual_to_enum_class[r.end_node_label]]
        else:
            tgt_class = class_name_by_label.get(r.end_node_label, "str")
        own_fields[src].setdefault(alias, []).append(
            {
                "type": tgt_class,
                "cardinality": getattr(r, "cardinality", "0..1"),
                "description": r.description,
                "unique": getattr(r, "unique", False),
                "range_kind": getattr(r, "range_kind", None),
            }
        )

    # Collect inherited field aliases for each class (walk ancestry chain).
    def _inherited_aliases(label: str) -> set:
        parent = subclass_map.get(label)
        if not parent or parent not in own_fields:
            return set()
        return set(own_fields[parent].keys()) | _inherited_aliases(parent)

    lines: List[str] = [
        "from __future__ import annotations",
        "",
        "from datetime import date, datetime",
        "from decimal import Decimal",
        "from enum import Enum",
        "from typing import List, Optional",
        "",
        "from pydantic import BaseModel, ConfigDict, Field",
        "",
    ]

    # Render enum classes first.
    for enum_label in [n.label for n in class_nodes if n.label in enum_class_labels]:
        cls = class_name_by_label[enum_label]
        enum_node = next((n for n in class_nodes if n.label == enum_label), None)
        lines.append(f"class {cls}(Enum):")
        doc = (enum_node.description if enum_node else "") or ""
        lines.append(f'    """{doc}"""')
        used_members = set()
        members = sorted(set(enum_members_by_class.get(enum_label, [])))
        if not members:
            lines.append("    pass")
        else:
            for member in members:
                member_name = _to_enum_member_name(member)
                base_name = member_name
                idx = 2
                while member_name in used_members:
                    member_name = f"{base_name}_{idx}"
                    idx += 1
                used_members.add(member_name)
                lines.append(f'    {member_name} = {json.dumps(member)}')
        lines.append("")

    # Edge models preserve attributed Neo4j relationships without promoting
    # them to ontology or domain concepts.
    for key, relationship in attributed_relationships.items():
        edge_class = edge_type_by_key[key]
        target_class = class_name_by_label.get(
            relationship.end_node_label,
            _to_pascal_case_label(relationship.end_node_label),
        )
        lines.append(f"class {edge_class}(BaseModel):")
        lines.append(
            f'    """Properties carried by the {relationship.type} relationship."""'
        )
        lines.append("")
        lines.append('    model_config = ConfigDict(populate_by_name=True, extra="forbid")')
        lines.append("")
        lines.append(f"    target: {target_class}")
        for prop in relationship.properties:
            lines.append(
                _render_field_line(
                    _to_snake_case(prop.name),
                    prop.name,
                    _map_type(prop.type, class_by_norm),
                    prop.cardinality or ("1" if prop.mandatory else "0..1"),
                    prop.description or "",
                    unique=prop.unique,
                )
            )
        lines.append("")

    # Topologically sorted non-enum class labels for rendering.
    non_enum_labels = [n.label for n in class_nodes if n.label not in enum_class_labels]
    sorted_labels = _topo_sort(non_enum_labels)

    for label in sorted_labels:
        n = next((x for x in class_nodes if x.label == label), None)
        if n is None:
            continue

        cls = class_name_by_label[n.label]

        # Determine base class: parent Pydantic model or BaseModel.
        parent_label = subclass_map.get(n.label)
        if parent_label and parent_label in class_name_by_label:
            base_cls = class_name_by_label[parent_label]
        else:
            base_cls = "BaseModel"

        lines.append(f"class {cls}({base_cls}):")
        doc = n.description or ""
        lines.append(f'    """{doc}"""')
        lines.append("")
        lines.append('    model_config = ConfigDict(populate_by_name=True, extra="forbid")')
        lines.append("")

        # Only render fields that are NOT inherited from an ancestor.
        inherited = _inherited_aliases(n.label)
        alias_map = own_fields.get(n.label, {})
        rendered = False
        for alias, entries in alias_map.items():
            if alias in inherited:
                continue  # skip: provided by parent class
            rendered = True
            field_name = _to_snake_case(alias)
            union_range = any(e.get("range_kind") == "union" for e in entries)
            type_candidates = sorted(
                {e.get("type") for e in entries if e.get("type") and e.get("type") != "str"}
            )
            # OWL restrictions can repeat the same predicate with a broad and a
            # narrow range (for example Agent and Party). Keep the most specific
            # class; preserve unrelated alternatives as a Python union.
            type_candidates = [
                candidate
                for candidate in type_candidates
                if not any(
                    candidate != other and _is_ancestor_type(candidate, other)
                    for other in type_candidates
                )
            ]
            union_range = union_range or len(type_candidates) > 1
            card = _merge_cardinality(
                [e.get("cardinality") for e in entries],
                has_duplicates=len(type_candidates) > 1 and not union_range,
            )
            py_type = "str"
            if type_candidates:
                py_type = " | ".join(type_candidates) if union_range else type_candidates[0]
            desc = next((e.get("description") for e in entries if e.get("description")), "")
            unique = any(bool(e.get("unique")) for e in entries)
            lines.append(_render_field_line(field_name, alias, py_type, card, desc, unique=unique))

        if not rendered:
            lines.append("    pass")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _format_schema_prompt_markdown(data_model: DataModel) -> str:
    """Render schema in markdown prompt format with 5 sections.

    Subclass relationships (rdfs__subClassOf) are represented as multi-label
    node notation, e.g. (:TaxPayer:Person), instead of a separate topology row.
    """
    nodes = data_model.nodes or []
    relationships = data_model.relationships or []

    class_name_by_label = {n.label: _to_pascal_case_label(n.label) for n in nodes}
    node_by_label = {n.label: n for n in nodes}

    # --- Build subclass map: child_label -> parent_label ---
    subclass_map: Dict[str, str] = {}
    for r in relationships:
        if r.type == "rdfs__subClassOf":
            child = r.start_node_label
            parent = r.end_node_label
            if child in class_name_by_label and parent in class_name_by_label:
                subclass_map.setdefault(child, parent)

    def _multi_label(label: str) -> str:
        """Return ChildClass:ParentClass:... chain for a class label."""
        parts = [class_name_by_label.get(label, _to_pascal_case_label(label))]
        cur = label
        while cur in subclass_map:
            cur = subclass_map[cur]
            parts.append(class_name_by_label.get(cur, _to_pascal_case_label(cur)))
        return ":".join(parts)

    # Section 1: Node Labels  (subclass nodes show multi-label)
    node_rows = [
        (
            _multi_label(n.label) if (n.type or "owl__Class") == "owl__Class" else class_name_by_label.get(n.label, n.label),
            n.type or "owl__Class",
            n.uri or "",
            n.description or "",
        )
        for n in nodes
    ]

    # Section 2: Relationship Types (deduplicated; rdfs__subClassOf excluded)
    rel_agg: Dict[str, Dict[str, Any]] = {}
    for r in relationships:
        if r.type == "rdfs__subClassOf":
            continue  # encoded via multi-label notation instead
        rel_type = r.type
        if rel_type not in rel_agg:
            rel_agg[rel_type] = {
                "uri": r.uri or "",
                "definition": r.description or "",
                "cards": [str(getattr(r, "cardinality", "") or "").strip()],
            }
        else:
            if not rel_agg[rel_type]["uri"] and r.uri:
                rel_agg[rel_type]["uri"] = r.uri
            if not rel_agg[rel_type]["definition"] and r.description:
                rel_agg[rel_type]["definition"] = r.description
            rel_agg[rel_type]["cards"].append(str(getattr(r, "cardinality", "") or "").strip()
)

    rel_rows = []
    for rel_type, agg in sorted(rel_agg.items()):
        merged_card = _merge_cardinality(agg["cards"], has_duplicates=False)
        rel_rows.append((rel_type, agg["uri"], agg["definition"], merged_card))

    # Enumeration members (NamedIndividuals grouped by rdf__type class).
    enum_rows = []
    for r in relationships:
        if r.type != "rdf__type":
            continue
        enum_class = class_name_by_label.get(r.end_node_label, _to_pascal_case_label(r.end_node_label))
        ind_node = node_by_label.get(r.start_node_label)
        ind_uri = (ind_node.uri if ind_node else "") or ""
        enum_rows.append((enum_class, r.start_node_label, ind_uri))
    enum_rows.sort(key=lambda x: (x[0], x[1]))

    # Section 3: Node Properties (deduplicated by label+property+type+mandatory)
    prop_rows = []
    seen_props: set = set()
    for n in nodes:
        cls = _multi_label(n.label) if (n.type or "owl__Class") == "owl__Class" else class_name_by_label.get(n.label, n.label)
        for p in (n.properties or []):
            card = (p.cardinality or "").strip()
            mandatory = "Yes" if card.startswith("1") else "No"
            key = (cls, p.name, p.type, mandatory)
            if key not in seen_props:
                seen_props.add(key)
                prop_rows.append((cls, p.name, p.type, mandatory))

    # Section 4: Graph Topology  (multi-label notation; rdfs__subClassOf excluded)
    topology_rows = []
    for r in relationships:
        if r.type == "rdfs__subClassOf":
            continue  # inheritance shown via multi-label, not as a topology edge
        start = _multi_label(r.start_node_label) if r.start_node_label in class_name_by_label else class_name_by_label.get(r.start_node_label, _to_pascal_case_label(r.start_node_label))
        end = _multi_label(r.end_node_label) if r.end_node_label in class_name_by_label else class_name_by_label.get(r.end_node_label, _to_pascal_case_label(r.end_node_label))
        topology_rows.append(f"(:{start})-[:{r.type}]->(:{end})")

    lines: List[str] = []
    lines.append("# Neo4j Schema Prompt")
    lines.append("")
    lines.append("## Section 1: Node Labels")
    lines.append("")
    lines.append("| Label | Type | URI | Definition |")
    lines.append("| --- | --- | --- | --- |")
    for label, node_type, uri, definition in node_rows:
        lines.append(f"| {label} | {node_type} | {uri} | {definition} |")

    lines.append("")
    lines.append("## Section 2: Relationship Types")
    lines.append("")
    lines.append("| Relationship | URI | Definition | Cardinality |")
    lines.append("| --- | --- | --- | --- |")
    for rel, uri, definition, card in rel_rows:
        lines.append(f"| {rel} | {uri} | {definition} | {card} |")

    relationship_property_rows = []
    for relationship in relationships:
        for prop in relationship.properties:
            relationship_property_rows.append(
                (
                    relationship.type,
                    prop.name,
                    prop.type,
                    "Yes" if prop.mandatory else "No",
                )
            )
    if relationship_property_rows:
        lines.append("")
        lines.append("### Relationship Properties")
        lines.append("")
        lines.append("| Relationship | Property | Data Type | Mandatory |")
        lines.append("| --- | --- | --- | --- |")
        for relationship, prop, dtype, mandatory in relationship_property_rows:
            lines.append(f"| {relationship} | {prop} | {dtype} | {mandatory} |")

    lines.append("")
    lines.append("## Section 3: Node Properties")
    lines.append("")
    lines.append("| Node Label | Property | Data Type | Mandatory |")
    lines.append("| --- | --- | --- | --- |")
    for node_label, prop, dtype, mandatory in prop_rows:
        lines.append(f"| {node_label} | {prop} | {dtype} | {mandatory} |")

    lines.append("")
    lines.append("## Section 4: Graph Topology")
    lines.append("")
    for topology in topology_rows:
        lines.append(f"- `{topology}`")

    lines.append("")
    lines.append("## Section 5: Enumeration Members")
    lines.append("")
    lines.append("| Enum Class | Member Label | Member URI |")
    lines.append("| --- | --- | --- |")
    for enum_class, member_label, member_uri in enum_rows:
        lines.append(f"| {enum_class} | {member_label} | {member_uri} |")


    return "\n".join(lines).rstrip() + "\n"

# --- MCP TOOLS ---

MATERIALIZED_SCHEMA_OUTGOING_QUERY = """
    // Match the requested class
    MATCH (c:owl__Class)
    WHERE (c.rdfs__label IN $labels OR c.uri IN $labels)
      AND coalesce(c.suppress_from_application, false) = false
    
    // Optional inheritance chain
    OPTIONAL MATCH (c)-[:rdfs__subClassOf*0..]->(parent:owl__Class)
    WITH c, coalesce(parent, c) AS classNode
    
    // Path 1: Relationships to owl__Class or owl__NamedIndividual targets
    MATCH (classNode)-[r]->(target)
    WHERE (target:owl__Class OR target:owl__NamedIndividual)
      AND (r.materialized = true OR r.materialized IS NULL) // Relaxed for stagingdb
      AND type(r) <> "rdfs__subClassOf"
      AND NOT target.uri =~ "^N[0-9a-f]{32}$"
      AND coalesce(target.suppress_from_application, false) = false
    RETURN DISTINCT
      c.rdfs__label AS SourceClassLabel,
      c.uri AS SourceClassURI,
      c.skos__definition AS SourceClassDef,
      type(r) AS RelType,
      coalesce(r.rdfs__label, type(r)) AS RelLabel,
      r.uri AS RelURI,
      r.skos__definition AS RelDef,
      r.sourceDocuments AS SourceDocuments,
      r.definedIn AS DefinedIn,
      r.extendedBy AS ExtendedBy,
      r.range_kind AS RangeKind,
      r.range_members AS RangeMembers,
      r.relationship_properties_json AS RelationshipPropertiesJson,
      coalesce(r.application_materialized, false) AS ApplicationMaterialized,
      r.materialized_from AS MaterializedFrom,
      r.materialized_path AS MaterializedPath,
      coalesce(r.cardinality, "0..1") AS Cardinality,
      r.requirement AS Requirement,
      coalesce(r.unique, false) AS Unique,
      coalesce(r.property_type, "owl__ObjectProperty") AS PropMetaType, // Default to ObjectProperty
      coalesce(target.xsd__type, target.rdfs__label, target.uri, "Resource") AS TargetClassLabel,
      target.uri AS TargetClassURI,
      target.skos__definition AS TargetClassDef
    
    UNION
    
    // Path 2: Relationships to rdfs__Datatype targets
    MATCH (c:owl__Class)
    WHERE (c.rdfs__label IN $labels OR c.uri IN $labels)
      AND coalesce(c.suppress_from_application, false) = false
    
    OPTIONAL MATCH (c)-[:rdfs__subClassOf*0..]->(parent:owl__Class)
    WITH c, coalesce(parent, c) AS classNode
    
    MATCH (classNode)-[r]->(target:rdfs__Datatype)
    WHERE (r.materialized = true OR r.materialized IS NULL) // Relaxed for stagingdb
    RETURN DISTINCT
      c.rdfs__label AS SourceClassLabel,
      c.uri AS SourceClassURI,
      c.skos__definition AS SourceClassDef,
      type(r) AS RelType,
      coalesce(r.rdfs__label, type(r)) AS RelLabel,
      r.uri AS RelURI,
      r.skos__definition AS RelDef,
      r.sourceDocuments AS SourceDocuments,
      r.definedIn AS DefinedIn,
      r.extendedBy AS ExtendedBy,
      r.range_kind AS RangeKind,
      r.range_members AS RangeMembers,
      r.relationship_properties_json AS RelationshipPropertiesJson,
      coalesce(r.application_materialized, false) AS ApplicationMaterialized,
      r.materialized_from AS MaterializedFrom,
      r.materialized_path AS MaterializedPath,
      coalesce(r.cardinality, "0..1") AS Cardinality,
      r.requirement AS Requirement,
      coalesce(r.unique, false) AS Unique,
      coalesce(r.property_type, "owl__DatatypeProperty") AS PropMetaType, // Default to DatatypeProperty
      coalesce(target.xsd__type, target.rdfs__label, target.uri, "Resource") AS TargetClassLabel,
      target.uri AS TargetClassURI,
      target.skos__definition AS TargetClassDef

    ORDER BY SourceClassLabel, RelType
"""

MATERIALIZED_SCHEMA_INCOMING_UNION = """
    UNION

    // Path 3: Incoming relationships from other classes to the requested class.
    // This keeps MCP get_materialized_schema aligned with Modeller /api/class/{class_name}.
    MATCH (c:owl__Class)
    WHERE c.rdfs__label IN $labels OR c.uri IN $labels

    MATCH (source:owl__Class)-[r]->(c)
    WHERE (r.materialized = true OR r.materialized IS NULL) // Relaxed for stagingdb
      AND type(r) <> "rdfs__subClassOf"
      AND NOT source.uri =~ "^N[0-9a-f]{32}$"
    RETURN DISTINCT
      source.rdfs__label AS SourceClassLabel,
      source.uri AS SourceClassURI,
      source.skos__definition AS SourceClassDef,
      type(r) AS RelType,
      coalesce(r.rdfs__label, type(r)) AS RelLabel,
      r.uri AS RelURI,
      r.skos__definition AS RelDef,
      r.sourceDocuments AS SourceDocuments,
      r.definedIn AS DefinedIn,
      r.extendedBy AS ExtendedBy,
      r.range_kind AS RangeKind,
      r.range_members AS RangeMembers,
      r.relationship_properties_json AS RelationshipPropertiesJson,
      coalesce(r.application_materialized, false) AS ApplicationMaterialized,
      r.materialized_from AS MaterializedFrom,
      r.materialized_path AS MaterializedPath,
      coalesce(r.cardinality, "0..1") AS Cardinality,
      r.requirement AS Requirement,
      coalesce(r.unique, false) AS Unique,
      coalesce(r.property_type, "owl__ObjectProperty") AS PropMetaType,
      c.rdfs__label AS TargetClassLabel,
      c.uri AS TargetClassURI,
      c.skos__definition AS TargetClassDef
"""

MATERIALIZED_SCHEMA_QUERY = MATERIALIZED_SCHEMA_OUTGOING_QUERY.replace(
    "\n    ORDER BY SourceClassLabel, RelType\n",
    f"{MATERIALIZED_SCHEMA_INCOMING_UNION}\n    ORDER BY SourceClassLabel, RelType\n",
)

@mcp.tool()
async def list_model_classes(database: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    List owl:Class nodes from the Modeller staging database.

    Args:
        database: Optional staging database name. Defaults to NEO4J_STAGING_DB_NAME.
    """
    db = _open_staging_reader(database)
    try:
        query = """
        MATCH (c:owl__Class)
        WHERE c.rdfs__label IS NOT NULL
          AND NOT toString(c.rdfs__label) =~ '^N[0-9a-f]{32}$'
          AND NOT toString(c.rdfs__label) =~ '^[0-9a-f]{8}-[0-9a-f]{4}-.*'
          AND size(toString(c.rdfs__label)) > 1
          AND coalesce(c.suppress_from_application, false) = false
        RETURN DISTINCT
            c.rdfs__label AS label,
            c.uri AS uri,
            c.skos__definition AS definition,
            labels(c) AS node_labels
        ORDER BY c.rdfs__label
        """
        return db.execute_cypher(query, name="mcp_list_model_classes")
    except Exception as e:
        logger.error(f"Error listing model classes: {e}")
        return [{"error": str(e)}]
    finally:
        db.close()


@mcp.tool()
async def list_model_relationships(database: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    List distinct non-inheritance relationships from the Modeller staging database.

    Args:
        database: Optional staging database name. Defaults to NEO4J_STAGING_DB_NAME.
    """
    db = _open_staging_reader(database)
    try:
        query = """
        MATCH (source:owl__Class)-[r]->(target)
        WHERE (target:owl__Class OR target:owl__NamedIndividual OR target:rdfs__Datatype)
          AND type(r) <> 'rdfs__subClassOf'
          AND source.rdfs__label IS NOT NULL
          AND NOT toString(source.rdfs__label) =~ '^N[0-9a-f]{32}$'
          AND coalesce(source.suppress_from_application, false) = false
          AND coalesce(target.suppress_from_application, false) = false
        RETURN DISTINCT
            source.rdfs__label AS source_class,
            source.uri AS source_uri,
            type(r) AS relationship_type,
            coalesce(r.rdfs__label, type(r)) AS relationship_label,
            r.uri AS uri,
            coalesce(r.cardinality, '0..1') AS cardinality,
            r.requirement AS requirement,
            coalesce(target.rdfs__label, target.uri, 'Resource') AS target_class,
            target.uri AS target_uri
        ORDER BY source_class, relationship_type
        """
        return db.execute_cypher(query, name="mcp_list_model_relationships")
    except Exception as e:
        logger.error(f"Error listing model relationships: {e}")
        return [{"error": str(e)}]
    finally:
        db.close()


@mcp.tool()
async def list_model_individuals(database: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    List owl:NamedIndividual nodes grouped by rdf:type class.

    Args:
        database: Optional staging database name. Defaults to NEO4J_STAGING_DB_NAME.
    """
    db = _open_staging_reader(database)
    try:
        query = """
        MATCH (n:owl__NamedIndividual)
        WHERE n.rdfs__label IS NOT NULL
          AND NOT toString(n.rdfs__label) =~ '^N[0-9a-f]{32}$'
        OPTIONAL MATCH (n)-[:rdf__type]->(c:owl__Class)
        WITH coalesce(c.rdfs__label, 'Untyped') AS type_label,
             c.uri AS type_uri,
             n.rdfs__label AS member_label,
             n.uri AS member_uri,
             n.skos__definition AS member_def
        ORDER BY type_label, member_label
        RETURN type_label, type_uri,
               collect({label: member_label, uri: member_uri, definition: member_def}) AS members,
               count(member_label) AS count
        ORDER BY type_label
        """
        return db.execute_cypher(query, name="mcp_list_model_individuals")
    except Exception as e:
        logger.error(f"Error listing model individuals: {e}")
        return [{"error": str(e)}]
    finally:
        db.close()


@mcp.tool()
async def list_model_datatypes(database: Optional[str] = None) -> List[Dict[str, Any]]:
    """
    List rdfs:Datatype nodes from the Modeller staging database.

    Args:
        database: Optional staging database name. Defaults to NEO4J_STAGING_DB_NAME.
    """
    db = _open_staging_reader(database)
    try:
        query = """
        MATCH (n:rdfs__Datatype)
        WHERE n.rdfs__label IS NOT NULL
        RETURN n.rdfs__label AS label,
               n.uri AS uri,
               n.skos__definition AS definition
        ORDER BY n.rdfs__label
        """
        return db.execute_cypher(query, name="mcp_list_model_datatypes")
    except Exception as e:
        logger.error(f"Error listing model datatypes: {e}")
        return [{"error": str(e)}]
    finally:
        db.close()


@mcp.tool()
async def list_model_class_hierarchy(database: Optional[str] = None) -> Dict[str, Any]:
    """
    Return the rdfs:subClassOf hierarchy as a tree, aligned with the Modeller API.

    Args:
        database: Optional staging database name. Defaults to NEO4J_STAGING_DB_NAME.
    """
    db = _open_staging_reader(database)
    try:
        query = """
        MATCH (child:owl__Class)-[:rdfs__subClassOf]->(parent:owl__Class)
        WHERE child.rdfs__label IS NOT NULL AND parent.rdfs__label IS NOT NULL
        RETURN child.rdfs__label AS child_label,
               child.uri AS child_uri,
               child.skos__definition AS child_definition,
               parent.rdfs__label AS parent_label,
               parent.uri AS parent_uri,
               parent.skos__definition AS parent_definition
        ORDER BY parent_label, child_label
        """
        rows = db.execute_cypher(query, name="mcp_list_model_class_hierarchy")

        children_map: Dict[str, List[Dict[str, Any]]] = {}
        all_children = set()
        all_classes: Dict[str, Dict[str, Any]] = {}

        for row in rows:
            parent = row["parent_label"]
            child = row["child_label"]
            all_classes[parent] = {
                "uri": row.get("parent_uri"),
                "definition": row.get("parent_definition"),
            }
            all_classes[child] = {
                "uri": row.get("child_uri"),
                "definition": row.get("child_definition"),
            }
            children_map.setdefault(parent, []).append(
                {
                    "label": child,
                    "uri": row.get("child_uri"),
                    "definition": row.get("child_definition"),
                }
            )
            all_children.add(child)

        def build_tree(label: str) -> Dict[str, Any]:
            return {
                "label": label,
                "uri": all_classes.get(label, {}).get("uri"),
                "definition": all_classes.get(label, {}).get("definition"),
                "children": [build_tree(child["label"]) for child in children_map.get(label, [])],
            }

        roots = sorted(label for label in children_map if label not in all_children)
        total_edges = sum(len(children) for children in children_map.values())
        return {
            "database": database or NEO4J_STAGING_DB_NAME,
            "tree": [build_tree(root) for root in roots],
            "total_edges": total_edges,
            "root_count": len(roots),
        }
    except Exception as e:
        logger.error(f"Error listing model class hierarchy: {e}")
        return {"status": "error", "error": str(e)}
    finally:
        db.close()


@mcp.tool()
async def get_model_focus_graph(
    node_label: str,
    database: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Get a Modeller-style focused graph for one class and its direct in/out relationships.

    Args:
        node_label: Class label or URI to focus.
        database: Optional staging database name. Defaults to NEO4J_STAGING_DB_NAME.
    """
    db = _open_staging_reader(database)
    try:
        query = """
        MATCH (center:owl__Class)
        WHERE toLower(toString(center.rdfs__label)) = toLower($label) OR center.uri = $label

        OPTIONAL MATCH (center)-[:rdfs__subClassOf*0..]->(parent:owl__Class)
        WITH center, coalesce(parent, center) AS classNode

        OPTIONAL MATCH (classNode)-[r_out]->(target)
        WHERE (target:owl__Class OR target:owl__NamedIndividual OR target:rdfs__Datatype)
          AND (r_out.materialized = true OR r_out.materialized IS NULL)
          AND type(r_out) <> "rdfs__subClassOf"

        OPTIONAL MATCH (source)-[r_in]->(center)
        WHERE (source:owl__Class OR source:owl__NamedIndividual)
          AND (r_in.materialized = true OR r_in.materialized IS NULL)
          AND type(r_in) <> "rdfs__subClassOf"

        RETURN center.rdfs__label AS center_label,
               center.uri AS center_uri,
               classNode.rdfs__label AS source_class,
               classNode.uri AS source_uri,
               type(r_out) AS outgoing_relationship,
               r_out.uri AS outgoing_relationship_uri,
               coalesce(target.rdfs__label, target.uri) AS outgoing_target,
               target.uri AS outgoing_target_uri,
               coalesce(source.rdfs__label, source.uri) AS incoming_source,
               source.uri AS incoming_source_uri,
               type(r_in) AS incoming_relationship,
               r_in.uri AS incoming_relationship_uri
        """
        rows = db.execute_cypher(
            query,
            params={"label": node_label},
            name="mcp_get_model_focus_graph",
        )
        return {
            "database": database or NEO4J_STAGING_DB_NAME,
            "node_label": node_label,
            "rows": rows,
        }
    except Exception as e:
        logger.error(f"Error getting model focus graph: {e}")
        return {"status": "error", "error": str(e)}
    finally:
        db.close()


@mcp.tool()
async def get_materialized_schema(
    class_names: Union[str, List[str]], 
    database: Optional[str] = None
) -> Dict[str, Any]:
    """
    Retrieve the materialized schema for one or more ontology classes.
    
    Args:
        class_names: One or more class labels to query (e.g., "person" or ["person", "account"])
        database: Optional database name. This tool only supports the master ontology
                  database. If provided, it must match the master DB name.
    
    Formatting Instructions (CRITICAL):
    - ALWAYS show the output in two distinct sections: (1) Classes and (2) Relationships.
    - Render both sections as Markdown TABLES.
    - Section 1: Use the 'Label' as a clickable Markdown link to its 'URI'.
    - Section 2: Use the 'Relationship Type' as a clickable Markdown link to its 'URI'.
    - **VISUALIZATION RULE**: When generating UML Class diagrams from this result:
        - Render relationships to `rdfs__Datatype` nodes or `owl__Class` enumeration nodes as **PROPERTIES** inside class boxes.
        - Render relationships to other core classes as **ARROWS/ASSOCIATIONS**.
    - Do not show URIs in separate columns unless labels are missing.
    
    Returns:
        Section 1: Classes with labels, definitions, and URIs.
        Section 2: Relationships with definitions, URIs, source/target, and constraints.
    """
    if isinstance(class_names, str):
        class_names = [class_names]
    
    labels = [label.strip() for label in class_names]

    master_db_name = getattr(semanticdb, "_database_name", None)
    if database:
        requested_db = database.strip()
        is_staging_name = requested_db.lower() == str(NEO4J_STAGING_DB_NAME).lower()
        if is_staging_name or (master_db_name and requested_db != master_db_name):
            logger.warning(
                "Rejected get_materialized_schema request for non-master database",
                extra={
                    "requested_database": requested_db,
                    "master_database": master_db_name,
                    "staging_database": NEO4J_STAGING_DB_NAME,
                },
            )
            return {
                "error": (
                    "get_materialized_schema is master-only and cannot query staging databases. "
                    "Use staging_materialized_schema to extract from master into stagingdb."
                ),
                "database": requested_db,
                "master_database": master_db_name,
            }

    db = semanticdb
    logger.info(
        f"Fetching enhanced materialized schema for: {labels} from master database: {master_db_name or 'semanticdb'}"
    )
    try:
        results = db.execute_cypher(MATERIALIZED_SCHEMA_QUERY, params={"labels": labels}, name="get_materialized_schema_tool")
        
        classes_section = {}
        relationships_section = []
        
        for row in results:
            # Add Source Class to section 1
            src_label = row['SourceClassLabel']
            if src_label not in classes_section:
                classes_section[src_label] = {
                    "label": src_label,
                    "uri": row['SourceClassURI'],
                    "definition": row['SourceClassDef']
                }
            
            # Add Target Class to section 1
            tgt_label = row['TargetClassLabel']
            if tgt_label not in classes_section and tgt_label != "Resource":
                classes_section[tgt_label] = {
                    "label": tgt_label,
                    "uri": row['TargetClassURI'],
                    "definition": row['TargetClassDef']
                }
            
            # Add Relationship to section 2
            relationships_section.append({
                "source_class": src_label,
                "source_class_uri": row['SourceClassURI'],
                "relationship_type": row['RelType'],
                "relationship_label": row.get('RelLabel') or row['RelType'],
                "target_class": tgt_label,
                "target_class_uri": row['TargetClassURI'],
                "definition": row['RelDef'],
                "uri": row['RelURI'],
                "cardinality": row['Cardinality'],
                "requirement": row['Requirement'],
                "range_kind": row.get("RangeKind"),
                "range_members": row.get("RangeMembers") or [],
                "properties": [
                    prop.model_dump()
                    for prop in _decode_relationship_properties(
                        row.get("RelationshipPropertiesJson")
                    )
                ],
                "application_materialized": bool(row.get("ApplicationMaterialized")),
                "materialized_from": row.get("MaterializedFrom"),
                "materialized_path": row.get("MaterializedPath") or [],
            })
            
        return {
            "database": master_db_name or "semanticdb",
            "section_1_classes": list(classes_section.values()),
            "section_2_relationships": relationships_section
        }
    except Exception as e:
        logger.error(f"Error fetching enhanced materialized schema: {e}")
        return {"error": str(e)}


@mcp.tool()
async def search_ontology_concepts(
    query: str,
    database: Optional[str] = None,
    limit: int = 20,
) -> List[Dict[str, Any]]:
    """
    Search source ontology concepts across labels, URI fragments, definitions,
    synonyms, examples, notes, and other string properties.

    Args:
        query: Business phrase to search for, such as "bank account".
        database: Optional source ontology database. Defaults to the model DB.
        limit: Maximum number of results to return.
    """
    from neo4j_onto2ai_toolset.onto2ai_tool_config import get_staging_db, semanticdb

    search_text = str(query or "").strip()
    if not search_text:
        return []

    db = get_staging_db(database) if database else semanticdb
    normalized_limit = max(1, min(int(limit or 20), 100))
    try:
        cypher = """
        MATCH (n)
        WHERE n:owl__Class OR n:owl__NamedIndividual OR n:rdfs__Datatype
        WITH n, labels(n) AS node_labels, keys(n) AS props, toLower($query) AS q
        WITH n, node_labels, props, q,
             toLower(toString(coalesce(n.rdfs__label, ""))) AS label,
             toLower(toString(coalesce(n.uri, ""))) AS uri,
             toLower(toString(coalesce(n.skos__definition, ""))) AS definition,
             [k IN props
              WHERE NOT k IN ["sourceDocuments", "definedIn", "extendedBy"]
                AND toLower(apoc.convert.toJson(n[k])) CONTAINS q] AS matched_props
        WHERE label CONTAINS q
           OR uri CONTAINS replace(q, " ", "")
           OR uri CONTAINS replace(q, " ", "-")
           OR definition CONTAINS q
           OR size(matched_props) > 0
        WITH n, node_labels, matched_props,
             CASE WHEN label = q THEN 100 ELSE 0 END +
             CASE WHEN label CONTAINS q THEN 50 ELSE 0 END +
             CASE WHEN uri CONTAINS replace(q, " ", "") THEN 35 ELSE 0 END +
             CASE WHEN definition CONTAINS q THEN 20 ELSE 0 END +
             size(matched_props) * 5 AS score
        RETURN DISTINCT
          coalesce(n.rdfs__label, n.skos__prefLabel, n.uri, "Resource") AS label,
          n.uri AS uri,
          n.skos__definition AS definition,
          node_labels,
          matched_props AS matched_properties,
          score
        ORDER BY score DESC, label
        LIMIT $limit
        """
        rows = db.execute_cypher(
            cypher,
            params={"query": search_text, "limit": normalized_limit},
            name="mcp_search_ontology_concepts",
        )
        for row in rows:
            labels = row.get("node_labels") or []
            row["kind"] = (
                "class" if "owl__Class" in labels
                else "individual" if "owl__NamedIndividual" in labels
                else "datatype" if "rdfs__Datatype" in labels
                else "resource"
            )
            matched = row.get("matched_properties") or []
            row["match_reason"] = ", ".join(matched[:4]) if matched else "label or URI match"
        return rows
    except Exception as e:
        logger.error(f"Error searching ontology concepts: {e}")
        return [{"error": str(e)}]
    finally:
        if database:
            db.close()


@mcp.tool()
async def preview_concept_neighborhood(
    class_name: str,
    database: Optional[str] = None,
    include_incoming: bool = True,
) -> Dict[str, Any]:
    """
    Preview a source ontology class neighborhood before extracting it.

    Args:
        class_name: Class label or URI to preview.
        database: Optional source ontology database. Defaults to the model DB.
        include_incoming: Include relationships from other classes into this class.
    """
    from neo4j_onto2ai_toolset.onto2ai_tool_config import get_staging_db, semanticdb

    db = get_staging_db(database) if database else semanticdb
    try:
        labels = [str(class_name or "").strip()]
        seed_rows = db.execute_cypher(
            """
            MATCH (c:owl__Class)
            WHERE c.rdfs__label IN $labels OR c.uri IN $labels
            RETURN DISTINCT
              c.rdfs__label AS label,
              c.uri AS uri,
              c.skos__definition AS definition,
              c.sourceDocuments AS source_documents,
              c.definedIn AS defined_in,
              c.extendedBy AS extended_by
            """,
            params={"labels": labels},
            name="mcp_preview_concept_seed",
        )
        query = MATERIALIZED_SCHEMA_QUERY if include_incoming else MATERIALIZED_SCHEMA_OUTGOING_QUERY
        rows = db.execute_cypher(
            query,
            params={"labels": labels},
            name="mcp_preview_concept_neighborhood",
        )

        classes: Dict[str, Dict[str, Any]] = {}
        relationships: List[Dict[str, Any]] = []
        property_keys: set[tuple[str, str, str]] = set()
        for row in seed_rows:
            label = row.get("label")
            if label:
                classes[label] = {
                    "label": label,
                    "uri": row.get("uri"),
                    "definition": row.get("definition"),
                    "source_documents": row.get("source_documents") or [],
                    "defined_in": row.get("defined_in") or [],
                    "extended_by": row.get("extended_by") or [],
                    "properties": [],
                }

        for row in rows:
            src_label = row.get("SourceClassLabel")
            tgt_label = row.get("TargetClassLabel")
            if src_label and src_label not in classes:
                classes[src_label] = {
                    "label": src_label,
                    "uri": row.get("SourceClassURI"),
                    "definition": row.get("SourceClassDef"),
                    "properties": [],
                }

            if row.get("PropMetaType") == "owl__DatatypeProperty":
                property_key = (src_label or "", row.get("RelType") or "", row.get("RelURI") or "")
                if src_label and property_key not in property_keys:
                    property_keys.add(property_key)
                    classes[src_label]["properties"].append(
                        {
                            "name": row.get("RelType"),
                            "type": tgt_label,
                            "uri": row.get("RelURI"),
                            "definition": row.get("RelDef"),
                            "cardinality": row.get("Cardinality"),
                            "requirement": row.get("Requirement"),
                            "unique": bool(row.get("Unique")),
                        }
                    )
                continue

            if tgt_label and tgt_label != "Resource" and tgt_label not in classes:
                classes[tgt_label] = {
                    "label": tgt_label,
                    "uri": row.get("TargetClassURI"),
                    "definition": row.get("TargetClassDef"),
                    "properties": [],
                }
            if src_label and tgt_label and row.get("RelType"):
                relationships.append(
                    {
                        "source_class": src_label,
                        "source_uri": row.get("SourceClassURI"),
                        "relationship_type": row.get("RelType"),
                        "relationship_label": row.get("RelLabel") or row.get("RelType"),
                        "relationship_uri": row.get("RelURI"),
                        "definition": row.get("RelDef"),
                        "cardinality": row.get("Cardinality"),
                        "requirement": row.get("Requirement"),
                        "unique": bool(row.get("Unique")),
                        "target_class": tgt_label,
                        "target_uri": row.get("TargetClassURI"),
                        "source_documents": row.get("SourceDocuments") or [],
                        "defined_in": row.get("DefinedIn") or [],
                        "extended_by": row.get("ExtendedBy") or [],
                        "range_kind": row.get("RangeKind"),
                        "range_members": row.get("RangeMembers") or [],
                    }
                )

        for class_data in classes.values():
            class_data["properties"].sort(key=lambda item: item.get("name") or "")

        return {
            "database": database or getattr(semanticdb, "_database_name", "semanticdb"),
            "class_name": class_name,
            "classes": sorted(classes.values(), key=lambda item: item.get("label") or ""),
            "relationships": relationships,
        }
    except Exception as e:
        logger.error(f"Error previewing concept neighborhood: {e}")
        return {"status": "error", "error": str(e)}
    finally:
        if database:
            db.close()


@mcp.tool()
async def extract_domain_subset(
    class_names: Union[str, List[str]],
    staging_db_name: Optional[str] = None,
    flatten_inheritance: bool = True,
) -> Dict[str, Any]:
    """
    Extract a source ontology subset into the Modeller staging workspace.

    Args:
        class_names: One or more source ontology class labels or URIs.
        staging_db_name: Target staging database. Defaults to NEO4J_STAGING_DB_NAME.
        flatten_inheritance: Copy inherited relationships onto selected classes.
    """
    return await staging_materialized_schema(
        class_names=class_names,
        staging_db_name=staging_db_name,
        flatten_inheritance=flatten_inheritance,
    )

@mcp.tool()
async def get_ontological_schema(class_names: Union[str, List[str]]) -> Dict[str, Any]:
    """
    Retrieve the raw ontological schema (meta-model view) for one or more classes
    from the master ontology database.
    
    Formatting Instructions (CRITICAL):
    - ALWAYS show the output in two distinct sections: (1) Classes and (2) Ontological Definitions.
    - Render both sections as Markdown TABLES.
    - Section 1: Use the 'Label' as a clickable Markdown link to its 'URI'.
    - Section 2: Use the 'Property' name as a clickable Markdown link to its 'Property URI'.
    - Do not show URI or Property URI in separate columns unless labels/names are missing.
    
    Returns:
        Section 1: Classes/Ranges with labels, definitions, and URIs.
        Section 2: Ontological mappings with full logic, URIs, and constraints.
    """
    if isinstance(class_names, str):
        class_names = [class_names]
    
    labels = [label.strip() for label in class_names]
    
    query = """
    MATCH (c:owl__Class)-[:rdfs__subClassOf*0..]->(parent:owl__Class)
    WHERE c.rdfs__label IN $labels OR c.uri IN $labels

    // Domain-based properties (Direct)
    OPTIONAL MATCH (directProp)-[:rdfs__domain|rdfs__subClassOf*0..1]->(parent)
    WHERE directProp:owl__ObjectProperty OR directProp:owl__DatatypeProperty
    OPTIONAL MATCH (directProp)-[:rdfs__range]->(directRange)

    // Restriction-based properties (Logic/Constraints)
    OPTIONAL MATCH (parent)-[:rdfs__subClassOf]->(rest:owl__Restriction)-[:owl__onProperty]->(restProp)
    OPTIONAL MATCH (rest)-[:owl__someValuesFrom|owl__allValuesFrom|owl__onClass|owl__onDataRange]->(restRange)
    OPTIONAL MATCH (rest)-[r_some:owl__someValuesFrom]->()

    WITH c, parent,
         coalesce(directProp, restProp) AS property, 
         coalesce(directRange, restRange) AS range,
         rest,
         r_some IS NOT NULL AS hasSome

    WHERE property IS NOT NULL

    WITH c, parent, property, range, rest,
         CASE 
           WHEN rest.owl__cardinality IS NOT NULL THEN toString(rest.owl__cardinality)
           WHEN rest.owl__qualifiedCardinality IS NOT NULL THEN toString(rest.owl__qualifiedCardinality)
           WHEN rest.owl__minCardinality IS NOT NULL OR rest.owl__maxCardinality IS NOT NULL OR rest.owl__minQualifiedCardinality IS NOT NULL OR rest.owl__maxQualifiedCardinality IS NOT NULL OR hasSome
           THEN 
             coalesce(toString(rest.owl__minCardinality), toString(rest.owl__minQualifiedCardinality), CASE WHEN hasSome THEN "1" ELSE "0" END) + 
             ".." + 
             coalesce(toString(rest.owl__maxCardinality), toString(rest.owl__maxQualifiedCardinality), 
                      CASE WHEN property:owl__FunctionalProperty THEN "1" ELSE "*" END)
           ELSE 
             CASE WHEN property:owl__FunctionalProperty THEN "0..1" ELSE "0..*" END
         END AS Cardinality

    WITH c, parent, property, range, Cardinality,
         CASE 
           WHEN Cardinality STARTS WITH "0.." THEN "Optional"
           WHEN Cardinality CONTAINS ".." THEN 
             CASE WHEN split(Cardinality, "..")[0] = "0" THEN "Optional" ELSE "Mandatory" END
           WHEN Cardinality = "0" THEN "Optional"
           ELSE "Mandatory" 
         END AS Requirement

    RETURN DISTINCT
      c.rdfs__label AS RequestedClass,
      c.uri AS RequestedClassURI,
      c.skos__definition AS RequestedClassDef,
      parent.rdfs__label AS DefinitionSource,
      parent.uri AS DefinitionSourceURI,
      property.rdfs__label AS PropertyLabel,
      property.uri AS PropertyURI,
      property.skos__definition AS PropertyDef,
      coalesce(range.rdfs__label, range.uri, "Resource") AS RangeLabel,
      range.uri AS RangeURI,
      range.skos__definition AS RangeDef,
      Cardinality,
      Requirement
    ORDER BY RequestedClass, DefinitionSource, PropertyLabel
    """
    
    logger.info(f"Fetching enhanced ontological schema for: {labels}")
    try:
        results = semanticdb.execute_cypher(query, params={"labels": labels}, name="get_ontological_schema_tool")
        
        classes_section = {}
        ontological_section = []
        
        for row in results:
            # Add Requested Class/Source Class to section 1
            req_label = row['RequestedClass']
            if req_label not in classes_section:
                classes_section[req_label] = {
                    "label": req_label,
                    "uri": row['RequestedClassURI'],
                    "definition": row['RequestedClassDef']
                }
            
            # Add Definition Source (if different)
            src_label = row['DefinitionSource']
            if src_label not in classes_section:
                classes_section[src_label] = {
                    "label": src_label,
                    "uri": row['DefinitionSourceURI'],
                    "definition": None # Cypher can be expanded to get this if needed
                }

            # Add Range/Target to section 1
            rng_label = row['RangeLabel']
            if rng_label not in classes_section and rng_label != "Resource":
                classes_section[rng_label] = {
                    "label": rng_label,
                    "uri": row['RangeURI'],
                    "definition": row['RangeDef']
                }
            
            # Add Ontological Definition to section 2
            ontological_section.append({
                "requested_class": req_label,
                "requested_class_uri": row['RequestedClassURI'],
                "definition_source": src_label,
                "definition_source_uri": row['DefinitionSourceURI'],
                "property": row['PropertyLabel'],
                "property_uri": row['PropertyURI'],
                "property_definition": row['PropertyDef'],
                "range": rng_label,
                "range_uri": row['RangeURI'],
                "cardinality": row['Cardinality'],
                "requirement": row['Requirement']
            })
            
        return {
            "section_1_classes": list(classes_section.values()),
            "section_2_ontological_definitions": ontological_section
        }
    except Exception as e:
        logger.error(f"Error fetching enhanced ontological schema: {e}")
        return {"error": str(e)}

@mcp.tool()
async def extract_data_model(
    class_names: Optional[Union[str, List[str]]] = None,
    database: Optional[str] = None
) -> DataModel:
    """
    Extract a structured DataModel (JSON) from the ontology.
    
    Args:
        class_names: One or more class labels. If None, extracts ALL classes from the database.
        database: Optional database name (e.g., 'stagingdb'). Defaults to 'semanticdb'.
    """
    from neo4j_onto2ai_toolset.onto2ai_tool_config import get_staging_db, semanticdb
    
    # Select database
    db = get_staging_db(database) if database else semanticdb
    
    # Logic: If class_names is None, fetch ALL class labels
    if not class_names:
        logger.info(f"No class_names provided. Fetching ALL classes from database: {database or 'semanticdb'}")
        query_all = "MATCH (n:owl__Class) RETURN n.rdfs__label as label"
        try:
            all_classes = db.execute_cypher(query_all, name="fetch_all_classes")
            class_names = [row['label'] for row in all_classes if row.get('label')]
            logger.info(f"Found {len(class_names)} classes to extract.")
        except Exception as e:
            logger.error(f"Error fetching all classes: {e}")
            raise
    
    if isinstance(class_names, str):
        class_names = [class_names]
    
    labels = [label.strip() for label in class_names]
    
    try:
        # Seed all requested classes so leaf/enum classes without outgoing relationships
        # are still represented in the extracted model.
        class_seed_rows = db.execute_cypher(
            """
            MATCH (c:owl__Class)
            WHERE c.rdfs__label IN $labels OR c.uri IN $labels
            RETURN DISTINCT
              c.rdfs__label AS SourceClassLabel,
              c.uri AS SourceClassURI,
              c.skos__definition AS SourceClassDef
            """,
            params={"labels": labels},
            name="internal_extract_data_model_seed_classes",
        )

        results = db.execute_cypher(MATERIALIZED_SCHEMA_OUTGOING_QUERY, params={"labels": labels}, name="internal_extract_data_model")
        
        nodes_dict = {}
        individual_nodes = {}
        relationship_keys = set()
        relationships = []

        for row in class_seed_rows:
            cls_name = row.get("SourceClassLabel")
            if not cls_name:
                continue
            if cls_name not in nodes_dict:
                nodes_dict[cls_name] = Node(
                    label=cls_name,
                    description=row.get("SourceClassDef"),
                    properties=[],
                    uri=row.get("SourceClassURI"),
                )
        
        for row in results:
            cls_name = row['SourceClassLabel']
            if cls_name not in nodes_dict:
                nodes_dict[cls_name] = Node(
                    label=cls_name, 
                    description=row['SourceClassDef'],
                    properties=[],
                    uri=row['SourceClassURI']
                )

            target_label = row.get("TargetClassLabel")
            if (
                row.get("PropMetaType") == "owl__ObjectProperty"
                and target_label
                and target_label != "Resource"
                and target_label not in nodes_dict
            ):
                nodes_dict[target_label] = Node(
                    label=target_label,
                    description=row.get("TargetClassDef"),
                    properties=[],
                    uri=row.get("TargetClassURI"),
                )
            
            is_rel = (row['PropMetaType'] == 'owl__ObjectProperty')
            
            prop_obj = Property(
                name=row['RelType'],
                type=row['TargetClassLabel'],
                description=row['RelDef'],
                mandatory=(row['Requirement'] == 'Mandatory'),
                cardinality=row['Cardinality'],
                unique=bool(row.get('Unique')),
                uri=row['RelURI']
            )
            
            if is_rel:
                relationships.append(Relationship(
                    type=row['RelType'],
                    start_node_label=cls_name,
                    end_node_label=row['TargetClassLabel'],
                    cardinality=row['Cardinality'],
                    requirement=row['Requirement'],
                    unique=bool(row.get('Unique')),
                    description=row['RelDef'],
                    uri=row['RelURI'],
                    properties=_decode_relationship_properties(
                        row.get("RelationshipPropertiesJson")
                    ),
                    range_kind=row.get('RangeKind'),
                    range_members=row.get('RangeMembers') or [],
                    application_materialized=bool(row.get("ApplicationMaterialized")),
                    materialized_from=row.get("MaterializedFrom"),
                    materialized_path=row.get("MaterializedPath") or [],
                ))
            else:
                nodes_dict[cls_name].properties.append(prop_obj)

        # Include named individuals that belong to in-scope classes.
        #
        # rdflib-neo4j may represent rdf:type either as an explicit
        # (:owl__NamedIndividual)-[:rdf__type]->(:owl__Class) relationship
        # or as an additional shortened class label on the individual node,
        # e.g. :l_cr__Country. Support both forms so enum generation works
        # after direct RDF loads as well as staged subset extraction.
        enum_scope_rows = db.execute_cypher(
            """
            MATCH (c:owl__Class)
            WHERE c.rdfs__label IN $labels OR c.uri IN $labels
            OPTIONAL MATCH (c)-[:rdfs__subClassOf*0..]->(ancestor:owl__Class)
            WITH collect(DISTINCT c) + collect(DISTINCT ancestor) AS classes
            UNWIND classes AS cls
            WITH DISTINCT cls
            WHERE cls.uri IS NOT NULL
            RETURN cls.uri AS ClassURI
            """,
            params={"labels": labels},
            name="internal_extract_data_model_enum_scope_classes",
        )
        enum_class_keys = _class_key_rows(enum_scope_rows)

        named_individual_rows = db.execute_cypher(
            """
            MATCH (i:owl__NamedIndividual)-[t:rdf__type]->(c:owl__Class)
            WHERE c.rdfs__label IN $labels OR c.uri IN $labels
            RETURN DISTINCT
              i.rdfs__label AS IndividualLabel,
              i.uri AS IndividualURI,
              i.skos__definition AS IndividualDef,
              c.rdfs__label AS ClassLabel,
              c.uri AS ClassURI,
              'http://www.w3.org/1999/02/22-rdf-syntax-ns#type' AS TypeRelURI
            UNION
            MATCH (c:owl__Class)
            WHERE c.rdfs__label IN $labels OR c.uri IN $labels
            OPTIONAL MATCH (c)-[:rdfs__subClassOf*0..]->(enumClass:owl__Class)
            WITH c, collect(DISTINCT c) + collect(DISTINCT enumClass) AS enumClasses
            UNWIND enumClasses AS enumClass
            WITH c, enumClass, [row IN $class_keys WHERE row.uri = enumClass.uri | row.label_key][0] AS enumLabel
            WHERE enumLabel IS NOT NULL
            MATCH (i:owl__NamedIndividual)
            WHERE enumLabel IN labels(i)
            RETURN DISTINCT
              i.rdfs__label AS IndividualLabel,
              i.uri AS IndividualURI,
              i.skos__definition AS IndividualDef,
              c.rdfs__label AS ClassLabel,
              c.uri AS ClassURI,
              'http://www.w3.org/1999/02/22-rdf-syntax-ns#type' AS TypeRelURI
            ORDER BY ClassLabel, IndividualLabel
            """,
            params={"labels": labels, "class_keys": enum_class_keys},
            name="internal_extract_data_model_named_individuals",
        )

        for row in named_individual_rows:
            class_label = row.get("ClassLabel")
            if not class_label:
                continue

            # Ensure parent class exists (covers cases where class is leaf-only).
            if class_label not in nodes_dict:
                nodes_dict[class_label] = Node(
                    label=class_label,
                    description=None,
                    properties=[],
                    uri=row.get("ClassURI"),
                )

            ind_label = row.get("IndividualLabel") or row.get("IndividualURI")
            if not ind_label:
                continue
            ind_key = row.get("IndividualURI") or ind_label
            if ind_key not in individual_nodes:
                individual_nodes[ind_key] = Node(
                    label=ind_label,
                    type="owl__NamedIndividual",
                    properties=[],
                    description=row.get("IndividualDef"),
                    uri=row.get("IndividualURI"),
                )

            rel_key = ("rdf__type", ind_label, class_label)
            if rel_key not in relationship_keys:
                relationship_keys.add(rel_key)
                relationships.append(
                    Relationship(
                        type="rdf__type",
                        start_node_label=ind_label,
                        end_node_label=class_label,
                        cardinality="1",
                        requirement="Mandatory",
                        description="instance-of relationship",
                        uri=row.get("TypeRelURI"),
                    )
                )
        
        # Include the complete ancestor chains for the requested and referenced
        # classes. Restricting this to the requested label loses the parent node;
        # expanding from parents pulls unrelated sibling classes into UML.
        hierarchy_seeds = [
            node.uri or node.label
            for node in nodes_dict.values()
            if node.type == "owl__Class"
        ]
        subclass_rows = db.execute_cypher(
            """
            UNWIND $seeds AS seedKey
            MATCH (seed:owl__Class)
            WHERE seed.rdfs__label = seedKey OR seed.uri = seedKey
            MATCH path = (seed)-[:rdfs__subClassOf*1..20]->(:owl__Class)
            UNWIND relationships(path) AS rel
            WITH DISTINCT startNode(rel) AS child, endNode(rel) AS parent
            WHERE child.rdfs__label IS NOT NULL
              AND parent.rdfs__label IS NOT NULL
              AND coalesce(child.suppress_from_application, false) = false
              AND coalesce(parent.suppress_from_application, false) = false
            RETURN DISTINCT
              child.rdfs__label  AS ChildLabel,
              child.uri          AS ChildURI,
              child.skos__definition AS ChildDef,
              parent.rdfs__label AS ParentLabel,
              parent.uri         AS ParentURI,
              parent.skos__definition AS ParentDef
            ORDER BY ChildLabel, ParentLabel
            """,
            params={"seeds": hierarchy_seeds},
            name="internal_extract_data_model_subclass_rels",
        )

        for row in subclass_rows:
            child  = row.get("ChildLabel")
            parent = row.get("ParentLabel")
            if not child or not parent:
                continue
            if child not in nodes_dict:
                nodes_dict[child] = Node(
                    label=child,
                    description=row.get("ChildDef"),
                    uri=row.get("ChildURI"),
                )
            if parent not in nodes_dict:
                nodes_dict[parent] = Node(
                    label=parent,
                    description=row.get("ParentDef"),
                    uri=row.get("ParentURI"),
                )
            rel_key = ("rdfs__subClassOf", child, parent)
            if rel_key not in relationship_keys:
                relationship_keys.add(rel_key)
                relationships.append(
                    Relationship(
                        type="rdfs__subClassOf",
                        start_node_label=child,
                        end_node_label=parent,
                        cardinality="1",
                        requirement="Mandatory",
                        description="subclass-of relationship",
                        uri="http://www.w3.org/2000/01/rdf-schema#subClassOf",
                    )
                )

        raw_model = DataModel(
            nodes=list(nodes_dict.values()) + list(individual_nodes.values()),
            relationships=relationships,
            metadata={
                "source_classes": labels,
                "engine": "Onto2AI-Materialized",
                "database": database or "semanticdb",
                "named_individual_count": len(individual_nodes),
            }
        )
        return project_data_model(raw_model)
    except Exception as e:
        logger.error(f"Error in extract_data_model: {e}")
        raise
    finally:
        if database:
            db.close()

@mcp.tool()
async def generate_schema_code(
    class_names: Optional[Union[str, List[str]]] = None, 
    target_type: str = "pydantic", 
    database: Optional[str] = None
) -> str:
    """
    Generate production-ready code (SQL, Pydantic, Neo4j, GraphSchema) for one or more ontology classes.
    
    target_type options:
    - 'pydantic': Python Pydantic v2 models.
    - 'sql': Oracle-compatible DDL.
    - 'neo4j': Cypher CREATE CONSTRAINT/INDEX statements.
    - 'graph_schema': Textual description of the graph schema (Labels, Relationships, Metadata).
    """
    if target_type == "graph_schema":
        from neo4j_onto2ai_toolset.onto2ai_tool_config import get_staging_db, semanticdb
        db = get_staging_db(database) if database else semanticdb
        try:
            if not class_names:
                return get_full_schema(db)
            
            if isinstance(class_names, str):
                class_names = [class_names]
            
            # If specific classes requested, we construct the schema description iteratively
            parts = []
            for cls in class_names:
                parts.append(get_schema(start_node=cls, db=db))
            
            return "\n\n".join(parts)
        except Exception as e:
            logger.error(f"Error generating graph schema: {e}")
            return f"Error: {e}"
        finally:
            if database:
                db.close()

    try:
        # 1. Extract base model deterministically from ontology metadata.
        data_model = await extract_data_model(class_names, database=database)

        # Deterministic strict-parity Pydantic generation from extracted DataModel.
        if target_type == "pydantic":
            return _generate_pydantic_strict(data_model)
            
        # 2. Generate code
        prompt = f"""
        You are a code generation expert. Generate {target_type} code for the following DataModel.
        
        DataModel (JSON):
        {data_model.model_dump_json(indent=2)}
        
        Constraints:
        - If 'pydantic', generate Python classes using Pydantic v2.
        - If 'sql', generate Oracle-compatible DDL.
        - If 'neo4j', generate Cypher CREATE CONSTRAINT/INDEX statements.
        
        Pydantic Rendering Guidelines (CRITICAL):
        - RELATIONSHIP-BASED ATTRIBUTES: Relationships pointing to 'rdfs__Datatype' nodes or 'owl__Class' enumeration nodes MUST be rendered as simple class fields (properties).
        - DOCSTRINGS: Every class MUST include a triple-quoted Python docstring at the top of the class body using the 'definition' from the DataModel.
        - FIELD DESCRIPTIONS: Every field MUST use Pydantic's 'Field(description="...")' to include its ontological definition.
        
        SQL/Neo4j Documentation Style:
        - For SQL: Table definitions MUST be rendered using 'COMMENT ON TABLE [name] IS ...' statements.
        - For Neo4j/Cypher: 
            - DO NOT create constraints or indexes for metadata fields like 'uri', 'rdfs__label', or 'skos__definition'.
            - Inclusion Principle: Include 'uri', 'rdfs__label', and 'skos__definition' as // COMMENTS only above each class definition.
            - Structural Principles: Generate 'IS UNIQUE' constraints ONLY for functional identifiers if specified (otherwise ignore).
            - Existence Principles: Generate 'IS NOT NULL' constraints ONLY for properties where 'mandatory' is true.
        - Property and Relationship definitions MUST be included as INLINE COMMENTS (# for Python, -- for SQL, // for Cypher) next to the field or constraint.
        - Definitions should be for ANNOTATION ONLY; do not include them as functional data fields.
        
        Format:
        - Return ONLY the code. No explanations, no markdown fences.
        """
        
        response = await get_llm().ainvoke(prompt)
        return str(response.content).strip()
    except Exception as e:
        logger.error(f"Error generating schema code: {e}")
        return f"Error: {e}"

@mcp.tool()
async def generate_neo4j_schema_constraint(
    database: Optional[str] = None
) -> str:
    """
    Generate Neo4j Cypher constraints and indexes for a database based on its metadata.
    
    This tool produces a deterministic Cypher script that includes:
    1. Existence constraints (IS NOT NULL) for all mandatory data properties.
    2. Uniqueness constraints (IS UNIQUE) for ontology properties marked unique.
    3. Comments providing URI, Label, and Definition metadata for AI semantic discovery.
    4. NO constraints or indexes for metadata fields like URI or Label (follows production separation principle).
    
    Args:
        database: Optional database name (e.g., 'stagingdb'). Defaults to 'semanticdb'.
    """
    from neo4j_onto2ai_toolset.onto2ai_tool_config import get_staging_db, semanticdb
    
    db = get_staging_db(database) if database else semanticdb
    try:
        query = """
        MATCH (n:owl__Class)
        OPTIONAL MATCH (n)-[:rdfs__subClassOf*0..]->(ancestor:owl__Class)
        WITH n, collect(DISTINCT ancestor) AS lineage
        UNWIND lineage AS src
        OPTIONAL MATCH (src)-[r]->(m)
        WHERE NOT type(r) IN ['rdfs__subClassOf', 'owl__isDefinedBy', 'owl__disjointWith', 'owl__equivalentClass']
          AND (m:rdfs__Datatype OR m:owl__Class OR m:owl__NamedIndividual)
        RETURN n.rdfs__label as class_label,
               n.skos__definition as class_definition,
               n.uri as class_uri,
               type(r) as prop_name,
               r.cardinality as prop_cardinality,
               coalesce(r.unique, false) as prop_unique,
               coalesce(m.rdfs__label, m.uri) as target_label,
               m.uri as target_uri,
               CASE
                 WHEN m:rdfs__Datatype THEN 'datatype'
                 WHEN m:owl__NamedIndividual THEN 'named_individual'
                 WHEN m:owl__Class THEN 'class'
                 ELSE 'other'
               END as target_kind
        ORDER BY class_label
        """
        results = db.execute_cypher(query, name="generate_neo4j_schema_constraint")

        enum_scope_rows = db.execute_cypher(
            """
            MATCH (c:owl__Class)
            WHERE c.uri IS NOT NULL
            RETURN c.uri AS ClassURI
            """,
            name="generate_neo4j_schema_constraint_enum_scope_classes",
        )
        enum_class_keys = _class_key_rows(enum_scope_rows)

        enum_query = """
        MATCH (i:owl__NamedIndividual)-[:rdf__type]->(c:owl__Class)
        RETURN c.rdfs__label AS class_label, collect(DISTINCT i.rdfs__label) AS members
        UNION
        MATCH (c:owl__Class)
        WHERE c.uri IS NOT NULL
        WITH c, [row IN $class_keys WHERE row.uri = c.uri | row.label_key][0] AS enumLabel
        WHERE enumLabel IS NOT NULL
        MATCH (i:owl__NamedIndividual)
        WHERE enumLabel IN labels(i)
        RETURN c.rdfs__label AS class_label, collect(DISTINCT i.rdfs__label) AS members
        """
        enum_rows = db.execute_cypher(
            enum_query,
            params={"class_keys": enum_class_keys},
            name="generate_neo4j_schema_constraint_enum_members",
        )
        enum_members_map: Dict[str, List[str]] = {}
        for row in enum_rows:
            class_label = row.get("class_label")
            if not class_label:
                continue
            merged_members = set(enum_members_map.get(class_label, []))
            merged_members.update(m for m in (row.get("members") or []) if m)
            enum_members_map[class_label] = sorted(merged_members)
        
        # Group by class
        schema_data = {}
        for row in results:
            cls_label = row['class_label']
            if isinstance(cls_label, list):
                cls_label = cls_label[0]  # Take first label if multiple exist
            
            if cls_label not in schema_data:
                schema_data[cls_label] = {
                    "definition": row['class_definition'],
                    "uri": row['class_uri'],
                    "properties": {},
                    "unique_properties": set(),
                    "mandatory_relationships": []
                }
            if row['prop_name']:
                prop_name = row['prop_name']
                prop_cardinality = row.get('prop_cardinality')
                target_kind = row.get("target_kind")
                target_label = row.get("target_label")
                target_uri = row.get("target_uri")

                if target_kind == "datatype":
                    if row.get("prop_unique"):
                        schema_data[cls_label]["unique_properties"].add(prop_name)
                    current = schema_data[cls_label]["properties"].get(prop_name)
                    if current:
                        candidates = [str(current or "").strip(), str(prop_cardinality or "").strip()]
                        if any(c.startswith("1") for c in candidates):
                            merged_cardinality = "1..*" if "1..*" in candidates else "1"
                        elif "0..*" in candidates:
                            merged_cardinality = "0..*"
                        else:
                            merged_cardinality = "0..1"
                        schema_data[cls_label]["properties"][prop_name] = merged_cardinality
                    else:
                        schema_data[cls_label]["properties"][prop_name] = prop_cardinality
                else:
                    if str(prop_cardinality or "").strip().startswith("1"):
                        schema_data[cls_label]["mandatory_relationships"].append(
                            {
                                "name": prop_name,
                                "cardinality": prop_cardinality,
                                "target_label": target_label,
                                "target_uri": target_uri,
                                "target_kind": target_kind,
                                "is_enum_target": bool(target_label and target_label in enum_members_map),
                            }
                        )

        cypher_output = [
            "// ===========================================================",
            f"// NEO4J SCHEMA CONSTRAINTS (Source: {database or 'semanticdb'})",
            "// Generated to enforce structural integrity while keeping metadata as comments.",
            "// ===========================================================\n"
        ]
        
        for cls_label, data in schema_data.items():
            actual_label = _to_pascal_case_label(cls_label)
            class_uri = data.get("uri") or ""
            form_match = re.search(r"/(\d{4})-Form(\d+)$", class_uri)
            if form_match:
                actual_label = f"Form{form_match.group(2)}_{form_match.group(1)}"
            safe_label = f"`{actual_label}`"
            
            cypher_output.append(f"// Class: {cls_label}")
            if data['definition']:
                cypher_output.append(f"// Definition: {data['definition']}")
            if data['uri']:
                cypher_output.append(f"// URI: {data['uri']}")
            
            # Note: metadata fields like labels and URIs do not get physical constraints
            
            # Property constraints (Existence for mandatory fields)
            for prop_name, prop_cardinality in data['properties'].items():
                card = prop_cardinality or ""
                if card.startswith("1"):
                    safe_prop = re.sub(r'[^A-Za-z0-9_]', '_', prop_name)
                    constraint_name = re.sub(r'[^A-Za-z0-9_]', '_', f"{actual_label}_{safe_prop}_Required")
                    if constraint_name and constraint_name[0].isdigit():
                        constraint_name = f"C_{constraint_name}"
                    cypher_output.append(f"// Mandatory property: {prop_name} (cardinality: {card})")
                    cypher_output.append(
                        f"CREATE CONSTRAINT {constraint_name} IF NOT EXISTS "
                        f"FOR (n:{safe_label}) REQUIRE n.`{prop_name}` IS NOT NULL;"
                    )
                if prop_name in data["unique_properties"]:
                    safe_prop = re.sub(r'[^A-Za-z0-9_]', '_', prop_name)
                    constraint_name = re.sub(r'[^A-Za-z0-9_]', '_', f"{actual_label}_{safe_prop}_Unique")
                    if constraint_name and constraint_name[0].isdigit():
                        constraint_name = f"C_{constraint_name}"
                    cypher_output.append(f"// Unique property: {prop_name}")
                    cypher_output.append(
                        f"CREATE CONSTRAINT {constraint_name} IF NOT EXISTS "
                        f"FOR (n:{safe_label}) REQUIRE n.`{prop_name}` IS UNIQUE;"
                    )

            # Relationship requirements are documented as comments only.
            # Neo4j does not support direct relationship-existence constraints on nodes.
            seen_rels = set()
            for rel in data.get("mandatory_relationships", []):
                rel_key = (
                    rel.get("name"),
                    rel.get("target_label"),
                    rel.get("cardinality"),
                )
                if rel_key in seen_rels:
                    continue
                seen_rels.add(rel_key)
                rel_name = rel.get("name")
                rel_card = rel.get("cardinality")
                tgt_label = rel.get("target_label") or "Resource"
                tgt_uri = rel.get("target_uri") or ""
                tgt_kind = rel.get("target_kind")
                if rel.get("is_enum_target"):
                    sample_members = enum_members_map.get(tgt_label, [])[:5]
                    members_note = f" members={sample_members}" if sample_members else ""
                    cypher_output.append(
                        f"// Mandatory enum relationship: {rel_name} -> {tgt_label} "
                        f"(cardinality: {rel_card}, uri: {tgt_uri}).{members_note}"
                    )
                else:
                    cypher_output.append(
                        f"// Mandatory {tgt_kind} relationship: {rel_name} -> {tgt_label} "
                        f"(cardinality: {rel_card}, uri: {tgt_uri})"
                    )
            
            cypher_output.append("")
            
        return "\n".join(cypher_output)
        
    except Exception as e:
        logger.error(f"Error generating schema constraints: {e}")
        return f"Error: {e}"
    finally:
        if database:
            db.close()

@mcp.tool()
async def generate_shacl_for_modelling(
    class_names: Union[str, List[str]]
) -> str:
    """
    Generate modeling-ready SHACL files for one or more ontology classes.
    
    SHACL Standard (CRITICAL):
    - EXACT NAMESPACES: Use official FIBO/CMNS URIs for sh:targetClass and sh:path.
    - LOCAL IDENTIFIERS: Use ex: namespace (http://example.org/shacl/) for NodeShapes and PropertyShapes.
    - NAMING CONVENTION: Identify shapes as 'xxx4Modelling' (e.g., Person4Modelling).
    - INCORPORATE: All definitions, datatypes, and cardinality from the ontology.
    """
    try:
        # Extract base model (includes URIs)
        data_model = await extract_data_model(class_names)
            
        prompt = f"""
        You are a semantic modeling expert. Generate SHACL code in Turtle format for the following DataModel.
        
        DataModel (JSON):
        {data_model.model_dump_json(indent=2)}
        
        Formatting Rules (MANDATORY):
        1. NAMESPACES: 
           - Use 'ex: <http://example.org/shacl/>' for the Shape identifiers.
           - Use official ontologies (fibo, cmns, lcc, etc.) for the targets. Define necessary prefixes.
        2. SHAPE NAMING:
           - NodeShape identifiers MUST end with '4Modelling' (e.g. ex:Person4Modelling).
           - PropertyShape identifiers MUST end with '4Modelling' (e.g. ex:HasName4Modelling).
        3. TARGETS:
           - sh:targetClass MUST use the official URI provided in the DataModel.
           - sh:path MUST use the official URI provided in the DataModel.
        4. CONSTRAINTS:
           - Use sh:datatype, sh:minCount, sh:maxCount, and sh:node based on the DataModel properties.
           - Include sh:description using the ontological definitions.
        
        Format:
        - Return ONLY the Turtle code. No explanations, no markdown fences.
        """
        
        response = await get_llm().ainvoke(prompt)
        return str(response.content).strip()
    except Exception as e:
        logger.error(f"Error generating SHACL: {e}")
        return f"Error: {e}"

@mcp.tool()
async def staging_materialized_schema(
    class_names: Union[str, List[str]],
    staging_db_name: Optional[str] = None,
    flatten_inheritance: bool = False
) -> Dict[str, Any]:
    """
    Extract materialized schema for one or more ontology classes and copy 
    all involved classes and relationships to a staging Neo4j database.
    
    Args:
        class_names: One or more class labels to extract (e.g., "person" or ["person", "account"])
        staging_db_name: Target database name. Defaults to NEO4J_STAGING_DB_NAME env var.
        flatten_inheritance: If True, copy inherited relationships from parent classes 
                           directly to the requested classes. This makes each class 
                           self-contained without needing to traverse parent hierarchy.
    
    Returns:
        Summary of copied classes and relationships with counts.
    """
    from neo4j_onto2ai_toolset.onto2ai_tool_config import get_staging_db
    
    if isinstance(class_names, str):
        class_names = [class_names]
    
    labels = [label.strip() for label in class_names]
    
    # Step 1: Extract materialized schema AND subclass hierarchy from source database
    # This query finds all classes in scope and extracts their full hierarchy and properties.
    # Key fix: We need to capture relationships for the ORIGINAL requested classes too,
    # not just from ancestors. We collect all classes (requested + ancestors + ranges)
    # and get ALL their materialized relationships.
    query = """
    // Start with requested classes
    MATCH (start:owl__Class)
    WHERE start.rdfs__label IN $labels OR start.uri IN $labels
    
    // Find the full ancestor chain for each starting class
    OPTIONAL MATCH (start)-[:rdfs__subClassOf*0..]->(ancestor:owl__Class)
    
    // Collect all classes in scope (start classes and their ancestors)
    WITH collect(DISTINCT start) + collect(DISTINCT ancestor) AS classScope
    
    // Now find all materialized relationships from classes in scope
    UNWIND classScope AS scopeClass
    OPTIONAL MATCH (scopeClass)-[r]->(target)
    WHERE r.materialized = true OR type(r) = "rdfs__subClassOf"
    
    // Also find any additional target classes that need to be included
    WITH scopeClass, r, target
    WHERE target IS NOT NULL
    
    // For class targets, also include THEIR ancestors and relationships
    OPTIONAL MATCH (target)-[:rdfs__subClassOf*0..]->(targetAncestor:owl__Class)
    WHERE target:owl__Class
    
    // Collect all relationships and targets
    WITH 
      scopeClass,
      r, 
      target,
      collect(DISTINCT targetAncestor) AS targetAncestors
    
    // Return the relationships
    RETURN DISTINCT
      scopeClass.rdfs__label AS SourceClassLabel,
      scopeClass.uri AS SourceClassURI,
      scopeClass.skos__definition AS SourceClassDef,
      type(r) AS RelType,
      r.uri AS RelURI,
      r.skos__definition AS RelDef,
      r.cardinality AS Cardinality,
      r.requirement AS Requirement,
      r.property_type AS PropertyType,
      r.range_kind AS RangeKind,
      r.range_members AS RangeMembers,
      coalesce(target.rdfs__label, target.uri, "Resource") AS TargetClassLabel,
      target.uri AS TargetClassURI,
      target.skos__definition AS TargetClassDef,
      labels(target) AS TargetLabels
    ORDER BY SourceClassLabel, RelType
    """
    
    logger.info(f"Extracting materialized schema for staging: {labels}")
    
    try:
        results = semanticdb.execute_cypher(query, params={"labels": labels}, name="staging_extract")
        
        if not results:
            return {
                "status": "warning",
                "message": f"No materialized schema or hierarchy found for classes: {labels}",
                "classes_copied": 0,
                "relationships_copied": 0
            }
        
        # Helper to identify "blank" or anonymous nodes
        def is_blank_class(uri, label):
            if not uri: return True
            # Matches NSMNTX generated IDs like Na28bbacb13304b099a6294f8e65c278a
            if label == uri: return True
            if uri.startswith('_:'): return True
            # Often blank nodes start with 'N' followed by hex
            import re
            if re.match(r'^N[0-9a-f]{10,}$', uri): return True
            return False

        # Step 2: Collect unique classes, datatypes, individuals and relationships
        classes = {}
        datatypes = {}
        named_individuals = {}
        relationships = []
        
        for row in results:
            src_uri = row['SourceClassURI']
            src_label = row['SourceClassLabel']
            tgt_uri = row['TargetClassURI']
            tgt_label = row['TargetClassLabel']
            tgt_labels = row.get('TargetLabels', []) or []
            rel_type = row['RelType']

            # SKIP if either source or target is a blank class
            if is_blank_class(src_uri, src_label): continue
            
            # For class-to-class relationships, check the target too
            is_class_target = not ('rdfs__Datatype' in tgt_labels or 'owl__NamedIndividual' in tgt_labels or 'XMLSchema#' in str(tgt_uri))
            if is_class_target and is_blank_class(tgt_uri, tgt_label):
                continue

            # Collect source class
            if src_uri not in classes:
                classes[src_uri] = {
                    "uri": src_uri,
                    "label": str(src_label).lower().strip(),
                    "definition": row['SourceClassDef']
                }
            
            # Collect target based on its type
            if tgt_uri:
                is_xsd_datatype = 'XMLSchema#' in tgt_uri or 'XMLSchema/' in tgt_uri
                
                if 'rdfs__Datatype' in tgt_labels or is_xsd_datatype:
                    if tgt_uri not in datatypes:
                        if is_xsd_datatype:
                            label = tgt_uri.split('#')[-1] if '#' in tgt_uri else tgt_uri.split('/')[-1]
                        else:
                            label = str(tgt_label).lower().strip()
                        datatypes[tgt_uri] = {
                            "uri": tgt_uri,
                            "label": label,
                            "definition": row['TargetClassDef']
                        }
                elif 'owl__NamedIndividual' in tgt_labels:
                    if tgt_uri not in named_individuals:
                        named_individuals[tgt_uri] = {
                            "uri": tgt_uri,
                            "label": str(tgt_label).lower().strip(),
                            "definition": row['TargetClassDef']
                        }
                else:
                    # Named Class
                    if tgt_uri not in classes:
                        classes[tgt_uri] = {
                            "uri": tgt_uri,
                            "label": str(tgt_label).lower().strip(),
                            "definition": row['TargetClassDef']
                        }
            
            # Normalize relationship type (except for rdfs__subClassOf)
            normalized_rel_type = rel_type
            if rel_type != "rdfs__subClassOf":
                normalized_rel_type = to_camel_case(rel_type)

            # Collect relationship
            relationships.append({
                "source_uri": src_uri,
                "target_uri": tgt_uri,
                "rel_type": normalized_rel_type,
                "rel_uri": row['RelURI'],
                "definition": row['RelDef'],
                "cardinality": row['Cardinality'],
                "requirement": row['Requirement'],
                "property_type": row.get('PropertyType'),
                "range_kind": row.get('RangeKind'),
                "range_members": row.get('RangeMembers') or [],
                "target_labels": tgt_labels
            })

        # Step 2b: Pull enum-style named individuals typed by classes in scope.
        class_uris = list(classes.keys())
        if class_uris:
            from neo4j_onto2ai_toolset.onto2ai_core.prefixes import uri_to_neo4j_key

            for class_uri in class_uris:
                class_key = uri_to_neo4j_key(class_uri)
                if not class_key:
                    continue
                individual_query = f"""
                MATCH (i:owl__NamedIndividual:`{class_key}`)
                RETURN DISTINCT
                  i.uri AS IndividualURI,
                  i.rdfs__label AS IndividualLabel,
                  i.skos__definition AS IndividualDef
                ORDER BY IndividualLabel
                """
                individual_rows = semanticdb.execute_cypher(
                    individual_query,
                    name="staging_enum_individual_extract",
                )
                for row in individual_rows or []:
                    ind_uri = row["IndividualURI"]
                    if not ind_uri:
                        continue
                    named_individuals[ind_uri] = {
                        "uri": ind_uri,
                        "label": str(row["IndividualLabel"]).lower().strip(),
                        "definition": row["IndividualDef"],
                        "class_uri": class_uri,
                    }
        
        # Step 3: Connect to staging database
        staging_db = get_staging_db(staging_db_name)
        
        try:
            # Step 4: Insert nodes
            class_insert_query = """
            MERGE (c:owl__Class {uri: $uri})
            SET c.rdfs__label = $label,
                c.skos__definition = $definition
            """
            for cls in classes.values():
                staging_db.execute_cypher(class_insert_query, params=cls, name="staging_class_insert")
            
            datatype_insert_query = """
            MERGE (d:rdfs__Datatype {uri: $uri})
            SET d.rdfs__label = $label,
                d.skos__definition = $definition
            """
            for dt in datatypes.values():
                staging_db.execute_cypher(datatype_insert_query, params=dt, name="staging_datatype_insert")
            
            individual_insert_query = """
            MERGE (i:owl__NamedIndividual {uri: $uri})
            SET i.rdfs__label = $label,
                i.skos__definition = $definition
            """
            for ind in named_individuals.values():
                staging_db.execute_cypher(individual_insert_query, params=ind, name="staging_individual_insert")

            individual_type_query = """
            MATCH (i:owl__NamedIndividual {uri: $uri})
            MATCH (c:owl__Class {uri: $class_uri})
            MERGE (i)-[r:rdf__type]->(c)
            SET r.materialized = true,
                r.uri = 'http://www.w3.org/1999/02/22-rdf-syntax-ns#type',
                r.skos__definition = 'Named individual is a member of the target class.'
            """
            for ind in named_individuals.values():
                staging_db.execute_cypher(individual_type_query, params=ind, name="staging_individual_type_insert")

            # Step 5: Insert relationships
            rel_types_created = set()
            for rel in relationships:
                rel_type = rel["rel_type"]
                if not rel_type: continue
                
                tgt_labels = rel.get("target_labels", []) or []
                tgt_uri = rel.get("target_uri", "")
                is_xsd_datatype = 'XMLSchema#' in tgt_uri or 'XMLSchema/' in tgt_uri
                
                if 'rdfs__Datatype' in tgt_labels or is_xsd_datatype:
                    target_label = "rdfs__Datatype"
                elif 'owl__NamedIndividual' in tgt_labels:
                    target_label = "owl__NamedIndividual"
                else:
                    target_label = "owl__Class"
                
                rel_insert_query = f"""
                MATCH (source:owl__Class {{uri: $source_uri}})
                MATCH (target:{target_label} {{uri: $target_uri}})
                MERGE (source)-[r:{rel_type}]->(target)
                SET r.uri = $rel_uri,
                    r.skos__definition = $definition,
                    r.cardinality = $cardinality,
                    r.requirement = $requirement,
                    r.property_type = $property_type,
                    r.range_kind = $range_kind,
                    r.range_members = CASE
                      WHEN $range_kind = 'union' THEN $range_members
                      ELSE null
                    END
                """
                # Only set materialized if it's NOT a subClassOf link (hierarchy is intrinsic)
                if rel_type != "rdfs__subClassOf":
                    rel_insert_query += "\nSET r.materialized = true"

                staging_db.execute_cypher(rel_insert_query, params=rel, name="staging_rel_insert")
                rel_types_created.add(rel_type)
            
            logger.info(f"Inserted {len(relationships)} relationships into staging database")
            
            # Step 6: Flatten inheritance if requested
            inherited_relationships_copied = 0
            if flatten_inheritance:
                logger.info(f"Flattening inheritance for requested classes: {labels}")
                
                # For each originally requested class, copy relationships from its ancestors
                flatten_query = """
                // Find the requested class (handle label as string or array)
                MATCH (requested:owl__Class)
                WHERE any(lbl IN apoc.coll.flatten([requested.rdfs__label]) WHERE toLower(lbl) = toLower($label))
                
                // Find all its ancestors
                MATCH (requested)-[:rdfs__subClassOf*1..]->(parent:owl__Class)
                
                // Find all materialized relationships from parents
                MATCH (parent)-[r]->(target)
                WHERE r.materialized = true
                
                // Extract parent label as string (handle array case)
                WITH requested, parent, r, target, type(r) AS relType,
                     CASE WHEN parent.rdfs__label IS :: STRING THEN parent.rdfs__label ELSE head(parent.rdfs__label) END AS parentLabel
                
                // Create a copy on the requested class with the same type
                WITH requested, parent, r, target, relType, parentLabel,
                     apoc.map.merge(properties(r), {inherited_from: parentLabel}) AS props
                CALL apoc.create.relationship(requested, relType, props, target) YIELD rel
                
                RETURN count(rel) AS copied
                """
                
                for label in labels:
                    result = staging_db.execute_cypher(
                        flatten_query, 
                        params={"label": label}, 
                        name="flatten_inheritance"
                    )
                    if result and len(result) > 0:
                        copied = result[0].get("copied", 0)
                        inherited_relationships_copied += copied
                        logger.info(f"Copied {copied} inherited relationships to '{label}'")

            application_projection = materialize_application_relationships(staging_db)

        finally:
            staging_db.close()
        
        # Return summary
        result = {
            "status": "success",
            "staging_database": staging_db_name or "stagingdb",
            "classes_copied": len(classes),
            "datatypes_copied": len(datatypes),
            "named_individuals_copied": len(named_individuals),
            "relationships_copied": len(relationships),
            "class_labels": [c["label"] for c in classes.values()],
            "datatype_labels": [d["label"] for d in datatypes.values()],
            "individual_labels": [i["label"] for i in named_individuals.values()],
            "relationship_types": list(rel_types_created),
            "application_projection": application_projection,
        }
        
        if flatten_inheritance:
            result["inherited_relationships_copied"] = inherited_relationships_copied
        
        return result
        
    except Exception as e:
        logger.error(f"Error staging materialized schema: {e}")
        return {"status": "error", "error": str(e)}


@mcp.tool()
async def materialize_application_model(
    staging_db_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Apply configured structural-class projections to a staging model."""
    db = get_staging_db(staging_db_name)
    try:
        result = materialize_application_relationships(db)
        return {
            "status": "success",
            "database": staging_db_name or NEO4J_STAGING_DB_NAME,
            **result,
        }
    except Exception as exc:
        logger.error("Error materializing application model: %s", exc)
        return {"status": "error", "error": str(exc)}
    finally:
        db.close()


@mcp.tool()
async def consolidate_inheritance(
    class_names: Union[str, List[str]],
    staging_db_name: Optional[str] = None
) -> Dict[str, Any]:
    """
    Consolidate inherited relationships by copying them directly to specified classes.
    This makes each class self-contained without needing to traverse parent hierarchy.
    
    Use this tool when you have already staged classes and want to flatten their 
    inheritance after the fact, rather than re-staging with flatten_inheritance=True.
    
    Args:
        class_names: One or more class labels to consolidate (e.g., "cardholder")
        staging_db_name: Target database name. Defaults to NEO4J_STAGING_DB_NAME env var.
    
    Returns:
        Summary of inherited relationships copied to each class.
    """
    from neo4j_onto2ai_toolset.onto2ai_tool_config import get_staging_db
    
    if isinstance(class_names, str):
        class_names = [class_names]
    
    labels = [label.strip() for label in class_names]
    staging_db = get_staging_db(staging_db_name)
    
    try:
        results_by_class = {}
        total_copied = 0
        
        # Query to copy inherited relationships
        flatten_query = """
        // Find the requested class (handle label as string or array)
        MATCH (requested:owl__Class)
        WHERE any(lbl IN CASE WHEN requested.rdfs__label IS :: LIST<ANY> THEN requested.rdfs__label ELSE [requested.rdfs__label] END WHERE toLower(lbl) = toLower($label))
        
        // Find all its ancestors
        MATCH (requested)-[:rdfs__subClassOf*1..]->(parent:owl__Class)
        
        // Find all materialized relationships from parents
        MATCH (parent)-[r]->(target)
        WHERE r.materialized = true
        
        // Extract parent label as string (handle array case)
        WITH requested, parent, r, target, type(r) AS relType,
             CASE WHEN parent.rdfs__label IS :: STRING THEN parent.rdfs__label ELSE head(parent.rdfs__label) END AS parentLabel
        
        // Create a copy on the requested class with the same type
        WITH requested, parent, r, target, relType, parentLabel,
             apoc.map.merge(properties(r), {inherited_from: parentLabel}) AS props
        CALL apoc.create.relationship(requested, relType, props, target) YIELD rel
        
        RETURN parentLabel AS parentClass, type(rel) AS relType, count(rel) AS count
        """
        
        for label in labels:
            result = staging_db.execute_cypher(
                flatten_query, 
                params={"label": label}, 
                name="consolidate_inheritance"
            )
            
            if result:
                class_details = []
                class_total = 0
                for row in result:
                    copied = row.get("count", 0)
                    class_total += copied
                    class_details.append({
                        "parent_class": row.get("parentClass"),
                        "relationship_type": row.get("relType"),
                        "count": copied
                    })
                
                results_by_class[label] = {
                    "relationships_copied": class_total,
                    "details": class_details
                }
                total_copied += class_total
                logger.info(f"Copied {class_total} inherited relationships to '{label}'")
            else:
                results_by_class[label] = {
                    "relationships_copied": 0,
                    "message": "No inherited relationships found or class not found"
                }
        
        return {
            "status": "success",
            "database": staging_db_name or "stagingdb",
            "total_relationships_copied": total_copied,
            "classes": results_by_class
        }
        
    except Exception as e:
        logger.error(f"Error consolidating inheritance: {e}")
        return {"status": "error", "error": str(e)}
    finally:
        staging_db.close()


@mcp.tool()
async def apply_data_model(
    data_model: Dict[str, Any],
    staging_db_name: Optional[str] = None
) -> Dict[str, Any]:
    """
    Apply a structured DataModel (JSON) to the staging database.
    Creates classes, datatypes, and relationships described in the model.
    """
    from neo4j_onto2ai_toolset.onto2ai_tool_config import get_staging_db
    
    db = get_staging_db(staging_db_name)
    logger.info(f"Applying data model to staging database: {staging_db_name or 'default'}")
    
    try:
        nodes = data_model.get("nodes", [])
        relationships = data_model.get("relationships", [])
        
        created_nodes = 0
        created_rels = 0
        
        # 1. Create Nodes (Classes and Datatypes)
        for node in nodes:
            label = node.get("label")
            # Handle potential variation in label key (sometimes "rdfs__label" in raw outputs)
            if not label: 
                label = node.get("rdfs__label")
            
            uri = node.get("uri")
            definition = node.get("description") or node.get("definition") or node.get("skos__definition")
            node_type = node.get("type", "owl__Class")
            
            # Sanitize inputs
            if not uri or not label:
                logger.warning(f"Skipping node without URI or label: {node}")
                continue
                
            query = f"""
            MERGE (n:{node_type} {{uri: $uri}})
            SET n.rdfs__label = $label,
                n.skos__definition = $definition
            """
            
            db.execute_cypher(query, params={
                "uri": uri,
                "label": label,
                "definition": definition
            }, name="apply_model_node")
            created_nodes += 1
            
            # Handle inline properties (turn into relationships to datatypes)
            for prop in node.get("properties", []):
                prop_name = prop.get("name")
                prop_uri = prop.get("uri")
                prop_type = prop.get("type", "string")  # Target label (e.g. string, date)
                cardinality = prop.get("cardinality", "0..1")
                prop_def = prop.get("description")
                
                if not prop_name or not prop_uri:
                    continue
                    
                # Creating the datatype node if it doesn't exist
                dt_query = """
                MERGE (dt:rdfs__Datatype {uri: $prop_uri})
                SET dt.rdfs__label = $prop_type
                """
                db.execute_cypher(dt_query, params={"prop_uri": prop_uri, "prop_type": prop_type}, name="apply_model_prop_dt")
                
                # Linking class to datatype
                link_query = f"""
                MATCH (c:{node_type} {{uri: $class_uri}})
                MATCH (dt:rdfs__Datatype {{uri: $prop_uri}})
                MERGE (c)-[r:{to_camel_case(prop_name)}]->(dt)
                SET r.uri = $prop_uri,
                    r.skos__definition = $prop_def,
                    r.cardinality = $cardinality,
                    r.materialized = true,
                    r.property_type = 'owl__DatatypeProperty'
                """
                db.execute_cypher(link_query, params={
                    "class_uri": uri,
                    "prop_uri": prop_uri,
                    "prop_def": prop_def,
                    "cardinality": cardinality
                }, name="apply_model_prop_link")
                created_rels += 1

        # 2. Create Relationships (Object Properties)
        for rel in relationships:
            src_label = rel.get("start_node_label")
            tgt_label = rel.get("end_node_label")
            rel_type = rel.get("type")
            rel_uri = rel.get("uri")
            rel_def = rel.get("description")
            cardinality = rel.get("cardinality", "0..*")
            relationship_properties = rel.get("properties", []) or []
            
            if not src_label or not tgt_label or not rel_type:
                continue
                
            # We match by Label since we might not have the URI handy in the relationship object
            # Ideally we should match by URI if available, but Label is often safer for cross-referencing in JSON
            
            query = f"""
            MATCH (source) WHERE source.rdfs__label = $src_label AND (source:owl__Class OR source:owl__NamedIndividual)
            MATCH (target) WHERE target.rdfs__label = $tgt_label AND (target:owl__Class OR target:owl__NamedIndividual)
            
            MERGE (source)-[r:{to_camel_case(rel_type)}]->(target)
            SET r.uri = $rel_uri,
                r.skos__definition = $rel_def,
                r.cardinality = $cardinality,
                r.relationship_properties_json = $relationship_properties_json,
                r.application_materialized = $application_materialized,
                r.materialized_from = $materialized_from,
                r.materialized_path = $materialized_path,
                r.materialized = true,
                r.property_type = 'owl__ObjectProperty'
            """
            
            db.execute_cypher(query, params={
                "src_label": src_label,
                "tgt_label": tgt_label,
                "rel_uri": rel_uri,
                "rel_def": rel_def,
                "cardinality": cardinality,
                "relationship_properties_json": json.dumps(
                    relationship_properties, sort_keys=True
                ),
                "application_materialized": bool(rel.get("application_materialized")),
                "materialized_from": rel.get("materialized_from"),
                "materialized_path": rel.get("materialized_path", []) or [],
            }, name="apply_model_rel")
            created_rels += 1
            
        return {
            "status": "success",
            "database": staging_db_name or "stagingdb",
            "nodes_created_or_updated": created_nodes,
            "relationships_created_or_updated": created_rels
        }
        
    except Exception as e:
        logger.error(f"Error applying data model: {e}")
        return {"status": "error", "error": str(e)}
    finally:
        db.close()


@mcp.tool()
async def consolidate_staging_db(
    transformations: List[Dict[str, str]],
    staging_db_name: Optional[str] = None
) -> Dict[str, Any]:
    """
    Consolidate classes in the staging database by converting them into datatypes.
    
    Args:
        transformations: List of dicts with keys:
            - 'old_label': The current label of the class (e.g., 'card verification code or value')
            - 'new_label': The simplified label (e.g., 'cvc')
            - 'xsd_type': The technical XSD type (e.g., 'xsd:string' or 'xsd:date')
        staging_db_name: Optional target database name. Defaults to the staging database.
    
    Returns:
        Summary of transformations applied.
    """
    from neo4j_onto2ai_toolset.onto2ai_tool_config import get_staging_db
    
    db = get_staging_db(staging_db_name)
    logger.info(f"Consolidating staging database: {staging_db_name or 'default'} with {len(transformations)} transformations")
    
    try:
        # We perform everything in a single session/transaction conceptually if possible, 
        # but here we execute sequentially via the db wrapper.
        results = []
        for t in transformations:
            old_label = t.get('old_label')
            new_label = t.get('new_label')
            xsd_type = t.get('xsd_type', 'xsd:string')
            
            if not old_label or not new_label:
                results.append({"old_label": old_label, "status": "error", "message": "Missing old_label or new_label"})
                continue
                
            # Pre-step: Delete NamedIndividuals linked via rdf__type before consolidation
            cleanup_individuals_query = """
            MATCH (ind:owl__NamedIndividual)-[:rdf__type]->(n:owl__Class {rdfs__label: $old_label})
            DETACH DELETE ind
            RETURN count(ind) as deleted_count
            """
            cleanup_res = db.execute_cypher(cleanup_individuals_query, params={
                "old_label": old_label
            }, name="consolidate_cleanup_individuals")
            deleted_individuals = cleanup_res[0].get("deleted_count", 0) if cleanup_res else 0
            if deleted_individuals > 0:
                logger.info(f"Deleted {deleted_individuals} NamedIndividual(s) linked to '{old_label}'")

            query = """
            MATCH (n)
            WHERE (n:owl__Class OR n:rdfs__Datatype) AND n.rdfs__label = $old_label
            
            // 1. Tag incoming relationships as datatype properties for visualization
            WITH n
            OPTIONAL MATCH ()-[r_in]->(n)
            SET r_in.property_type = 'owl__DatatypeProperty'

            // 2. Remove outgoing (reversed) relationships
            WITH DISTINCT n
            OPTIONAL MATCH (n)-[r_out]->()
            DELETE r_out
            
            // 3. Transform the class node into a datatype node
            WITH DISTINCT n
            REMOVE n:owl__Class
            SET n:rdfs__Datatype,
                n.rdfs__label = $new_label,
                n.xsd_type = $xsd_type
                
            RETURN n.uri as uri, count(n) as count
            """
            
            res = db.execute_cypher(query, params={
                "old_label": old_label,
                "new_label": new_label,
                "xsd_type": xsd_type
            }, name="consolidate_transform")
            
            if res:
                result_entry = {
                    "old_label": old_label,
                    "new_label": new_label,
                    "uri": res[0].get("uri"),
                    "status": "success",
                    "nodes_affected": res[0].get("count", 1)
                }
                if deleted_individuals > 0:
                    result_entry["individuals_deleted"] = deleted_individuals
                results.append(result_entry)
            else:
                results.append({"old_label": old_label, "status": "not_found"})

        # --- CLEANUP STEP: Remove duplicates ---
        logger.info("Performing final de-duplication and cleanup in staging database")
        
        cleanup_queries = [
            # 1. Merge nodes with SAME URI (Absolute duplicates)
            """
            MATCH (n)
            WHERE n.uri IS NOT NULL
            WITH n.uri AS uri, collect(n) AS nodes
            WHERE size(nodes) > 1
            CALL apoc.refactor.mergeNodes(nodes, {properties: 'combine', mergeRels: true}) YIELD node
            RETURN count(node)
            """,
            # 2. Merge DATATYPES with SAME LABEL (Application-level consolidation)
            """
            MATCH (n:rdfs__Datatype)
            WHERE n.rdfs__label IS NOT NULL
            WITH n.rdfs__label AS label, collect(n) AS nodes
            WHERE size(nodes) > 1
            CALL apoc.refactor.mergeNodes(nodes, {properties: 'combine', mergeRels: true}) YIELD node
            RETURN count(node)
            """,
            # 3. Merge identical relationships (Same type, source, target)
            """
            MATCH (a)-[r]->(b)
            WITH a, b, type(r) AS t, collect(r) AS rels
            WHERE size(rels) > 1
            CALL apoc.refactor.mergeRelationships(rels, {properties: 'combine'}) YIELD rel
            RETURN count(rel)
            """
        ]
        
        for cq in cleanup_queries:
            try:
                db.execute_cypher(cq, name="consolidate_cleanup")
            except Exception as cleanup_err:
                logger.warning(f"Cleanup query failed (possibly missing APOC or permissions): {cleanup_err}")
                
        return {
            "status": "success",
            "database": staging_db_name or "stagingdb",
            "transformations": results
        }
    except Exception as e:
        logger.error(f"Error during consolidation: {e}")
        return {"status": "error", "error": str(e)}
    finally:
        db.close()

@mcp.tool()
async def merge_semantic_individuals(
    label_pairs: List[Dict[str, str]],
    staging_db_name: Optional[str] = None
) -> Dict[str, Any]:
    """
    Merge local placeholder individuals with official FIBO nodes based on semantic equivalence.
    
    Args:
        label_pairs: List of dicts with:
            - 'fibo_uri': The official standard URI to keep.
            - 'local_uri': The local placeholder URI to be merged/deleted.
        staging_db_name: Optional target database name.
    
    Returns:
        Summary of merged pairs.
    """
    from neo4j_onto2ai_toolset.onto2ai_tool_config import get_staging_db
    db = get_staging_db(staging_db_name)
    results = []
    
    try:
        for pair in label_pairs:
            fibo_uri = pair.get('fibo_uri')
            local_uri = pair.get('local_uri')
            
            if not fibo_uri or not local_uri:
                continue
                
            query = """
            MATCH (fibo:owl__NamedIndividual {uri: $fibo_uri})
            MATCH (local:owl__NamedIndividual {uri: $local_uri})
            CALL apoc.refactor.mergeNodes([fibo, local], {properties: 'overwrite', mergeRels: true}) YIELD node
            RETURN node.uri AS uri
            """
            
            res = db.execute_cypher(query, params={
                "fibo_uri": fibo_uri,
                "local_uri": local_uri
            }, name="merge_semantic_individual")
            
            if res:
                results.append({"fibo_uri": fibo_uri, "local_uri": local_uri, "status": "merged"})
            else:
                results.append({"fibo_uri": fibo_uri, "local_uri": local_uri, "status": "not_found"})
                
        return {
            "status": "success",
            "database": staging_db_name or "stagingdb",
            "merges": results
        }
    finally:
        db.close()

@mcp.tool()
async def generate_neo4j_schema_description(
    database: Optional[str] = None,
    use_heuristics: bool = True
) -> str:
    """
    Retrieve schema description in markdown prompt format:
    1) Node Labels, 2) Relationship Types, 3) Node Properties, 4) Graph Topology,
    5) Enumeration Members.
    
    Args:
        database: Optional database name (e.g., 'stagingdb'). Defaults to 'semanticdb'.
        use_heuristics: Kept for backward compatibility. Currently ignored because the output
                        is generated directly from extract_data_model for strict schema parity.
    """
    try:
        data_model = await extract_data_model(class_names=None, database=database)
        return _format_schema_prompt_markdown(data_model)
    except Exception as e:
        logger.error(f"Error getting neo4j schema description: {e}")
        return f"Error: {e}"

def cli_main():
    """Console entrypoint for running the Onto2AI MCP server."""
    # Support HTTP transport if requested via command line
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "http":
        port = 8082
        if len(sys.argv) > 2:
            try:
                port = int(sys.argv[2])
            except ValueError:
                pass
        
        mcp.settings.port = port
        mcp.settings.host = "localhost"
        
        print(f"Starting Onto2AI MCP Server on HTTP port {port}...", file=sys.stderr)
        mcp.run(transport="sse")
    else:
        # By default, run using stdio for MCP integration
        mcp.run()


if __name__ == "__main__":
    cli_main()
