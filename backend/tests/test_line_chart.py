"""Regression coverage for image/source isolation and line-chart integration."""
import io
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from flask import Flask
from openpyxl import Workbook

from backend import line_chart, config, scatter_coverage
from backend.app import _crop_chart_candidate, _register_routes


def workbook(secret=91234567):
    book=Workbook(); sh=book.active; sh.title='实验'
    sh['A1']='time';sh['B1']='rep1';sh['C1']='rep2';sh['A2']=12;sh['B2']=secret;sh['C2']=secret+2;sh['A3']=24
    out=io.BytesIO();book.save(out);return out.getvalue()


def test_workbook_preview_masks_numeric_data_and_formulas():
    data=line_chart.workbook_structure(workbook(),'实验')
    text=json.dumps(data,ensure_ascii=False)
    assert '91234567' not in text and '91234569' not in text
    assert '<numeric>' in text and '实验' in text


def test_multiple_panel_recommendations_keep_only_real_panels_and_sheets(monkeypatch):
    captured={}
    def model(prompt, image=None):
        captured['prompt']=prompt
        return {'panel_id':'A','reason':'依据', 'matches':[
            {'panel_id':'A','sheet':'实验','range':'A1:C3','reason':'标签','confidence':'高'},
            {'panel_id':'B','sheet':'实验','range':'A1:C3','reason':'标签','confidence':'中'},
            {'panel_id':'C','sheet':'实验','reason':'虚构子图'},
            {'panel_id':'A','sheet':'不存在','reason':'虚构表格'}]}
    monkeypatch.setattr(scatter_coverage,'_model_json',model)
    candidates=[{'id':'A','box':[0,0,.5,1]},{'id':'B','box':[.5,0,1,1]}]
    result=scatter_coverage.recommend_panel(b'image',workbook(),candidates)
    assert [m['panel_id'] for m in result['matches']]==['A','B']
    assert '91234567' not in captured['prompt']


def test_rules_do_not_allow_similar_or_unidentifiable_colors():
    rule={'plot_box':[10,10,90,90], 'x_unit':'h', 'y_unit':'unit','y_scale':'linear',
          'x_ticks':[{'value':'1','pixel':20}], 'y_ticks':[{'value':0,'pixel':90},{'value':1,'pixel':10}],
          'series':[{'name':'a','marker':'hollow_circle','color_rgb':[0,0,255]},
                    {'name':'b','marker':'hollow_circle','color_rgb':[0,0,240]}]}
    with pytest.raises(ValueError,match='颜色过于接近'):
        line_chart.validate_image_rule(rule,100,100)


def test_matching_uses_chart_and_workbook_separately_and_keeps_missing():
    rule={'x_unit':'h','y_unit':'u','x_title':'time','series':[{'name':'blue'}]}
    source={'sheet':'实验','x_column':'A','rows':[2],'x_unit':'h','y_unit':'u',
            'series':[{'name':'blue','value_columns':['B','C'],'aggregate':'mean'}]}
    def chart(blob, provided_rule, panel):
        assert blob == b'image-only'
        return ([{'chart_id':panel,'chart_type':'line','category':'12','series':'blue','chart_value':10,
                  'unit':'u','image_unit':'u','status':'recognized','position':{'x':4,'y':5}}],[])
    with patch.object(line_chart,'detect_points',side_effect=chart):
        one=line_chart.run(b'image-only',workbook(9),rule,source,'C')
        two=line_chart.run(b'image-only',workbook(900),rule,source,'C')
    assert one['chart_csv'] == two['chart_csv']
    assert one['metric']['numerator']==1 and one['metric']['denominator']==1
    assert two['metric']['numerator']==0 and two['metric']['denominator']==1
    assert one['chart_csv'].splitlines()[0] == one['standard_csv'].splitlines()[0]
    assert one['standard_rows'][0]['source_cell']=='B2,C2'
    source['rows']=[2,3]
    with patch.object(line_chart,'detect_points',side_effect=chart):
        missing=line_chart.run(b'image-only',workbook(9),rule,source,'C')
    assert missing['metric']['state']=='review' and missing['metric']['denominator']==2


def test_source_rules_retries_when_a_series_is_missing(monkeypatch):
    calls=[]
    def model(prompt):
        calls.append(prompt)
        series=[{'name':'2 MOI'}]
        if len(calls)>1: series.append({'name':'20 MOI'})
        return {'sheet':'实验','series':series}
    monkeypatch.setattr(line_chart, '_model_json', model)
    result=line_chart.source_rules(workbook(), {'series':[{'name':'2 MOI'},{'name':'20 MOI'}]}, '实验', 'C')
    assert len(result['series'])==2 and len(calls)==2
    assert 'panel_label' in calls[0] and '遗漏' in calls[1]


def test_line_rejects_missing_series():
    with pytest.raises(ValueError, match='全部系列'):
        line_chart.run(b'', b'', {'x_unit':'hr','series':[{'name':'2 MOI'},{'name':'20 MOI'}]},
                       {'x_unit':'h','series':[{'name':'2 MOI'}]}, 'C')


def test_real_user_image_calibrates_ticks_and_detects_six_points(tmp_path,monkeypatch):
    image=Path(__file__).resolve().parents[2]/'流程模拟'/'折线图'/'1用户输入'/'673995v2_fig1.png'
    if not image.exists(): pytest.skip('user-provided image not available')
    monkeypatch.setattr(config,'DATA_DIR',tmp_path)
    crop,_=_crop_chart_candidate(image.read_bytes(),'figure.png',{'id':'C','box':[.5,.19,1,.49]})
    rule={'plot_box':[130,120,430,390],'x_title':'time','x_unit':'h','y_title':'virus',
          'y_unit':'10^6 pfu/mL','y_scale':'linear','x_discontinuous':True,
          'x_ticks':[{'value':str(v),'pixel':p} for v,p in [(12,185),(24,289),(36,393)]],
          'y_ticks':[{'value':v,'pixel':p} for v,p in [(0,366),(10,317),(20,268),(30,219),(40,170),(50,121)]],
          'series':[{'name':'2 MOI','color_rgb':[0,0,255],'marker':'hollow_circle'},
                    {'name':'20 MOI','color_rgb':[0,128,0],'marker':'hollow_circle'}]}
    calibrated=line_chart.calibrate_axes(line_chart._decode(crop),rule)
    points,_=line_chart.detect_points(crop,calibrated,'C')
    assert [p['status'] for p in points] == ['recognized']*6
    assert abs(points[0]['position']['y']-381.5)<2
    assert abs(points[4]['position']['y']-313.5)<2
    assert calibrated['x_ticks'][0]['pixel'] != 185


def test_http_line_route_uses_selected_workbook_and_image_before_source(tmp_path,monkeypatch):
    monkeypatch.setattr(config,'DATA_DIR',tmp_path)
    app=Flask(__name__); app.testing=True; _register_routes(app)
    sequence=[]
    def image_rule(blob): sequence.append(('image',blob)); return {'x_unit':'h','y_unit':'u'}
    def source_rule(blob, rule, sheet): sequence.append(('source',blob)); assert sheet=='实验'; return {'sheet':sheet}
    def run(blob, data, rule, table, panel):
        assert blob==b'cropped' and data==workbook_bytes and panel=='C'
        return {'chart_csv':'same-header\n','standard_csv':'same-header\n'}
    workbook_bytes=workbook()
    with patch('backend.app._crop_chart_candidate',return_value=(b'cropped',{'crop_size':[2,2],'crop_preview_data_url':'data:image/jpeg;base64,','crop_artifact':{}})), patch.object(line_chart,'image_rules',side_effect=image_rule), patch.object(line_chart,'source_rules',side_effect=source_rule), patch.object(line_chart,'run',side_effect=run):
        response=app.test_client().post('/api/chart-upload/line/run',data={'file':(io.BytesIO(b'raw'),'figure.png'),'source':(io.BytesIO(workbook_bytes),'data.xlsx'),'candidate':json.dumps({'id':'C','box':[0,0,1,1]}),'sheet':'实验'},content_type='multipart/form-data')
    assert response.status_code==200
    assert sequence==[('image',b'cropped'),('source',workbook_bytes)]


def test_real_user_files_line_preview_api(tmp_path, monkeypatch):
    root=Path(__file__).resolve().parents[2]/'流程模拟'/'折线图'/'1用户输入'
    image=root/'673995v2_fig1.png'; xlsx=root/'673995_file07.xlsx'
    if not image.exists() or not xlsx.exists(): pytest.skip('user-provided files unavailable')
    monkeypatch.setattr(config, 'DATA_DIR', tmp_path)
    app=Flask(__name__); app.testing=True; _register_routes(app)
    image_rule={'plot_box':[167,127,425,390], 'x_title':'time post-CHPV infection','x_unit':'hr',
        'y_title':'progeny virus','y_unit':'10^6 pfu/mL','y_scale':'linear','x_discontinuous':True,
        'x_ticks':[{'value':str(v),'pixel':p} for v,p in [(12,211.5),(24,316.5),(36,421)]],
        'y_ticks':[{'value':v,'pixel':p} for v,p in [(50,128.5),(40,180.5),(30,233),(20,285),(10,337.5),(0,389.5)]],
        'series':[{'name':'2 MOI','color_rgb':[0,0,255],'marker':'hollow_circle'},
                  {'name':'20 MOI','color_rgb':[0,128,0],'marker':'hollow_circle'}]}
    source_rule={'sheet':'Experimental replicates','x_column':'H','rows':[6,7,8],'x_unit':'h',
        'y_unit':'10^6 pfu/mL','series':[{'name':'2 MOI','value_columns':['I','J','K'],'aggregate':'mean'},
        {'name':'20 MOI','value_columns':['L','M','N'],'aggregate':'mean'}]}
    result=app.test_client().post('/api/chart-upload/line/compare',data={
        'file':(io.BytesIO(image.read_bytes()),image.name),'source':(io.BytesIO(xlsx.read_bytes()),xlsx.name),
        'candidate':json.dumps({'id':'panel-c','label':'C','box':[.5,.19,1,.49]}),
        'image_rule':json.dumps(image_rule),'source_rule':json.dumps(source_rule)},content_type='multipart/form-data')
    assert result.status_code == 200, result.get_json()
    data=result.get_json()
    assert len(data['markings'])==6 and len(data['standard_rows'])==6
    assert data['metric']['denominator']==6
    assert data['chart_csv'].splitlines()[0]==data['standard_csv'].splitlines()[0]
