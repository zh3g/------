"""Describe auditable bar-source locations using chart labels and cell structure only."""
import re
import math
from statistics import fmean

from openpyxl.utils import get_column_letter, column_index_from_string


def verified_treatment_means(sheet, observations):
    """Verify the source's named groups and every signed pairwise mean difference."""
    if not 2 <= len(observations) <= 30 or (sheet.max_row or 0) > 2048 or (sheet.max_column or 0) > 128:
        return {}
    rows = list(sheet.values)
    def normalize(s):
        return re.sub(r"[\W_]+", "", str(s or "").casefold())

    def treatment(s):
        return normalize(re.sub(r"(?<=\d)\s*mM\b", "", str(s or "")))
    if not any("between treatment means" in str(s).casefold() for r in rows for s in r):
        return {}
    ordered = sorted(observations, key=lambda r: column_index_from_string(re.match("[A-Z]+", r["category_cell"])[0]))
    means = [fmean(c["value"] for c in item["source_observations"]) for item in ordered]
    expected = [treatment(sheet[item["category_cell"]].value) for item in ordered]
    for i, row in enumerate(rows[:-3]):
        if normalize(row[0]) != "groups":
            continue
        ids = [v for v in row[1:] if v is not None]
        treatments = [treatment(v) for v in rows[i+1][1:] if v is not None]
        if (len(ids) != len(means) or len(set(ids)) != len(ids) or normalize(rows[i+1][0]) != "treatment"
                or treatments != expected):
            continue
        pair_rows = [k for k in range(i+2, min(i+6, len(rows))) if
                     [normalize(v) for v in rows[k][:2]] == ["pair", "difference"]]
        if len(pair_rows) != 1:
            continue
        expected_pairs = {f"{a}-{b}": means[k]-means[j] for k,a in enumerate(ids)
                          for j,b in enumerate(ids) if j > k}
        start = pair_rows[0]+1
        observed = rows[start:start+len(expected_pairs)]
        if ({r[0] for r in observed} == set(expected_pairs) and
                all(isinstance(r[1], (float, int)) and math.isclose(r[1], expected_pairs[r[0]], abs_tol=.000051)
                    for r in observed)):
            return {item["category"]: value for item,value in zip(ordered, means)}
    return {}


def _variant_parts(text):
    parts = re.split(r"\s*\+\s*|\s+", text.strip())
    if text.strip()=="WT" or all(re.fullmatch(r"[A-Z]\d+[A-Z]",p) for p in parts):
        return tuple(parts)
    return ()


def _color_header(text):
    words = set(re.findall(r"[a-z]+", str(text).casefold()))
    colors = {"red","blue","green","purple","gray","black","orange","yellow","magenta","pink"}
    return bool(words & colors) and words <= colors | {"dark","light","strong"}


def _species_cell_counts(sheet, labels):
    """Require a partition of every accession into the chart's complete species list."""
    header = next(sheet.iter_rows(min_row=1, max_row=1, values_only=True), ())
    names = [str(v or "").strip().casefold() for v in header]
    required = ["data accession", "species", "number of cells"]
    if not all(names.count(k) == 1 for k in required):
        return []
    accession, species, cells = (names.index(k) for k in required)
    words = {k: re.findall(r"[^\W_]+", k.casefold()) for k in labels}
    if any(not v for v in words.values()):
        return []
    groups, spellings, records = {}, {}, set()
    total_seen = False
    for i, row in enumerate(sheet.iter_rows(min_row=2, values_only=True), 2):
        identity = row[accession]
        if isinstance(identity, str) and identity.strip().casefold() == "total":
            total_seen = True
            continue
        if not any(v is not None for v in row):
            continue
        # One accession can report separate species, platforms or study cohorts.
        record = tuple(row[j] for j, name in enumerate(names) if name and not name.startswith("number of"))
        if total_seen or not identity or record in records or not isinstance(row[species], str):
            return []
        records.add(record)
        tokens = re.findall(r"[^\W_]+", row[species].casefold())
        exact = [k for k,v in words.items() if v == tokens]
        hits = exact or [k for k,v in words.items() if tokens[:len(v)] == v]
        if len(hits) != 1 or spellings.setdefault(hits[0], tokens) != tokens:
            return []
        ref = groups.setdefault(hits[0], dict(label_cell=f"{get_column_letter(species+1)}{i}", values=[]))
        ref["values"].append(f"{get_column_letter(cells+1)}{i}")
    if set(groups) != set(labels):
        return []
    return [dict(mode="located_cells", sheet=sheet.title, operation="species_cell_sum",
                 locations=groups, measure="Number of cells", unit="cells",
                 reason="逐条核对 Data accession，按 Species 汇总 Number of cells，排除 Total 行")]


def _survey_phase(sheet, labels):
    def phase(text):
        return re.fullmatch(r"(pre|post)[\s-]*survey", text.strip(), re.I)

    phases = {phase(s)[1].lower(): s for s in labels if phase(s)}
    if len(phases) != 2:
        return []
    categories = {s.casefold():s for s in labels if not phase(s)}
    if len(categories)<2:
        return []
    rows = list(sheet.values)
    titles = [str(r[0]) for r in rows[:3] if r and sum(v is not None for v in r)==1]
    marks = {v.casefold() for t in titles for v in re.findall(r"\b(pre|post)[\s-]*survey\b", t, re.I)}
    if len(marks)!=1:
        return []
    series = phases[marks.pop()]
    rules = []
    for i,row in enumerate(rows):
        headers = [str(v or "").strip().casefold() for v in row]
        if not i or headers.count("options")!=1 or headers.count("responses")!=1:
            continue
        c, v = headers.index("options"), headers.index("responses")
        refs = {}
        for j in range(i+1,len(rows)):
            option = str(rows[j][c] or "").strip().casefold()
            if option=="total":
                if set(refs)==set(categories.values()):
                    for ref in refs.values():
                        ref["values"].append(f"{get_column_letter(v+1)}{j+1}")
                    question = str(rows[i-1][0] or "")
                    rules.append(dict(sheet=sheet.title,mode="located_cells",operation="survey_phase",
                        measure=question, unit="%", locations=refs,reason=f"{series} 选项人数除以同题 Total"))
                break
            short = re.split(r"\s+[–—-]\s+",option)[0]
            if short.startswith("neither "):
                short = "neither" if "neither" in categories else short
            label = categories.get(short)
            if not label or label in refs:
                break
            refs[label] = dict(series=series, label_cell=f"{get_column_letter(c+1)}{j+1}",
                               values=[f"{get_column_letter(v+1)}{j+1}"])
    return rules


def locate(sheet, labels):
    if not 2<=len(labels)<=80 or (sheet.max_row or 0)>2048 or (sheet.max_column or 0)>60:
        return []
    survey = _survey_phase(sheet, labels)
    if survey:
        return survey
    cell_counts = _species_cell_counts(sheet, labels)
    if cell_counts:
        return cell_counts
    variants = all(_variant_parts(s) for s in labels)
    counts = all(re.fullmatch(r"[A-Za-z]{1,5}\d+",s) for s in labels)
    days = all(re.fullmatch(r"(?:day\s*)?\d+",s,re.I) for s in labels)
    if not (variants or counts or days):
        return []
    rows=list(sheet.iter_rows(values_only=True))
    rules=[]
    if not rows:
        return rules

    def append(operation, locations, measure):
        if set(locations)==set(labels):
            rules.append(dict(mode="located_cells", sheet=sheet.title, operation=operation,
                              locations=locations,measure=measure,reason=measure))

    if variants:
        lookup={_variant_parts(s):s for s in labels}
        for i,row in enumerate(rows[:8]):
            columns=[j for j,v in enumerate(row) if re.fullmatch(r"(?:average|mean)\s+Tm",str(v),re.I)]
            if len(columns)!=1 or columns[0]==0:
                continue
            locations={}
            for n,record in enumerate(rows[i+1:],i+2):
                key=_variant_parts(str(record[0]))
                if key in lookup:
                    if lookup[key] in locations:
                        break
                    locations[lookup[key]]=dict(label_cell=f"A{n}",values=[f"{get_column_letter(columns[0]+1)}{n}"])
            else:
                append("mean_tm",locations,"average Tm")
    if counts:
        links={}
        for n,row in enumerate(rows,1):
            if len(row)>=2 and row[0] in labels and isinstance(row[1],str):
                links.setdefault(row[0],[]).append((row[1],f"A{n}"))
        if set(links)==set(labels) and all(len(v)==1 for v in links.values()):
            ids={pairs[0][0]:(label,pairs[0][1]) for label,pairs in links.items()}
            matches={}
            colors={}
            for n,row in enumerate(rows,1):
                if str(row[0]).casefold() in {"fish","sample","subject","id"}:
                    colors={get_column_letter(j+1) for j,c in enumerate(row) if _color_header(c)}
                if row[0] not in ids:
                    continue
                for j,formula in enumerate(row):
                    m=re.fullmatch(r'=\+?COUNTIF\(\$?([A-Z]+)\$?(\d+):\$?([A-Z]+)\$?(\d+),\s*">0"\)',str(formula),re.I)
                    if not m or not colors or int(m[2])!=n or int(m[4])!=n:
                        continue
                    # Every column counted by this exact formula must be a named color.
                    fields={get_column_letter(k) for k in range(column_index_from_string(m[1]),column_index_from_string(m[3])+1)}
                    if fields!=colors:
                        continue
                    label,address=ids[row[0]]
                    matches.setdefault(label,[]).append(dict(label_cell=address,source_id_cell=f"A{n}",
                                                            values=[f"{get_column_letter(j+1)}{n}"]))
            if matches and all(len(options)==1 for options in matches.values()):
                append("color_count",{label:op[0] for label,op in matches.items()},"COUNTIF · 不同颜色数")
    if days:
        lookup={re.sub(r"^day\s*","",s,flags=re.I):s for s in labels}
        for i,(top,header) in enumerate(zip(rows[:12],rows[1:13])):
            if str(top[0]).strip().casefold() not in {"day","days"}:
                continue
            cols=[j for j,value in enumerate(header) if re.fullmatch(r"(?:repeat|replicate)\s*\d+",str(value),re.I)]
            if len(cols)<2 or not top[cols[0]] or any(top[c] for c in cols[1:]):
                continue
            locations={}
            for n,row in enumerate(rows[i+2:],i+3):
                if row[0] is None:
                    break
                label=lookup.get(str(row[0]).strip())
                if label:
                    if label in locations:
                        locations={}
                        break
                    locations[label]=dict(label_cell=f"A{n}",values=[f"{get_column_letter(j+1)}{n}" for j in cols])
            # Only pass the measurement header when it is a short schema label.
            if re.fullmatch(r"[\w /()\-]{1,65}",str(top[cols[0]])) and not re.search(r"\d+\.\d+|=|%",str(top[cols[0]])):
                append("observations",locations,str(top[cols[0]]))
    return rules
