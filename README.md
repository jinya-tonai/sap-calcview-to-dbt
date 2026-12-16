# SAP Calculation View to dbt Converter

**sap-calcview-to-dbt** — convert SAP HANA graphical calculation views
into Snowflake SQL and dbt models, locally and deterministically.

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)
[![GitHub stars](https://img.shields.io/github/stars/jinya-tonai/sap-calcview-to-dbt?style=social)](https://github.com/jinya-tonai/sap-calcview-to-dbt)

**English** | [日本語](README.ja.md)

A Claude Code skill (also installable as a plugin) that parses **SAP
HANA Graphical Calculation View** XML (`calculation.xml` /
`.hdbcalculationview`, as exported from HANA Studio) into a complete
pre-migration inventory — nodes, data sources, column-level lineage,
expressions, input parameters, and unsupported items — then generates
**Snowflake SQL** (one CTE per node) and a **ready-to-run dbt project**
(staging / intermediate / marts, sources, and key tests). Built for
**SAP BW/HANA → Snowflake migration** projects where calculation-view
logic has to be reproduced as dbt models.

> **Validated on a real migration corpus:** 186 production calculation
> views parsed 186/186, 99.5% of expressions auto-translated, and 586
> dbt models generated (186 marts / 113 staging / 287 intermediate)
> with 0 dangling `ref()`s. Anything that cannot be converted is
> reported as a TODO — never silently dropped.

## Why

- Converter SaaS tools exist, but uploading a client's `calculation.xml` to
  an external service is often a compliance non-starter. This skill runs
  **entirely locally** — nothing leaves your machine.
- Manual spec-writing from the HANA Studio GUI is the usual bottleneck.
  The parser generates the inventory (nodes, lineage, expressions,
  variables, unsupported items) mechanically, so humans only review.
- Anything the parser cannot handle is **never silently dropped**: it is
  reported in `unsupported.md` and preserved in the IR.
- Conversion is **deterministic and template-based** — the same XML
  always produces the same output, so migration decisions live in
  reviewable files (mapping table, project profile, inventory), not in
  an AI's one-off answer.

Design: [skills/sap-calcview-to-dbt/references/hanacv2sql-reproduction-spec.md](skills/sap-calcview-to-dbt/references/hanacv2sql-reproduction-spec.md)
(a reproduction spec of the HANACV2SQL conversion pipeline, adapted to a
TROCCO → Snowflake → dbt stack).

## How it compares

| | sap-calcview-to-dbt | Typical SaaS converters |
|---|---|---|
| Where your XML goes | **Never leaves your machine** | Uploaded to a vendor cloud |
| Conversion method | Deterministic templates (same input → same output) | AI-generated, varies per run |
| Output | Inventory + Snowflake SQL + **full dbt project** | SQL files |
| Unsupported logic | Listed in `unsupported.md` / `ISSUES.md` with counts | Often dropped or left implicit |
| Cost | Free, MIT, Python stdlib only | Per-conversion credits / subscription |

## Install

As a Claude Code plugin — this repository is its own marketplace:

```
/plugin marketplace add jinya-tonai/sap-calcview-to-dbt
/plugin install sap-calcview-to-dbt@sap-calcview-to-dbt
```

Or with the skills CLI (also listed on
[skills.sh](https://www.skills.sh/jinya-tonai/sap-calcview-to-dbt/sap-calcview-to-dbt)):

```bash
npx skills add jinya-tonai/sap-calcview-to-dbt
```

Or as a standalone skill — clone the repository and copy the skill
folder into your Claude Code skills directory:

```bash
git clone https://github.com/jinya-tonai/sap-calcview-to-dbt
cp -r sap-calcview-to-dbt/skills/sap-calcview-to-dbt ~/.claude/skills/
```

Also listed on [Agensi](https://www.agensi.io/skills/sap-calculation-view-to-dbt-converter)
as "SAP Calculation View to dbt Converter" — connect any MCP-compatible
agent (Claude, ChatGPT, Cursor, …) and use it without cloning.

## Usage

In Claude Code, invoke the skill with a slash command and point it at
your calculation view XML:

```
/sap-calcview-to-dbt path/to/calculation.xml
```

You can also just describe the task — the skill triggers automatically
when you ask about converting a calculation view, e.g. "convert this
calculation view to Snowflake SQL" or "generate a dbt project from
these views".

Under the hood the skill runs three Python scripts (stdlib only,
Python 3.10+). They also work standalone:

Inventory:

```bash
python3 skills/sap-calcview-to-dbt/scripts/calcview_parser.py path/to/calculation.xml --out output
python3 skills/sap-calcview-to-dbt/scripts/calcview_parser.py folder/with/views/     --out output
```

SQL generation — one CTE per node, final SELECT per the
logicalModel (base measures are projected, never re-aggregated):

```bash
python3 skills/sap-calcview-to-dbt/scripts/calcview_to_sql.py path/to/calculation.xml --out output_sql
# with a mapping table (datasource_id, sf_database, sf_schema, sf_table):
python3 skills/sap-calcview-to-dbt/scripts/calcview_to_sql.py folder/with/views/ --out output_sql --mapping mapping.csv
```

Expressions are translated per the spec §7.3 dictionary
(`daysbetween(a, b)` → `datediff(day, a, b)`, `adddays(d, n)` →
`dateadd(day, n, d)`, `$$IP_X$$` → dbt `var('ip_x', …)`, …).
Anything unconvertible stays in the SQL as a `-- TODO` header entry —
never silently dropped. Without a mapping table, data sources use
placeholder names and are flagged as TODOs.

dbt project generation — sources, staging, intermediate and
mart models wired with `ref()` / `source()`, plus key tests derived
from `key="true"` attributes. Landing database/schema, layer names and
the intermediate-split rules come from a project profile file (copy
`skills/sap-calcview-to-dbt/references/project-profile-template.yaml` into your working folder as
`project_profile.yaml`; the shipped values are generic dummy defaults):

```bash
python3 skills/sap-calcview-to-dbt/scripts/calcview_to_dbt_project.py folder/with/views/ --out dbt_project \
    --mapping mapping.csv --profile project_profile.yaml
```

```
dbt_project/
├─ dbt_project.yml
├─ ISSUES.md               … all TODOs / manual items as one checkbox backlog
├─ inventory/              … per-view inventory (shared with the team)
└─ models/
   ├─ _sources.yml          … landed tables (from the mapping table)
   ├─ staging/stg_*.sql     … one passthrough model per landed table
   ├─ intermediate/int_*.sql … nodes split out of large views (profile rule)
   └─ marts/<view>.sql      … final model per view, plus _marts.yml (tests)
```

Output, per view:

```
output/<VIEW_NAME>/
├─ ir.json                 … intermediate representation
├─ summary.md              … node counts, lineage resolution, expression coverage
└─ inventory/
   ├─ nodes.csv            … nodes (type, inputs, outputs, filters, joins)
   ├─ datasources.csv      … data sources (basis for the mapping sheet)
   ├─ lineage.csv          … output column → origin table.column chains
   ├─ expressions.csv      … formulas, functions used, unknown functions, variables
   ├─ variables.csv        … variables / input parameters and their usages
   └─ unsupported.md       … items that need manual handling
```

## Examples

`skills/sap-calcview-to-dbt/examples/` contains two fixtures:

- `SALES_ORDER_WORKLIST.hdbcalculationview` — a faithful reconstruction of
  the public openSAP sample (3 joins, 4 data sources, 16 output columns).
  Lineage resolves **16/16** columns back to their origin tables, including
  renames (`PRODUCTDESC ← PRODUCT_DESCRIPTION`).
- `SYNTHETIC_ALL_NODES.hdbcalculationview` — a synthetic view covering all
  node types: Projection (filter + calculated columns), Join, Aggregation,
  Union (with a constant mapping), Rank, an input parameter, and a
  restricted measure (which the parser correctly flags as unsupported).

Expected summaries and generated SQL snapshots are in
`skills/sap-calcview-to-dbt/examples/expected/`. Try it:

```bash
python3 skills/sap-calcview-to-dbt/scripts/calcview_parser.py skills/sap-calcview-to-dbt/examples --out output
python3 skills/sap-calcview-to-dbt/scripts/calcview_to_sql.py skills/sap-calcview-to-dbt/examples --out output_sql
```

## FAQ

### How do I convert a SAP HANA calculation view to Snowflake SQL?

Export the view's XML from HANA Studio (open the calculation view and
save its XML definition as `calculation.xml`, or use the
`.hdbcalculationview` file from your HANA project), then run
`calcview_to_sql.py` on it — or ask Claude Code with this skill
installed. You get Snowflake SQL with one CTE per node, plus an
inventory of everything the view depends on.

### Does my calculation.xml get uploaded anywhere?

No. All parsing and generation is local Python (standard library
only). The skill's first design rule is that client XML never leaves
the machine — that is the point of this tool versus SaaS converters.

### Can I use it for a SAP BW / BW/4HANA to Snowflake migration?

Yes — that is the primary use case. Point the parser at a folder of
exported calculation views to get a pre-migration inventory of the
whole estate (dependencies, lineage, expression coverage, manual
items), then generate dbt models per view and reconcile against BW
output. It covers the calculation-view layer; BW transformations,
ABAP routines, and BEx queries are out of scope.

### What does the generated dbt project look like?

Sources from your mapping table, a passthrough staging model per
landed table, intermediate models split out of large views, and one
mart per calculation view, wired with `ref()` / `source()` and key
tests derived from `key="true"` attributes. Layer names and landing
schemas come from a project profile you control.

### Which calculation views are supported?

Graphical (TREE_BASED) calculation views. Script-based views are
detected and inventoried but their procedural logic needs manual
review. Restricted measures, hierarchies, and currency conversion are
flagged as manual items rather than approximated.

## Repository layout

```
.claude-plugin/            … plugin + marketplace manifests
skills/sap-calcview-to-dbt/
├─ SKILL.md                … skill definition (read by Claude Code)
├─ scripts/                … parser, SQL generator, dbt project generator,
│                            expression translator (Python stdlib only)
├─ references/             … the reproduction spec (design source of truth)
│                            and the project profile template
└─ examples/               … fixtures + expected summaries / SQL snapshots
```

## Contributing

Contributions welcome — see [CONTRIBUTING.md](CONTRIBUTING.md).
Help is especially wanted with real-world expression functions and
XML structures (synthetic examples only; never commit client XML).

## License

MIT
