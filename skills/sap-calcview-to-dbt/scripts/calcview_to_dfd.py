#!/usr/bin/env python3
"""SAP CalcView XML -> DFD (.drawio), traced recursively from the root view down to the source tables.
Python standard library only. Diagram labels are in English.

SCRIPT_BASED joins are drawn as a chain: base -> JOIN 1 <- target 1 -> JOIN 2 <- target 2 ... -> view
(SQL joins stack up in the order written).
View-to-view references are resolved among the files given as input; a view that is not there is
drawn as "XML not found" and the trace stops.

usage: calcview_to_dfd.py <XML file or folder> [--view VIEW_ID] [--out dfd]
  A folder yields one DFD per view; --view narrows it to one. calcview_to_dbt_project.py writes
  the same files to <out>/dfd/ alongside the dbt project.
"""
import argparse, html, math, re, sys
import xml.etree.ElementTree as ET
from pathlib import Path
from xml.sax.saxutils import quoteattr

PATTERNS = ("*.hdbcalculationview", "*.calculationview", "*.xml")
# SCHEMA.OBJECT right after FROM/JOIN (quotes optional)
REF = re.compile(r'\b(?:FROM|JOIN)\s+(?:"?(\w+)"?\s*\.\s*)"?([^"\s,()]+)"?', re.I)
# LEFT/RIGHT count as keywords only when [OUTER] JOIN follows (RIGHT(x,9) is a function)
KW = re.compile(r"\b(FROM|JOIN|WHERE|GROUP|ORDER|UNION|HAVING|LIMIT|(?:LEFT|RIGHT|INNER|FULL)(?=\s+(?:OUTER\s+)?JOIN\b))", re.I)
RESERVED = {"ON", "LEFT", "RIGHT", "INNER", "FULL", "JOIN", "WHERE", "GROUP", "ORDER", "UNION", "HAVING", "LIMIT", "CROSS", "FROM"}
EQ = re.compile(r'(\w+\.\w+)\s*=\s*(\w+\.\w+)')
JT = {"inner": "INNER", "leftOuter": "LEFT", "rightOuter": "RIGHT", "referential": "REF", "textTable": "TEXT"}


def local(t): return t.rsplit("}", 1)[-1]


def short(x):
    """'pkg::NAME' / '/pkg/calculationviews/NAME' -> 'NAME'"""
    name = x.rsplit("/", 1)[-1].rsplit("::", 1)[-1]
    # the name becomes a file name: keep word chars, '.' and '-' only, and no leading dots ('..')
    return re.sub(r"[^\w.-]+", "_", name).lstrip(".") or "view"


def collect(src: Path):
    if not src.is_dir():
        return [src]
    return sorted({f for pat in PATTERNS for f in src.rglob(pat)})


def index_views(files) -> dict:
    """view name (scenario id after '::') -> path. XML that is not a CalcView is skipped."""
    out = {}
    for f in files:
        try:
            root = ET.parse(f).getroot()
        except ET.ParseError:
            continue
        if local(root.tag) == "scenario":
            out.setdefault(short(root.attrib.get("id") or f.stem), f)
    return out


def strip_sql_comments(s):
    return re.sub(r"--[^\n]*|/\*.*?\*/", "", s, flags=re.S)


def dep_of(sch, obj):
    obj = obj.strip('"')
    return obj.rsplit("/", 1)[-1] if sch.upper() == "_SYS_BIC" else f"{sch}.{obj}"


def key_text(pairs):
    return ", ".join(dict.fromkeys(a if a == b else f"{a}={b}" for a, b in pairs))


# ------------------------------------------------------------ SCRIPT_BASED ---

def depth_map(sql):
    d, out = 0, []
    for ch in sql:
        d -= ch == ")"
        out.append(d)
        d += ch == "("
    return out


def match_paren(sql, i):
    d = 0
    for j in range(i, len(sql)):
        d += (sql[j] == "(") - (sql[j] == ")")
        if d == 0:
            return j
    return len(sql) - 1


def operand(sql, i):
    """read the operand right after FROM/JOIN -> (deps, display name, alias, next position)"""
    while i < len(sql) and sql[i].isspace(): i += 1
    if i < len(sql) and sql[i] == "(":
        j = match_paren(sql, i)
        deps, desc, i = [dep_of(a, b) for a, b in REF.findall(sql[i + 1:j])], "(subquery)", j + 1
    else:
        m = REF.match("FROM " + sql[i:])
        if not m:
            return [], None, None, i
        deps, i = [dep_of(m.group(1), m.group(2))], i + m.end() - 5
        desc = deps[0]
    a = re.match(r'\s*(?:AS\s+)?"?(\w+)"?', sql[i:], re.I)
    alias = a.group(1) if a and a.group(1).upper() not in RESERVED else None
    if alias: i += a.end()
    return list(dict.fromkeys(deps)), desc, alias, i


def script_plan(sql):
    """scan depth-0 FROM/JOIN in order -> chains[{base:(deps,desc), steps:[{jt,deps,desc,on}]}]"""
    dm, chains, cur = depth_map(sql), [], None
    for m in KW.finditer(sql):
        if dm[m.start()] != 0:
            continue
        w = m.group(1).upper()
        if w == "FROM":
            deps, desc, alias, _ = operand(sql, m.end())
            cur = {"base": (deps, desc, alias), "steps": []}; chains.append(cur)
        elif w == "JOIN" and cur is not None:
            jt = re.search(r"(LEFT|RIGHT|INNER|FULL)(?:\s+OUTER)?\s*$", sql[:m.start()], re.I)
            deps, desc, alias, i = operand(sql, m.end())
            on = re.compile(r"\bON\b", re.I).match(sql, re.match(r"\s*", sql[i:]).end() + i)
            cond = ""
            if on:
                k, d0 = on.end(), 0
                while k < len(sql):
                    if sql[k] == "(": d0 += 1
                    elif sql[k] == ")":
                        d0 -= 1
                        if d0 < 0: break
                    elif d0 == 0 and KW.match(sql, k) and not sql[k - 1].isalnum() and KW.match(sql, k).group(1).upper() != "FROM": break
                    k += 1
                raw = " ".join(sql[on.end():k].split())
                cond = " AND ".join(f"{a} = {b}" for a, b in EQ.findall(raw)) or raw[:120]  # no equality: keep the raw text
            cur["steps"].append({"jt": (jt.group(1) if jt else "INNER").upper(), "deps": deps, "desc": desc, "alias": alias, "on": cond})
    return chains


# --------------------------------------------------------------------- reading ---
# Each view is split into a list of "objects": obj = {shape: join|step|union|agg|pass, lines:[str], feeds:[('dep',name)|('obj',idx)]}
# shape: join/union = rhombus, step (filter) / agg / pass = rounded box. top = feeds flowing into the view box itself

JTXT = {"inner": "inner join", "leftOuter": "left outer join", "rightOuter": "right outer join", "referential": "referential join", "textTable": "text join"}
q = lambda names, n=3: ", ".join(names[:n]) + (", ..." if len(names) > n else "")


def filter_text(va_id, f, lname):
    c = lambda v: v if v.startswith("$$") else f"'{v}'"
    if local(f.tag) != "filter": return None
    if "ListValueFilter" in (f.attrib.get("{http://www.w3.org/2001/XMLSchema-instance}type") or ""):
        vals = ",".join(c(o.attrib.get("value", "")) for o in f if local(o.tag) == "operands")
        return f"{lname(va_id)} IN ({vals})" if f.attrib.get("including") != "false" else f"{lname(va_id)} NOT IN ({vals})"
    v = f.attrib.get("value")
    if v is None: return None
    return f"{lname(va_id)} {'=' if f.attrib.get('including') != 'false' else '<>'} {c(v)}"


def read_plan(path: Path, known=()):
    """-> (kind, deps, objs, top, desc, tables). deps = every source referenced in the XML, desc = the view's
    description (may be empty), tables = the deps known to be tables. known = view names present in the input
    (to classify DataSources that only have a uri)."""
    root = ET.parse(path).getroot()
    deps, ds_dep, tables = [], {}, set()
    script = root.attrib.get("calculationScenarioType") == "SCRIPT_BASED"
    d0 = next((c.attrib.get("defaultDescription", "") for c in root if local(c.tag) == "descriptions"), "")
    desc = d0.strip()
    for ds in root.iter():
        if local(ds.tag) != "DataSource":
            continue
        uri = next((c.text for c in ds if local(c.tag) == "resourceUri"), None)
        co = next((c for c in ds if local(c.tag) == "columnObject"), None)
        if ds.attrib.get("type") == "CALCULATION_VIEW" and uri:
            d = short(uri)
        elif co is not None:
            d = f'{co.attrib.get("schemaName", "")}.{co.attrib["columnObjectName"]}'.lstrip(".")
            tables.add(d)
        elif uri:  # no type / columnObject: a package-qualified ('::' or '/') or in-corpus name is a view, anything else a table
            isview = "::" in uri or "/" in uri or short(uri) in known
            d = short(uri) if isview else uri
            if not isview: tables.add(d)
        else:
            continue
        deps.append(d); ds_dep[ds.attrib["id"]] = d
    objs, top = [], []
    if script:
        for d in root.iter():
            if local(d.tag) != "definition" or not d.text:
                continue
            sql = strip_sql_comments(d.text)
            deps += [dep_of(a, b) for a, b in REF.findall(sql)]
            for ch in script_plan(sql):
                def operand_feeds(deps, desc, alias):  # a subquery collapses its inner tables into one "subquery" object
                    if desc == "(subquery)" and deps:
                        objs.append({"shape": "step", "lines": [f"Subquery {alias or ''} (inner filter/join/aggregation omitted)"], "feeds": [("dep", x) for x in deps]})
                        return [("obj", len(objs) - 1)]
                    return [("dep", x) for x in deps]
                prev = operand_feeds(*ch["base"])
                for st in ch["steps"]:
                    tgt = st["desc"] if st["desc"] != "(subquery)" else f'(subquery {st["alias"] or ""})'
                    if st["alias"] and st["desc"] not in ("(subquery)", None) and st["alias"] != st["desc"].split(".")[-1]:
                        tgt += f' [alias {st["alias"]}]'
                    right = operand_feeds(st["deps"], st["desc"], st["alias"])
                    objs.append({"shape": "join", "lines": [f"JOIN target: {tgt}", f'ON {st["on"] or "(condition not parsed)"}', f'{st["jt"].lower()} join'],
                                 "feeds": prev + right})
                    prev = [("obj", len(objs) - 1)]
                top += prev if ch["steps"] else []
        return "script", list(dict.fromkeys(deps)), objs, top, desc, tables
    cv = {n.attrib["id"]: n for n in root.iter() if local(n.tag) == "calculationView"}
    names = {}  # column id -> logical name (logicalModel description, any language; the id itself when there is none)
    for e in root.iter():
        if local(e.tag) in ("attribute", "measure", "calculatedAttribute") and e.attrib.get("id"):
            t = next((c.attrib.get("defaultDescription", "") for c in e if local(c.tag) == "descriptions"), "")
            if t.strip() and t != e.attrib["id"]: names.setdefault(e.attrib["id"], t.strip())
    lname = lambda x: names.get(x, x)
    def src(inp, attr):
        m = next((m for m in inp if m.attrib.get("target") == attr), None)
        return m.attrib.get("source", attr) if m is not None else attr
    memo = {}
    def out(ref):
        """feeds representing ref's output. A Projection that does nothing is passed through."""
        ref = ref.lstrip("#")
        if ref in ds_dep: return [("dep", ds_dep[ref])]
        if ref not in cv: return []
        if ref in memo: return memo[ref]
        n = cv[ref]
        typ = (n.attrib.get("{http://www.w3.org/2001/XMLSchema-instance}type") or "").split(":")[-1]
        ins = [c for c in n if local(c.tag) == "input"]
        vas = [v for c in n if local(c.tag) == "viewAttributes" for v in c if local(v.tag) == "viewAttribute"]
        feeds_of = lambda: list(dict.fromkeys(f for i in ins for f in out(i.attrib["node"])))
        shape, lines = None, []
        if typ == "JoinView":
            attrs = [j.attrib["name"] for j in n if local(j.tag) == "joinAttribute"]
            shape, lines = "join", [f'{JTXT.get(n.attrib.get("joinType"), "join")} on {q([lname(x) for x in attrs], 4) or "(keys unknown)"}']
        elif typ == "UnionView":
            shape, lines = "union", ["UNION ALL"]
        elif typ == "AggregationView":
            ms = [(v.attrib["id"], v.attrib["aggregationType"].upper()) for v in vas if v.attrib.get("aggregationType")]
            shape = "agg"
            lines = [f'{"/".join(sorted({t for _, t in ms}))} of {q([lname(m) for m, _ in ms], 2)}' if ms else "GROUP BY"]
        elif typ == "ProjectionView":
            fs = [t for v in vas for f in v if (t := filter_text(v.attrib["id"], f, lname))]
            nf = next((" ".join(f.text.split()) for f in n if local(f.tag) == "filter" and f.text), None)
            if nf:  # show "COL" = 'v' as <logical name> = 'v' (other expressions stay verbatim)
                nf = re.sub(r'"(\w+)"\s*=\s*(\'[^\']*\')', lambda m: f"{lname(m.group(1))} = {m.group(2)}", nf)
                fs.append(nf)
            if fs: shape, lines = "step", ["Filter: " + " AND ".join(fs)]
        else:
            shape, lines = "step", [typ]
        if shape is None:  # pass-through
            memo[ref] = feeds_of(); return memo[ref]
        objs.append({"shape": shape, "lines": lines, "feeds": []}); idx = len(objs) - 1
        memo[ref] = [("obj", idx)]
        objs[idx]["feeds"] = feeds_of()
        return memo[ref]
    lm = next((e for e in root.iter() if local(e.tag) == "logicalModel"), None)
    if lm is not None and lm.attrib.get("id"):
        top = out(lm.attrib["id"])
        if not objs and top and all(t == "dep" for t, _ in top):  # a view that transforms nothing says so explicitly
            ins = [c for c in cv.get(lm.attrib["id"], []) if local(c.tag) == "input"]
            mp = [m for c in ins[:1] for m in c if local(m.tag) == "mapping"]
            ren = sum(1 for m in mp if m.attrib.get("target") != m.attrib.get("source"))
            objs.append({"shape": "pass", "feeds": top, "lines": [f"Pass-through ({len(mp)} columns" + (f", {ren} renamed" if ren else "") + ")"]})
            top = [("obj", 0)]
    return "graphical", list(dict.fromkeys(deps)), objs, top, desc, tables


def trace(root_id, views):
    """-> nodes{id:{type:table|view|obj, kind, shape?, lines?, desc?}}, edges{(src,dst)}"""
    nodes, edges = {}, {}
    def walk(vid):
        if vid in nodes:
            return
        if vid not in views:
            nodes[vid] = {"type": "view", "kind": "missing"}  # external view whose XML is not in the input
            return
        kind, deps, objs, top, desc, tbls = read_plan(views[vid], views)
        nodes[vid] = {"type": "view", "kind": kind, "desc": desc}
        def node(x):
            if x in views or x not in nodes and x not in tbls and "." not in x:
                walk(x)
            else:
                nodes.setdefault(x, {"type": "table", "kind": "table"})
            return x
        oid = lambda i: f"{vid}::{i + 1}"
        for i, o in enumerate(objs):
            nodes[oid(i)] = {"type": "obj", "kind": o["shape"], "lines": o["lines"]}
        used = set()
        def link(f, dst):
            t, x = f
            if t == "dep": edges[(node(x), dst)] = None; used.add(x)
            else: edges[(oid(x), dst)] = None; used.add(("obj", x))
        for i, o in enumerate(objs):
            for f in o["feeds"]: link(f, oid(i))
        for f in top: link(f, vid)
        if kind == "script":  # sources outside every chain connect straight to the view
            for i in range(len(objs)):
                if ("obj", i) not in used: edges[(oid(i), vid)] = None
        for x in deps:
            if x not in used: edges[(node(x), vid)] = None
    walk(root_id)
    return nodes, edges


# ------------------------------------------------------------------- drawing ---

# Colour per source schema, assigned in order of appearance (the XML does not say what a schema means, so no fixed mapping).
PALETTE = [("#dae8fc", "#6c8ebf"), ("#e1d5e7", "#9673a6"), ("#b0e3e6", "#0e8088"), ("#ffe6cc", "#d79b00")]
OTHER = ("#f5f5f5", "#666666")  # no schema, or palette exhausted
TBL = "shape=partialRectangle;right=0;left=1;top=1;bottom=1;fillColor=%s;strokeColor=%s;fontSize=11;"
STYLE = {
    "graphical": "rounded=1;arcSize=50;fillColor=#d5e8d4;strokeColor=#82b366;fontSize=11;",
    "script": "rounded=1;arcSize=50;fillColor=#fff2cc;strokeColor=#d6b656;fontSize=11;",
    "missing": "rounded=1;arcSize=50;fillColor=#f8cecc;strokeColor=#b85450;dashed=1;fontSize=11;",
    "join": "rhombus;fillColor=#eeeeee;strokeColor=#36393d;fontSize=10;",
    "step": "rounded=1;arcSize=32;fillColor=#eeeeee;strokeColor=#36393d;fontSize=10;",
    "union": "rhombus;fillColor=#ffffff;strokeColor=#36393d;fontSize=10;",
    "agg": "rounded=1;arcSize=32;fillColor=#ffffff;strokeColor=#36393d;fontSize=10;",
    "pass": "rounded=1;arcSize=32;fillColor=#ffffff;strokeColor=#999999;dashed=1;fontSize=10;fontColor=#666666;",
}
W, GAP, X0, Y0, SPACE_Y, CHARS, LINE_H = 240, 110, 40, 40, 30, 30, 14


def schema_of(name): return name.split(".", 1)[0] if "." in name else ""


def schema_colors(nodes):
    """table schema -> (fill, stroke), palette handed out in order of appearance"""
    schemas = list(dict.fromkeys(schema_of(n) for n, v in nodes.items() if v["type"] == "table" and schema_of(n)))
    return {sc: PALETTE[k] for k, sc in enumerate(schemas[:len(PALETTE)])}


def text_h(n, nodes):
    if nodes[n]["type"] != "obj": return 60
    k = nodes[n]["kind"]
    v = max(90 if k in ("join", "union") else 60, 16 + LINE_H * sum(math.ceil(len(l) / CHARS) for l in nodes[n]["lines"]) * (1.7 if k in ("join", "union") else 1))
    return int(math.ceil(v / 2) * 2)  # even integer (an off-centre midpoint would make a slanted line)


def unfold(root_id, nodes, edges):
    """Unfold the DAG into a tree. A table is duplicated at each place it is used; a view seen a second time is
    just a box (expanded only at its first occurrence).
    -> inst{iid:{base, kids:[iid], note}}. kids[0] is the main flow (the left input of a JOIN)."""
    srcs = {}
    for s_, d in edges: srcs.setdefault(d, []).append(s_)
    inst, seen = {}, set()
    def go(n):
        iid = f"i{len(inst)}"
        inst[iid] = {"base": n, "kids": [], "note": ""}
        if nodes[n]["type"] == "view" and n in seen:
            inst[iid]["note"] = "(expanded elsewhere)"; return iid
        seen.add(n)
        for c in srcs.get(n, []): inst[iid]["kids"].append(go(c))
        return iid
    return inst, go(root_id)


def relayout(inst, h, i):
    """Relative layout of the subtree with i at (column 0, centre y=0) -> (pos{iid:(col, centre y)}, occ{col:[(y0,y1)]}, side{iid:'S'|'N'}).
    The main flow (kids[0]) sits one column left on the same row. Branches (kids[1:]) go directly below/above in the same
    column, on the free side, nearest first."""
    pos, occ, side = {i: (0, 0.0)}, {0: [(-h[i] / 2, h[i] / 2)]}, {}
    def merge(p, o, sd, dc, dy):
        for k, (c, y) in p.items(): pos[k] = (c + dc, y + dy)
        for c, ivs in o.items(): occ.setdefault(c + dc, []).extend((a + dy, b + dy) for a, b in ivs)
        side.update(sd)
    kids = inst[i]["kids"]
    fan = len(kids) >= 3  # 3+ inputs: stack them in the column to the left with the parent centred (joined by a bus line)
    if kids and not fan:
        p, o, sd = relayout(inst, h, kids[0]); merge(p, o, sd, 1, 0)
    near = lambda a, b: a[0] < b[1] + SPACE_Y and b[0] < a[1] + SPACE_Y  # keep boxes at least SPACE_Y apart
    if fan:
        placed, occf = [], {}
        for k in kids:
            p, o, sd = relayout(inst, h, k); found = 0
            for t in range(0, 20000, 10):
                for sign in (1, -1):
                    sh = sign * t
                    if not any(near((a + sh, b + sh), iv) for c, ivs in o.items() for a, b in ivs for iv in occf.get(c, [])):
                        found = sh; break
                else: continue
                break
            for c, ivs in o.items(): occf.setdefault(c, []).extend((a + found, b + found) for a, b in ivs)
            placed.append((p, o, sd, found, k))
        ys = [found for *_, found, k in placed]; dy = -(min(ys) + max(ys)) / 2
        for p, o, sd, found, k in placed:
            merge(p, o, sd, 1, found + dy); side[k] = "F"
        return pos, occ, side
    for k in kids[1:]:
        p, o, sd = relayout(inst, h, k)
        base, found = h[i] / 2 + h[k] / 2 + SPACE_Y, None
        for t in range(0, 6000, 10):
            for sign in (1, -1):
                sh = sign * (base + t)
                col0 = [iv for iv in o.get(0, [])]
                if sign > 0 and any(a < -h[k] / 2 - 0.1 for a, b in col0): continue  # root is not the topmost: cannot go below
                if sign < 0 and any(b > h[k] / 2 + 0.1 for a, b in col0): continue   # root is not the bottommost: cannot go above
                trunk = (h[i] / 2, sh - h[k] / 2) if sign > 0 else (sh + h[k] / 2, -h[i] / 2)  # vertical line to the parent
                if any(near((a + sh, b + sh), iv) for c, ivs in o.items() for a, b in ivs for iv in occ.get(c, [])): continue
                if any(iv[0] < trunk[1] and trunk[0] < iv[1] for iv in occ.get(0, [])[1:]): continue  # [0] is the parent itself
                found = (sh, trunk); break
            if found: break
        sh, trunk = found or (base + 6000, (h[i] / 2, base + 6000))
        merge(p, o, sd, 0, sh)
        occ[0].append(trunk); side[k] = "S" if sh > 0 else "N"
    return pos, occ, side


def to_drawio(root_id, nodes, edges):
    inst, root = unfold(root_id, nodes, edges)
    h = {i: text_h(v["base"], nodes) for i, v in inst.items()}
    rel, _, side = relayout(inst, h, root)
    maxc = max(c for c, _ in rel.values()); ymin = min(y - h[i] / 2 for i, (_, y) in rel.items())
    pos = {i: (X0 + (maxc - c) * (W + GAP), Y0 + y - h[i] / 2 - ymin) for i, (c, y) in rel.items()}
    cells, eid, scol = [], 0, schema_colors(nodes)
    for i, v in inst.items():
        n, t = v["base"], nodes[v["base"]]
        if t["type"] == "obj":
            label, sty = "<br>".join(html.escape(l) for l in t["lines"]), STYLE[t["kind"]]
        else:
            sty = (TBL % scol.get(schema_of(n), OTHER) if t["type"] == "table" else STYLE[t["kind"]]) + "strokeWidth=2;"
            label = html.escape(n) + (f' ( {html.escape(t["desc"])} )' if t.get("desc") and t["desc"] != n else "") + {"script": "<br>(SCRIPT_BASED)", "missing": "<br>(XML not found)"}.get(t["kind"], "") + (f"<br>{v['note']}" if v["note"] else "")
        cells.append(f'<mxCell id="{i}" value={quoteattr(label)} style="{sty}whiteSpace=wrap;html=1;" vertex="1" parent="1">'
                     f'<mxGeometry x="{pos[i][0]}" y="{pos[i][1]:.0f}" width="{W}" height="{h[i]:.0f}" as="geometry"/></mxCell>')
    for p_, v in inst.items():
        for j, k in enumerate(v["kids"]):
            pts = ""
            if side.get(k) == "F":  # bus line: run horizontally to the channel before the parent, merge vertically, then enter
                ends = "exitX=1;exitY=0.5;entryX=0;entryY=0.5;"
                yk, yp = pos[k][1] + h[k] / 2, pos[p_][1] + h[p_] / 2
                if abs(yk - yp) > 1:
                    xb = pos[p_][0] - GAP / 2
                    pts = f'<Array as="points"><mxPoint x="{xb}" y="{yk:.2f}"/><mxPoint x="{xb}" y="{yp:.2f}"/></Array>'
            elif j == 0:  # main flow: horizontal to the right
                ends = "exitX=1;exitY=0.5;entryX=0;entryY=0.5;"
            else:       # branch: enter vertically from directly below (above) the parent
                ends = "exitX=0.5;exitY=0;entryX=0.5;entryY=1;" if side[k] == "S" else "exitX=0.5;exitY=1;entryX=0.5;entryY=0;"
            cells.append(f'<mxCell id="e{eid}" style="endArrow=block;endFill=1;html=1;strokeColor=#666666;{ends}exitPerimeter=0;entryPerimeter=0;" '
                         f'edge="1" parent="1" source="{k}" target="{p_}"><mxGeometry relative="1" as="geometry">{pts}</mxGeometry></mxCell>')
            eid += 1
    used = {schema_of(v["base"]) for v in inst.values() if nodes[v["base"]]["type"] == "table"}
    items = [(f"Source table (schema {sc})", TBL % c) for sc, c in scol.items() if sc in used]
    if any(sc not in scol for sc in used):
        items.append(("Source table (other schemas)", TBL % OTHER))
    names = {"graphical": "CalcView (graphical)", "script": "CalcView (SCRIPT_BASED)", "missing": "CalcView (XML not found)"}
    items += [(names[k], STYLE[k]) for k in dict.fromkeys(nodes[v["base"]]["kind"] for v in inst.values() if nodes[v["base"]]["type"] == "view")]
    ob = {"join": "JOIN (type and keys)", "step": "Filter / other processing", "union": "UNION ALL", "agg": "Aggregation (measures)", "pass": "Pass-through (column selection only)"}
    items += [(ob[k], STYLE[k]) for k in ob if any(nodes[v["base"]]["type"] == "obj" and nodes[v["base"]]["kind"] == k for v in inst.values())]
    ly = max(pos[i][1] + h[i] for i in inst) + 80
    for i, (txt, sty) in enumerate(items):
        cells.append(f'<mxCell id="lg{i}" value="" style="{sty}" vertex="1" parent="1"><mxGeometry x="{X0}" y="{ly + i * 26:.0f}" width="40" height="16" as="geometry"/></mxCell>')
        cells.append(f'<mxCell id="lt{i}" value={quoteattr(txt)} style="text;html=1;align=left;verticalAlign=middle;fontSize=11;" vertex="1" parent="1">'
                     f'<mxGeometry x="{X0 + 50}" y="{ly + i * 26:.0f}" width="520" height="16" as="geometry"/></mxCell>')
    return ('<mxfile host="app.diagrams.net" agent="Claude" version="21.0.0"><diagram name=%s id="dfd"><mxGraphModel dx="1200" dy="800" grid="1" '
            'gridSize="10" guides="1" tooltips="1" connect="1" arrows="1" fold="1" page="1" pageScale="1" pageWidth="1169" pageHeight="827" '
            'math="0" shadow="0" darkMode="0"><root><mxCell id="0"/><mxCell id="1" parent="0"/>%s</root></mxGraphModel></diagram></mxfile>'
            % (quoteattr(root_id), "".join(cells)))


def generate(files, out: Path, only=None):
    """Write <out>/<view>.drawio for each CalcView in files (only that view when `only` is set).-> [{view, file, views, tables, objects, edges, missing}]"""
    views = index_views(files)
    out.mkdir(parents=True, exist_ok=True)
    res = []
    for vid in views if only is None else [only]:
        if vid not in views:
            raise SystemExit(f"view not found: {vid}")
        nodes, edges = trace(vid, views)
        (out / f"{vid}.drawio").write_text(to_drawio(vid, nodes, edges), encoding="utf-8")
        cnt = lambda t: sum(v["type"] == t for v in nodes.values())
        res.append({"view": vid, "file": f"{vid}.drawio", "views": cnt("view"), "tables": cnt("table"),
                    "objects": {k: sum(v["type"] == "obj" and v["kind"] == k for v in nodes.values()) for k in ("join", "step", "union", "agg", "pass")},
                    "edges": len(edges), "missing": sorted(n for n, v in nodes.items() if v["kind"] == "missing")})
    return res


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("input", help="CalcView XML file, or a folder containing them (searched recursively)")
    ap.add_argument("--view", help="only this view (name = scenario id after '::')")
    ap.add_argument("--out", default="dfd", help="output folder")
    a = ap.parse_args()
    files = collect(Path(a.input))
    if not files:
        sys.exit("no input files found")
    for r in generate(files, Path(a.out), a.view):
        print(f"{Path(a.out) / r['file']}: views={r['views']} tables={r['tables']} objects={r['objects']} edges={r['edges']}")
        if r["missing"]: print("  views with no XML in the input:", ", ".join(r["missing"]))


if __name__ == "__main__":
    main()
