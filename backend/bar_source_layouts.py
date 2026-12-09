"""Describe auditable bar-source locations using chart labels and cell structure only."""
import re

from openpyxl.utils import get_column_letter, column_index_from_string


def _variant_parts(text):
    parts = re.split(r"\s*\+\s*|\s+", text.strip())
    if text.strip()=="WT" or all(re.fullmatch(r"[A-Z]\d+[A-Z]",p) for p in parts):
        return tuple(parts)
    return ()


def _color_header(text):
    words = set(re.findall(r"[a-z]+", str(text).casefold()))
    colors = {"red","blue","green","purple","gray","black","orange","yellow","magenta","pink"}
    return bool(words & colors) and words <= colors | {"dark","light","strong"}


def locate(sheet, labels):
    if not 2<=len(labels)<=80 or (sheet.max_row or 0)>2048 or (sheet.max_column or 0)>60:
        return []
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
