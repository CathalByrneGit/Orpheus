"""An ontology in and out as OWL, so it is not locked in a bundle.

Two directions, and they are not symmetrical, on purpose.

**Export is a projection and needs nothing installed.** A bundle becomes OWL in
Turtle: object types are `owl:Class`, properties are `owl:DatatypeProperty`,
links are `owl:ObjectProperty`. With `facts=True` the store's *reviewed* pages
and relations follow, each relation reified with the documents that assert it --
a bare triple cannot say who vouched for it, and a claim without its source is
the thing this project exists not to produce. Provenance columns, the surrogate
key and link foreign keys are bookkeeping, not domain knowledge, and stay out.

**Import is a proposal and needs `rdflib`.** Turtle, RDF/XML, N-Triples or
JSON-LD is parsed and mapped to a *draft bundle*, validated, and handed back.
It is never registered here: an ontology reaches a store only because somebody
chose it, the rule `ontology.draft_bundle` keeps. What the mapping cannot carry
is reported in `warnings` rather than dropped quietly, because an OWL file that
says "every Invoice has exactly one Customer" is making a claim a bundle cannot
hold, and a reader who is not told will assume it survived.

What maps, and what does not:

- `owl:Class` / `rdfs:Class` (and any class a property names) -> object type.
- `owl:DatatypeProperty`, or a property whose range is an XSD type -> property.
- `owl:ObjectProperty`, or a property whose range is a class -> link type.
- `rdfs:subClassOf` -> the subclass *copies* the parent's properties. A bundle
  has no inheritance, so this is flattening, and it says so. Links are not
  inherited.
- `rdfs:label` / `rdfs:comment` / `skos:definition` -> display name and text.
- Several `rdfs:domain`s are read as "any of these", the way people write them;
  strict OWL reads them as "all of these".
- Skipped, and counted: individuals, restrictions, SKOS concepts, property
  characteristics and inverses.
"""

from __future__ import annotations

import re
from typing import Any

from . import ontology as ontology_mod
from .store import Store
from .utils import OrpheusError

XSD = "http://www.w3.org/2001/XMLSchema#"
OWL = "http://www.w3.org/2002/07/owl#"
RDFS = "http://www.w3.org/2000/01/rdf-schema#"
RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
SKOS = "http://www.w3.org/2004/02/skos/core#"
DCT = "http://purl.org/dc/terms/"

#: Orpheus's own annotations, so a bundle exported and imported again is the
#: same bundle. A URN rather than a web address: nothing is published there.
ORPHEUS = "urn:orpheus:ns#"

_TO_XSD = {"string": "string", "number": "double", "integer": "integer",
           "boolean": "boolean", "date": "date", "json": "string"}
_FROM_XSD = {
    "string": "string", "anyURI": "string", "normalizedString": "string",
    "token": "string", "language": "string", "langString": "string",
    "integer": "integer", "int": "integer", "long": "integer",
    "short": "integer", "byte": "integer", "nonNegativeInteger": "integer",
    "positiveInteger": "integer", "negativeInteger": "integer",
    "nonPositiveInteger": "integer", "unsignedInt": "integer",
    "unsignedLong": "integer",
    "decimal": "number", "float": "number", "double": "number",
    "boolean": "boolean",
    "date": "date", "dateTime": "date", "gYear": "date", "gYearMonth": "date",
}

#: Columns every managed table carries. Not the ontology's to describe.
_BOOKKEEPING = {"instance_id", "document_id", "source", "confidence", "status",
                "amended_by", "amended_at", "naive_key"}


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

def _lit(text: Any) -> str:
    out = (str(text).replace("\\", "\\\\").replace('"', '\\"')
           .replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t"))
    return f'"{out}"'


def _iri(value: str) -> str:
    # Angle-bracket IRIs cannot hold these; an id with one is a malformed id.
    return "<" + re.sub(r'[<>"{}|^`\\\s]', "_", value) + ">"


def _own_properties(obj: dict, joined: set[str]) -> list[dict]:
    return [p for p in obj.get("properties", [])
            if p["id"] not in _BOOKKEEPING and p["id"] not in joined]


def export_turtle(bundle: dict, base: str | None = None, store: Store | None = None,
                  facts: bool = False, viewer=None) -> str:
    """The bundle's ontology as Turtle, and optionally its reviewed facts."""
    bundle_id = bundle.get("bundleId", "ontology")
    base = base or f"http://orpheus.local/ontology/{bundle_id}#"
    meta = bundle.get("metadata", {}) or {}
    # Foreign keys a link joins on are plumbing; the link itself is the fact.
    joined = {k for link in bundle.get("links", [])
              for k in (link.get("join") or {}).get("toKeys", [])}

    lines = [
        f"@prefix : <{base}> .",
        f"@prefix owl: <{OWL}> .", f"@prefix rdfs: <{RDFS}> .",
        f"@prefix rdf: <{RDF}> .", f"@prefix xsd: <{XSD}> .",
        f"@prefix skos: <{SKOS}> .", f"@prefix dcterms: <{DCT}> .",
        f"@prefix orpheus: <{ORPHEUS}> .", "",
        f"<{base.rstrip('#')}> a owl:Ontology ;",
        f"    rdfs:label {_lit(meta.get('name') or bundle_id)} ;",
    ]
    if meta.get("description"):
        lines.append(f"    rdfs:comment {_lit(meta['description'])} ;")
    lines.append(f"    owl:versionInfo {_lit(bundle.get('bundleVersion', ''))} .")
    lines.append("")

    # A property id used by two types would, as one global OWL property with
    # two domains, mean "both" -- so qualify it by type when it is shared.
    owners: dict[str, list[str]] = {}
    for obj in bundle.get("objects", []):
        for prop in _own_properties(obj, joined):
            owners.setdefault(prop["id"], []).append(obj["id"])

    def block(subject: str, kind: str, display: dict | None, extra: list[str]):
        parts = [f"a {kind}"]
        if display and display.get("name"):
            parts.append(f"rdfs:label {_lit(display['name'])}")
        if display and display.get("description"):
            parts.append(f"rdfs:comment {_lit(display['description'])}")
        parts += extra
        lines.append(f"{subject} " + " ;\n    ".join(parts) + " .")
        lines.append("")

    for obj in bundle.get("objects", []):
        orph = (obj.get("extensions") or {}).get("orpheus") or {}
        extra = []
        if any(p["id"] == "name" for p in obj.get("properties", [])):
            # Said either way: a type can carry a `name` and not be Named, and
            # an importer that assumed otherwise would give it a wiki page.
            extra.append("orpheus:named "
                         + ("true" if "Named" in obj.get("implements", [])
                            else "false"))
        if "DocumentScoped" in obj.get("implements", []):
            extra.append("orpheus:documentScoped true")
        if orph.get("nameStyle"):
            extra.append(f"orpheus:nameStyle {_lit(orph['nameStyle'])}")
        block(f":{obj['id']}", "owl:Class", obj.get("display"), extra)
        for prop in _own_properties(obj, joined):
            local = (prop["id"] if len(owners[prop["id"]]) == 1
                     else f"{obj['id']}.{prop['id']}")
            block(f":{local}", "owl:DatatypeProperty", prop.get("display"),
                  [f"rdfs:domain :{obj['id']}",
                   f"rdfs:range xsd:{_TO_XSD.get(prop.get('type'), 'string')}"])

    for link in bundle.get("links", []):
        block(f":{link['id']}", "owl:ObjectProperty", link.get("display"),
              [f"rdfs:domain :{link['from']}", f"rdfs:range :{link['to']}"])

    if facts:
        if store is None:
            raise OrpheusError("Exporting facts needs a store to read them from.")
        lines += _facts(store, bundle, viewer)
    return "\n".join(lines).rstrip() + "\n"


def _entity_iri(entity_id: str) -> str:
    return _iri(f"urn:orpheus:entity:{entity_id}")


def _document_iri(document_id: str) -> str:
    return _iri(f"urn:orpheus:document:{document_id}")


def _facts(store: Store, bundle: dict, viewer) -> list[str]:
    """Reviewed pages and relations, with the documents behind them.

    Only what a person confirmed or amended: exporting machine guesses as
    triples would launder them into something that looks like knowledge. A page
    or relation the viewer may not read is left out, as it is everywhere else.
    """
    from . import graph as graph_mod

    type_ids = {o["id"] for o in bundle.get("objects", [])}
    out = ["# -- Reviewed facts " + "-" * 40, ""]
    documents: dict[str, str] = {}

    pages = store.query(
        "SELECT entity_id, type_id, canonical_name FROM entities "
        "WHERE merged_into IS NULL AND status IN ('confirmed', 'amended') "
        "ORDER BY entity_id")
    kept = set()
    for page in pages:
        if viewer is not None and not viewer.sees_entity(page["entity_id"]):
            continue
        kept.add(page["entity_id"])
        sources = [r["document_id"] for r in store.query(
            "SELECT DISTINCT m.document_id FROM entity_mentions m "
            "WHERE m.entity_id = ? AND m.unlinked_at IS NULL "
            "AND m.document_id IS NOT NULL ORDER BY 1", (page["entity_id"],))
            if viewer is None or viewer.can_view(r["document_id"])]
        parts = [f"a :{page['type_id']}" if page["type_id"] in type_ids
                 else "a owl:Thing",
                 f"rdfs:label {_lit(page['canonical_name'])}"]
        if sources:
            parts.append("dcterms:source " + ", ".join(
                _document_iri(d) for d in sources))
        out.append(f"{_entity_iri(page['entity_id'])} "
                   + " ;\n    ".join(parts) + " .")
        out.append("")

    for edge in graph_mod.canonical_edges(store, reviewed_only=True,
                                          viewer=viewer):
        if edge["from_entity_id"] not in kept or edge["to_entity_id"] not in kept:
            continue
        subject = _entity_iri(edge["from_entity_id"])
        obj = _entity_iri(edge["to_entity_id"])
        predicate = f":{edge['link_type_id']}"
        out.append(f"{subject} {predicate} {obj} .")
        # The same relation again as a statement about itself: a bare triple
        # cannot say which documents assert it, and that is the part worth
        # keeping.
        sources = [s["document_id"] for s in edge["support"]
                   if s["document_id"] and s["status"] in ("confirmed", "amended")]
        if sources:
            for d in sources:
                documents.setdefault(d, d)
            out.append("[] a rdf:Statement ; "
                       f"rdf:subject {subject} ; rdf:predicate {predicate} ; "
                       f"rdf:object {obj} ;\n    dcterms:source "
                       + ", ".join(_document_iri(d) for d in dict.fromkeys(sources))
                       + " .")
        out.append("")
    return out


# ---------------------------------------------------------------------------
# Import
# ---------------------------------------------------------------------------

def available() -> bool:
    import importlib.util
    return importlib.util.find_spec("rdflib") is not None


def _local(uri: str) -> str:
    return re.split(r"[#/]", str(uri).rstrip("#/"))[-1]


def _prop_id(label: str) -> str:
    """`partyName` -> `party_name`, which is how bundle ids are spelled."""
    return ontology_mod.property_id_for(
        re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", label))


def _parse(text: str, fmt: str | None):
    try:
        import rdflib
    except ImportError as exc:
        raise OrpheusError(
            "Reading RDF or OWL needs rdflib. `pip install 'orpheus[rdf]'`."
        ) from exc
    graph = rdflib.Graph()
    guesses = [fmt] if fmt else ["turtle", "xml", "json-ld", "nt"]
    last: Exception | None = None
    for guess in guesses:
        try:
            graph.parse(data=text, format=guess)
            return graph
        except Exception as exc:  # rdflib raises per-parser types
            last = exc
            graph = rdflib.Graph()
    raise OrpheusError(
        f"Could not read this as RDF ({', '.join(guesses)}): {last}") from last


def import_ontology(text: str, fmt: str | None = None,
                    bundle_id: str = "imported-core",
                    bundle_version: str = "0.1.0", name: str | None = None,
                    primary_type: str | None = None,
                    named: list[str] | None = None,
                    document_types: list[str] | None = None) -> dict:
    """Map OWL/RDFS to a draft bundle. Reads and returns; registers nothing.

    `named` lists the types that should get a `name` property -- and so a wiki
    page and a place in the graph -- or `["*"]` for all of them. Not defaulted
    on: whether an `Invoice` is a thing people look up by name is a decision
    about the domain, and an ontology file does not make it.
    """
    from rdflib import BNode, Literal, URIRef
    from rdflib.namespace import OWL as _OWL, RDF as _RDF, RDFS as _RDFS, SKOS as _SKOS
    from rdflib.collection import Collection

    g = _parse(text, fmt)
    warnings: list[str] = []

    def uris(subject, predicate):
        return [o for o in g.objects(subject, predicate) if isinstance(o, URIRef)]

    def text_of(subject, predicates) -> str:
        best = None
        for predicate in predicates:
            for value in g.objects(subject, predicate):
                if not isinstance(value, Literal):
                    continue
                lang = (value.language or "").lower()
                if lang in ("", "en") or lang.startswith("en-"):
                    return str(value)
                best = best or str(value)
        return best or ""

    LABEL = (_RDFS.label, _SKOS.prefLabel)
    COMMENT = (_RDFS.comment, _SKOS.definition, URIRef(DCT + "description"))
    ignored_ns = (OWL, RDFS, RDF, XSD)

    def foreign(uri) -> bool:
        return str(uri).startswith(ignored_ns)

    def members(node) -> list:
        """`rdfs:domain [ owl:unionOf (A B) ]` as [A, B]; a plain class as itself."""
        if isinstance(node, URIRef):
            return [node]
        out = []
        for lst in g.objects(node, _OWL.unionOf):
            out += [m for m in Collection(g, lst) if isinstance(m, URIRef)]
        return out

    # -- classes ----------------------------------------------------------
    classes: dict[URIRef, str] = {}
    for kind in (_OWL.Class, _RDFS.Class):
        for s in g.subjects(_RDF.type, kind):
            if isinstance(s, URIRef) and not foreign(s):
                classes.setdefault(s, "declared")

    prop_kinds = (_OWL.DatatypeProperty, _OWL.ObjectProperty, _RDF.Property)
    props: list[URIRef] = []
    for kind in prop_kinds:
        for s in g.subjects(_RDF.type, kind):
            if isinstance(s, URIRef) and s not in props and not foreign(s):
                props.append(s)

    def range_of(prop) -> URIRef | None:
        found = [r for r in g.objects(prop, _RDFS.range) if isinstance(r, URIRef)]
        return found[0] if found else None

    def is_link(prop) -> bool:
        if (prop, _RDF.type, _OWL.ObjectProperty) in g:
            return True
        if (prop, _RDF.type, _OWL.DatatypeProperty) in g:
            return False
        rng = range_of(prop)
        return bool(rng) and not str(rng).startswith(XSD) and rng != _RDFS.Literal

    # Classes a property or subclass names without declaring.
    implicit: set[URIRef] = set()
    for sub, sup in g.subject_objects(_RDFS.subClassOf):
        for c in (sub, sup):
            if isinstance(c, URIRef) and not foreign(c) and c not in classes:
                implicit.add(c)
    for prop in props:
        for d in g.objects(prop, _RDFS.domain):
            implicit.update(m for m in members(d)
                            if not foreign(m) and m not in classes)
        if is_link(prop):
            rng = range_of(prop)
            if rng and not foreign(rng) and rng not in classes:
                implicit.add(rng)
    for c in sorted(implicit, key=str):
        classes[c] = "implicit"
    if implicit:
        # Full IRIs: two namespaces often use one local name, and "Person" alone
        # does not say which of them this file borrowed.
        warnings.append(
            f"{len(implicit)} class(es) were used but never declared, and are "
            "included anyway: " + ", ".join(sorted(str(c) for c in implicit))
            + ".")

    ids: dict[URIRef, str] = {}
    taken: set[str] = set()
    # Declared classes first, so a class the file defines keeps the plain name
    # and the one it merely borrows is the one that is qualified.
    for uri in sorted(classes, key=lambda c: (classes[c] != "declared", str(c))):
        base = ontology_mod._identifier(_local(uri), "type") or "Class"
        candidate, n = base, 2
        if candidate in taken:
            try:
                prefix = g.namespace_manager.compute_qname(str(uri))[0]
            except Exception:
                prefix = ""
            qualified = ontology_mod._identifier(f"{prefix} {base}", "type") if prefix else None
            if qualified and qualified not in taken:
                candidate = qualified
        while candidate in taken:
            candidate, n = f"{base}{n}", n + 1
        if candidate != base:
            warnings.append(f"Two classes are both called '{base}'; this one "
                            f"is '{candidate}' ({uri}).")
        taken.add(candidate)
        ids[uri] = candidate

    if not ids:
        raise OrpheusError(
            "No classes found. Expected `owl:Class` or `rdfs:Class` "
            "declarations; an ontology made only of SKOS concepts is a "
            "vocabulary, not a set of types.")

    objects: dict[str, dict] = {}
    for uri, oid in ids.items():
        orph: dict[str, Any] = {"managed": True}
        style = next((str(v) for v in g.objects(uri, URIRef(ORPHEUS + "nameStyle"))), None)
        if style in ontology_mod.NAME_STYLES:
            orph["nameStyle"] = style
        objects[oid] = {
            "id": oid,
            "display": {"name": text_of(uri, LABEL) or oid,
                        "description": text_of(uri, COMMENT)},
            "implements": ["Reviewable"],
            "primaryKey": "instance_id",
            "source": {"kind": "table", "table": f"instances_{oid}"},
            "properties": [{"id": "instance_id", "type": "string",
                            "nullable": False,
                            "source": {"column": "instance_id"}}],
            "extensions": {"orpheus": orph},
        }

    def ancestors(uri) -> list[URIRef]:
        seen, queue = [], uris(uri, _RDFS.subClassOf)
        while queue:
            nxt = queue.pop(0)
            if nxt in seen or nxt == uri:
                continue
            seen.append(nxt)
            queue += uris(nxt, _RDFS.subClassOf)
        return [a for a in seen if a in ids]

    # -- properties and links --------------------------------------------
    own: dict[URIRef, list[tuple[str, dict]]] = {u: [] for u in ids}
    links: list[dict] = []
    link_ids: set[str] = set()
    reserved = _BOOKKEEPING - {"naive_key"}
    skipped_unattached, skipped_unranged = [], []
    for prop in sorted(props, key=str):
        domains = [m for d in g.objects(prop, _RDFS.domain) for m in members(d)
                   if m in ids]
        label = _local(prop)
        if not domains:
            skipped_unattached.append(label)
            continue
        if is_link(prop):
            rng = range_of(prop)
            if rng is None or rng not in ids:
                skipped_unranged.append(label)
                continue
            lid = _prop_id(label)
            if lid in link_ids:
                warnings.append(f"Link '{lid}' is declared twice; the second is ignored.")
                continue
            link_ids.add(lid)
            for dom in domains:
                from_obj, to_obj = objects[ids[dom]], objects[ids[rng]]
                key = ontology_mod.property_id_for(from_obj["id"]) + "_instance_id"
                if not any(p["id"] == key for p in to_obj["properties"]):
                    to_obj["properties"].append({
                        "id": key, "type": "string", "nullable": True,
                        "display": {"name": f"{from_obj['id']} instance",
                                    "description": f"The {from_obj['id']} this belongs to."},
                        "source": {"column": key}})
                # One link per domain class; a shared id would collide.
                these = lid if len(domains) == 1 else f"{lid}_{from_obj['id'].lower()}"
                if these in link_ids and these != lid:
                    continue
                link_ids.add(these)
                links.append({
                    "id": these, "from": from_obj["id"], "to": to_obj["id"],
                    "display": {"name": text_of(prop, LABEL) or these,
                                "description": text_of(prop, COMMENT)},
                    "cardinality": "one-to-many",
                    "join": {"fromKeys": ["instance_id"], "toKeys": [key]}})
            continue

        rng = range_of(prop)
        data_type = _FROM_XSD.get(str(rng)[len(XSD):], "string") \
            if rng and str(rng).startswith(XSD) else "string"
        pid = _prop_id(label)
        for dom in domains:
            # "Person.name" was exported to keep two types' `name` apart.
            local = label
            prefix = ids[dom] + "."
            if local.startswith(prefix):
                local = local[len(prefix):]
            this = _prop_id(local) or pid
            if this in reserved:
                warnings.append(
                    f"Property '{this}' on {ids[dom]} collides with a column "
                    f"every managed type carries, so it is imported as "
                    f"'{this}_value'.")
                this = f"{this}_value"
            own[dom].append((this, {
                "id": this, "type": data_type, "nullable": True,
                "display": {"name": text_of(prop, LABEL) or this,
                            "description": text_of(prop, COMMENT)},
                "source": {"column": this}}))

    if skipped_unattached:
        warnings.append(
            f"{len(skipped_unattached)} propert(ies) have no `rdfs:domain`, so "
            "there is nothing to attach them to and they are left out: "
            + ", ".join(sorted(skipped_unattached)) + ".")
    if skipped_unranged:
        warnings.append(
            f"{len(skipped_unranged)} relationship(s) have no class as range "
            "and are left out: " + ", ".join(sorted(skipped_unranged)) + ".")

    flattened = 0
    for uri, oid in ids.items():
        have = objects[oid]["properties"]
        for owner in [uri, *ancestors(uri)]:
            for pid, definition in own.get(owner, []):
                if not any(p["id"] == pid for p in have):
                    have.append(dict(definition))
                    if owner != uri:
                        flattened += 1
    if flattened:
        warnings.append(
            f"{flattened} propert(ies) were copied down from a superclass, "
            "because a bundle has no inheritance. Links are not inherited.")

    # Which types are Named: asked for, or annotated as such in an export.
    wanted = set(named or [])
    unnamed: set[str] = set()
    scoped: list[str] = []
    for uri, oid in ids.items():
        marks = {str(v).lower() for v in g.objects(uri, URIRef(ORPHEUS + "named"))}
        if any(str(v).lower() == "true"
               for v in g.objects(uri, URIRef(ORPHEUS + "documentScoped"))):
            scoped.append(oid)
        if "false" in marks:
            unnamed.add(oid)
        if "*" in wanted or oid in wanted or "true" in marks:
            if not any(p["id"] == "name" for p in objects[oid]["properties"]):
                objects[oid]["properties"].append({
                    "id": "name", "type": "string", "nullable": True,
                    "display": {"name": "Name", "description": ""},
                    "source": {"column": "name"}})

    # What was in the file and has no home in a bundle.
    for label, count in (
            ("individual(s)", sum(1 for s in g.subjects(_RDF.type, None)
                                  if isinstance(s, URIRef)
                                  and not foreign(s) and s not in classes
                                  and s not in props
                                  and (s, _RDF.type, _SKOS.Concept) not in g
                                  and (s, _RDF.type, _SKOS.ConceptScheme) not in g
                                  and (s, _RDF.type, _OWL.Ontology) not in g
                                  and any(t in classes for t in g.objects(s, _RDF.type)))),
            ("SKOS concept(s)", sum(1 for _ in g.subjects(_RDF.type, _SKOS.Concept))),
            ("`owl:Restriction`(s)", sum(1 for _ in g.subjects(_RDF.type, _OWL.Restriction)))):
        if count:
            warnings.append(
                f"{count} {label} in the file are not represented: a bundle "
                "holds types, properties and links, not instances, concepts "
                "or constraints.")

    result = ontology_mod.assemble_bundle(
        objects, links, bundle_id, bundle_version=bundle_version,
        name=name or bundle_id, primary_type=primary_type,
        document_types=document_types, document_scoped=scoped or None,
        unnamed=unnamed,
        origin="Imported from an OWL/RDFS ontology. Review before registering.")
    result["warnings"] = warnings + result.get("warnings", [])
    result["n_classes"] = len(objects)
    return result
