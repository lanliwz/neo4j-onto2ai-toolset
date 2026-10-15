import unittest

from onto2ai_modeller.api.models import GraphData
from onto2ai_modeller.api.schemas import (
    data_model_to_graph_data,
    _map_pydantic_attr_type,
    _normalize_source_search_results,
    _normalize_uml_relationship_attributes,
    results_to_graph_data,
)


class SourceSearchApiTests(unittest.TestCase):
    def test_single_concept_is_normalized_to_list(self):
        concept = {
            "uri": "https://www.omg.org/spec/Commons/RolesAndCompositions/Role",
            "label": "role",
        }

        self.assertEqual(_normalize_source_search_results(concept), [concept])

    def test_list_and_error_payloads_are_unchanged(self):
        concepts = [{"uri": "urn:example:Role", "label": "role"}]
        error = {"error": "source unavailable"}

        self.assertIs(_normalize_source_search_results(concepts), concepts)
        self.assertIs(_normalize_source_search_results(error), error)


class UmlPydanticNormalizationTests(unittest.TestCase):
    def test_ontology_class_names_are_rendered_as_python_class_names(self):
        self.assertEqual(_map_pydantic_attr_type("agent"), "Agent")
        self.assertEqual(_map_pydantic_attr_type("party role"), "PartyRole")
        self.assertEqual(
            _map_pydantic_attr_type("composition | situation"),
            "Composition | Situation",
        )

    def test_duplicate_relationship_range_keeps_most_specific_class(self):
        graph = GraphData(
            nodes=[
                {
                    "key": "provider",
                    "label": "crypto provider",
                    "attributes": [
                        {
                            "name": "isPlayedBy",
                            "uri": "urn:isPlayedBy",
                            "type": "agent",
                            "kind": "association",
                            "targetKey": "agent",
                            "cardinality": "0..*",
                        },
                        {
                            "name": "isPlayedBy",
                            "uri": "urn:isPlayedBy",
                            "type": "party",
                            "kind": "association",
                            "targetKey": "party",
                            "cardinality": "0..*",
                        },
                    ],
                },
                {"key": "party", "label": "party", "attributes": []},
                {"key": "agent", "label": "agent", "attributes": []},
            ],
            links=[
                {"from": "provider", "to": "agent", "relationship": "isPlayedBy"},
                {"from": "provider", "to": "party", "relationship": "isPlayedBy"},
                {
                    "from": "party",
                    "to": "agent",
                    "relationship": "rdfs__subClassOf",
                    "category": "inheritance",
                },
            ],
        )

        normalized = _normalize_uml_relationship_attributes(graph)

        provider = next(node for node in normalized.nodes if node["key"] == "provider")
        self.assertEqual(len(provider["attributes"]), 1)
        self.assertEqual(provider["attributes"][0]["type"], "party")
        self.assertIn("List[Party]", provider["attributes"][0]["pydanticSuffix"])
        self.assertNotIn(
            ("provider", "agent", "isPlayedBy"),
            {
                (link.get("from"), link.get("to"), link.get("relationship"))
                for link in normalized.links
            },
        )


class OntologyRelationshipLabelTests(unittest.TestCase):
    def test_neo4j_graph_links_include_explicit_relationship_label(self):
        graph = results_to_graph_data(
            [
                {
                    "source": {
                        "_type": "node",
                        "_id": "source-id",
                        "_labels": ["owl__Class"],
                        "rdfs__label": "account",
                    },
                    "relationship": {
                        "_type": "relationship",
                        "_id": "relationship-id",
                        "_rel_type": "isProvidedBy",
                        "_start": "source-id",
                        "_end": "target-id",
                        "rdfs__label": "is provided by",
                    },
                    "target": {
                        "_type": "node",
                        "_id": "target-id",
                        "_labels": ["owl__Class"],
                        "rdfs__label": "account provider",
                    },
                }
            ]
        )

        self.assertEqual(graph.links[0]["relationshipLabel"], "is provided by")

    def test_data_model_graph_links_include_explicit_relationship_label(self):
        graph = data_model_to_graph_data(
            {
                "nodes": [
                    {"label": "account", "properties": []},
                    {"label": "party", "properties": []},
                ],
                "relationships": [
                    {
                        "type": "hasHolder",
                        "start_node_label": "account",
                        "end_node_label": "party",
                    }
                ],
            }
        )

        self.assertEqual(graph.links[0]["relationshipLabel"], "hasHolder")
