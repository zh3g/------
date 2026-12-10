import io
import csv

import numpy as np
from openpyxl import Workbook

from backend import workbook_candidates as wc
from backend.bar_measure_sources import measured_rules
from backend.cwh_reader.bar_rectangles import refine_stack_boundaries
from backend.cwh_reader.chart_reader import chart_json_to_csv
from backend import bar_tolerance, chart_upload


def workbook(*rows):
    wb=Workbook()
    for row in rows:
        wb.active.append(row)
    stream=io.BytesIO()
    wb.save(stream)
    return wb.active,stream.getvalue()


def test_pathway_labels_choose_nes_only_and_keep_values_out_of_prompt():
    sheet,blob=workbook(("Primary pathways",),("NAME","ES","NES"),
                        ("HALLMARK_WNT_BETA_CATENIN_SIGNALING",13.12345,7.98765),
                        ("HALLMARK_PI3K_AKT_MTOR_SIGNALING",19.12345,3.98765))
    keys=[("Wnt b-catenin signaling","单系列"),("PI3K/Akt/mTOR signaling","单系列")]
    labels=[k[0] for k in keys]
    axis="Normalized Enrichment Score"
    sheets=wc.inspect_workbook(blob,bar_labels=labels,bar_keys=keys,facet_axis=axis)
    rules=wc._measure_directory(sheets,labels,"",axis)
    rule,=rules.values()
    _,rows,complete=wc.extract_standard_rows(blob,rule,sheets)
    assert complete and [(r["value"],r["source_cell"]) for r in rows]==[(7.98765,"C3"),(3.98765,"C4")]
    prompt=wc._prompt(sheets,labels,"NES",chart_types=["bar"],chart_keys=keys,value_axis_title=axis)
    assert "7.98765" not in prompt and "13.12345" not in prompt
    sheet.append(("HALLMARK_WNT_BETA_CATENIN_SIGNALING",None,None))
    assert not measured_rules(sheet,keys,"",axis,(5,3))


def test_pupation_mean_row_requires_matching_sex_strain_and_statistic():
    ws,_=workbook(("Tank","strain","m pupation","f pupation"),
                  ("one","WT",4,5),("mean","WT","=AVERAGE(C2:C2)","=AVERAGE(D2:D2)"),
                  ("one","GSS",8,9),("mean","GSS","=AVERAGE(C4:C4)","=AVERAGE(D4:D4)"))
    keys=[(gender,strain) for gender in ["♂","♀"] for strain in ["WT","GSS"]]
    rule,=measured_rules(ws,keys,"","Average days till pupation",(5,4))
    assert [r["values"] for r in rule["locations"].values()]==[["C3"],["C5"],["D3"],["D5"]]
    assert not measured_rules(ws,keys,"","Average days till hatching",(5,4))


def test_relative_expression_source_references_both_cells_and_rejects_duplicate_control():
    ws,_=workbook(("WT average 2^-ΔΔCT","=AVERAGE(C2:C4)"),
                  ("Gene overexpression average 2^-ΔΔCT","=AVERAGE(C5:C7)"))
    keys=[("WT","单系列"),("Gene overexpression","单系列")]
    rule,=measured_rules(ws,keys,"","Gene expression relative to control",(2,2))
    assert [r["values"] for r in rule["locations"].values()]==[["B1","B1"],["B2","B1"]]
    assert not measured_rules(ws,keys,"","Gene expression",(2,2))
    ws.append(("WT average 2^-ΔΔCT","=AVERAGE(C8:C9)"))
    assert not measured_rules(ws,keys,"","Gene expression relative to control",(3,2))


def test_stack_interface_requires_cross_bar_pixel_evidence_and_updates_both_segments():
    image=np.full((300,100,3),255,dtype=np.uint8)
    image[30:140,40:60]=140
    image[140:260,40:60]=20
    lower=dict(category="group",series="black",position_x_ratio=.5,position_y_ratio=.475,
               segment_start_ratio=.87,review_status="ok")
    upper=dict(lower,series="grey",position_y_ratio=.1,segment_start_ratio=.475)
    assert refine_stack_boundaries(image,[lower,upper])==2
    assert abs(lower["position_y_ratio"]*300-139.5)<.01
    assert upper["segment_start_ratio"]==lower["position_y_ratio"]
    assert upper["position_y_ratio"]==.1
    image[:]=255
    assert refine_stack_boundaries(image,[lower,upper])==0


def test_extrapolate_bar_tip_past_40_on_its_own_axis(tmp_path):
    for dim in ("y","x"):
        pos=lambda v: (.9-v*.018) if dim=="y" else (.1+v*.018)
        axis=dict(scale="linear",ticks=[{"value":v,dim+"_ratio":pos(v)} for v in range(0,41,10)])
        obs={"chart_type":"grouped_bar","bar_orientation":"vertical" if dim=="y" else "horizontal",
             dim+"_axis":axis,"points":[]}
        for s,val in [("T4",42),("T6",42.2),("T2",36)]:
            obs["points"].append(dict(category="1",series=s,confidence="high",review_status="ok",
                value_source="axis_position",**{"position_"+dim+"_ratio":pos(val),"position_"+("x" if dim=="y" else "y")+"_ratio":.5}))
        path=tmp_path/(dim+".csv")
        chart_json_to_csv(obs,path)
        with path.open(encoding="utf-8-sig") as stream:
            rows=list(csv.DictReader(stream))
        assert [round(float(r["value"]),1) for r in rows]==[42,42.2,36]
        assert [r["tick_extrapolated"] for r in rows]==["true","true",""]
        assert all("刻度外推" in r["note"] for r in rows[:2])
        assert all(r["review_status"]=="ok" for r in rows)
    assert bar_tolerance.extrapolate_ticks([(.2,40),(.4,30),(.6,32)],.1) is None
    assert bar_tolerance.extrapolate_ticks([(.2,40),(.2,30)],.1) is None
    assert bar_tolerance.extrapolate_ticks([(.2,40),(.4,30)],-.1) is None
    val,why=chart_upload._linear_axis_estimate(dict(chart_type="bar",position={"y":.1},
        axis=dict(scale="linear",value_axis="y",ticks=[dict(coordinate=.2,value=40),dict(coordinate=.4,value=30)])))
    assert val==45 and "刻度外推" in why
