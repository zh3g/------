import io
from openpyxl import Workbook

from backend import workbook_candidates as wc
from backend.bar_facet_evidence import proportion_rule
from backend.bar_source_layouts import verified_treatment_means


def workbook(rows):
    book = Workbook()
    for row in rows:
        book.active.append(row)
    stream = io.BytesIO()
    book.save(stream)
    return book.active, stream.getvalue()


def test_species_totals_require_separate_records_and_complete_category_coverage():
    headers = ["Data accession", "Species", "Number of cells"]
    rows = [headers, ["X", "Human retina", 30], ["X", "Human retina organoids", 40],
            ["Y", "Human retina", 20], ["Z", "Mouse", 10], ["Total", None, 100]]
    labels = ["Human", "Human Retina Organoids", "Mouse"]
    _, blob = workbook(rows)
    sheets = wc.inspect_workbook(blob, bar_labels=set(labels))
    rule, = wc._located_rules(sheets, labels, "", "Number of cells").values()
    _, result, complete = wc.extract_standard_rows(blob, rule, sheets)
    assert complete
    human = next(r for r in result if r["category"]=="Human")
    assert (human["value"], human["source_cell"]) == (50, "C2, C4")
    for bad in (rows[:3]+[rows[1]]+rows[3:], [headers]+rows[1:4]):
        _, blob = workbook(bad)
        assert not wc._located_rules(wc.inspect_workbook(blob,bar_labels=set(labels)),labels,"","Number of cells")


def test_survey_percent_links_one_phase_and_uses_same_question_total():
    _, blob = workbook([["Open House Post-Survey Results"],["How familiar are you?"],
                        ["Options","Responses"], ["Familiar – enough to describe",3],
                        ["Unfamiliar – cannot describe",1],["Total",4]])
    labels = ["Familiar","Unfamiliar"]
    sheets = wc.inspect_workbook(blob,bar_labels=set(labels+["Pre-Survey","Post-Survey"]))
    rule, = wc._located_rules(sheets, labels, "Response", "Response (%)").values()
    _, rows, ok = wc.extract_standard_rows(blob,rule,sheets)
    assert ok and [(r["series"],r["value"],r["source_cell"]) for r in rows] == [
        ("Post-Survey",75,"B4 / B6"),("Post-Survey",25,"B5 / B6")]


def test_facet_sample_evidence_uses_proportion_column_and_unique_identity():
    raw = [["Genotype","Property Analyzed","Age (days)","Proportion","n"],
           ["group A","Proportion with marker",1,.6,8],[None,"Proportion with marker",2,.4,12],
           ["group A","Mean length",1,None,16],[None,"Mean length",2,None,24]]
    labels = [dict(category="A",age="1",n=16),dict(category="A",age="2",n=24)]
    s,_ = workbook(raw)
    rule = proportion_rule(s,labels,"Proportion of cells with marker")
    assert [r["values"] for r in rule["locations"].values()] == [["D2"],["D3"]]
    assert [r["sample_cells"] for r in rule["locations"].values()] == [["E4"],["E5"]]
    s.append(["group B","Mean length",1,None,16])
    s.append([None,"Mean length",2,None,24])
    assert proportion_rule(s,labels,"Proportion of cells with marker") is None


def test_facet_sample_sizes_inside_selected_composite_panel(monkeypatch):
    from PIL import Image
    from backend.bar_facet_evidence import sample_labels
    from backend.cwh_reader import bar_rectangles

    image = io.BytesIO()
    Image.new("RGB",(300,200),"white").save(image,"PNG")
    points, words = [], []
    for index, name in enumerate(("DTC", "PSG", "Muscle")):
        center = 50+index*90
        words.extend([(name,center,12),(name,center,120)])
        for age,x in (("1",center-15),("10",center+15)):
            points.append(dict(category=name,series=age,position={"x":x/300},
                               axis={"ticks":[{"coordinate":.45,"value":0}]}))
            words.extend([(f"n={x}",x,160),(age,x,175)])
    monkeypatch.setattr(bar_rectangles,"_ocr_words",lambda image:words)
    def labels():
        return sample_labels(image.getvalue(),(0,0,300,200),{"value_axis_title":"Proportion"},points)
    assert [p["n"] for p in labels()] == [35,65,125,155,215,245]
    words.remove(("DTC",50,120))
    assert labels()==[]


def test_group_means_require_independent_pairwise_table():
    s,_ = workbook([["A","B"],[3,1],[5,3],["Groups:","x1","x2"],["Treatment:","A","B"],
                    ["Pair","Difference"],["x1-x2",2],["Pairwise comparisons between treatment means"]])
    obs = [dict(category=k,category_cell=f"{k}1",source_observations=[{"value":v} for v in vs])
           for k,vs in [("A",[3,5]),("B",[1,3])]]
    assert verified_treatment_means(s,obs)=={"A":4,"B":2}
    s["B7"]=1
    assert not verified_treatment_means(s,obs)


def test_survey_empty_slots_require_a_visible_baseline_and_no_visible_bar():
    import numpy as np
    from backend.cwh_reader.bar_rectangles import complete_survey_slots

    image = np.full((120,240,3),255,np.uint8)
    image[99:102,10:230]=0
    data=dict(chart_type="grouped_bar",categories=list("ABCD"),series=["Pre-Survey","Post-Survey"],
              y_axis=dict(scale="linear",baseline_value=0,ticks=[
                  dict(value=v,y_ratio=(100-v*.8)/120) for v in (0,50,100)]),points=[])
    for i,c in enumerate(data["categories"]):
        for j,s in enumerate(data["series"]):
            x=30+i*50+j*15
            if not (i==2 and j==1):
                image[65:100,x-6:x+7]=60
            if (i,j) not in ((2,1),(3,0)):
                data["points"].append(dict(category=c,series=s,review_status="ok",position_x_ratio=x/240,
                                           position_y_ratio=65/120,value_source="axis_position"))
    complete_survey_slots(image,data)
    by_key={(p["category"],p["series"]):p for p in data["points"]}
    assert by_key["C","Post-Survey"]["position_y_ratio"]==100/120
    assert by_key["D","Pre-Survey"]["value_source"]=="unknown"
