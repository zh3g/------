"""Link repeated facet headings using independently printed sample-size annotations."""
import io
import re
from collections import defaultdict

import numpy as np
from PIL import Image
from openpyxl.utils import get_column_letter


def _text(value):
    return re.sub(r"[^\w≥≤<>+=-]+", "", str(value or "").casefold()).replace("µ", "μ")


def sample_labels(image_bytes, box, chart, points):
    """A sibling plot must repeat every heading, age label and aligned sample-size position."""
    if not re.search(r"proportion", str(chart.get("value_axis_title")), re.I):
        return []
    if not 6 <= len(points) <= 60 or any(not isinstance((p.get("position") or {}).get("x"), (float,int))
                                          for p in points):
        return []
    left, top, right, bottom = box
    ordered = sorted(points, key=lambda p: p["position"]["x"])
    xs = [left+p["position"]["x"]*(right-left) for p in ordered]
    step = min(np.diff(xs))
    age_fields = [key for key in ("category","series") if
                  all(re.fullmatch(r"\d{1,3}", str(p.get(key))) for p in ordered)]
    if step < 5 or len(age_fields)!=1:
        return []
    age_field = age_fields[0]
    group_field = "category" if age_field=="series" else "series"
    # A selected panel may include the sample-size plot below the bars. Use
    # the selected bars' zero tick to separate the two sets of headings.
    baseline = {round(t["coordinate"], 3) for p in ordered for t in (p.get("axis") or {}).get("ticks", [])
                if t.get("value")==0 and isinstance(t.get("coordinate"), (int,float))}
    divider = (top+baseline.pop()*(bottom-top)) if len(baseline)==1 else bottom
    from .cwh_reader.bar_rectangles import _ocr_words
    with Image.open(io.BytesIO(image_bytes)) as im:
        if im.width*im.height > 12_000_000:
            return []
        words = _ocr_words(np.asarray(im.convert("RGB"))[:,:,::-1].copy())
    lines = []
    for text,x,y in sorted(words,key=lambda w:w[2]):
        match = re.fullmatch(r"n\s*=\s*(\d+)", text, re.I)
        if not match or y <= divider or not left <= x <= right:
            continue
        if not lines or y-lines[-1][0][1] > 8:
            lines.append([])
        lines[-1].append((x,y,int(match[1])))
    valid = []
    for line in lines:
        line.sort()
        if len(line) != len(xs) or any(abs(x-a[0]) > .42*step for x,a in zip(xs,line)):
            continue
        label_y = line[0][1]
        if not all(any(t == str(p[age_field]) and abs(xx-x)<step*.35 and label_y<yy<label_y+step
                       for t,xx,yy in words) for p,(x,y,n) in zip(ordered,line)):
            continue
        by_facet = defaultdict(list)
        for p,(x,y,n) in zip(ordered,line):
            by_facet[p[group_field]].append(x)
        for name,positions in by_facet.items():
            token = _text(re.split(r"::|;",name)[0]).replace("i","l")
            center = sum(positions)/len(positions)
            occurrences = [y for s,x,y in words if abs(x-center)<step*.7 and token
                           and token in _text(s).replace("i","l")]
            if not any(top<=y<divider for y in occurrences) or not any(divider<=y<label_y for y in occurrences):
                break
        else:
            valid.append([dict(category=p["category"],series=p["series"],facet=p[group_field],
                               age=p[age_field],n=n) for p,(x,y,n) in zip(ordered,line)])
    return valid[0] if len(valid)==1 else []


def proportion_rule(sheet, labels, axis):
    if not labels or (sheet.max_row or 0)>3000 or (sheet.max_column or 0)>60:
        return None
    rows = iter(sheet.values)
    header = [_text(v) for v in next(rows, ())]
    fields = ["genotype","propertyanalyzed","agedays","proportion","n"]
    if any(header.count(field)!=1 for field in fields):
        return None
    group, measure, age, value, count = map(header.index,fields)
    blocks = defaultdict(dict)
    identity = None
    for i,row in enumerate(rows,2):
        if row[group]:
            identity = str(row[group])
        if not row[measure] or not identity:
            identity = None
            continue
        key = identity, str(row[measure])
        age_id = str(row[age])
        if age_id in blocks[key]:
            return None
        blocks[key][age_id] = (row[count], f"{get_column_letter(value+1)}{i}", f"{get_column_letter(count+1)}{i}")
    facets = defaultdict(list)
    for p in labels:
        facets[p.get("facet",p["category"])].append(p)
    matches = {}
    used = set()
    for category, points in facets.items():
        refs = [(identity,prop,block) for (identity,prop),block in blocks.items()
                if len(points)>=2 and all(block.get(str(p["age"]),(None,))[0]==p["n"] for p in points)]
        identities = {identity for identity,_,_ in refs}
        if len(identities)!=1 or used & identities:
            return None
        identity = identities.pop()
        used.add(identity)
        # The common property phrase must occur in the chart's printed measure.
        target = [(prop,b) for (name,prop),b in blocks.items() if name==identity
                  and _text(prop).startswith("proportion") and _text(prop)[len("proportion"):] in _text(axis)]
        if len(target)!=1:
            return None
        for p in points:
            a = str(p["age"])
            if a not in target[0][1]:
                return None
            matches[f"{len(matches)+1}"] = dict(category=p["category"], series=p.get("series",a), genotype=identity,
                values=[target[0][1][a][1]], sample_cells=[b[a][2] for _,_,b in refs])
    return dict(mode="located_cells", sheet=sheet.title, operation="facet_proportion", unit="proportion",
                locations=matches, measure="proportion", reason="上下分面标题及年龄一致，印刷样本量组合唯一定位同一组，再取相应年龄的 Proportion 单元格")
