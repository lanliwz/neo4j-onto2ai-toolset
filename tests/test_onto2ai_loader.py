import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from rdflib import BNode, Graph, Literal, URIRef
from rdflib.namespace import OWL, RDF

from neo4j_onto2ai_toolset import onto2ai_loader
from neo4j_onto2ai_toolset.onto2ai_core import base_functions
from neo4j_onto2ai_toolset.onto2ai_core.prefixes import PREFIXES_CANON


class OntologyLoaderTests(unittest.TestCase):
    def test_entitlement_namespace_is_registered_for_strict_shortening(self):
        self.assertEqual(
            PREFIXES_CANON["onto2ai_entitlement"],
            "http://www.onto2ai-toolset.com/ontology/entitlement/Onto2AIEntitlement/",
        )

    def test_load_ontology_tracks_loaded_and_processed_iris_separately(self):
        root_iri = "http://example.com/root"
        missing_iri = "http://example.com/missing"
        root_turtle = f"""
            @prefix owl: <http://www.w3.org/2002/07/owl#> .
            <{root_iri}> a owl:Ontology ;
                owl:imports <{missing_iri}> .
        """

        original_get_rdf_data = onto2ai_loader.get_rdf_data

        def fake_get_rdf_data(uri, local_only=False):
            if uri == root_iri:
                return root_turtle
            raise FileNotFoundError(uri)

        onto2ai_loader.get_rdf_data = fake_get_rdf_data
        try:
            graph = Graph()
            loaded = set()
            processed = set()
            failed = []

            onto2ai_loader.load_ontology_with_imports(
                graph,
                root_iri,
                format="turtle",
                imported_set=loaded,
                processed_set=processed,
                failed_uris=failed,
                local_files_only=True,
            )
        finally:
            onto2ai_loader.get_rdf_data = original_get_rdf_data

        self.assertEqual(loaded, {root_iri})
        self.assertEqual(processed, {root_iri, missing_iri})
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["uri"], missing_iri)
        self.assertEqual(failed[0]["stage"], "fetch")

    def test_load_ontology_records_definition_and_extension_documents(self):
        base_iri = "http://example.com/model/"
        extension_iri = "http://example.com/extension/"
        class_iri = f"{base_iri}Account"
        parent_iri = f"{base_iri}Resource"
        documents = {
            base_iri: f"""
                @prefix owl: <http://www.w3.org/2002/07/owl#> .
                <{base_iri}> a owl:Ontology ; owl:imports <{extension_iri}> .
                <{class_iri}> a owl:Class .
            """,
            extension_iri: f"""
                @prefix owl: <http://www.w3.org/2002/07/owl#> .
                @prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
                <{extension_iri}> a owl:Ontology .
                <{class_iri}> a owl:Class ; rdfs:subClassOf <{parent_iri}> .
            """,
        }
        original_get_rdf_data = onto2ai_loader.get_rdf_data
        onto2ai_loader.get_rdf_data = lambda uri, local_only=False: documents[uri]
        try:
            graph = Graph()
            entity_provenance = {}
            relationship_provenance = {}
            onto2ai_loader.load_ontology_with_imports(
                graph,
                base_iri,
                format="turtle",
                imported_set=set(),
                processed_set=set(),
                source_documents={},
                entity_provenance=entity_provenance,
                relationship_provenance=relationship_provenance,
            )
        finally:
            onto2ai_loader.get_rdf_data = original_get_rdf_data

        self.assertEqual(
            entity_provenance[class_iri]["source_documents"],
            {base_iri, extension_iri},
        )
        self.assertEqual(entity_provenance[class_iri]["defined_in"], {base_iri})
        self.assertEqual(
            relationship_provenance[
                (class_iri, "rdfs__subClassOf", parent_iri)
            ],
            {extension_iri},
        )

    def test_get_rdf_data_raises_when_local_file_is_missing(self):
        original_root = base_functions.ONTO_ROOT
        with tempfile.TemporaryDirectory() as temp_dir:
            base_functions.ONTO_ROOT = temp_dir
            try:
                with self.assertRaises(FileNotFoundError):
                    base_functions.get_rdf_data(
                        "http://example.com/missing", local_only=True
                    )
            finally:
                base_functions.ONTO_ROOT = original_root

    def test_get_rdf_data_resolves_named_resource_through_catalog_namespace(self):
        original_catalog = os.environ.get("ONTOLOGY_CATALOG_PATH")
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            rdf_file = root / "FND" / "MetadataFND.rdf"
            rdf_file.parent.mkdir(parents=True)
            rdf_file.write_text("<rdf:RDF />", encoding="utf-8")
            catalog = root / "catalog-v001.xml"
            catalog.write_text(
                """<?xml version="1.0"?>
                <catalog xmlns="urn:oasis:names:tc:entity:xmlns:xml:catalog">
                  <uri name="https://example.com/FND/MetadataFND/"
                       uri="./FND/MetadataFND.rdf"/>
                </catalog>
                """,
                encoding="utf-8",
            )
            os.environ["ONTOLOGY_CATALOG_PATH"] = str(catalog)
            base_functions._read_ontology_catalog.cache_clear()
            try:
                content = base_functions.get_rdf_data(
                    "https://example.com/FND/MetadataFND/FNDDomain",
                    local_only=True,
                )
            finally:
                base_functions._read_ontology_catalog.cache_clear()
                if original_catalog is None:
                    os.environ.pop("ONTOLOGY_CATALOG_PATH", None)
                else:
                    os.environ["ONTOLOGY_CATALOG_PATH"] = original_catalog

        self.assertEqual(content, "<rdf:RDF />")

    def test_load_parser_accepts_local_files_only(self):
        args = onto2ai_loader.build_parser().parse_args(
            ["load", "--uri", "http://example.com/root", "--local-files-only"]
        )

        self.assertEqual(args.command, "load")
        self.assertTrue(args.local_files_only)

    def test_load_parser_accepts_source_provenance_overrides(self):
        args = onto2ai_loader.build_parser().parse_args(
            [
                "load",
                "--preset",
                "default-domains",
                "--source-version",
                "2025Q4",
                "--source-commit",
                "abc123",
            ]
        )

        self.assertEqual(args.source_version, "2025Q4")
        self.assertEqual(args.source_commit, "abc123")

    def test_source_provenance_detects_fibo_channel_and_fingerprints_content(self):
        ontology = "https://spec.edmcouncil.org/fibo/ontology/FND/Test/"
        graph = Graph()
        graph.add((URIRef(ontology), RDF.type, OWL.Ontology))
        graph.add(
            (
                URIRef(ontology),
                OWL.versionIRI,
                URIRef(
                    "https://spec.edmcouncil.org/fibo/ontology/master/latest/FND/Test/"
                ),
            )
        )
        graph.add(
            (
                URIRef(ontology),
                onto2ai_loader.DCTERMS.modified,
                Literal("2025-12-26T01:40:17Z"),
            )
        )
        imported_ontology = URIRef("https://www.omg.org/spec/Commons/Test/")
        graph.add((imported_ontology, RDF.type, OWL.Ontology))
        graph.add((imported_ontology, OWL.versionInfo, Literal("1.2")))
        graph.add(
            (
                imported_ontology,
                onto2ai_loader.DCTERMS.modified,
                Literal("2026-01-15T00:00:00Z"),
            )
        )
        metadata = {}
        onto2ai_loader._record_ontology_metadata(graph, metadata)
        documents = {
            ontology: {
                "sha256": hashlib.sha256(b"test ontology").hexdigest(),
                "byte_count": 13,
            }
        }

        source = onto2ai_loader._build_source_provenance(
            selection=[ontology],
            selection_preset="default-domains",
            documents=documents,
            ontology_metadata=metadata,
            source_version=None,
            source_commit=None,
        )

        self.assertEqual(source["source_family"], "FIBO")
        self.assertEqual(source["source_version"], "master/latest")
        self.assertEqual(source["source_version_origin"], "owl:versionIRI")
        self.assertTrue(source["rolling_version"])
        self.assertEqual(source["latest_source_modified"], "2025-12-26T01:40:17Z")
        self.assertEqual(len(source["content_sha256"]), 64)

    def test_persist_load_provenance_uses_operational_node(self):
        class FakeDatabase:
            def __init__(self):
                self.calls = []

            def execute_cypher(self, query, params=None, *, name=None):
                self.calls.append((query, params, name))

        original_semanticdb = onto2ai_loader.semanticdb
        fake_database = FakeDatabase()
        onto2ai_loader.semanticdb = fake_database
        try:
            onto2ai_loader._persist_load_provenance(
                {
                    "run_id": "run123",
                    "ended_at": "2026-09-02T12:00:00Z",
                    "status": "success",
                    "selection": {"root_iris": ["https://example.com/root"]},
                    "loaded_ontology_count": 1,
                    "source": {
                        "source_family": "FIBO",
                        "selection_preset": "default-domains",
                        "source_version": "2025Q4",
                        "source_version_origin": "operator",
                        "source_commit": "abc123",
                        "rolling_version": False,
                        "latest_source_modified": "2025-12-26T01:40:17Z",
                        "content_sha256": "f" * 64,
                        "source_document_count": 1,
                        "source_ontology_count": 1,
                    },
                }
            )
        finally:
            onto2ai_loader.semanticdb = original_semanticdb

        query, params, name = fake_database.calls[0]
        self.assertIn("Onto2AILoadProvenance", query)
        self.assertEqual(params["properties"]["sourceVersion"], "2025Q4")
        self.assertEqual(params["properties"]["sourceCommit"], "abc123")
        self.assertEqual(name, "persist_ontology_load_provenance")

    def test_persist_hybrid_provenance_writes_documents_entities_and_relationships(self):
        class FakeDatabase:
            def __init__(self):
                self.calls = []

            def execute_cypher(self, query, params=None, *, name=None):
                self.calls.append((query, params, name))

        original_semanticdb = onto2ai_loader.semanticdb
        fake_database = FakeDatabase()
        onto2ai_loader.semanticdb = fake_database
        try:
            counts = onto2ai_loader._persist_hybrid_provenance(
                {
                    "http://example.com/model/": {
                        "sha256": "a" * 64,
                        "byte_count": 42,
                        "local_path": "/tmp/model.rdf",
                        "ontology_iris": ["http://example.com/model/"],
                    }
                },
                {
                    "http://example.com/model/Account": {
                        "source_documents": {
                            "http://example.com/model/",
                            "http://example.com/extension/",
                        },
                        "defined_in": {"http://example.com/model/"},
                    }
                },
                {
                    (
                        "http://example.com/model/Account",
                        "rdfs__subClassOf",
                        "http://example.com/model/Resource",
                    ): {"http://example.com/extension/"}
                },
            )
        finally:
            onto2ai_loader.semanticdb = original_semanticdb

        self.assertEqual(
            [name for _, _, name in fake_database.calls],
            [
                "persist_source_documents",
                "persist_entity_source_provenance",
                "persist_relationship_source_provenance",
            ],
        )
        entity_row = fake_database.calls[1][1]["rows"][0]
        self.assertEqual(entity_row["definedIn"], ["http://example.com/model/"])
        self.assertEqual(
            entity_row["extendedBy"], ["http://example.com/extension/"]
        )
        self.assertEqual(
            counts,
            {"document_count": 1, "entity_count": 1, "relationship_count": 1},
        )

    def test_load_neo4j_db_skips_store_write_when_root_fails(self):
        original_load_ontology = onto2ai_loader.load_ontology_with_imports
        root_iri = "http://example.com/root"
        failed = []

        def fake_load_ontology(
            graph,
            uri,
            *,
            format=None,
            imported_set=None,
            processed_set=None,
            failed_uris=None,
            source_documents=None,
            entity_provenance=None,
            relationship_provenance=None,
            local_files_only=False,
        ):
            if processed_set is not None:
                processed_set.add(uri)
            if failed_uris is not None:
                failed_uris.append(
                    {"uri": uri, "stage": "fetch", "error": "not found"}
                )

        onto2ai_loader.load_ontology_with_imports = fake_load_ontology
        try:
            onto2ai_loader.load_neo4j_db(
                root_iri,
                "application/rdf+xml",
                imported_set=set(),
                processed_set=set(),
                failed_uris=failed,
                local_files_only=True,
            )
        finally:
            onto2ai_loader.load_ontology_with_imports = original_load_ontology

        self.assertEqual(failed[0]["uri"], root_iri)

    def test_neo4j_compatible_triples_skip_anonymous_rdf_type_object(self):
        graph = Graph()
        subject = URIRef("http://example.com/account-scheme")
        anonymous_restriction = BNode()
        named_type = URIRef("http://example.com/ClassificationScheme")
        graph.add((subject, RDF.type, anonymous_restriction))
        graph.add((subject, RDF.type, named_type))
        graph.add((anonymous_restriction, RDF.type, OWL.Restriction))

        compatible = set(onto2ai_loader._neo4j_compatible_triples(graph))

        self.assertNotIn((subject, RDF.type, anonymous_restriction), compatible)
        self.assertIn((subject, RDF.type, named_type), compatible)
        self.assertIn((anonymous_restriction, RDF.type, OWL.Restriction), compatible)

    def test_root_load_failure_marks_run_failed_in_history(self):
        original_get_config = onto2ai_loader.get_neo4j_model_config
        original_load_neo4j_db = onto2ai_loader.load_neo4j_db

        root_iri = "http://example.com/root"

        def fake_get_config():
            return SimpleNamespace(
                url="bolt://example.invalid:7687",
                database="testdb",
                username="neo4j",
            )

        def fake_load_neo4j_db(
            onto_uri,
            rdf_format,
            *,
            discover=False,
            imported_set=None,
            processed_set=None,
            failed_uris=None,
            source_documents=None,
            ontology_metadata=None,
            entity_provenance=None,
            relationship_provenance=None,
            local_files_only=False,
        ):
            if processed_set is not None:
                processed_set.add(onto_uri)
            if failed_uris is not None:
                failed_uris.append(
                    {"uri": onto_uri, "stage": "fetch", "error": "not found"}
                )

        onto2ai_loader.get_neo4j_model_config = fake_get_config
        onto2ai_loader.load_neo4j_db = fake_load_neo4j_db

        with tempfile.TemporaryDirectory() as temp_dir:
            history_path = Path(temp_dir) / "history.json"
            try:
                with self.assertRaises(RuntimeError):
                    onto2ai_loader.execute_loader_run(
                        selection=[root_iri],
                        rdf_format="application/rdf+xml",
                        discover_mode=True,
                        do_reset=False,
                        do_materialize=False,
                        do_cleanup=False,
                        history_path=history_path,
                        local_files_only=True,
                    )
            finally:
                onto2ai_loader.get_neo4j_model_config = original_get_config
                onto2ai_loader.load_neo4j_db = original_load_neo4j_db

            history = json.loads(history_path.read_text(encoding="utf-8"))

        run = history["runs"][0]
        self.assertEqual(run["status"], "failed")
        self.assertEqual(run["loaded_ontology_count"], 0)
        self.assertEqual(run["processed_ontology_count"], 1)
        self.assertEqual(run["failed_ontology_count"], 1)


if __name__ == "__main__":
    unittest.main()
