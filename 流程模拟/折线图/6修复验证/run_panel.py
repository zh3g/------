"""Local verification driver: invoke the same image/source/run APIs for one panel."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from backend import config, line_chart, security  # noqa: E402
from backend.app import _crop_chart_candidate  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--panel', required=True)
    parser.add_argument('--box', required=True)
    parser.add_argument('--stage', choices=['image', 'source', 'run'], required=True)
    args = parser.parse_args()
    if not os.environ.get('CHARTAUDIT_AI_KEY'):
        os.environ['CHARTAUDIT_AI_KEY'] = security.decrypt_api_key(
            (config.DATA_DIR / 'ecloud.enc').read_bytes())
    work = Path(__file__).resolve().parent
    inputs = work.parent / '1用户输入'
    image_blob = (inputs / '673995v2_fig1.png').read_bytes()
    workbook = (inputs / '673995_file07.xlsx').read_bytes()
    box = [float(v) for v in args.box.split(',')]
    crop, provenance = _crop_chart_candidate(
        image_blob, '673995v2_fig1.png', {'id': args.panel, 'box': box})
    image_rule_path = work / f'{args.panel}_image_rule.json'
    source_rule_path = work / f'{args.panel}_source_rule.json'
    raw_path = work / f'{args.panel}_model_raw.json'

    if args.stage == 'image':
        original = line_chart._model_json
        captured = {}
        def capture(*a, **kw):
            value = original(*a, **kw)
            captured['raw'] = value
            return value
        line_chart._model_json = capture
        try:
            rule = line_chart.image_rules(crop)
        finally:
            line_chart._model_json = original
        raw_path.write_text(json.dumps(captured.get('raw'), ensure_ascii=False, indent=2),
                            encoding='utf-8')
        image_rule_path.write_text(json.dumps(rule, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps({'stage': 'image', 'panel': args.panel,
                          'raw': captured.get('raw'), 'calibrated': rule}, ensure_ascii=False))
        return
    if not image_rule_path.exists():
        raise SystemExit(f'missing {image_rule_path.name}')
    image_rule = json.loads(image_rule_path.read_text(encoding='utf-8'))
    if args.stage == 'source':
        rule = line_chart.source_rules(workbook, image_rule, '', args.panel, '1')
        source_rule_path.write_text(json.dumps(rule, ensure_ascii=False, indent=2), encoding='utf-8')
        print(json.dumps({'stage': 'source', 'panel': args.panel, 'rule': rule}, ensure_ascii=False))
        return
    if not source_rule_path.exists():
        raise SystemExit(f'missing {source_rule_path.name}')
    source_rule = json.loads(source_rule_path.read_text(encoding='utf-8'))
    result = line_chart.run(crop, workbook, image_rule, source_rule, args.panel)
    result['crop_size'] = provenance['crop_size']
    result['crop_preview_data_url'] = provenance['crop_preview_data_url']
    (work / f'{args.panel}_result.json').write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    (work / f'{args.panel}_chart.csv').write_text(result['chart_csv'], encoding='utf-8-sig')
    (work / f'{args.panel}_source.csv').write_text(result['standard_csv'], encoding='utf-8-sig')
    print(json.dumps({'stage': 'run', 'panel': args.panel,
                      'metric': result['metric'],
                      'chart_count': len(result['chart_rows']),
                      'source_count': len(result['standard_rows']),
                      'comparison': result['comparison'],
                      'markings': result['markings']}, ensure_ascii=False))


if __name__ == '__main__':
    main()
