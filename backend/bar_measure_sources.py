"""Address-only worksheet rules for chart-labelled measurements and formula summaries."""
import re
from collections import defaultdict

from openpyxl.utils import get_column_letter


def _text(value):
    return " ".join(str(value or "").casefold().split())


def _pathway(value):
    # The HALLMARK file convention encodes pathway words and separators in identifiers.
    s = re.sub(r"^hallmark_", "", _text(value))
    s = re.sub(r"\b(?:b|β)[- ]catenin", "beta catenin", s)
    return " ".join(re.findall(r"[a-z0-9]+|[+]", s))


def _address(i, row):
    return f"{get_column_letter(i + 1)}{row}"


def measured_rules(sheet, keys, title, axis, dimensions):
    """Require a unique row/column identity for *every* visible key. Never rank by value."""
    if not keys or len(keys) != len(set(keys)) or not 1 < len(keys) <= 160:
        return []
    height, width = dimensions
    if height > 8000 or width > 180:
        return []
    singles = all(s in ("", "单系列") for _, s in keys)
    metric = _text(axis)
    rel = bool(re.search(r"\brelative to (?:the )?control\b", metric))
    nes = metric in ("normalized enrichment score", "normalised enrichment score", "nes")
    count = metric in ("n", "count", "number", "number of genes", "gene count")
    gc = bool(re.fullmatch(r"(?:genome )?gc[ -]content(?:\s*\(%\)|\s*%)?", metric))
    days = re.fullmatch(r"(?:average|mean) days (?:till|to|until) ([a-z]+)", metric)
    ratios = metric.startswith("ratio to ")
    model_variance = "variance" in metric and "signature" in metric
    fractions = metric in ("fraction of total","fraction of total (%)","fraction of total (%) (%)")
    density = metric == "expected density factor"
    if not (nes or rel or count or gc or days or ratios or model_variance or fractions or density):
        return []
    rows = list(sheet.iter_rows(min_row=1, max_row=height, max_col=width, values_only=True))
    rules = []

    def add(found, unit, measure, operation="measurement", caveat=None):
        if set(found) != set(keys) or any(len(refs) != 1 for refs in found.values()):
            return
        locations = {}
        for index, (cat, series) in enumerate(keys):
            label, addr = found[cat, series][0]
            locations[str(index)] = dict(category=cat, series="" if singles else series, label_cell=label, values=addr)
        if len({r["values"][0] for r in locations.values()}) != len(keys) and operation!="parameter_columns":
            return
        rules.append(dict(mode="located_cells", operation=operation, unit=unit, measure=measure,
                          reason=measure, sheet=sheet.title, locations=locations,
                          **({"semantic_review":caveat} if caveat else {})))

    if singles and (nes or count or gc):
        for h, header in enumerate(rows[:15]):
            hdr = [_text(v) for v in header]
            label_fields = ("name", "pathway name") if not gc else ("new strain id", "strain id")
            targets = ("nes",) if nes else ("genome gc content", "gc content (%)") if gc else ("n", "count")
            for col, field in enumerate(hdr):
                if field not in targets:
                    continue
                if gc and "%" not in field:
                    values=[r[col] for r in rows[h+1:] if r[col] is not None]
                    if (not values or any(type(v) not in (int,float) or not 0<=v<=100 for v in values)
                            or max(values)<=1):
                        continue
                for names in (i for i, field in enumerate(hdr) if field in label_fields):
                    norm = _pathway if nes else _text
                    by_name = {norm(cat): (cat, s) for cat, s in keys}
                    if len(by_name) != len(keys):
                        continue
                    found = defaultdict(list)
                    for n, row in enumerate(rows[h+1:], h+2):
                        k = by_name.get(norm(row[names]))
                        if k is not None:
                            found[k].append((_address(names,n), [_address(col,n)]))
                        if gc and "source_catalog_number" in hdr:
                            catalog=hdr.index("source_catalog_number")
                            token=str(row[catalog] or "").strip()
                            # A printed collection number must also be the ID's complete numeral.
                            alias=by_name.get(token)
                            if (alias and alias!=k and token.isdigit() and
                                    re.fullmatch(r"[a-z]+"+re.escape(token),_text(row[names]))):
                                found[alias].append((_address(catalog,n),[_address(col,n)]))
                    if gc and 8 <= len(found) < len(keys) and len(found) >= .8*len(keys):
                        partial={k:v for k,v in found.items() if len(v)==1}
                        if len(partial)>=.8*len(keys):
                            locations={str(i):dict(category=k[0],series="",label_cell=ref[0][0],values=ref[0][1])
                                       for i,(k,ref) in enumerate(partial.items())}
                            rules.append(dict(mode="located_cells",sheet=sheet.title,operation="partial_measurement",
                                              unit="%",measure=hdr[col],locations=locations,
                                              reason="仅列出名称或馆藏编号逐项核实的菌株；未唯一对应的图标签保留。"))
                    add(found, "NES" if nes else "%" if gc else "count", hdr[col])

    if singles and rel:
        controls = [k for k in keys if _text(k[0]) in ("wt","wild type","wild-type","control","ctrl")]
        if len(controls) == 1:
            found = defaultdict(list)
            for n, row in enumerate(rows,1):
                for c, label in enumerate(row[:-1]):
                    for k in keys:
                        if (_text(label) == _text(k[0]) + " average 2^-δδct"
                                and re.fullmatch(r"=AVERAGE\(\$?[A-Z]+\$?\d+:\$?[A-Z]+\$?\d+\)",str(row[c+1]),re.I)):
                            found[k].append((_address(c,n), [_address(c+1,n)]))
            if len(found[controls[0]])==1:
                den = found[controls[0]][0][1][0]
                for refs in found.values():
                    for _, addresses in refs:
                        addresses.append(den)
                add(found,"fold","组平均表达量 ÷ 图上对照组平均表达量","relative_control")

    if days:
        sex = {"♂":"m","male":"m","♀":"f","female":"f"}
        for h, header in enumerate(rows[:10]):
            hdr = [_text(v) for v in header]
            if "strain" not in hdr:
                continue
            found = defaultdict(list)
            for k in keys:
                gender, strain = (_text(v) for v in k)
                if singles:
                    parts=gender.split()
                    if len(parts)!=2:
                        continue
                    gender,strain=parts
                if gender not in sex:
                    strain, gender = gender, strain
                field = sex.get(gender,"?") + " " + days[1]
                if hdr.count(field) != 1:
                    continue
                col = hdr.index(field)
                for n,row in enumerate(rows[h+1:],h+2):
                    if (_text(row[hdr.index("strain")])==strain and "mean" in map(_text,row[:col])
                            and re.match(r"=AVERAGE\(",str(row[col]),re.I)):
                        found[k].append((_address(hdr.index("strain"),n),[_address(col,n)]))
            add(found,"days","按品系及雌雄读取源表标明的化蛹时间均值")

    if singles and ratios:
        words = set(re.findall(r"[a-z]+|\d+", _text(title)))
        for col, header in enumerate(rows[0]):
            parts = re.fullmatch(r"clustering:\s*ai_subcluster_([a-z]+)_(\d+)",_text(header))
            if not parts or not {parts[1].rstrip("s"),parts[2],"subcluster"} <= {w.rstrip("s") for w in words}:
                continue
            found = defaultdict(list)
            kmap = {_text(k[0]):k for k in keys}
            section = active = None
            for n, row in enumerate(rows[2:],3):
                name = _text(row[0])
                if name and all(v is None for v in row[1:]):
                    if name in kmap:
                        active = (kmap[name],n)
                    else:
                        section,active = name,None
                if (section in words and active and name=="mean" and
                        re.fullmatch(rf"=AVERAGE\({get_column_letter(col+1)}{active[1]+1}:{get_column_letter(col+1)}{n-1}\)",str(row[col]),re.I)):
                    found[active[0]].append((f"A{active[1]}",[_address(col,n)]))
                    active=None
            denominator = _text(rows[1][col]).replace("'", "")
            add(found,"ratio","图题中的组织、亚群及组别对应的 Mean 公式",
                caveat=None if denominator == metric else "图轴和源表标明的比例分母不同，不能据此判定数值一致。")

    if model_variance:
        for h, header in enumerate(rows[:16]):
            hdr=[_text(v) for v in header]
            fields=("damage-specific signature","etiology of damage-specific signature","tissue/cancer","data type")
            if not all(hdr.count(f)==1 for f in fields):
                continue
            sig, etiology, tissue, kind = [hdr.index(f) for f in fields]
            found=defaultdict(list)
            for k in keys:
                label,series=k
                parts=label.split(" · ")
                if len(parts)!=3 or not re.search(r"sbs5\s*~\s*sbsx",series,re.I):
                    continue
                extended=bool(re.search(r"\bSBS1\b",series,re.I) and re.search(r"\bAge\b",series,re.I))
                number=2 if extended else 1
                definition=[_text(v) for r in rows[:h] for v in r if _text(v).startswith(f"model {number}:")]
                if (len(definition)!=1 or "damage-specific signature" not in definition[0]
                        or bool(re.search(r"\bage\b",definition[0]))!=extended):
                    continue
                field=f"r2 (model {number})"
                if hdr.count(field)!=1:
                    continue
                for n,row in enumerate(rows[h+1:],h+2):
                    if ([_text(row[c]) for c in (tissue,sig,etiology)] == list(map(_text,parts))
                            and _text(row[kind]) and re.search(r"\b"+re.escape(_text(row[kind]))+r"\b",_text(title))):
                        found[k].append((_address(tissue,n),[_address(hdr.index(field),n)]))
            add(found,"R²","图上组织、签名、分区和模型分别对应源表的 R2")
    if fractions:
        panel=re.search(r"图上面板标识\s+([a-z])\)",str(title),re.I)
        for h,header in enumerate(rows[:8]):
            hdr=[_text(v) for v in header]
            if (not panel or not hdr[0].startswith("figure") or "*1 indicates data in figure" not in hdr[0]
                    or "rnai" not in hdr or "maternal pheromone conditioning" not in hdr):
                continue
            found=defaultdict(list)
            for k in keys:
                category,segment=k
                parts=category.split(" · ")
                field=re.sub(r"\s","",_text(segment))+"(%)"
                fields=[i for i,v in enumerate(hdr) if v.replace(" ","")==field]
                if len(parts)!=2 or len(fields)!=1:
                    continue
                group,condition=map(_text,parts)
                for n,row in enumerate(rows[h+1:],h+2):
                    if not re.fullmatch(r"\d+"+panel[1].casefold()+r"\*1",_text(row[0])):
                        continue
                    treatment=_text(row[hdr.index("rnai")])
                    exposure=_text(row[hdr.index("maternal pheromone conditioning")])
                    if not (treatment==group or treatment.endswith("("+group+")")):
                        continue
                    if condition==exposure or (condition=="ctrl" and exposure=="control") or (
                            condition=="cp" and exposure.startswith("crude pheromone ")):
                        found[k].append((_address(hdr.index("rnai"),n),[_address(fields[0],n)]))
            add(found,"%","按面板标识、处理和堆叠色段读取正文图的百分数列")
    if density:
        for h,header in enumerate(rows[:8]):
            if list(map(_text,header[:3]))!=["method","k","w"]:
                continue
            fields={_text(v):i for i,v in enumerate(header) if i>=3 and v is not None}
            if not fields or len(fields)!=len({s for _,s in keys}):
                continue
            mapped={}
            for name in {s for _,s in keys}:
                tokens=re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z]|\b)",name)
                initials="".join(t[0] for t in tokens).casefold()
                matches=[c for field,c in fields.items() if field==_text(name) or
                         (len(tokens)>=2 and field==initials)]
                if len(matches)==1:
                    mapped[name]=matches[0]
            if not mapped or len(set(mapped.values()))!=len(mapped):
                continue
            rest=sorted(set(fields.values())-set(mapped.values()))
            found=defaultdict(list)
            for key in keys:
                label,series=key
                group=re.fullmatch(r"(.+?)\*?\s*[,;(]?\s*k\s*=\s*(\d+)\s*[,; ]+\s*w\s*=\s*(\d+)\s*\)?",_text(label))
                if not group:
                    continue
                for n,row in enumerate(rows[h+1:],h+2):
                    if (re.sub(r"\s","",_text(row[0]))==re.sub(r"\s","",group[1]) and
                            str(row[1])==group[2] and str(row[2])==group[3]):
                        cols=[mapped[series]] if series in mapped else rest
                        found[key].append((f"A{n}",[_address(c,n) for c in cols]))
            if all(refs and all(ref[1] for ref in refs) for refs in found.values()):
                add(found,"density factor","方法名称、k 和 w 均须相符；工作表未解释的系列缩写仅列候选位置","parameter_columns")
    return rules
