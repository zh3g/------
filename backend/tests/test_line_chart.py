"""Regression coverage for image/source isolation and line-chart integration."""
import io
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from flask import Flask
from openpyxl import Workbook
from copy import deepcopy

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
    def model(prompt, image=None, **kwargs):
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


def test_panel_recommendation_exposes_figure_labels_without_values(monkeypatch):
    book=Workbook(); sheet=book.active; sheet.title='Experimental replicates'
    sheet['H2']='Fig 1c'; sheet['I3']='2 MOI'; sheet['I6']=91234567
    sheet['H22']='Fig 3c'; sheet['I24']=91234569
    stream=io.BytesIO(); book.save(stream)
    captured={}
    def model(prompt, image=None, **kwargs):
        captured['prompt']=prompt
        return {'panel_id':'panel-c','matches':[{'panel_id':'panel-c','sheet':sheet.title,'confidence':'高'}]}
    monkeypatch.setattr(scatter_coverage,'_model_json',model)
    result=scatter_coverage.recommend_panel(b'image',stream.getvalue(),[{'id':'panel-c','label':'c','box':[0,0,1,1]}])
    assert result['matches'][0]['sheet']==sheet.title
    assert 'Fig 1c' in captured['prompt'] and 'Fig 3c' in captured['prompt']
    assert '91234567' not in captured['prompt'] and '91234569' not in captured['prompt']


def test_panel_recommendation_retries_invalid_model_json(monkeypatch):
    calls = []
    def model(prompt, image=None, **kwargs):
        calls.append(prompt)
        if len(calls) == 1:
            raise scatter_coverage.ModelJSONError('模型返回的规则不是有效 JSON')
        return {'panel_id':'panel-c','matches':[{'panel_id':'panel-c','sheet':'实验'}]}
    monkeypatch.setattr(scatter_coverage, '_model_json', model)
    result = scatter_coverage.recommend_panel(b'image', workbook(), [{'id':'panel-c','box':[0,0,1,1]}])
    assert len(calls) == 2 and '上次回答无法解析' in calls[1]
    assert result['matches'][0]['sheet'] == '实验'


def test_panel_recommendation_checks_omitted_figure_labels(monkeypatch):
    book=Workbook(); sh=book.active; sh.title='实验'; sh['A1']='Fig 1b'; sh['H1']='Fig 1c'
    buf=io.BytesIO(); book.save(buf)
    prompts=[]
    def model(prompt, image=None, **kwargs):
        prompts.append(prompt)
        panel = 'panel-b' if len(prompts)==1 else 'panel-c'
        return {'panel_id':panel,'matches':[{'panel_id':panel,'sheet':'实验','reason':'图号对应'}]}
    monkeypatch.setattr(scatter_coverage, '_model_json', model)
    candidates=[{'id':'panel-b','label':'b','box':[0,0,1,1]}, {'id':'panel-c','label':'c','box':[0,0,1,1]}]
    result=scatter_coverage.recommend_panel(b'image',buf.getvalue(),candidates)
    assert [item['panel_id'] for item in result['matches']] == ['panel-b','panel-c']
    assert len(prompts)==2 and 'panel-c' in prompts[1]


def test_panel_recommendation_does_not_retry_missing_api_key(monkeypatch):
    calls = []
    def model(prompt, image=None, **kwargs):
        calls.append(prompt)
        raise ValueError('视觉模型尚未配置 API Key')
    monkeypatch.setattr(scatter_coverage, '_model_json', model)
    with pytest.raises(ValueError, match='API Key'):
        scatter_coverage.recommend_panel(b'image', workbook(), [{'id':'panel-c','box':[0,0,1,1]}])
    assert len(calls) == 1


def test_rules_do_not_allow_similar_or_unidentifiable_colors():
    rule={'plot_box':[10,10,90,90], 'x_unit':'h', 'y_unit':'unit','y_scale':'linear',
          'x_ticks':[{'value':'1','pixel':20}], 'y_ticks':[{'value':0,'pixel':90},{'value':1,'pixel':10}],
          'series':[{'name':'a','marker':'hollow_circle','color_rgb':[0,0,255]},
                    {'name':'b','marker':'hollow_circle','color_rgb':[0,0,240]}]}
    with pytest.raises(ValueError,match='颜色和点形状过于相似'):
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
    book=Workbook(); sh=book.active; sh.title='实验'
    sh['A1']='time';sh['B1']='rep1';sh['C1']='rep2';sh['A2']=12;sh['B2']=10;sh['C2']=10;sh['A3']=24;sh['B3']=99;sh['C3']=99
    stream=io.BytesIO();book.save(stream)
    with patch.object(line_chart,'detect_points',side_effect=chart):
        missing=line_chart.run(b'image-only',stream.getvalue(),rule,{**source,'rows':[2,3]},'C')
    assert missing['metric']['state']=='review' and missing['metric']['denominator']==2
    assert missing['metric']['numerator']==1

    # A blank row is not a required observation for that series, but a formula
    # without a cached value remains as review and stays in the denominator.
    book2=Workbook(); sh2=book2.active; sh2.title='实验'
    sh2['A1']='time';sh2['B1']='rep1';sh2['C1']='rep2'
    sh2['A2']=12;sh2['B2']=10;sh2['C2']=10
    sh2['A3']=24;sh2['B3']='=B2*2';sh2['C3']='=C2*2'
    sh2['A4']=36
    stream2=io.BytesIO();book2.save(stream2)
    source3={**source,'rows':[2,3,4]}
    with patch.object(line_chart,'detect_points',side_effect=chart):
        formula=line_chart.run(b'image-only',stream2.getvalue(),rule,source3,'C')
    assert len(formula['standard_rows'])==2
    assert formula['standard_rows'][1]['status']=='review'
    assert 'B3' in formula['standard_rows'][1]['reason']
    assert formula['metric']['denominator']==2


def test_source_rules_retries_when_a_series_is_missing(monkeypatch):
    calls=[]
    def model(prompt, **kwargs):
        calls.append(prompt)
        series=[{'name':'2 MOI','row_start':2,'row_end':3}]
        if len(calls)>1: series.append({'name':'20 MOI','row_start':2,'row_end':3})
        return {'sheet':'实验','series':series}
    monkeypatch.setattr(line_chart, '_model_json', model)
    result=line_chart.source_rules(workbook(), {'series':[{'name':'2 MOI'},{'name':'20 MOI'}]}, '实验', 'C')
    assert len(result['series'])==2 and len(calls)==2
    assert 'panel_label' in calls[0] and '遗漏' in calls[1]


def test_source_rule_audit_retries_when_last_valid_row_is_omitted(monkeypatch):
    book=Workbook(); sh=book.active; sh.title='实验'
    for row,value in [(2,10),(3,20),(4,30)]:
        sh.cell(row,1,row); sh.cell(row,2,value); sh.cell(row,3,value)
    stream=io.BytesIO(); book.save(stream)
    prompts=[]
    def model(prompt, **kwargs):
        prompts.append(prompt)
        start = 2 if len(prompts) > 1 else 3
        return {'sheet':'实验','x_column':'A','x_unit':'h','y_unit':'u','value_scale':1,
                'unit_evidence':'测试表头','series':[{'name':'s','row_start':start,'row_end':4,
                'value_columns':['B','C'],'aggregate':'mean'}]}
    monkeypatch.setattr(line_chart,'_model_json',model)
    result=line_chart.source_rules(stream.getvalue(),{'series':[{'name':'s'}]},'实验','C')
    assert result['series'][0]['row_start']==2 and len(prompts)==2
    assert '第 2 行' in prompts[1] and '第 4 行' in prompts[1]


def test_long_source_rules_use_plain_chat_so_gateway_is_not_cut_off(monkeypatch):
    # Some OpenAI-compatible gateways return finish_reason=length with empty
    # content when a long structured prompt also carries response_format.
    calls = []
    def model(prompt, **kwargs):
        calls.append(kwargs)
        if kwargs.get('json_mode'):
            raise AssertionError('long source rule must not force strict JSON mode')
        return {'sheet':'实验','x_column':'A','x_unit':'h','y_unit':'u','value_scale':1,
                'unit_evidence':'表头',
                'series':[{'name':'s','row_start':2,'row_end':3,
                           'value_columns':['B'],'aggregate':'direct'}]}
    monkeypatch.setattr(line_chart,'_model_json',model)
    result=line_chart.source_rules(workbook(),{'series':[{'name':'s'}]},'实验','C')
    assert result['sheet']=='实验'
    assert calls and all(not c.get('json_mode') for c in calls)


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
          'series':[{'name':'2 MOI','color_rgb':[0,0,255],'marker':'hollow_circle','point_x_values':['12','24','36'],'point_y_ranges':{'12':[340,395],'24':[210,270],'36':[170,220]}},
                    {'name':'20 MOI','color_rgb':[0,128,0],'marker':'hollow_circle','point_x_values':['12','24','36'],'point_y_ranges':{'12':[340,400],'24':[290,330],'36':[280,320]}}]}
    calibrated=line_chart.calibrate_axes(line_chart._decode(crop),rule)
    points,_=line_chart.detect_points(crop,calibrated,'C')
    assert [p['status'] for p in points] == ['recognized']*6
    assert abs(points[0]['position']['y']-381.5)<2
    assert abs(points[4]['position']['y']-313.5)<2
    assert calibrated['x_ticks'][0]['pixel'] != 185
    # AI window [340,395] is transformed from model y ticks to calibrated ticks.
    assert calibrated['series'][0]['point_y_ranges']['12'][0] == pytest.approx(361.802, abs=.01)
    assert calibrated['series'][0]['point_y_ranges']['12'][1] == pytest.approx(398.0, abs=.01)
    assert calibrated['series'][0]['point_y_ranges_coordinate_space']=='calibrated_crop_pixels'


def test_http_line_route_uses_selected_workbook_and_image_before_source(tmp_path,monkeypatch):
    monkeypatch.setattr(config,'DATA_DIR',tmp_path)
    app=Flask(__name__); app.testing=True; _register_routes(app)
    sequence=[]
    def image_rule(blob): sequence.append(('image',blob)); return {'x_unit':'h','y_unit':'u'}
    def source_rule(blob, rule, sheet, label, figure_number): sequence.append(('source',blob)); assert sheet=='实验'; return {'sheet':sheet}
    def run(blob, data, rule, table, panel):
        assert blob==b'cropped' and data==workbook_bytes and panel=='C'
        return {'chart_csv':'same-header\n','standard_csv':'same-header\n'}
    workbook_bytes=workbook()
    with patch('backend.app._crop_chart_candidate',return_value=(b'cropped',{'crop_size':[2,2],'crop_preview_data_url':'data:image/jpeg;base64,','crop_artifact':{}})), patch.object(line_chart,'image_rules',side_effect=image_rule), patch.object(line_chart,'source_rules',side_effect=source_rule), patch.object(line_chart,'run',side_effect=run):
        response=app.test_client().post('/api/chart-upload/line/run',data={'file':(io.BytesIO(b'raw'),'figure.png'),'source':(io.BytesIO(workbook_bytes),'data.xlsx'),'candidate':json.dumps({'id':'C','box':[0,0,1,1]}),'sheet':'实验'},content_type='multipart/form-data')
    assert response.status_code==200
    assert sequence==[('image',b'cropped'),('source',workbook_bytes)]


def test_shared_visible_origin_is_diagnosed_without_copying_coordinates(tmp_path):
    import cv2
    import numpy as np
    image=np.full((120,180,3),255,np.uint8)
    # One light-blue hollow circle at x=40; two other series have their lines
    # entering the same visible point but no separable ring of their own.
    cv2.circle(image,(40,80),6,(235,170,80),2)
    cv2.line(image,(40,80),(55,70),(200,80,60),2)
    cv2.line(image,(40,80),(55,60),(60,60,200),2)
    path=tmp_path/'shared.png'; assert cv2.imwrite(str(path),image)
    rule={'plot_box':[10,10,170,110],'x_unit':'h','y_unit':'u','y_scale':'linear','x_discontinuous':True,
          'x_ticks':[{'value':0,'pixel':40}],
          'y_ticks':[{'value':0,'pixel':110},{'value':100,'pixel':10}],
          'series':[{'name':'light','color_rgb':[80,170,235],'marker':'hollow_circle','point_x_values':[0]},
                    {'name':'mid','color_rgb':[60,80,200],'marker':'hollow_circle','point_x_values':[0]},
                    {'name':'dark','color_rgb':[200,60,60],'marker':'hollow_circle','point_x_values':[0]}]}
    rows,_=line_chart.detect_points(path.read_bytes(),rule,'shared')
    light=next(r for r in rows if r['series']=='light')
    others=[r for r in rows if r['series']!='light' and r['status']=='review']
    assert light['status']=='recognized'
    for row in others:
        assert row['chart_value'] is None and row['position'] is None
        if row.get('shared_visible_point'):
            assert row['shared_visible_point']['series']=='light'
            assert '共用同一位置' in row['reason']


    # The C panel has a break between 8 h and 12 h, so the left and right
    # segments have different pixels-per-hour. A single affine fit must not be
    # forced; detected strokes still have to be selected in order.
    ticks=[{'value':'0','pixel':10},{'value':'8','pixel':20},{'value':'12','pixel':30},
           {'value':'24','pixel':60},{'value':'36','pixel':90}]
    actual=[12,24,36,70,100]
    result=line_chart._align_ticks(ticks,actual,120,piecewise=True)
    assert [t['pixel'] for t in result]==actual
    assert {t['alignment'] for t in result} <= {'affine','piecewise_order'}
    with pytest.raises(ValueError,match='刻度线不足或过多'):
        line_chart._align_ticks(ticks,[12,24,36,48],120,piecewise=True)


def test_range_conversion_and_full_plot_fallback():
    rule={'plot_box':[0,0,100,100], 'x_unit':'h','y_unit':'u','y_scale':'linear',
          'x_ticks':[{'value':0,'pixel':10},{'value':20,'pixel':90}],
          'y_ticks':[{'value':0,'pixel':80},{'value':100,'pixel':20}],
          'series':[{'name':'a','marker':'filled_circle','color_rgb':[0,120,230],
                     'point_x_values':[10], 'point_y_ranges':{'10':[60,80]}},
                    {'name':'b','marker':'filled_square','color_rgb':[0,0,160],'point_x_values':[20]}]}
    refined={**deepcopy(rule),'y_ticks':[{'value':0,'pixel':84},{'value':100,'pixel':16}]}
    line_chart._calibrate_point_y_ranges(refined, rule['y_ticks'], refined['y_ticks'])
    assert refined['series'][0]['point_y_ranges']['10']==[pytest.approx(184/3),84]
    assert refined['series'][1]['point_y_ranges_coordinate_space']=='not_applicable_full_calibrated_plot'
    bad=deepcopy(rule); bad['y_ticks']=[{'value':0,'pixel':80},{'value':100,'pixel':80}]
    with pytest.raises(ValueError,match='纵轴刻度'):
        line_chart._calibrate_point_y_ranges(deepcopy(rule), rule['y_ticks'], bad['y_ticks'])


def test_similar_colors_different_positions_and_shapes_are_supported(tmp_path):
    import cv2
    import numpy as np
    image=np.full((120,160,3),255,np.uint8)
    # Values at a non-tick x=5 are interpolated between tick x=0 and x=10.
    centers=[(40,30),(40,45),(40,80)]
    for (x,y),rgb in zip(centers,[(0,150,240),(0,0,190),(0,150,0)]):
        bgr=tuple(int(v) for v in rgb[::-1])
        cv2.circle(image,(x,y),5,bgr,2)
    path=tmp_path/'chart.png'; assert cv2.imwrite(str(path),image)
    rule={'plot_box':[10,10,130,100], 'x_unit':'h','y_unit':'u','y_scale':'linear','x_discontinuous':False,
          'x_ticks':[{'value':0,'pixel':20},{'value':10,'pixel':60}],
          'y_ticks':[{'value':0,'pixel':100},{'value':100,'pixel':10}],
          'series':[{'name':'light','color_rgb':[0,150,240],'marker':'hollow_circle','point_x_values':[5],'point_y_ranges':{'5':[20,38]}},
                    {'name':'dark','color_rgb':[0,0,190],'marker':'hollow_circle','point_x_values':[5],'point_y_ranges':{'5':[38,52]}},
                    {'name':'green','color_rgb':[0,150,0],'marker':'hollow_circle','point_x_values':[5],'point_y_ranges':{'5':[70,90]}}]}
    rows,_=line_chart.detect_points(path.read_bytes(),rule,'synthetic')
    assert [(r['status'],round(r['chart_value'])) for r in rows]==[('recognized',78),('recognized',61),('recognized',22)]


def test_per_series_ranges_blank_and_formula_without_cache_remain_in_denominator():
    book=Workbook(); sh=book.active; sh.title='data'
    for row,x,a,b in [(2,0,10,20),(3,10,11,None),(4,20,12,None),(5,30,None,None),(6,40,None,None),(7,50,None,40)]:
        sh.cell(row,1,x);sh.cell(row,2,a);sh.cell(row,3,b)
    sh['B5']='=B4*2'
    out=io.BytesIO();book.save(out)
    rule={'sheet':'data','x_column':'A','x_unit':'h','y_unit':'u','value_scale':1,
          'series':[{'name':'a','row_start':2,'row_end':5,'value_columns':['B'],'aggregate':'direct'},
                    {'name':'b','row_start':2,'row_end':7,'value_columns':['C'],'aggregate':'direct'}]}
    rows=line_chart.extract_table(out.getvalue(),rule)
    assert [(r['series'],r['category']) for r in rows]==[('a','0'),('a','10'),('a','20'),('a','30'),('b','0'),('b','50')]
    assert rows[-1]['value']==40
    assert rows[3]['value'] is None and '公式' in rows[3]['reason']
    assert rows[-1]['status']=='ready'
    assert rows[3]['uncached_formula_cells']==['B5'] and 'B5' in rows[3]['reason']


def test_fraction_to_percent_requires_and_uses_explicit_evidence():
    book=Workbook();sh=book.active;sh.title='fraction';sh['A1']=0;sh['B1']=0.5
    out=io.BytesIO();book.save(out)
    base={'sheet':'fraction','x_column':'A','x_unit':'h','y_unit':'%',
          'series':[{'name':'live','rows':[1],'value_columns':['B'],'aggregate':'direct'}]}
    with pytest.raises(ValueError,match='依据'):
        line_chart.extract_table(out.getvalue(),{**base,'value_scale':100})
    rows=line_chart.extract_table(out.getvalue(),{**base,'value_scale':100,'unit_evidence':'图轴%；源表表头明确为0至1 fraction'})
    assert rows[0]['value']==50 and rows[0]['replicates']==[0.5]
    with pytest.raises(ValueError,match='仅支持'):
        line_chart.extract_table(out.getvalue(),{**base,'value_scale':0.01})


def test_line_tolerance_is_eight_percent_even_when_review():
    rule={'x_unit':'h','y_unit':'u','x_title':'time','series':[{'name':'blue'}]}
    source={'sheet':'实验','x_column':'A','rows':[2],'x_unit':'h','y_unit':'u',
            'series':[{'name':'blue','value_columns':['B','C'],'aggregate':'mean'}]}
    charts=[{'chart_id':'a','chart_type':'line','category':'12','series':'blue','chart_value':9.72,
             'unit':'u','image_unit':'u','status':'recognized','position':{'x':4,'y':5}}]
    with patch.object(line_chart,'detect_points',return_value=(charts,[])):
        result=line_chart.run(b'image',workbook(9),rule,source,'C')
    assert result['metric']['numerator']==1
    assert result['comparison'][0]['tolerance']['absolute_limit']==pytest.approx(.8)
    assert result['metric']['tolerance_rule']=='绝对误差 <= max(0.08×|源表值|, 0.05)'
    assert '8%' in result['metric']['name']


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
    assert len(data['standard_rows'])==6
    assert data['metric']['denominator']==6
    assert data['chart_csv'].splitlines()[0]==data['standard_csv'].splitlines()[0]
