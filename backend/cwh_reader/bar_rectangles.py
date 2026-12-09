"""Verify complete rows of filled bars against printed tick labels on the same axis."""
import re
from itertools import combinations

import cv2
import numpy as np

from .units import parse_number, parse_ratio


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
    return [(float(token),x,y) for s,x,y in words
            if re.fullmatch(r"-?\d+(?:\.\d+)?", token:=s.replace("−","-").rstrip("%"))]


def _numbers(image):
    return _numeric_words(_ocr_words(image))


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
    if any(p.get("value_source")!="axis_position" or p.get("printed_value") is not None or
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
