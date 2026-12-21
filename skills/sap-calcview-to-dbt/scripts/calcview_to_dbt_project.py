#!/usr/bin/env python3
"""Calculation View IRs -> dbt project (spec section 10).

Generates a dbt project skeleton from one or more calculation view XMLs:

  models/
    _sources.yml                 landed tables (from the mapping table)
    _groups.yml                  the group all generated models join
    staging/stg_<source>__<table>.sql
                                 one staging model per landed table
                                 (source CTE -> renamed CTE)
    intermediate/int_<cv>__<node>.sql
                                 nodes split out of large views
                                 (project profile layer_split rules)
    marts/<cv>.sql               final model per view (logicalModel)
    <model>.yml                  one schema yml per model (staging /
                                 intermediate / marts), next to its .sql:
                                 columns, descriptions, key tests and
                                 join tests (cardinality / referential,
                                 severity warn). Sources keep _sources.yml
                                 only.

Layer names, prefixes, the landing database/schema and the split rules
come from project_profile.yaml (see references/project-profile-template
.yaml). Without a profile, the template's dummy defaults are used and
the run reports that. Table/view wiring comes from the mapping CSV
(same file as calcview_to_sql.py; the optional `kind` column distinguishes landed
tables from in-corpus view references).

A DFD (draw.io) per view is written to dfd/<view>.drawio next to the
project (calcview_to_dfd.py); pass --no-dfd to skip it.

Usage:
  python3 calcview_to_dbt_project.py <xml-or-dir> --out dbt_project \
      [--mapping mapping.csv] [--profile project_profile.yaml] [--no-dfd]
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from calcview_parser import parse, slugify, process as write_inventory  # noqa: E402
from calcview_to_sql import Generator, snake, qident  # noqa: E402
from calcview_to_dfd import generate as generate_dfd  # noqa: E402

DEFAULT_PROFILE = {
    "outputs": {"parser_out": "output", "sql_out": "output_sql",
                "dbt_out": "dbt_project", "inventory_out": "inventory"},
    "landing": {"database": "RAW", "raw_schema": "SAP", "table_naming": "same"},
    "view_references": {"connect_to": "models"},
    "dbt_layers": {
        "staging": {"dir": "staging", "prefix": "stg_"},
        "intermediate": {"dir": "intermediate", "prefix": "int_"},
        "marts": {"dir": "marts", "prefix": ""},
        "sources_yml": "models/_sources.yml",
    },
    "layer_split": {"int_when": ["node_count > 10",
                                 "shared_by_multiple_views"],
                    "mart_is": "final_node"},
    "conventions": {"client_filter": "", "currency_uom": ""},
}


# ------------------------------------------------------------ profile I/O
def _scalar(text: str):
    text = text.strip()
    if text.startswith("{"):
        text = text[:text.index("}") + 1]
    elif text.startswith(("\"", "'")):
        end = text.find(text[0], 1)
        if end > 0:
            text = text[:end + 1]
    elif " #" in text:
        text = text.split(" #", 1)[0].rstrip()
    if text.startswith("{") and text.endswith("}"):
        out = {}
        inner = text[1:-1].strip()
        if inner:
            for part in inner.split(","):
                k, _, v = part.partition(":")
                out[k.strip()] = _scalar(v)
        return out
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        return [_scalar(p) for p in inner.split(",")] if inner else []
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def load_profile(path: Path | None) -> dict:
    """Minimal reader for the documented profile shape (no PyYAML need)."""
    prof = json.loads(json.dumps(DEFAULT_PROFILE))
    if path is None:
        return prof
    stack: list[tuple[int, dict]] = [(-1, prof)]
    lines = path.read_text(encoding="utf-8").splitlines()
    i = 0
    while i < len(lines):
        raw = lines[i]
        i += 1
        if not raw.strip() or raw.strip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip())
        key, _, rest = raw.strip().partition(":")
        key = key.strip()
        while stack and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        rest = rest.strip()
        if rest.startswith("["):
            while not rest.endswith("]") and i < len(lines):
                rest += " " + lines[i].strip()
                i += 1
            parent[key] = _scalar(rest)
        elif rest:
            parent[key] = _scalar(rest)
        else:
            parent[key] = {}
            stack.append((indent, parent[key]))
    return prof


def int_threshold(profile: dict) -> int | None:
    for rule in profile.get("layer_split", {}).get("int_when", []):
        m = re.search(r"node_count\s*>\s*(\d+)", str(rule))
        if m:
            return int(m.group(1))
    return None


# ------------------------------------------------------------- dbt wiring
class DbtGenerator(Generator):
    """Generator whose FROM targets are dbt ref() calls.

    external: node ids rendered as separate intermediate models.
    wiring: datasource id -> ("stg", model_name) | ("model", model_name)
            | ("placeholder", qualified_name)
    """

    def __init__(self, ir, wiring, external, prefixes):
        super().__init__(ir, {})
        self.wiring = wiring
        self.external = external
        self.prefixes = prefixes
        self.imports: dict[str, str] = {}

    def _import(self, model_name: str) -> str:
        """Register an import CTE (dbt style guide: all ref() calls
        live in import CTEs at the top of the file) and return the
        CTE name to reference from node SQL."""
        self.imports.setdefault(
            model_name, "{{ ref('" + model_name + "') }}")
        return model_name

    def _import_ctes(self) -> list[str]:
        out = []
        for name, expr in self.imports.items():
            out.append(f"-- import: {name}\n{name} as (\n"
                       f"    select *\n    from {expr}\n)")
        return out

    def ref(self, input_id: str) -> str:
        if input_id in self.nodes:
            if input_id in self.external:
                name = (self.prefixes["int"]
                        + snake(self.ir["scenario"]["id"])
                        + "__" + snake(input_id))
                return self._import(name)
            return qident(snake(input_id))
        kind = self.wiring.get(input_id)
        if kind is None:
            self.todo(input_id, "data source not in mapping table; "
                                "placeholder table name used")
            ds = next((d for d in self.ir["dataSources"]
                       if d["id"] == input_id), None)
            return qident(snake((ds or {}).get("resourceUri") or input_id))
        sort, target = kind
        if sort in ("stg", "model"):
            return self._import(target)
        return target  # pre-quoted placeholder

    def header(self, model_name: str, extra: str = "") -> list[str]:
        sc = self.ir["scenario"]
        lines = [
            f"-- {model_name}.sql",
            f"-- generated by sap-calcview-to-dbt from {self.ir['sourceFile']}",
            f"-- view: {sc['id']} (scenario type: {sc['type']})",
            "-- do not edit by hand; fix the converter, the mapping "
            "table or the project profile instead",
        ]
        if extra:
            lines.append(extra)
        return lines

    def mart_sql(self, model_name: str) -> tuple[str, list[str]]:
        self.todos = []
        self.imports = {}
        final = self.final_select()
        if self.external or not self.nodes:
            head = self.header(model_name)
            if self.todos:
                head.append(f"-- TODO items: {len(self.todos)}")
                head += [f"-- TODO {t}" for t in self.todos]
            if self.imports:
                return ("\n".join(head) + "\n\nwith\n"
                        + ",\n\n".join(self._import_ctes())
                        + "\n\n" + final + "\n"), self.todos
            return "\n".join(head) + "\n\n" + final + "\n", self.todos
        ctes = []
        for node in self.topo_order():
            body = self.node_sql(node)
            indented = "\n".join("    " + line if line else line
                                 for line in body.splitlines())
            ctes.append(f"-- node: {node['id']} ({node['type']})\n"
                        f"{qident(snake(node['id']))} as (\n{indented}\n)")
        head = self.header(model_name)
        if self.todos:
            head.append(f"-- TODO items: {len(self.todos)}")
            head += [f"-- TODO {t}" for t in self.todos]
        all_ctes = self._import_ctes() + ctes
        return ("\n".join(head) + "\n\nwith\n" + ",\n\n".join(all_ctes)
                + "\n\n" + final + "\n"), self.todos

    def int_sql(self, node: dict, model_name: str) -> tuple[str, list[str]]:
        self.todos = []
        self.imports = {}
        body = self.node_sql(node)
        head = self.header(model_name,
                           f"-- intermediate model for node {node['id']} "
                           f"({node['type']})")
        if self.todos:
            head.append(f"-- TODO items: {len(self.todos)}")
            head += [f"-- TODO {t}" for t in self.todos]
        if self.imports:
            return ("\n".join(head) + "\n\nwith\n"
                    + ",\n\n".join(self._import_ctes())
                    + "\n\n" + body + "\n"), self.todos
        return "\n".join(head) + "\n\n" + body + "\n", self.todos


# ---------------------------------------------------------------- helpers
def load_mapping_rows(path: Path | None) -> dict[str, dict]:
    if path is None:
        return {}
    rows = {}
    with path.open(newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            if row.get("datasource_id"):
                rows[row["datasource_id"]] = row
    return rows


def unquote(name: str) -> str:
    name = (name or "").strip()
    if name.startswith('"') and name.endswith('"'):
        return name[1:-1].replace('""', '"')
    return name


def yaml_quote(text: str) -> str:
    return "'" + str(text).replace("'", "''") + "'"


# SAP standard field logical names (English). Most calculation-view
# columns are SAP standard fields, so their logical name is known
# without the XML saying so; used as the column description in the
# generated yml. Unknown fields stay blank — never guessed.
SAP_FIELD_NAMES = {
    # general / admin
    "MANDT": "Client", "SPRAS": "Language Key", "LANGU": "Language Key",
    "ERDAT": "Created On", "ERZET": "Creation Time",
    "ERNAM": "Created By", "AEDAT": "Changed On", "AENAM": "Changed By",
    "UNAME": "User Name", "SYDAT": "System Date", "WAERS": "Currency Key",
    "MEINS": "Base Unit of Measure", "NAME1": "Name 1",
    "LAND1": "Country Key", "BUKRS": "Company Code",
    "GJAHR": "Fiscal Year", "MONAT": "Fiscal Period",
    "PERIO": "Fiscal Period", "POPER": "Posting Period",
    "CALDAY": "Calendar Day", "CALMONTH": "Calendar Month",
    "CALYEAR": "Calendar Year", "CALWEEK": "Calendar Week",
    "CALQUART": "Calendar Quarter", "FISCPER": "Fiscal Period (BW)",
    "FISCYEAR": "Fiscal Year (BW)", "FISCVARNT": "Fiscal Year Variant",
    "KOKRS": "Controlling Area", "KOSTL": "Cost Center",
    "PRCTR": "Profit Center", "SEGMENT": "Segment",
    "GSBER": "Business Area", "WERKS": "Plant", "LGORT": "Storage Location",
    "MATNR": "Material Number", "MAKTX": "Material Description",
    "MATKL": "Material Group", "MTART": "Material Type",
    "CHARG": "Batch Number", "BWKEY": "Valuation Area",
    "BISMT": "Old Material Number", "NORMT": "Industry Standard Description",
    "EXTWG": "External Material Group", "BSTME": "Order Unit",
    "XCHPF": "Batch Management Requirement Indicator",
    "KTOPL": "Chart of Accounts", "RYEAR": "Fiscal Year",
    "RLDNR": "Ledger in General Ledger Accounting",
    "AWTYP": "Reference Procedure", "YEAR": "Calendar Year",
    "MONTH": "Calendar Month", "BRAND": "Brand",
    # SD
    "VBELN": "Sales Document Number", "POSNR": "Item Number",
    "VBELV": "Originating Document Number", "VBTYP": "SD Document Category",
    "AUART": "Sales Document Type", "VKORG": "Sales Organization",
    "VTWEG": "Distribution Channel", "SPART": "Division",
    "VKBUR": "Sales Office", "VKGRP": "Sales Group",
    "KUNNR": "Customer Number", "KUNAG": "Sold-To Party",
    "KUNWE": "Ship-To Party", "KUNRE": "Bill-To Party",
    "LIFNR": "Vendor Number", "PERNR": "Personnel Number",
    "BSTNK": "Customer Purchase Order Number",
    "AUDAT": "Document Date", "VDATU": "Requested Delivery Date",
    "LFDAT": "Delivery Date", "WADAT": "Goods Issue Date",
    "FKDAT": "Billing Date", "NETWR": "Net Value", "BRGEW": "Gross Weight",
    "NTGEW": "Net Weight", "GEWEI": "Weight Unit", "VOLUM": "Volume",
    "VOLEH": "Volume Unit", "MENGE": "Quantity", "LFIMG": "Delivery Quantity",
    "KWMENG": "Order Quantity", "VRKME": "Sales Unit",
    "FKIMG": "Billing Quantity", "FKMEN": "Billing Quantity",
    "MWSBP": "Tax Amount", "KZWI1": "Subtotal 1",
    "ABGRU": "Rejection Reason", "LIFSK": "Delivery Block",
    "FAKSK": "Billing Block", "GBSTK": "Overall Status",
    "LFSTK": "Delivery Status", "FKSTK": "Billing Status",
    "SPEDN": "Shipping Point", "VSTEL": "Shipping Point",
    "ROUTE": "Route", "INCO1": "Incoterms Part 1",
    "ZTERM": "Terms of Payment Key", "SALESORDERID": "Sales Order ID",
    # MM / purchasing
    "EBELN": "Purchase Order Number", "EBELP": "Purchase Order Item",
    "BSART": "Purchasing Document Type", "EKORG": "Purchasing Organization",
    "EKGRP": "Purchasing Group", "BEDAT": "Purchasing Document Date",
    "BANFN": "Purchase Requisition Number", "BNFPO": "Requisition Item",
    "EINDT": "Delivery Date (PO)", "NETPR": "Net Price",
    "PEINH": "Price Unit", "BPRME": "Order Price Unit",
    "ELIKZ": "Delivery Completed Indicator", "EREKZ": "Final Invoice Indicator",
    "BWART": "Movement Type", "MBLNR": "Material Document Number",
    "MJAHR": "Material Document Year", "ZEILE": "Material Document Item",
    "SHKZG": "Debit/Credit Indicator", "DMBTR": "Amount in Local Currency",
    "WRBTR": "Amount in Document Currency",
    # FI
    "BELNR": "Accounting Document Number", "BLART": "Document Type",
    "BLDAT": "Document Date", "BUDAT": "Posting Date",
    "CPUDT": "Entry Date", "CPUTM": "Entry Time",
    "USNAM": "Entered By", "TCODE": "Transaction Code",
    "XBLNR": "Reference Document Number", "BKTXT": "Document Header Text",
    "SGTXT": "Item Text", "HKONT": "General Ledger Account",
    "SAKNR": "G/L Account Number", "KTOKK": "Vendor Account Group",
    "KTOKD": "Customer Account Group", "BSCHL": "Posting Key",
    "BUZEI": "Line Item Number", "ZUONR": "Assignment Number",
    "HWBAS": "Local Currency Amount", "SKFBT": "Cash Discount Base",
    "WSKTO": "Cash Discount Amount", "ZFBDT": "Baseline Date",
    "ZBD1T": "Cash Discount Days 1", "AUGBL": "Clearing Document",
    "AUGDT": "Clearing Date", "AUFNR": "Order Number",
    "PSPID": "Project Definition", "POSID": "WBS Element",
    "ANLN1": "Asset Number", "ANLN2": "Asset Subnumber",
    "KSTAR": "Cost Element", "LTEXT": "Long Text",
    "KTEXT": "Description", "STEXT": "Object Name",
}


def logical_name(column: str) -> str | None:
    """English logical name for a SAP standard field, else None.

    Calculation views often prefix columns with the source table
    (MARA_MATNR, T001_WAERS, M_TIME_DIMENSION_CALMONTH), so leading
    segments are stripped progressively until a known field matches.
    """
    name = (column or "").upper()
    if name in SAP_FIELD_NAMES:
        return SAP_FIELD_NAMES[name]
    parts = name.split("_")
    for i in range(1, len(parts)):
        cand = "_".join(parts[i:])
        if cand in SAP_FIELD_NAMES:
            return SAP_FIELD_NAMES[cand]
    return None


# HANA -> Snowflake data types for yml data_type (spec 11.3). The
# landing side stays authoritative (spec 4); this only documents the
# type the XML declares, mapped to the closest Snowflake type.
HANA_TO_SF_TYPE = {
    "TINYINT": "smallint", "SMALLINT": "smallint", "INTEGER": "integer",
    "INT": "integer", "BIGINT": "bigint", "DECIMAL": "number",
    "NUMERIC": "number", "SMALLDECIMAL": "number", "REAL": "float",
    "FLOAT": "double", "DOUBLE": "double", "DATE": "date",
    "TIME": "time", "TIMESTAMP": "timestamp_ntz",
    "SECONDDATE": "timestamp_ntz", "BOOLEAN": "boolean",
    "NVARCHAR": "varchar", "VARCHAR": "varchar", "ALPHANUM": "varchar",
    "CHAR": "varchar", "NCHAR": "varchar", "SHORTTEXT": "varchar",
    "TEXT": "varchar", "CLOB": "varchar", "NCLOB": "varchar",
    "BLOB": "binary", "VARBINARY": "binary",
}


def sf_type(hana_type: str | None) -> str | None:
    if not hana_type:
        return None
    base = re.split(r"[(\s]", str(hana_type).strip().upper())[0]
    return HANA_TO_SF_TYPE.get(base)


def build_project(files: list[Path], out: Path, mapping_rows: dict,
                  profile: dict, profile_given: bool) -> dict:
    layers = profile["dbt_layers"]
    prefixes = {"stg": layers["staging"]["prefix"],
                "int": layers["intermediate"]["prefix"],
                "mart": layers["marts"]["prefix"]}
    landing = profile["landing"]
    threshold = int_threshold(profile)
    connect_models = (profile.get("view_references", {})
                      .get("connect_to", "models") == "models")

    irs = [parse(f) for f in files]
    view_ids = {ir["scenario"]["id"] for ir in irs}
    mart_name = {vid: prefixes["mart"] + snake(vid) for vid in view_ids}

    # staging models: one per distinct landed table, named
    # stg_<source>__<table> (dbt style guide, spec 11.3)
    source_name = str(landing.get("source_name") or "sap_raw")
    stg_prefix = prefixes["stg"] + snake(source_name) + "__"

    def stg_name(table: str) -> str:
        return stg_prefix + snake(table)

    stg_for_table: dict[str, str] = {}
    for row in mapping_rows.values():
        table = unquote(row.get("sf_table", ""))
        if not table or row.get("kind") == "view_in_corpus":
            continue
        name = stg_name(table)
        if name in stg_for_table and stg_for_table[name] != table:
            name = name + "_2"
        stg_for_table[name] = table

    # per-datasource wiring
    def wiring_for(ir) -> dict[str, tuple[str, str]]:
        wiring = {}
        for d in ir["dataSources"]:
            row = mapping_rows.get(d["id"])
            base = d["id"].split("$$$$", 1)[1].rstrip("$") \
                if "$$$$" in d["id"] else None
            if base and base not in mapping_rows and row is None:
                row = mapping_rows.get(base)
            if row is None:
                continue
            kind = row.get("kind", "")
            table = unquote(row.get("sf_table", ""))
            if kind == "view_in_corpus" and connect_models \
                    and d["id"] in mart_name:
                wiring[d["id"]] = ("model", mart_name[d["id"]])
            elif kind == "generated_from_base" and table:
                if table in view_ids and connect_models:
                    wiring[d["id"]] = ("model", mart_name[table])
                else:
                    wiring[d["id"]] = ("stg", stg_name(table))
            elif table:
                wiring[d["id"]] = ("stg", stg_name(table))
        return wiring

    models_dir = out / "models"
    stg_dir = models_dir / layers["staging"]["dir"]
    int_dir = models_dir / layers["intermediate"]["dir"]
    mart_dir = models_dir / layers["marts"]["dir"]
    for d in (stg_dir, int_dir, mart_dir):
        d.mkdir(parents=True, exist_ok=True)

    report = {"views": [], "stagingModels": len(stg_for_table),
              "profileUsed": profile_given}

    # sources.yml
    src_rel = Path(layers["sources_yml"])
    src_path = out / src_rel
    src_path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["version: 2", "", "sources:",
             f"  - name: {source_name}",
             "    description: 'Landed SAP tables (generated by "
             "sap-calcview-to-dbt)'",
             f"    database: {landing.get('database', '')}",
             f"    schema: {landing.get('raw_schema', '')}"]
    loaded_at = landing.get("loaded_at_field")
    if loaded_at:
        warn_h = landing.get("freshness_warn_hours", 24)
        err_h = landing.get("freshness_error_hours", 48)
        lines += [f"    loaded_at_field: {loaded_at}",
                  "    freshness:",
                  f"      warn_after: {{count: {warn_h}, period: hour}}",
                  f"      error_after: {{count: {err_h}, period: hour}}"]
    lines.append("    tables:")
    for name in sorted(stg_for_table):
        table = stg_for_table[name]
        lines.append(f"      - name: {yaml_quote(table)}")
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
            quoted = '"' + table.replace('"', '""') + '"'
            lines.append(f"        identifier: {yaml_quote(quoted)}")
    src_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # staging models: dbt style-guide shape — source CTE, then a
    # renamed CTE (the one place renames / casts / client filter go)
    for name, table in sorted(stg_for_table.items()):
        body = (f"-- {name}.sql\n"
                "-- generated by sap-calcview-to-dbt (staging: "
                "passthrough;\n-- renames / type fixes / client filter "
                "belong in the renamed CTE, spec 10.1)\n\n"
                "with\n"
                "source as (\n"
                "    select *\n"
                "    from {{ source('" + source_name + "', "
                + yaml_quote(table) + ") }}\n"
                "),\n\n"
                "renamed as (\n"
                "    select *\n"
                "    from source\n"
                ")\n\n"
                "select *\nfrom renamed\n")
        (stg_dir / f"{name}.sql").write_text(body, encoding="utf-8")

    # Per-model schema yml registry (v0.9.0): every generated model
    # (staging / intermediate / mart) gets its own <model>.yml next to
    # its .sql, holding its columns and tests. Sources stay in
    # _sources.yml only (no per-source yml).
    # model -> {"dir", "description", "columns": {col: {"tests", "notes"}},
    #           "column_order": [...], "comments": [...]}
    model_yml: dict[str, dict] = {}
    join_tests_unresolved = 0
    join_tests_placed = 0

    def _dir_for_model(name_):
        if name_ in stg_for_table:
            return stg_dir
        if name_ in mart_name.values():
            return mart_dir
        return int_dir

    group_name = str(profile.get("dbt_layers", {}).get(
        "group", "calcview_generated"))

    def _access_for(name_):
        return "public" if name_ in mart_name.values() else "private"

    def _yml_entry(name_, dir_=None, description=""):
        e = model_yml.setdefault(name_, {
            "dir": dir_ or _dir_for_model(name_),
            "description": "", "columns": {}, "column_order": [],
            "comments": [], "access": _access_for(name_),
            "group": group_name})
        if description and not e["description"]:
            e["description"] = description
        return e

    def _yml_column(entry, col, data_type=None, description=None):
        if col not in entry["columns"]:
            entry["columns"][col] = {"tests": [], "notes": [],
                                     "data_type": None,
                                     "description": ""}
            entry["column_order"].append(col)
        c = entry["columns"][col]
        if data_type and not c["data_type"]:
            c["data_type"] = data_type
        desc = description or logical_name(col)
        if desc and not c["description"]:
            c["description"] = desc
        return c

    def _add_join_test(model, column, test, note):
        nonlocal join_tests_placed
        col = _yml_column(_yml_entry(model), column)
        if test not in col["tests"]:
            col["tests"].append(test)
            join_tests_placed += 1
        if note and note not in col["notes"]:
            col["notes"].append(note)

    # staging entries (columns unknown — passthrough; only columns
    # that carry a join test are listed, which dbt allows)
    for sname, stable in sorted(stg_for_table.items()):
        _yml_entry(sname, stg_dir,
                   f"Staging passthrough for {stable} "
                   f"(source {source_name}.{stable})")

    def _join_col(node, input_id, ja):
        for inp in node["inputs"]:
            if inp["node"] == input_id:
                for m in inp["mappings"]:
                    if m["target"] == ja:
                        return (m["source"] or ja).rsplit(".", 1)[-1]
        return ja

    def _model_for(ir_, input_id, external_, wiring_):
        if input_id in {n["id"] for n in ir_["nodes"]}:
            if input_id in external_:
                return (prefixes["int"] + snake(ir_["scenario"]["id"])
                        + "__" + snake(input_id))
            return None  # CTE inside the mart model; not testable directly
        kind = wiring_.get(input_id)
        if kind and kind[0] in ("stg", "model"):
            return kind[1]
        return None

    # marts + intermediates
    total_int = 0
    issues_by_view: dict[str, list[tuple[str, str]]] = {}
    for ir in irs:
        sc = ir["scenario"]
        vid = sc["id"]
        name = mart_name[vid]
        split = threshold is not None and len(ir["nodes"]) > threshold \
            and sc["type"] != "SCRIPT_BASED"
        external = {n["id"] for n in ir["nodes"]} if split else set()
        wiring = wiring_for(ir)
        gen = DbtGenerator(ir, wiring, external, prefixes)
        # collect join tests for this view; tests that cannot be
        # placed on a model become TODOs (ISSUES.md), never a file
        pending_todos: list[str] = []
        for node in ir["nodes"]:
            join = node.get("join") or {}
            jas = join.get("joinAttributes") or []
            if not jas or len(node["inputs"]) != 2:
                continue
            if len(jas) != 1:
                join_tests_unresolved += 1
                pending_todos.append(
                    f"{node['id']}: composite join key {jas}; join test "
                    "not generated — use a unique_combination_of_columns "
                    "test manually (spec 11.2)")
                continue
            ja = jas[0]
            left_in, right_in = node["inputs"][0], node["inputs"][1]
            lmodel = _model_for(ir, left_in["node"], external, wiring)
            rmodel = _model_for(ir, right_in["node"], external, wiring)
            lcol = _join_col(node, left_in["node"], ja)
            rcol = _join_col(node, right_in["node"], ja)
            src = f"{vid}.{node['id']} (cardinality {join.get('cardinality') or 'n/a'})"
            if join.get("cardinalityRight") == "1" and rmodel:
                _add_join_test(rmodel, rcol,
                               {"type": "unique", "severity": "warn"},
                               f"right side is 1 in {src}: join key must "
                               "be unique (severity warn: cardinality is a "
                               "modelling assertion, spec 11.2)")
            if join.get("cardinalityLeft") == "1" and lmodel:
                _add_join_test(lmodel, lcol,
                               {"type": "unique", "severity": "warn"},
                               f"left side is 1 in {src}: join key must "
                               "be unique (severity warn: cardinality is a "
                               "modelling assertion, spec 11.2)")
            if (join.get("joinType") or "").lower() == "referential" \
                    and lmodel and rmodel:
                _add_join_test(lmodel, lcol,
                               {"type": "relationships", "to": rmodel,
                                "field": rcol, "severity": "warn"},
                               f"referential join in {src} assumes every "
                               "left key exists on the right (severity "
                               "warn, spec 11.2)")
            if (join.get("cardinality") or
                    (join.get("joinType") or "").lower() == "referential") \
                    and not (lmodel and rmodel):
                join_tests_unresolved += 1
                pending_todos.append(
                    f"{node['id']}: join test could not be placed on a "
                    "model (a join input is a CTE or unmapped); split "
                    "the view to intermediate models or add the test "
                    "manually (spec 11.2)")
        sql, todos = gen.mart_sql(name)
        todos = todos + pending_todos
        (mart_dir / f"{name}.sql").write_text(sql, encoding="utf-8")
        int_models = []
        if split:
            for node in ir["nodes"]:
                iname = (prefixes["int"] + snake(vid) + "__"
                         + snake(node["id"]))
                isql, itodos = gen.int_sql(node, iname)
                (int_dir / f"{iname}.sql").write_text(isql, encoding="utf-8")
                int_models.append(iname)
                todos = todos + [f"{iname}: {t}" for t in itodos]
                ientry = _yml_entry(
                    iname, int_dir,
                    f"Intermediate model for node {node['id']} "
                    f"({node['type']}) of {vid}")
                for va in node["viewAttributes"]:
                    _yml_column(ientry, va["id"],
                                data_type=sf_type(va.get("dataType")))
                for ca in node["calculatedAttributes"]:
                    _yml_column(ientry, ca["id"],
                                data_type=sf_type(ca.get("dataType")))
            total_int += len(int_models)
        report["views"].append({"view": vid, "model": name,
                                "nodes": len(ir["nodes"]),
                                "splitToInt": len(int_models),
                                "todoItems": len(todos)})
        issues_by_view[vid] = [(categorize(t), t, None) for t in todos
                               if categorize(t) != "未知の関数"]
        # mart's own per-model yml: logicalModel columns + key tests
        lm = ir["logicalModel"] or {}
        keys = [a["id"] for a in lm.get("attributes", []) if a.get("key")]
        desc = (sc.get("description") or vid).replace("\n", " ")
        mentry = _yml_entry(name, mart_dir, desc)
        for group in ("attributes", "calculatedAttributes",
                      "baseMeasures", "calculatedMeasures"):
            for item in lm.get(group, []):
                _yml_column(mentry, item["id"],
                            data_type=sf_type(item.get("dataType")))
        if len(keys) == 1:
            kcol = _yml_column(mentry, keys[0])
            # key tests (error severity) come first and supersede a
            # cardinality-derived unique at warn severity
            rest = [t for t in kcol["tests"]
                    if t.get("type") not in ("unique", "not_null")]
            kcol["tests"] = [{"type": "unique"}, {"type": "not_null"}] + rest
        elif len(keys) > 1:
            # composite key: dbt_utils test (packages.yml ships it)
            first = _yml_column(mentry, keys[0])
            combo = {"type": "dbt_utils.unique_combination_of_columns",
                     "combination": keys}
            if combo not in first["tests"]:
                first["tests"].append(combo)
            note = (f"composite key {keys}: uniqueness is tested by "
                    "dbt_utils.unique_combination_of_columns on "
                    f"{keys[0]} (spec 11.3)")
            if note not in mentry["comments"]:
                mentry["comments"].append(note)
        # model contract: only when the profile asks for it AND every
        # column's type is known (enforced contracts need data_type)
        contracts_on = str(profile.get("dbt_layers", {}).get(
            "contracts", "")).lower() in ("true", "yes", "enforced")
        if contracts_on and mentry["column_order"] and all(
                mentry["columns"][c]["data_type"]
                for c in mentry["column_order"]):
            mentry["contract"] = True

    # Write one schema yml per model (v0.9.0), next to its .sql.
    def _render_test(t):
        """One dbt test as a list of yml lines (without the '- ' of
        the first line; the caller adds list markers/indentation)."""
        if t["type"] == "relationships":
            lines = ["relationships:",
                     f"    to: ref('{t['to']}')",
                     f"    field: {yaml_quote(t['field'])}"]
        elif t["type"] == "dbt_utils.unique_combination_of_columns":
            lines = ["dbt_utils.unique_combination_of_columns:",
                     "    combination_of_columns:"]
            lines += [f"      - {c}" for c in t["combination"]]
        else:
            lines = [t["type"] + (":" if t.get("severity") else "")]
        if t.get("severity"):
            lines += ["    config:", f"      severity: {t['severity']}"]
        return lines

    for mname, entry in sorted(model_yml.items()):
        lines = ["version: 2", "", "models:", f"  - name: {mname}"]
        if entry["description"]:
            lines.append(f"    description: "
                         f"{yaml_quote(entry['description'])}")
        lines.append(f"    access: {entry['access']}")
        lines.append(f"    group: {entry['group']}")
        if entry.get("contract"):
            lines += ["    config:", "      contract:",
                      "        enforced: true"]
        for comment in entry["comments"]:
            lines.append(f"    # {comment}")
        if entry["column_order"]:
            lines.append("    columns:")
            for col_name in entry["column_order"]:
                col = entry["columns"][col_name]
                for note in col["notes"]:
                    lines.append(f"      # {note}")
                lines.append(f"      - name: {yaml_quote(col_name)}")
                if col.get("data_type"):
                    lines.append(f"        data_type: {col['data_type']}")
                if col.get("description"):
                    lines.append(
                        f"        description: "
                        f"{yaml_quote(col['description'])}")
                if col["tests"]:
                    lines.append("        tests:")
                    for t in col["tests"]:
                        block = _render_test(t)
                        lines.append(f"          - {block[0]}")
                        for cont in block[1:]:
                            lines.append(f"          {cont}")
        (entry["dir"] / f"{mname}.yml").write_text(
            "\n".join(lines) + "\n", encoding="utf-8")

    # _groups.yml: the group every generated model belongs to
    owner = str(profile.get("dbt_layers", {}).get(
        "group_owner", "data-engineering"))
    (models_dir / "_groups.yml").write_text(
        "version: 2\n\ngroups:\n"
        f"  - name: {group_name}\n"
        f"    owner: {{name: {yaml_quote(owner)}}}\n",
        encoding="utf-8")
    report["modelYmlFiles"] = len(model_yml)
    report["joinTestsPlaced"] = join_tests_placed
    report["joinTestsUnresolved"] = join_tests_unresolved

    # dbt_project.yml: folder-level config only (style guide);
    # +schema keeps each layer in its own warehouse schema (spec 11.3)
    def _layer_schema(key, default_mat):
        lay = layers[key]
        return lay.get("schema") or lay["dir"], \
            lay.get("materialized") or default_mat

    stg_schema, stg_mat = _layer_schema("staging", "view")
    int_schema, int_mat = _layer_schema("intermediate", "view")
    mart_schema, mart_mat = _layer_schema("marts", "table")
    proj = ["name: 'sap_calcview_repro'", "version: '1.0.0'",
            "config-version: 2", "",
            "profile: 'sap_calcview_repro'", "",
            "model-paths: ['models']", "",
            "models:",
            "  sap_calcview_repro:",
            f"    {layers['staging']['dir']}:",
            f"      +materialized: {stg_mat}",
            f"      +schema: {stg_schema}",
            f"    {layers['intermediate']['dir']}:",
            f"      +materialized: {int_mat}",
            f"      +schema: {int_schema}",
            f"    {layers['marts']['dir']}:",
            f"      +materialized: {mart_mat}",
            f"      +schema: {mart_schema}", ""]
    (out / "dbt_project.yml").write_text("\n".join(proj), encoding="utf-8")

    # packages.yml: dbt_utils backs the composite-key test (spec 11.3)
    (out / "packages.yml").write_text(
        "packages:\n  - package: dbt-labs/dbt_utils\n"
        "    version: [\">=1.0.0\", \"<2.0.0\"]\n", encoding="utf-8")

    # .sqlfluff matching the generator's own style (spec 11.3)
    (out / ".sqlfluff").write_text(
        "[sqlfluff]\n"
        "dialect = snowflake\n"
        "templater = jinja\n"
        "max_line_length = 80\n\n"
        "[sqlfluff:indentation]\n"
        "indent_unit = space\n"
        "tab_space_size = 4\n\n"
        "[sqlfluff:rules:capitalisation.keywords]\n"
        "capitalisation_policy = lower\n\n"
        "[sqlfluff:rules:capitalisation.functions]\n"
        "capitalisation_policy = lower\n\n"
        "[sqlfluff:rules:capitalisation.literals]\n"
        "capitalisation_policy = lower\n", encoding="utf-8")
    report["projectFiles"] = ["dbt_project.yml", "packages.yml",
                              ".sqlfluff", "models/_groups.yml"]
    report["intermediateModels"] = total_int
    report["totalTodos"] = sum(v["todoItems"] for v in report["views"])

    # The inventory is a shared team artifact: embed it in the project
    # so conversion decisions (and their corrections) are visible to
    # everyone working on the project, not just whoever ran the parser.
    inv_rel = profile.get("outputs", {}).get("inventory_out", "inventory")
    for f in files:
        write_inventory(f, out / inv_rel)
    report["inventoryDir"] = inv_rel
    report["inventoryViews"] = len(files)

    # ISSUES.md: one readable, checkbox-style backlog for the team.
    # Derived from the inventory itself wherever the CSVs cover the
    # item (unknown functions come from expressions.csv, so counts
    # always match the CSV), plus generator TODOs and unsupported.md
    # items for the rest. Every entry references its inventory file.
    ref_for = {"マッピング未対応": "datasources.csv",
               "未知の関数": "expressions.csv",
               "要検証の変換": "expressions.csv",
               "結合セマンティクス": "nodes.csv",
               "制限メジャー": "unsupported.md"}
    for ir in irs:
        vid = ir["scenario"]["id"]
        slug = slugify(vid)
        base = out / inv_rel / slug / "inventory"
        existing = issues_by_view.setdefault(vid, [])
        # attach inventory references to generator-derived entries
        issues_by_view[vid] = existing = [
            (c, t, f"{inv_rel}/{slug}/inventory/{ref_for[c]}"
             if c in ref_for else f"{inv_rel}/{slug}/summary.md")
            for c, t, _ in existing]
        # unknown functions: from expressions.csv (the inventory is
        # the source of truth; generator TODOs count translation
        # events and would double-count split views)
        epath = base / "expressions.csv"
        if epath.exists():
            with epath.open(newline="", encoding="utf-8") as fh:
                for row in csv.DictReader(fh):
                    for fn in (row.get("unknown_functions") or "").split("|"):
                        if fn:
                            existing.append((
                                "未知の関数",
                                f"{row['location']}.{row['id']}: "
                                f"unknown function {fn}() — "
                                f"{(row.get('formula') or '')[:80]}"
                                f"{'…' if len(row.get('formula') or '') > 80 else ''}",
                                f"{inv_rel}/{slug}/inventory/expressions.csv"))
        upath = base / "unsupported.md"
        if not upath.exists():
            continue
        labels = []
        for line in upath.read_text(encoding="utf-8").splitlines():
            m = re.match(r"- \*\*(.+?)\*\*", line)
            if not m:
                continue
            label = m.group(1)
            low = label.lower()
            if low.startswith("unknown function"):
                continue  # covered by expressions.csv above
            if ("script_based" in low or "sqlscriptview" in low) and \
                    any(c == "SCRIPT_BASED" for c, _, _ in existing):
                continue
            labels.append(label)
            existing.append((label, line[2:].strip(),
                             f"{inv_rel}/{slug}/inventory/unsupported.md"))
        if any("Restricted measure" in lb for lb in labels):
            # the same item also appears as a generator TODO; keep the
            # unsupported.md version (it carries the fuller description)
            issues_by_view[vid] = [
                (c, t, r) for c, t, r in issues_by_view[vid]
                if not (c == "制限メジャー"
                        and "restricted measure" in t.lower())]
    total_issues = sum(len(v) for v in issues_by_view.values())
    (out / "ISSUES.md").write_text(
        render_issues(issues_by_view, len(irs)), encoding="utf-8")
    report["issuesFile"] = "ISSUES.md"
    report["issuesTotal"] = total_issues
    return report


def categorize(todo: str) -> str:
    t = todo.lower()
    if "not in mapping table" in t:
        return "マッピング未対応"
    if "unconverted function" in t:
        return "未知の関数"
    if "sqlscriptview" in t or "script_based" in t:
        return "SCRIPT_BASED"
    if "restricted measure" in t:
        return "制限メジャー"
    if "approximated as left join" in t or "referential join converted" in t \
            or "fan out" in t or "join test" in t:
        return "結合セマンティクス"
    if "verify" in t or "needs confirmation" in t or "ilike" in t:
        return "要検証の変換"
    if "not supported" in t:
        return "未対応の要素"
    return "その他"


def render_issues(issues_by_view: dict, total_views: int) -> str:
    from collections import Counter
    counts = Counter(c for items in issues_by_view.values()
                     for c, _, _ in items)
    total = sum(counts.values())
    with_issues = sum(1 for v in issues_by_view.values() if v)
    lines = [
        "# 課題管理",
        "",
        "生成器が自動生成した課題一覧。手で編集せず、原因側"
        "（mapping.csv / プロファイル / 変換辞書 / 変換器）を直して",
        "再生成すること。対応が終わった課題は再生成で消える。",
        "",
        "## サマリー",
        "",
        f"- 対象ビュー: {total_views}",
        f"- 課題のあるビュー: {with_issues}",
        f"- 課題総数: {total}",
        "",
        "| 区分 | 件数 |",
        "|---|---|",
    ]
    for cat, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        lines.append(f"| {cat} | {n} |")
    lines += ["", "## ビュー別", ""]
    for vid in sorted(issues_by_view):
        items = issues_by_view[vid]
        if not items:
            continue
        lines.append(f"### {vid}")
        lines.append("")
        for cat, text, ref in items:
            suffix = f" （参照: {ref}）" if ref else ""
            lines.append(f"- [ ] [{cat}] {text}{suffix}")
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.ArgumentDefaultsHelpFormatter)
    ap.add_argument("input", help="calculation view XML file, or a directory "
                                  "of them (searched recursively)")
    ap.add_argument("--out", default=None,
                    help="output project directory; when omitted, the "
                         "profile's outputs.dbt_out is used")
    ap.add_argument("--mapping",
                    help="mapping CSV with columns datasource_id and "
                         "sf_database, sf_schema, sf_table (optional kind "
                         "column: sap_table / view_in_corpus / ...)")
    ap.add_argument("--profile",
                    help="project_profile.yaml (outputs, landing, dbt "
                         "layers, layer split, lint, conventions); when "
                         "omitted, generic dummy defaults apply")
    ap.add_argument("--no-dfd", action="store_true",
                    help="skip the DFD (<out>/dfd/<view>.drawio) that is "
                         "generated alongside the project")
    args = ap.parse_args()
    src = Path(args.input)
    files: list[Path] = []
    if src.is_dir():
        for pat in ("*.hdbcalculationview", "*.calculationview", "*.xml"):
            files.extend(sorted(src.rglob(pat)))
    else:
        files = [src]
    if not files:
        print("no input files found", file=sys.stderr)
        return 1
    profile = load_profile(Path(args.profile) if args.profile else None)
    out_dir = (Path(args.out) if args.out else Path(
        profile.get("outputs", {}).get("dbt_out", "dbt_project")))
    report = build_project(files, out_dir,
                           load_mapping_rows(Path(args.mapping)
                                             if args.mapping else None),
                           profile, bool(args.profile))
    if not args.no_dfd:
        dfd = generate_dfd(files, out_dir / "dfd")
        report["dfdDir"] = "dfd"
        report["dfdFiles"] = [r["file"] for r in dfd]
        report["dfdMissingViews"] = sorted({m for r in dfd
                                            for m in r["missing"]})
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
