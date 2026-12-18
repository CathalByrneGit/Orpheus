"""The ontology in and out as OWL.

Export is checked by parsing it back with rdflib rather than by matching text,
because a Turtle file that looks right and does not parse is worse than none.
Import is checked against ontologies written out by hand, so the expected
answer is known rather than read off what the code produced.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import orpheus.bundle as bundle_mod
from orpheus.rdf import export_turtle, import_ontology
from orpheus.utils import OrpheusError

rdflib = pytest.importorskip("rdflib")
from rdflib import OWL, RDF, RDFS, Literal, URIRef  # noqa: E402

BUNDLES = Path(bundle_mod.__file__).parent / "bundles"
BOOKKEEPING = {"instance_id", "document_id", "source", "confidence", "status",
               "amended_by", "amended_at", "naive_key"}


def _graph(text):
    g = rdflib.Graph()
    g.parse(data=text, format="turtle")
    return g


def _domain_ids(bundle):
    """What a bundle says about its domain, minus bookkeeping."""
    joined = {k for l in bundle["links"] for k in l["join"]["toKeys"]}
    return {
        "types": {o["id"] for o in bundle["objects"]},
        "props": {(o["id"], p["id"]) for o in bundle["objects"]
                  for p in o["properties"]
                  if p["id"] not in BOOKKEEPING and p["id"] not in joined},
        "links": {(l["id"], l["from"], l["to"]) for l in bundle["links"]},
        "named": {o["id"] for o in bundle["objects"]
                  if "Named" in o.get("implements", [])},
    }


# -- export ------------------------------------------------------------------

def test_export_is_valid_turtle_with_a_class_per_object_type():
    bundle = bundle_mod.load(BUNDLES / "council-core-0.2.0.json")
    g = _graph(export_turtle(bundle))
    classes = {str(s).rsplit("#", 1)[1] for s in g.subjects(RDF.type, OWL.Class)}
    assert classes == {o["id"] for o in bundle["objects"]}
    assert (None, RDF.type, OWL.Ontology) in g


def test_export_leaves_out_bookkeeping_columns_and_join_keys():
    bundle = bundle_mod.load(BUNDLES / "council-core-0.2.0.json")
    g = _graph(export_turtle(bundle))
    local = {str(s).rsplit("#", 1)[1]
             for s in g.subjects(RDF.type, OWL.DatatypeProperty)}
    assert not (local & BOOKKEEPING)
    assert not any(name.endswith("_instance_id") for name in local)


def test_a_property_two_types_share_is_qualified_not_given_two_domains():
    bundle = bundle_mod.load(BUNDLES / "council-core-0.2.0.json")
    g = _graph(export_turtle(bundle))
    # `name` is on several types; one global `name` with several domains would
    # mean "all of them" in OWL.
    for s in g.subjects(RDF.type, OWL.DatatypeProperty):
        assert len(list(g.objects(s, RDFS.domain))) == 1


@pytest.mark.parametrize("name", sorted(p.name for p in BUNDLES.glob("*-core-*.json")))
def test_every_shipped_bundle_survives_a_round_trip(name):
    original = bundle_mod.load(BUNDLES / name)
    drafted = import_ontology(export_turtle(original), bundle_id="round-trip",
                              primary_type=original["extensions"]["orpheus"]
                              .get("primaryObjectType"))
    assert drafted["valid"], drafted["problems"]
    assert _domain_ids(drafted["bundle"]) == _domain_ids(original)


def test_special_characters_in_a_description_are_escaped():
    bundle = bundle_mod.load(BUNDLES / "council-core-0.2.0.json")
    bundle["objects"][0]["display"]["description"] = 'He said "yes"\\no\nand left'
    g = _graph(export_turtle(bundle))
    cls = URIRef(f"http://orpheus.local/ontology/{bundle['bundleId']}#"
                 + bundle["objects"][0]["id"])
    assert str(g.value(cls, RDFS.comment)) == 'He said "yes"\\no\nand left'


# -- import ------------------------------------------------------------------

ONTOLOGY = """
@prefix : <http://example.org/o#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
@prefix skos: <http://www.w3.org/2004/02/skos/core#> .

:Party a owl:Class ; rdfs:label "Party" ; rdfs:comment "Someone to a contract." .
:Company a owl:Class ; rdfs:subClassOf :Party .
:Contract a owl:Class .
:partyName a owl:DatatypeProperty ; rdfs:domain :Party ; rdfs:range xsd:string .
:value a owl:DatatypeProperty ; rdfs:domain :Contract ; rdfs:range xsd:decimal .
:signed a owl:DatatypeProperty ; rdfs:domain :Contract ; rdfs:range xsd:date .
:status a owl:DatatypeProperty ; rdfs:domain :Contract ; rdfs:range xsd:string .
:hasParty a owl:ObjectProperty ; rdfs:domain :Contract ; rdfs:range :Party .
:orphan a owl:DatatypeProperty ; rdfs:range xsd:string .
:Widget a owl:Class .
:thing1 a :Widget .
:Tag a skos:Concept .
"""


def test_import_maps_classes_properties_and_links():
    out = import_ontology(ONTOLOGY, bundle_id="xyz-core", primary_type="Contract")
    assert out["valid"], out["problems"]
    bundle = out["bundle"]
    types = {o["id"]: o for o in bundle["objects"]}
    assert set(types) == {"Party", "Company", "Contract", "Widget"}
    assert types["Party"]["display"]["description"] == "Someone to a contract."
    by_type = {t: {p["id"]: p["type"] for p in o["properties"]}
               for t, o in types.items()}
    assert by_type["Contract"]["value"] == "number"
    assert by_type["Contract"]["signed"] == "date"
    assert [l for l in bundle["links"] if l["id"] == "has_party"][0]["to"] == "Party"


def test_subclass_gets_the_parents_properties_and_the_file_says_so():
    out = import_ontology(ONTOLOGY, bundle_id="xyz-core", primary_type="Contract")
    company = next(o for o in out["bundle"]["objects"] if o["id"] == "Company")
    assert "party_name" in [p["id"] for p in company["properties"]]
    assert any("copied down from a superclass" in w for w in out["warnings"])


def test_what_cannot_be_represented_is_reported_not_dropped_silently():
    warnings = " ".join(import_ontology(ONTOLOGY, bundle_id="xyz-core",
                                        primary_type="Contract")["warnings"])
    assert "orphan" in warnings and "rdfs:domain" in warnings
    assert "1 individual(s)" in warnings
    assert "1 SKOS concept(s)" in warnings


def test_a_property_named_like_a_provenance_column_is_renamed():
    out = import_ontology(ONTOLOGY, bundle_id="xyz-core", primary_type="Contract")
    contract = next(o for o in out["bundle"]["objects"] if o["id"] == "Contract")
    ids = [p["id"] for p in contract["properties"]]
    assert "status_value" in ids and ids.count("status") == 1
    assert any("collides" in w for w in out["warnings"])


def test_types_get_a_name_only_when_asked_for():
    plain = import_ontology(ONTOLOGY, bundle_id="xyz-core", primary_type="Contract")
    assert all("Named" not in o.get("implements", []) for o in plain["bundle"]["objects"])
    asked = import_ontology(ONTOLOGY, bundle_id="xyz-core", primary_type="Contract",
                            named=["Party"])
    party = next(o for o in asked["bundle"]["objects"] if o["id"] == "Party")
    assert "Named" in party["implements"]
    assert "naive_key" in [p["id"] for p in party["properties"]]


def test_a_union_domain_attaches_to_each_member():
    text = ONTOLOGY + """
    :note a owl:DatatypeProperty ; rdfs:range xsd:string ;
        rdfs:domain [ owl:unionOf ( :Contract :Widget ) ] .
    """
    out = import_ontology(text, bundle_id="xyz-core", primary_type="Contract")
    for type_id in ("Contract", "Widget"):
        obj = next(o for o in out["bundle"]["objects"] if o["id"] == type_id)
        assert "note" in [p["id"] for p in obj["properties"]]


def test_a_class_used_but_never_declared_is_included_and_reported():
    text = ONTOLOGY + ":owner a owl:ObjectProperty ; rdfs:domain :Contract ; rdfs:range :Person .\n"
    out = import_ontology(text, bundle_id="xyz-core", primary_type="Contract")
    assert "Person" in {o["id"] for o in out["bundle"]["objects"]}
    assert any("never declared" in w and "Person" in w for w in out["warnings"])


def test_a_file_with_no_classes_is_refused_with_a_reason():
    with pytest.raises(OrpheusError, match="No classes"):
        import_ontology("@prefix skos: <http://www.w3.org/2004/02/skos/core#> ."
                        " <http://e/x> a skos:Concept .")


def test_an_unreadable_file_names_what_was_tried():
    with pytest.raises(OrpheusError, match="Could not read"):
        import_ontology("this is not rdf", fmt="turtle")


# -- the API -----------------------------------------------------------------

@pytest.fixture
def call(store):
    from orpheus.api import handle
    from orpheus.auth import create_actor, create_token
    admin = create_actor(store, "Admin", actor_id="act_admin", is_admin=True)
    reader = create_actor(store, "Reader", actor_id="act_reader")
    bundle_mod.register(store, bundle_mod.load(), actor_id=admin)
    tokens = {"admin": create_token(store, admin)["token"],
              "reader": create_token(store, reader)["token"]}
    return lambda method, path, body=None, who="admin": handle(
        store, method, path, body or {}, token=tokens[who])


def test_any_reader_can_export_the_ontology(call):
    status, out = call("GET", "/ontology/export", who="reader")
    assert status == 200 and out["media_type"] == "text/turtle"
    assert out["filename"].endswith(".ttl")
    _graph(out["content"])


def test_only_an_administrator_can_import_one(call):
    body = {"content": ONTOLOGY, "bundle_id": "xyz-core", "primary_type": "Contract"}
    assert call("POST", "/ontology/import", body, who="reader")[0] == 403
    status, out = call("POST", "/ontology/import", body)
    assert status == 200 and out["valid"]


def test_importing_registers_nothing(call, store):
    before = store.scalar("SELECT COUNT(*) FROM bundles")
    call("POST", "/ontology/import", {"content": ONTOLOGY, "bundle_id": "xyz-core",
                                       "primary_type": "Contract"})
    assert store.scalar("SELECT COUNT(*) FROM bundles") == before


def test_a_borrowed_class_does_not_take_the_name_of_one_the_file_defines():
    text = """
    @prefix owl: <http://www.w3.org/2002/07/owl#> .
    @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
    @prefix foaf: <http://xmlns.com/foaf/0.1/> .
    @prefix : <http://example.org/o#> .
    :Organization a owl:Class .
    :memberOf a owl:ObjectProperty ; rdfs:domain :Organization ; rdfs:range foaf:Organization .
    """
    out = import_ontology(text, bundle_id="xyz-core", primary_type="Organization")
    ids = {o["id"] for o in out["bundle"]["objects"]}
    assert ids == {"Organization", "FoafOrganization"}
    assert any("http://xmlns.com/foaf/0.1/Organization" in w for w in out["warnings"])
