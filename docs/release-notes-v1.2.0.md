# Onto2AI Toolset v1.2.0

## Highlights

- **Onto2AI Modeler** has a new logo, a refreshed header, and a searchable OpenAI model pricing catalog. The chat selector shows the selected model's published input, output, and cached-input rates when available.
- **Source ontology discovery** supports search, relationship previews, and extraction into a staging workspace. The loader can record FIBO release and commit provenance.
- **MCP schema descriptions** share a Markdown renderer across the schema-description tool and the graph-schema generation target. The materialized ontology view includes relationship labels and provenance for review.
- **The Custodian Wealth demo** walks through source discovery, target modeling, and validation for a fictional custody bank. Its editable presentation uses the updated Modeler branding.
- **Release verification** checks ontology syntax, schema artifacts, and instance-only smoke datasets before packaging the core toolset. The four required canonical RDF files are now tracked for fresh clones. Use `--schema-database` to validate against a separate populated Neo4j model database.

## Upgrade

Reinstall the core package to register `onto2ai-modeler`. The previous `onto2ai-modeller` command and `onto2ai_modeller` imports remain supported. New integrations should use `onto2ai_modeler`, including `python -m onto2ai_modeler.main`.

Use `ONTO2AI_MODELER_CONFIG` for a custom Modeler configuration. The old `ONTO2AI_MODELLER_CONFIG` variable remains supported as a fallback.

The core release uses package and Modeler API version `1.2.0`. Entitlement and parcel remain independently versioned domain packages.
