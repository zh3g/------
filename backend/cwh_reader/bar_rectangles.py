"""Verify complete rows of filled bars against printed tick labels on the same axis."""
import re
from collections import defaultdict
from itertools import combinations

import cv2
import numpy as np

from .units import parse_number, parse_ratio


def refine_stack_boundaries(image, points):
    """Snap only a shared segment interface with a consistent colour step across the bar."""
    height, width = image.shape[:2]
    groups = {}
    for point in points:
        x = parse_ratio(point.get("position_x_ratio"))
        if x is not None and 0 < x < 1:
            groups.setdefault((point.get("category"), round(x*width/3)), []).append(point)
    refined = set()
    for (_, xbin), group in groups.items():
        x = round(3*xbin)
        if len(group) < 2 or x < 5 or x+5 >= width:
            continue
        for lower in group:
            end = parse_ratio(lower.get("position_y_ratio"))
            if end is None or lower.get("review_status") != "ok":
                continue
            upper = [p for p in group if p is not lower and p.get("review_status")=="ok"
                     and (start:=parse_ratio(p.get("segment_start_ratio"))) is not None and abs(start-end)*height<=3]
            if len(upper)!=1:
                continue
            r = round(end*height)
            radius = max(3, min(18,round(height*.018)))
            hits=[]
            for column in range(x-4,x+5):
                profile=image[:,column].astype(float)
                lo,hi=max(3,r-radius),min(height-3,r+radius+1)
                if lo>=hi:
                    break
                strength=np.linalg.norm(profile[lo:hi]-profile[lo-1:hi-1],axis=1)
                y=lo+int(np.argmax(strength))
                if strength.max()>=18 and np.linalg.norm(profile[y:y+3].mean(axis=0)-profile[y-3:y].mean(axis=0))>=30:
                    hits.append(y)
            if len(hits)>=8 and np.ptp(hits)<=2:
                ratio=round((float(np.median(hits))-.5)/height,7)
                lower.setdefault("vlm_position_y_ratio",end)
                lower["position_y_ratio"]=lower["cv_position_y_ratio"]=ratio
                upper[0].setdefault("vlm_segment_start_ratio",upper[0]["segment_start_ratio"])
                upper[0]["segment_start_ratio"]=ratio
                refined.update([id(lower),id(upper[0])])
    return len(refined)


def aligned_horizontal_strips(image, axis, points):
    """Locate coloured, outlined horizontal rows sharing one origin in a narrow multi-panel strip."""
    h,w=image.shape[:2]
    if h<3*w or len(points)<16 or axis.get("scale")!="linear":
        return 0
    ticks=sorted((x for t in axis.get("ticks",[]) if (x:=parse_ratio(t.get("x_ratio"))) is not None))
    if len(ticks)<2:
        return 0
    known=[(i,y*h) for i,p in enumerate(points) if (y:=parse_ratio(p.get("position_y_ratio"))) is not None]
    if len(known)<max(8,len(points)//2):
        return 0
    ids,ys=np.array(known).T
    pitch,top=np.polyfit(ids,ys,1)
    if pitch<6 or np.max(abs(ys-(ids*pitch+top)))>.32*pitch:
        return 0
    hsv=cv2.cvtColor(image,cv2.COLOR_BGR2HSV)
    mask=((hsv[:,:,1]>=23)&(hsv[:,:,2]>85)).astype("uint8")
    rects=defaultdict(list)
    gray=cv2.cvtColor(image,cv2.COLOR_BGR2GRAY)
    for x,y,width,height,_ in cv2.connectedComponentsWithStats(mask)[2][1:]:
        if not (.45*pitch<height<1.1*pitch and abs(x-w*ticks[0])<=max(4,w*.015) and width>=3):
            continue
        center=y+(height-1)/2
        i=round((center-top)/pitch)
        if not 0<=i<len(points) or abs(center-(top+i*pitch))>.32*pitch:
            continue
        row=gray[round(center),x+width:min(w,x+width+8)]
        if len(row)<2 or row.min()>100:
            continue
        rects[i].append(((x+width+int(np.argmin(row)))/w,center/h))
    if len(rects)<.8*len(points) or any(len(rs)!=1 for rs in rects.values()):
        return 0
    refined = 0
    for i,(p,) in rects.items():
        point=points[i]
        if point.get("category") in ("","未知",None) or point.get("value_source")=="printed_label":
            continue
        point.setdefault("vlm_position_x_ratio",point.get("position_x_ratio"))
        point.update(cv_position_x_ratio=round(p[0],7),position_x_ratio=round(p[0],7),
                     position_y_ratio=round(p[1],7),value_source="axis_position",review_status="ok")
        refined += 1
    return refined


def _outline_profile(image, x, tip, base, radius):
    """Measure both sides of an outlined bar, using its lighter unobscured body rows."""
    left, right = max(0, x-radius), min(image.shape[1], x+radius+1)
    start = int(tip + max(2, (base-tip)*.2))
    if base-start < 4 or right-left < 13 or min(x-left, right-1-x) < 5:
        return None
    band = np.percentile(image[start:base, left:right], 80, axis=0)
    paper = np.minimum(band[:2].mean(axis=0), band[-2:].mean(axis=0))
    channel = int(np.argmax(paper - np.percentile(band, 15, axis=0)))
    profile = band[:,channel]
    mid = x-left
    fill = np.percentile(profile[mid-2:mid+3], 75)
    walls = []
    for side in (profile[:mid+1], profile[mid:][::-1]):
        peak = int(np.argmin(side))
        rim = side[peak]
        if peak < 2 or peak > len(side)-3 or paper[channel]-rim < 65 or fill-rim < 35:
            return None
        # Interpolate the paper-to-ink and ink-to-fill half-contrast crossings.
        outer = np.flatnonzero(side[:peak] > (paper[channel]+rim)/2)
        inner = np.flatnonzero(side[peak+1:] >= (fill+rim)/2)
        if not len(outer) or not len(inner):
            return None
        a, b = outer[-1], peak+inner[0]+1
        outer_x = a + (side[a]-(paper[channel]+rim)/2)/(side[a]-side[a+1])
        inner_x = b-1 + ((fill+rim)/2-side[b-1])/(side[b]-side[b-1])
        walls.append((inner_x-outer_x, outer_x, rim))
    widths = [v[0] for v in walls]
    if min(widths)<2 or max(widths)>min(widths)*1.5:
        return None
    bounds = [left+walls[0][1]-x, right-1-walls[1][1]-x]
    return np.array([np.mean(widths), *bounds, np.mean([v[2] for v in walls]), paper[channel], channel])


def _center_visible_outline(image, point, x, tip, base, profile):
    """Read both edges of the top stroke in this bar's own ink channel."""
    stroke, left, right, rim, paper, channel = profile
    a, b = round(x+left+stroke), round(x+right-stroke)
    start = max(0, int(tip-1.5*stroke))
    stop = min(base, round(tip+3*stroke))
    if b-a < 5 or stop-start < stroke:
        return
    band = image[start:stop, :, int(channel)].astype(float)
    inner = np.quantile(band[:, a:b+1], .8, axis=1)
    shoulders = [round(x+left+.5*stroke), round(x+right-.5*stroke)]
    wall = band[:, shoulders].max(axis=1) <= (paper+rim)/2
    dark = inner <= rim+.24*(paper-rim)
    centers = []
    for run in _runs(dark & wall):
        first, last = int(run[0]), int(run[-1])
        below = slice(last+1, last+1+max(2, round(.4*stroke)))
        if (first == 0 or below.stop > len(inner) or abs(first+start-tip) > stroke or
                not .45*stroke <= len(run) <= 1.6*stroke or
                not np.all(wall[below]) or not np.all(~dark[below])):
            continue
        centers.append(start+(first+last)/2)
    if len(centers) == 1:
        ratio = round(centers[0]/image.shape[0], 7)
        point["position_y_ratio"] = point["cv_position_y_ratio"] = ratio
        point["note"] = "；".join(filter(None, (point.get("note"), "按本柱顶边的上下两侧取描边中心。")))


def refine_outline_centers(image, points, frame):
    """Locate the centerline of a printed cap even when markers cover its interior."""
    h, w = image.shape[:2]
    base = int(frame["y_baseline_top"])
    groups = {}
    centers = []
    for p in points:
        xr, yr = parse_ratio(p.get("position_x_ratio")), parse_ratio(p.get("cv_position_y_ratio"))
        if (xr is None or not 0 < xr < 1 or yr is None or not 0 <= yr <= 1
                or p.get("value_source") != "axis_position"):
            return
        x = round(xr*w)
        centers.append(x)
        groups.setdefault(p.get("series"), []).append((p,x,yr*h))
    if len(set(centers))!=len(points):
        return
    for bars in groups.values():
        if len(bars)<3:
            continue
        profiles = []
        for point,x,tip in bars:
            radius = int(.5*min(abs(x-other) for other in centers if other!=x))
            profile = _outline_profile(image,x,tip,base,radius)
            if profile is not None:
                if len(groups) == 1:
                    _center_visible_outline(image, point, x, tip, base, profile)
                else:
                    profiles.append(profile)
        if len(profiles)<2:
            continue
        stroke, left, right, rim, paper, channel = np.median(profiles,axis=0)
        if (len({p[-1] for p in profiles})!=1 or np.ptp([p[0] for p in profiles])>.45*stroke
                or max(np.ptp([p[i] for p in profiles]) for i in (1,2)) > max(2,stroke*.65)):
            continue
        for p,x,tip in bars:
            a,b = round(x+left+.5*stroke),round(x+right-.5*stroke)
            start,stop = max(1, int(tip-2.5*stroke)),min(base, int(tip+5*stroke)+1)
            if a<1 or b>=w-1 or b-a<4 or stop-start<4:
                continue
            ink = (paper-image[start-1:stop,a:b+1,int(channel)].astype(float))/(paper-rim)
            # A marker can obscure the middle. Require both sidewalls and a
            # nearly full-width top stroke, continuously for half a pen width.
            shoulders = np.minimum(ink[:,:2].mean(axis=1),ink[:,-2:].mean(axis=1))
            strength = np.minimum(np.quantile(ink,.20,axis=1), shoulders)
            length = max(2,round(.55*stroke))
            run = None
            for candidate in _runs(strength>=.5):
                k = candidate[0]
                if k==0 or len(candidate)<length:
                    continue
                head = shoulders[k:k+round(2.5*stroke)] >= .4
                if np.mean(head)>=.85 and not np.any(~head[:-1] & ~head[1:]):
                    run = candidate
                    break
            if run is None:
                continue
            k = run[0]
            outer = start-2+k + (.5-strength[k-1])/(strength[k]-strength[k-1])
            cap = outer+stroke/2
            if abs(cap-tip)>3*stroke or cap>=base:
                continue
            p["cv_position_y_ratio"] = p["position_y_ratio"] = round(cap/h,7)
            p["outline_stroke_px"] = round(float(stroke),3)
            p["note"] = "；".join(filter(None, (p.get("note"),
                f"按同系列两侧柱壁测得的描边宽度 {stroke:.1f} 像素，取柱顶线中心 y={cap/h:.4f}")))


def _groups(mask, horizontal, count):
    size = max(3, min(9, (min(mask.shape) // 150) | 1))
    opened = cv2.morphologyEx(mask.astype("uint8"), cv2.MORPH_OPEN, np.ones((size, size), np.uint8))
    _, _, stats, _ = cv2.connectedComponentsWithStats(opened)
    rects = []
    for x, y, w, h, area in stats[1:]:
        if min(w, h) < max(4, size) or area < .78 * w * h:
            continue
        # category center, body thickness, origin, endpoint
        rects.append((y+(h-1)/2, h, x, x+w) if horizontal else (x+(w-1)/2, w, y+h, y))
    rects.sort(key=lambda r: r[2])
    for group in np.split(np.asarray(rects), [i for i in range(1,len(rects))
                                              if rects[i][2]-rects[i-1][2] > 3]):
        if len(group) < count or len(group) > 3*count:
            continue
        for thickness in np.unique(group[:,1]):
            subset = group[(group[:,1] >= thickness) & (group[:,1] <= thickness*1.28+1)]
            if len(subset) != count or np.ptp(subset[:,2]) > 4:
                continue
            subset = subset[np.argsort(subset[:,0])]
            pitch = np.diff(subset[:,0])
            if min(pitch) < max(subset[:,1])*.94 or max(pitch) > 2.3*np.median(pitch):
                continue
            yield subset
            break


def _label_fit(words, horizontal, group, ticks, dim, label_margin=0):
    """Match physical OCR labels to model tick values at the rectangle baseline."""
    origin = np.median(group[:,2])
    boundary = (group[-1,0]+group[-1,1]/2 if horizontal else group[0,0]-group[0,1]/2)
    thickness = np.median(group[:,1])
    lo, hi = sorted([origin, (max if horizontal else min)(group[:,3])])
    labels = []
    for value, x, y in words:
        pos, offset = (x, y-boundary) if horizontal else (y, boundary-x)
        if (value in ticks and 0 <= offset <= max(45,2.8*thickness,label_margin) and
                lo-.15*dim <= pos <= hi+.15*dim and value >= 0):
            labels.append((value,pos,offset))
    best = {}
    for a,b in combinations(labels,2):
        if a[0]==b[0] or abs(a[1]-b[1]) < .08*dim or abs(a[2]-b[2]) > max(12,.4*thickness):
            continue
        step=(b[1]-a[1])/(b[0]-a[0])
        if (step>0) != horizontal or abs(a[1]-a[0]*step-origin)>max(4,dim*.008):
            continue
        fit={v:pos for v,pos,offset in labels if abs(offset-a[2]) < max(15,.5*thickness)
             and abs(pos-(origin+step*v)) <= max(4,.006*dim)}
        if len(fit) <= len(best):
            continue
        best = fit
    if len(best) < 2 or 0 not in ticks:
        return None
    best[0] = float(origin)
    values = sorted(best)
    slope,intercept=np.polyfit(values,[best[v] for v in values],1)
    if max(abs(slope*v+intercept-p) for v,p in best.items()) > max(3,.004*dim):
        return None
    return sorted(best.items())


def _touching_color_bars(image, ordered, ticks):
    """Separate touching bars by fill hue, requiring repeated series and a printed scale."""
    series = [p.get("series") for p in ordered]
    names = list(dict.fromkeys(series))
    if not 2 <= len(names) <= 5 or not all(names) or len(series) < 3*len(names):
        return None
    if series != names * (len(series)//len(names)) or min(ticks) != 0:
        return None
    h, w = image.shape[:2]
    hue, saturation, value = cv2.split(cv2.cvtColor(image, cv2.COLOR_BGR2HSV))
    colorful = (saturation > 90) & (value > 55)
    counts = np.bincount(hue[colorful], minlength=180)
    centers = np.array([float(p.get("vlm_position_x_ratio", p["position_x_ratio"]))*w for p in ordered])
    interior = (centers > .005*w) & (centers < .995*w)
    if interior.sum() < max(4, .65*len(ordered)) or min(np.diff(centers[interior])) <= 0:
        return None
    peaks, groups = [], {}
    per_series = len(series)//len(names)
    for peak in np.argsort(-counts):
        if counts[peak] < max(80, .0002*w*h) or len(peaks) >= 10:
            break
        if any(min(abs(peak-p),180-abs(peak-p)) <= 8 for p in peaks):
            continue
        peaks.append(peak)
        delta = np.abs(hue.astype(np.int16) - peak)
        mask = colorful & (np.minimum(delta, 180-delta) <= 6)
        for rects in _groups(mask, False, per_series):
            if np.median(rects[:, 2]-rects[:, 3]) < 1.5*np.median(rects[:, 1]):
                continue
            if abs(np.median(rects[:, 2])/h - ticks[0]) > .18:
                continue
            groups.setdefault(peak, []).append(rects)
    if len(groups) != len(names) or any(len(options) != 1 for options in groups.values()):
        return None
    rows = sorted((opts[0] for opts in groups.values()), key=lambda r: r[0,0])
    rects = np.stack(rows, axis=1).reshape(-1,4)
    if min(np.diff(rects[:,0])) <= 0 or np.ptp(rects[:,2]) > 4:
        return None
    # Model hints may be clipped at the edge of the crop. Verify the ordering
    # and affine scale on the unclipped part, then validate the clipped tail.
    slope, intercept = np.polyfit(rects[interior,0], centers[interior], 1)
    predicted = np.clip(slope*rects[:,0]+intercept, 0, w)
    pitch = np.median(np.diff(rows[0][:,0]))
    if not .55 <= slope <= 1.8 or max(abs(predicted-centers)) > .4*pitch:
        return None
    # Each cluster must exhibit the same series order, offsets and bar widths.
    offsets = np.stack([r[:,0]-rows[0][:,0] for r in rows])
    width = np.median(rects[:,1])
    if max(np.ptp(offsets, axis=1)) > .45*width or np.ptp(rects[:,1]) > .5*width:
        return None
    words = _numbers(image)
    margin = max(.06*w, 3*width)
    left = rects[0,0] - rects[0,1]/2
    if not any(v == 0 and 0 < left-x < margin and abs(y-rects[0,2]) <= max(4,.006*h)
               for v,x,y in words):
        return None
    fit = _label_fit(words, False, rects, ticks, h, label_margin=margin)
    if not fit or len(fit) < 3:
        return None
    return rects, fit


def _physical_tick_fit(words, rects, axis, ticks, frame, h):
    """Tie numeric OCR to actual tick stubs, including scales with minor ticks or nonzero origins."""
    marks=np.asarray(frame.get("tick_ys",[]),dtype=float)
    if len(marks)<3 or min(np.diff(marks))<3:
        return None
    origin=parse_number(axis.get("baseline_value"))
    if origin not in ticks or origin!=min(ticks) or abs(frame["y_baseline"]-marks[-1])>5:
        return None
    spine=frame["x_spine"]
    width=np.median(rects[:,1])
    if rects[0,0]<spine or abs(np.median(rects[:,2])-marks[-1])>max(12,.02*h):
        return None
    anchors={origin:marks[-1]}
    for v,x,y in words:
        if v not in ticks or not 0<spine-x<max(55,3*width):
            continue
        nearest=marks[np.argmin(abs(marks-y))]
        if abs(nearest-y)<=max(4,.008*h):
            if v in anchors and anchors[v]!=nearest:
                return None
            anchors[v]=nearest
    if len(anchors)<2:
        return None
    slope,intercept=np.polyfit(list(anchors),list(anchors.values()),1)
    if slope>=0 or max(abs(slope*v+intercept-y) for v,y in anchors.items())>max(3,.004*h):
        return None
    fit=[]
    for v in sorted(ticks):
        prediction=slope*v+intercept
        near=marks[abs(marks-prediction)<=max(3,.004*h)]
        if len(near)!=1:
            return None
        fit.append((v,float(near[0])))
    if len(anchors)==2 and (len(fit)<3 or np.ptp(np.diff(marks))>max(2,.04*np.median(np.diff(marks)))):
        return None
    return fit


def _ocr_words(image):
    from ..ocr_engine import recognize
    try:
        records, _ = recognize(image)
    except (ImportError, OSError, RuntimeError):
        return []
    return [(text.strip(), *map(float, np.mean(box,axis=0))) for box,text,confidence in records or []
            if confidence >= .82]


def _numeric_words(words):
    return [(float(token.replace(",", "")), x, y) for s, x, y in words
            if re.fullmatch(r"-?(?:\d+|\d{1,3}(?:,\d{3})+)(?:\.\d+)?",
                            token := s.replace("−", "-").removesuffix("%"))]


def _numbers(image):
    return _numeric_words(_ocr_words(image))


def framed_horizontal_ticks(image, axis, points):
    """Confirm labeled grid lines and the right frame before extending one tick."""
    ticks = sorted((t for t in axis.get("ticks", []) if isinstance(t, dict)
                    and parse_number(t.get("value")) is not None and parse_ratio(t.get("x_ratio")) is not None),
                   key=lambda t: parse_ratio(t["x_ratio"]))
    h, w = image.shape[:2]
    rows = sorted(float(p["position_y_ratio"]) * h for p in points)
    if len(rows) < 4 or len(ticks) < 3 or parse_number(ticks[0]["value"]) != 0:
        return None
    lo, hi = round(rows[0]), round(rows[-1])
    if not 0 <= lo < hi < h or hi-lo < h*.15:
        return None
    gray = cv2.cvtColor(image[lo:hi+1], cv2.COLOR_BGR2GRAY).astype(float)
    radius = max(3, round(w*.004))
    # A grid line has lighter background on both sides along the same rows.
    score = np.zeros(w)
    neighbors = np.minimum(gray[:, :-2*radius], gray[:, 2*radius:])
    score[radius:-radius] = ((neighbors-gray[:, radius:-radius]) > 22).mean(axis=0)
    tick_x = []
    region = np.flatnonzero(score > .28)
    for tick in ticks:
        guess = round(parse_ratio(tick["x_ratio"])*w)
        near = region[abs(region-guess) <= radius*2]
        if not len(near) or np.ptp(near) > radius*2:
            return None
        tick_x.append(float(np.median(near)))
    distances = np.diff(tick_x)
    step = np.median(distances)
    values = np.array([parse_number(t["value"]) for t in ticks])
    increments = np.diff(values)
    if (step < 10 or np.max(abs(distances-step)) > .03*step or increments[0] <= 0
            or not np.allclose(increments, increments[0])):
        return None
    # Some printed labels are right-aligned. Require consistent label offsets.
    words = _numbers(image)
    offsets = []
    for tick, px in zip(ticks, tick_x):
        labels = [x-px for value, x, y in words if value == parse_number(tick["value"])
                  and hi < y < hi+max(.09*h, 24) and abs(x-px) < .18*step]
        if len(labels) == 1:
            offsets.extend(labels)
    if len(offsets) < 3 or np.ptp(offsets) > max(.04*step, 4):
        return None
    frame = np.flatnonzero((score > .85) & (np.arange(w) > tick_x[-1]+radius))
    if not len(frame) or np.ptp(frame) > 2*radius or frame[0]-tick_x[-1] > step:
        return None
    return list(zip(ticks, tick_x)), float(np.median(frame))


def correct_diagonal_category_labels(image, points, baseline):
    """Remove neighbouring label text only when the printed tick independently confirms it."""
    from ..ocr_engine import recognize

    ordered = sorted(points, key=lambda p: p["position_x_ratio"])
    names = [str(p.get("category") or "").split() for p in ordered]
    folded = [tuple(w.casefold() for w in name) for name in names]
    suspects = {i for i, name in enumerate(folded) if len(name) >= 3 and
                any(name[-1] in neighbour for neighbour in folded[max(0, i-1):i] + folded[i+1:i+2])}
    if not suspects or len(set(folded)) != len(points):
        return {}
    height, width = image.shape[:2]
    centers = np.array([p["position_x_ratio"] * width for p in ordered])
    pitch = float(np.median(np.diff(centers)))
    start = int(baseline) + max(2, round(.07*pitch))
    if pitch < 8 or height - start < 2*pitch or min(np.diff(centers)) < .7*pitch:
        return {}
    strip = image[start:]
    h, w = strip.shape[:2]
    matrix = cv2.getRotationMatrix2D((w/2, h/2), -50, 1)
    size = np.ceil(np.abs(matrix[:, :2]) @ [w, h]).astype(int)
    matrix[:, 2] += (size - [w, h])/2
    rotated = cv2.warpAffine(strip, matrix, tuple(size), borderValue=(255, 255, 255))
    try:
        records, _ = recognize(rotated)
    except (ImportError, OSError, RuntimeError):
        return {}
    inverse = cv2.invertAffineTransform(matrix)
    by_index = {}
    for box, text, confidence in records or []:
        if confidence < .90:
            continue
        corners = cv2.transform(np.asarray([box], dtype=float), inverse)[0]
        x, y = corners[[1, 2]].mean(axis=0)
        i = int(np.argmin(abs(centers-x)))
        if abs(centers[i]-x) <= .42*pitch and -.12*pitch <= y <= .55*pitch:
            # Clipped labels may corroborate an existing name but cannot shorten it.
            complete = corners[:, 0].min() > 1 and corners[:, 1].max() < h-2
            by_index.setdefault(i, []).append((text.strip(), complete))
    verified = {i: items[0] for i, items in by_index.items() if len(items) == 1}
    def compact(text):
        return "".join(text.casefold().split()).rstrip("'’")
    if sum(compact(text) == "".join(folded[i]) for i, (text, _) in verified.items()) < .75*len(points):
        return {}
    changes = {}
    for i in suspects & verified.keys():
        text, complete = verified[i]
        words = tuple(text.casefold().split())
        if complete and words == folded[i][:-1] and words not in folded:
            point = ordered[i]
            changes[point["category"]] = text
            point["vlm_category"] = point["category"]
            point["category"] = text
    return changes


def vertical_facets(image,payload):
    points = payload["points"]
    # Stacked panels can put their title in either dimension of the model schema.
    for group_key, label_key in (("series","category"),("category","series")):
        sets={}
        for p in points:
            sets.setdefault(p.get(group_key),[]).append(p)
        if not 2<=len(sets)<=6 or not all(sets):
            continue
        count=len(next(iter(sets.values())))
        if not 3<=count<=18 or any(len(ps)!=count for ps in sets.values()):
            continue
        groups=sorted(sets.items(),key=lambda item:np.median([parse_ratio(p.get("position_y_ratio")) for p in item[1]]))
        names=[p.get(label_key) for p in groups[0][1]]
        if len(set(names))!=count or any([p.get(label_key) for p in ps]!=names for _,ps in groups):
            continue
        break
    else:
        return False
    if any(p.get("value_source")!="axis_position" or p.get("printed_value") is not None
           or parse_ratio(p.get("position_x_ratio")) is None for p in points):
        return False
    h,w=image.shape[:2]
    mask=cv2.cvtColor(image,cv2.COLOR_BGR2HSV)[:,:,1]>70
    rects=sorted(_groups(mask,False,count),key=lambda rs:np.median(rs[:,2]))
    if len(rects)!=len(groups) or any(a[0,2]>=min(b[:,3]) for a,b in zip(rects,rects[1:])):
        return False
    words=_numbers(image)
    axes={}
    updates=[]
    for (key,ps),rs in zip(groups,rects):
        top=min(rs[:,3])
        base=float(np.median(rs[:,2]))
        pitch=float(np.median(np.diff(rs[:,0])))
        if any(abs(parse_ratio(p["position_x_ratio"])*w-c)>.75*pitch for p,c in zip(ps,rs[:,0])):
            return False
        near=[(v,x,y) for v,x,y in words if top-.40*(base-top)<=y<=base+.07*(base-top)]
        fit=_label_fit(near,False,rs,{v for v,_,_ in near},h)
        if not fit or len(fit)<3:
            return False
        axes[key]={"scale":"linear","baseline_value":0,"label":str(payload.get("y_label") or key),
                   "axis_id":key,"ticks":[{"value":v,"y_ratio":round(y/h,7)} for v,y in fit]}
        updates.extend((p,key,c,y,fit) for p,(c,_,_,y) in zip(ps,rs))
    payload["y_axes"]=axes
    for p,key,c,y,fit in updates:
        p.setdefault("vlm_position_x_ratio",p.get("position_x_ratio"))
        p.setdefault("vlm_position_y_ratio",p.get("position_y_ratio"))
        p.update(axis_id=key,position_x_ratio=round(float(c)/w,7),position_y_ratio=round(float(y)/h,7),
                 cv_position_y_ratio=round(float(y)/h,7),
                 rectangle_axis_verified=abs(y-fit[-1][1])<=abs(fit[-1][1]-fit[-2][1]))
    return True


def _runs(mask):
    indices = np.flatnonzero(mask)
    return np.split(indices, np.flatnonzero(np.diff(indices)>1)+1) if indices.size else []


def titled_grid(image):
    """Split a two-by-two bar panel only where four related axis titles and clear gutters agree."""
    h,w=image.shape[:2]
    if w<h or min(h,w)<180:
        return []
    words=_ocr_words(image)
    headers=[]
    for title,x,y in words:
        compact=re.sub(r"\s+","",title).casefold()
        match=re.fullmatch(r"(?:number|count)of[a-z]{2,28}per([a-z]{2,18})",compact)
        if match:
            headers.append((x,y,title,match[1]))
    if len(headers)!=4 or len({r[3] for r in headers})!=1 or len({r[2] for r in headers})!=4:
        return []
    by_y=sorted(headers,key=lambda r:r[1])
    top=sorted(by_y[:2])
    bottom=sorted(by_y[2:])
    if (any(abs(a[0]-b[0])>.07*w for a,b in zip(top,bottom)) or
            any(abs(r[0][1]-r[1][1])>.035*h or r[1][0]-r[0][0]<.25*w for r in (top,bottom)) or
            bottom[0][1]-top[0][1]<.26*h):
        return []
    dark=cv2.cvtColor(image,cv2.COLOR_BGR2GRAY)<185
    def gutter(density, lower, upper, expected):
        runs=[r+lower for r in _runs(density[lower:upper]<=1) if len(r)>=3]
        if not runs:
            return None
        chosen=min(runs,key=lambda r:abs(np.mean(r)-expected))
        return int(np.mean(chosen))
    midx=gutter(dark.sum(axis=0),int(.40*w),int(.60*w),w/2)
    yb=min(item[1] for item in bottom)
    midy=gutter(dark.sum(axis=1),max(0,int(yb-.15*h)),int(yb-.01*h),yb-.04*h)
    if midx is None or midy is None:
        return []
    return [(title,(l,t,r,b)) for (x,y,title,_),(l,t,r,b) in zip(top+bottom,[
        (0,0,midx,midy),(midx,0,w,midy),(0,midy,midx,h),(midx,midy,w,h)]) if l<x<r and t<y<b]


def _diagonal_labels(image, y0, y1):
    """Return tick centers in original image coordinates after deskewing the label strip."""
    strip = image[y0:y1]
    h, w = strip.shape[:2]
    transform = cv2.getRotationMatrix2D((w/2,h/2),45,1)
    size = (int(np.ceil((w+h)/np.sqrt(2))),)*2
    transform[:,2] += [(size[0]-w)/2,(size[1]-h)/2]
    rotated = cv2.warpAffine(strip,transform,size,borderValue=(255,255,255))
    inverse = cv2.invertAffineTransform(transform)
    return [(v,*(inverse @ [x,y,1]+[0,y0])) for v,x,y in _numbers(rotated)]


def complete_survey_slots(image, payload):
    """Recover visually empty slots in a regular, zero-based grouped response chart."""
    categories = payload.get("categories") or []
    series = payload.get("series") or [r.get("series") for r in payload.get("legend") or [] if isinstance(r,dict)]
    if (payload.get("chart_type") not in ("grouped_bar","bar") or not 3<=len(categories)<=20
            or not isinstance(categories,list) or not isinstance(series,list)
            or not all(isinstance(c,str) for c in categories+series) or len(set(categories))!=len(categories)
            or {re.sub(r"[\s-]","",s.casefold()) for s in series}!={"presurvey","postsurvey"} or len(series)!=2):
        return
    axis=payload.get("y_axis") or {}
    ticks=[(parse_number(t.get("value")),parse_ratio(t.get("y_ratio"))) for t in axis.get("ticks",[]) if isinstance(t,dict)]
    if (axis.get("scale")!="linear" or payload.get("y_axes") or len(ticks)<3 or
            any(v is None or y is None or v<0 for v,y in ticks) or parse_number(axis.get("baseline_value"))!=0):
        return
    zeros=[y for v,y in ticks if v==0]
    if len(zeros)!=1 or not any(v==100 for v,y in ticks):
        return
    points=payload["points"]
    observed={(p.get("category"),p.get("series")):p for p in points}
    if len(observed)!=len(points) or any(c not in categories or s not in series for c,s in observed):
        return
    h,w=image.shape[:2]
    gray=cv2.cvtColor(image,cv2.COLOR_BGR2GRAY)
    design=[]
    coords=[]
    for (c,s),p in observed.items():
        x=parse_ratio(p.get("position_x_ratio"))
        if x is not None and p.get("review_status")=="ok":
            design.append([1,categories.index(c),series.index(s)])
            coords.append(x*w)
    if len(coords)<4 or any(sum(row[2]==i for row in design)<2 for i in (0,1)):
        return
    (origin,pitch,offset),_,rank,_=np.linalg.lstsq(design,coords,rcond=None)
    if (rank!=3 or pitch<12 or not .15*pitch<=abs(offset)<=.55*pitch
            or max(abs(np.dot(design,[origin,pitch,offset])-coords))>max(2,.055*pitch)):
        return
    base=round(zeros[0]*h)
    for i,c in enumerate(categories):
        for j,s in enumerate(series):
            p=observed.get((c,s))
            if p is not None and (p.get("printed_value") is not None or
                    p.get("review_status")=="ok" and parse_ratio(p.get("position_y_ratio")) is not None):
                continue
            if p is None:
                p=dict(category=c,series=s,value_source="unknown",confidence="low",review_status="review",
                       note="该选项与系列已列出，尚未确认柱端")
                points.append(p)
            x=int(round(origin+pitch*i+offset*j))
            radius=max(3,int(abs(offset)*.49))
            delta=max(3,round(.008*h))
            if x-radius<0 or x+radius>=w or base-delta<1 or base+delta>=h:
                continue
            feet=np.flatnonzero((gray[base-delta:base+delta+1,x-radius:x+radius+1]<150).mean(axis=1)>.93)
            if not len(feet) or np.max(np.diff(feet),initial=0)>1:
                continue
            above=base-delta+int(feet[0])
            strip=gray[max(0,above-max(5,radius)):above-1,x-radius:x+radius+1]
            if not strip.size or np.any((strip<220).mean(axis=0)>.15):
                continue
            p.update(position_x_ratio=round(x/w,7),position_y_ratio=zeros[0],value_source="axis_position",
                     review_status="ok",confidence="medium",note="同组柱中心间距与零刻度经像素核验，槽位内未见柱体；按图像分辨率估读为零")


def horizontal_facets(image, payload):
    """Measure adjacent panels only after matching their titles, physical ticks and label order."""
    points = payload["points"]
    sets = {}
    for p in points:
        sets.setdefault(p.get("series"),[]).append(p)
    if not 3<=len(sets)<=6 or not all(isinstance(k,str) and k for k in sets):
        return False
    labels = [p["category"] for p in next(iter(sets.values()))]
    if (not 3<=len(labels)<=30 or len(set(labels))!=len(labels) or
            any([p["category"] for p in ps]!=labels for ps in sets.values())):
        return False
    if any(p.get("value_source") not in ("axis_position","unknown") or p.get("printed_value") is not None or
           parse_ratio(p.get("position_y_ratio")) is None for p in points):
        return False
    gray=cv2.cvtColor(image,cv2.COLOR_BGR2GRAY)
    h,w=gray.shape
    # Look for one horizontal baseline per facet, all on the same row.
    minimum = w/(len(sets)*3)
    rails = None
    for y in range(int(.95*h),int(.4*h),-1):
        runs=[r for r in _runs(gray[y]<155) if len(r)>minimum]
        if len(runs)==len(sets) and max(map(len,runs))<=1.12*min(map(len,runs)):
            rails=[(int(r[0]),int(r[-1])+1) for r in runs]
            break
    if not rails:
        return False
    text=_ocr_words(image)
    names=[]
    for left,right in rails:
        titles={s for s,x,cy in text if s in sets and left<x<right and cy<y}
        if len(titles)!=1:
            return False
        names.append(titles.pop())
    if len(set(names))!=len(sets):
        return False
    numeric=_diagonal_labels(image,y+1,min(h,y+max(48,int(.18*h))))
    axes, windows = {}, []
    for (left,right),name in zip(rails,names):
        stubs = np.sum(gray[y+1:min(h,y+max(6,h//63)),left:right]<160,axis=0)
        marks=[left+float(np.mean(r)) for r in _runs(stubs>=max(3,h//165)) if len(r)<(right-left)*.03]
        words=sorted((x,v) for v,x,cy in numeric if left-2<=x<right+.025*(right-left))
        fit=[]
        for x,v in words:
            nearby=[m for m in marks if abs(x-m)<.045*(right-left)]
            if len(nearby)==1:
                fit.append((v,nearby[0]))
        if (len(fit)<3 or fit[0][0]!=0 or len(set(m for _,m in fit))!=len(fit) or
                any(b[0]<=a[0] for a,b in zip(fit,fit[1:]))):
            return False
        slope,intercept=np.polyfit(*zip(*fit),1)
        if max(abs(m-(slope*v+intercept)) for v,m in fit)>max(2,.004*(right-left)):
            return False
        axes[name]={"scale":"linear","baseline_value":0,"label":payload.get("x_label") or name,"axis_id":name,
                    "ticks":[{"value":v,"x_ratio":round(m/w,7)} for v,m in fit]}
        windows.append((int(round(fit[0][1])),right))
    hints=np.median([[parse_ratio(p["position_y_ratio"])*h for p in sets[name]] for name in names],axis=0)
    pitch=float(np.median(np.diff(hints)))
    if pitch<8 or min(np.diff(hints))<.6*pitch or max(np.diff(hints))>1.4*pitch:
        return False
    # Locate each row independently from stable rectangular fills anchored at zero.
    visible={}
    for i,cy in enumerate(hints):
        bands=[]
        for origin,right in windows:
            line=(gray[:y,origin+2:min(right,origin+6)]<188).mean(axis=1)>.7
            bands.extend([(r[0]+r[-1])/2 for r in _runs(line)
                          if .38*pitch<=len(r)<=1.1*pitch and abs((r[0]+r[-1])/2-cy)<.47*pitch])
        if bands and max(bands)-min(bands)<.10*pitch:
            visible[i]=float(np.median(bands))
    if len(visible)<max(3,len(hints)-1):
        return False
    grid=np.polyfit(list(visible),list(visible.values()),1)
    if max(abs(np.polyval(grid,i)-m) for i,m in visible.items())>max(2,.04*pitch):
        return False
    updates=[]
    for name,(origin,right) in zip(names,windows):
        for i,p in enumerate(sets[name]):
            center=visible.get(i,float(np.polyval(grid,i)))
            half=max(2,int(.18*pitch))
            strip=gray[int(center)-half:int(center)+half+1,origin-2:right]
            runs=_runs(np.mean(strip<190,axis=0)>.86)
            attached=[r for r in runs if r[0]<=5]
            if len(attached)>1:
                return False
            end=origin-2+attached[0][-1]+1 if attached else None
            updates.append((p,name,center,end))
    payload["x_axes"]=axes
    for p,name,center,end in updates:
        p.setdefault("vlm_position_y_ratio",p["position_y_ratio"])
        p.setdefault("vlm_position_x_ratio",p.get("position_x_ratio"))
        p.update(axis_id=name,position_y_ratio=round(float(center)/h,7))
        origin=axes[name]["ticks"][0]["x_ratio"]
        if end is None or end/w-origin<=1/w:
            p.update(position_x_ratio=None,review_status="review",note="条形末端无法与零刻度在像素上分开",
                     category_anchor={"x":origin,"y":p["position_y_ratio"]})
        else:
            if p.get("value_source") == "unknown":
                # Preserve the review flag for an originally uncertain label.
                p["value_source"] = "axis_position"
            p.update(position_x_ratio=round(float(end)/w,7),cv_position_x_ratio=round(float(end)/w,7))
    return True


def repeated_horizontal_axes(image, payload):
    """Bind repeated category lists to independent plots with printed titles and ticks."""
    points=payload["points"]
    labels=[p.get("category") for p in points]
    count=len(set(labels))
    if (count<4 or len(points)!=2*count or labels[:count]!=labels[count:]
            or not all(labels) or len(set(labels[:count]))!=count):
        return False
    sets=[points[:count],points[count:]]
    h,w=image.shape[:2]
    rects=list(_groups(cv2.cvtColor(image,cv2.COLOR_BGR2GRAY)<185,True,count))
    if len(rects)!=2 or max(rects[0][:,3])>=min(rects[1][:,2]):
        return False
    words=_ocr_words(image)
    numbers=_numeric_words(words)
    axes={}
    assignments=[]
    for i,rs in enumerate(rects):
        left=float(np.median(rs[:,2]))
        right=float(max(rs[:,3]))
        bottom=rs[-1,0]+rs[-1,1]/2
        near=[(v,x,y) for v,x,y in numbers if left-8<=x<=right+.13*(right-left)
              and bottom<y<bottom+max(50,.13*h)]
        fit=_label_fit(near,True,rs,{v for v,_,_ in near},w)
        if not fit or len(fit)<3:
            return False
        tick_y=min(y for v,x,y in near if v in dict(fit))
        titles=[s for s,x,y in words if re.fullmatch(r"[a-zA-Z][a-zA-Z ._/-]{1,45}",s)
                and abs(x-(left+right)/2)<.24*(right-left) and tick_y+3<y<tick_y+.10*h]
        if len(titles)!=1 or titles[0] in axes:
            return False
        title=titles[0]
        matching=[ps for ps in sets if all(title in (p.get("axis_id"),p.get("series")) for p in ps)]
        ps=matching[0] if len(matching)==1 else sets[i]
        if not matching:
            side=r"左|left" if i==0 else r"右|right"
            if not all(re.search(side," ".join(str(p.get(k) or "") for k in ("axis_id","note")),re.I)
                       for p in ps):
                return False
        if any(p.get("value_source")!="axis_position" or p.get("confidence") not in ("high","medium")
               or parse_ratio(p.get("position_y_ratio")) is None for p in ps):
            return False
        if any(parse_ratio(b["position_y_ratio"])<=parse_ratio(a["position_y_ratio"]) for a,b in zip(ps,ps[1:])):
            return False
        axes[title]={"label":title,"axis_id":title,"scale":"linear","baseline_value":0,
                     "ticks":[{"value":v,"x_ratio":round(x/w,7)} for v,x in fit]}
        assignments.append((title,ps,rs))
    if assignments[0][1] is assignments[1][1]:
        return False
    payload["x_axes"]=axes
    payload["series"]=list(axes)
    for title,ps,rs in assignments:
        maximum=axes[title]["ticks"][-1]["x_ratio"]
        step=maximum-axes[title]["ticks"][-2]["x_ratio"]
        for p,(center,_,_,tip) in zip(ps,rs):
            p.setdefault("vlm_position_x_ratio",p.get("position_x_ratio"))
            p.setdefault("vlm_position_y_ratio",p["position_y_ratio"])
            p.update(axis_id=title,series=title,position_x_ratio=round(float(tip/w),7),
                     cv_position_x_ratio=round(float(tip/w),7),position_y_ratio=round(float(center/h),7),
                     rectangle_axis_verified=bool(maximum<tip/w<=maximum+step),review_status="ok")
    return True


def refine(image, groups, horizontal, physical_axis=None):
    h,w=image.shape[:2]
    dim, cross = (w,h) if horizontal else (h,w)
    coord, other = ("x","y") if horizontal else ("y","x")
    gray=cv2.cvtColor(image,cv2.COLOR_BGR2GRAY)
    masks=[gray < 72, gray < 185, cv2.cvtColor(image,cv2.COLOR_BGR2HSV)[:,:,1] > 55]
    if physical_axis and not horizontal and "y_baseline_top" in physical_axis:
        for mask in masks.copy():
            clipped=mask.copy()
            clipped[max(0,int(physical_axis["y_baseline_top"])-1):]=False
            masks.append(clipped)
    ocr=None
    refined=0
    for axis, points in groups:
        if axis.get("scale")!="linear" or not 2<=len(points)<=80:
            continue
        valkey="position_"+coord+"_ratio"
        catkey="position_"+other+"_ratio"
        ticks = {v:p for t in axis.get("ticks",[]) if isinstance(t,dict)
                 and (v:=parse_number(t.get("value"))) is not None
                 and (p:=parse_ratio(t.get(coord+"_ratio"))) is not None}
        if len(ticks)<2 or (min(ticks)!=0 and not physical_axis):
            continue
        if any(p.get("value_source")!="axis_position" or p.get("printed_value") is not None
               or parse_ratio(p.get(catkey)) is None or parse_ratio(p.get(valkey)) is None for p in points):
            continue
        ordered = sorted(points,key=lambda p:float(p.get("vlm_"+catkey,p[catkey])))
        hints=np.array([p.get("vlm_"+catkey,p[catkey]) for p in ordered],dtype=float)*cross
        values=np.array([p.get("vlm_"+valkey,p[valkey]) for p in ordered],dtype=float)*dim
        best=None
        separate_masks = masks if min(np.diff(hints)) > 0 else ()
        for mask in separate_masks:
            for rects in _groups(mask,horizontal,len(points)):
                centers,_,bases,tips=rects.T
                pitch=np.median(np.diff(centers))
                if (abs(np.median(bases)/dim-ticks[min(ticks)])>.34 or
                        max(abs(centers-hints)) > max(.14*cross,1.2*pitch)):
                    continue
                trend=np.polyfit(hints,centers,1)
                if not .45<trend[0]<1.65 or max(abs(np.polyval(trend,hints)-centers))>.35*pitch:
                    continue
                if ocr is None:
                    ocr=_numbers(image)
                physical_fit=(_physical_tick_fit(ocr,rects,axis,ticks,physical_axis,h)
                              if physical_axis and not horizontal else None)
                fit=physical_fit or (_label_fit(ocr,horizontal,rects,ticks,dim) if min(ticks)==0 else None)
                if fit is None:
                    continue
                if len(points)<5:
                    if len(fit)<3:
                        continue
                    # With just a pair, correspondence by trend is weak. Both
                    # visible ends must corroborate previously calibrated heights.
                    if max(abs(tips-np.asarray([float(p[valkey]) for p in ordered])*dim))>.034*dim:
                        continue
                # The reading must describe the same sequence of endpoints.
                # A row of equal stack totals cannot stand in for varying segments.
                if np.ptp(values)>.025*dim and np.ptp(tips) < .012*dim:
                    continue
                if np.ptp(tips) > .025*dim:
                    if np.ptp(values) < .006*dim or np.corrcoef(values,tips)[0,1]<.78:
                        continue
                if physical_fit:
                    rects=rects.copy()
                    for rect in rects:
                        center,thickness,base,tip=rect
                        l,r=int(center-.37*thickness),int(center+.37*thickness)+1
                        ink=mask[int(tip):int(base),l:r].mean(axis=1)>.84
                        body=next((run for run in _runs(ink) if len(run)>=3),None)
                        if body is not None:
                            rect[3]=tip+body[0]
                score = sum(abs(centers-hints))/cross + sum(abs((tips-tips.mean())/dim-(values-values.mean())/dim))
                if physical_fit:
                    score-=len(points)
                if best is None or score < best[0]:
                    best=(score,rects,fit,bool(physical_fit))
        if best is None and not horizontal:
            color_fit = _touching_color_bars(image, ordered, ticks)
            if color_fit is not None:
                best = (0, *color_fit, False)
        if best is None:
            continue
        _, rects, fit, validated_ticks = best
        physical_ticks = (physical_axis or {}).get("tick_ys",[])
        plot_top = None
        if validated_ticks:
            top=physical_axis.get("y_top_spine")
            if top is not None and 0<=fit[-1][1]-top<=abs(fit[-1][1]-fit[-2][1])+2:
                plot_top=top/dim
        if not horizontal and len(fit)>=3 and len(physical_ticks)>=3:
            slope, intercept = np.polyfit(*zip(*fit),1)
            step_value = fit[-1][0]-fit[-2][0]
            next_value = fit[-1][0]+step_value
            projected = slope*next_value+intercept
            near = [y for y in physical_ticks if abs(y-projected)<=max(4,.006*dim)]
            if len(near)==1 and np.allclose(np.diff([value for value,_ in fit]),step_value):
                # Require both the image model's printed tick and a physical stub.
                if next_value in ticks:
                    fit = [*fit,(next_value,near[0])]
                # Beyond the last printed label, the next unlabelled stub and
                # the spine still independently bound the plot. Do not invent a label.
                top = physical_axis.get("y_top_spine")
                if (top is not None and 0<=near[0]-top<=abs(slope*step_value)+2 and
                        all(any(abs(mark-pos)<=max(5,.008*dim) for mark in physical_ticks) for _,pos in fit)):
                    plot_top = top/dim
        axis["ticks"]=[{"value":v,coord+"_ratio":round(y/dim,7)} for v,y in fit]
        axis["baseline_value"]=fit[0][0]
        if plot_top is not None:
            axis["verified_plot_top_ratio"]=plot_top
        ratio_key=coord+"_ratio"
        for p,(center,_,base,tip) in zip(ordered,rects):
            p.setdefault("vlm_"+catkey,p[catkey])
            p.setdefault("vlm_"+valkey,p[valkey])
            p[catkey]=round(float(center/cross),7)
            p[valkey]=p["cv_"+valkey]=round(float(tip/dim),7)
            if plot_top is not None and plot_top<=p[valkey]:
                p["solid_bar_verified"]=True
            # An endpoint beyond the last label is bounded by one independently
            # measured tick interval. Keep the original printed ticks for display.
            last=axis["ticks"][-1][ratio_key]
            interval=abs(last-axis["ticks"][-2][ratio_key])
            p["rectangle_axis_verified"]=abs(p[valkey]-last)<=interval+1/dim
            if p.get("confidence") in ("medium","high"):
                p["review_status"]="ok"
            refined+=1
    return refined
