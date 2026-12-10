import argparse
import csv
import json
import mimetypes
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
URL = 'http://127.0.0.1:8872'


def post_image(path, timeout):
    boundary = '----ChartBatch' + uuid.uuid4().hex
    mime = mimetypes.guess_type(path.name)[0] or 'application/octet-stream'
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{path.name}"\r\n'
            f'Content-Type: {mime}\r\n\r\n').encode('utf-8') + path.read_bytes() + f'\r\n--{boundary}--\r\n'.encode()
    req = urllib.request.Request(URL + '/api/chart-upload/analyze', data=body,
                                 headers={'Content-Type': 'multipart/form-data; boundary=' + boundary})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        data = exc.read().decode('utf-8', errors='replace')
        try:
            return exc.code, json.loads(data)
        except ValueError:
            return exc.code, {'error': data}


def main():
    parser = argparse.ArgumentParser(description='逐张调用本地图表识别服务')
    parser.add_argument('--timeout', type=int, default=300, help='每张图的超时时间（秒）')
    parser.add_argument('--limit', type=int, default=0, help='仅测试前 N 张，默认全部')
    args = parser.parse_args()
    images = sorted(p for p in (BASE / '图片').iterdir() if p.suffix.lower() in {'.png', '.jpg', '.jpeg'})
    if args.limit:
        images = images[:args.limit]
    if not images:
        raise SystemExit('图片文件夹中没有 PNG/JPEG 图片。')
    out = BASE / '结果' / (datetime.now().strftime('%Y%m%d_%H%M%S') + '_' + uuid.uuid4().hex[:4])
    out.mkdir(parents=True)
    csv_path = out / '汇总结果.csv'
    fields = ['图片', '请求结果', 'HTTP状态', '后端状态', '识别数据行数', '耗时秒', '错误信息', '完整结果文件', '识别数据文件']
    print(f'图片数量：{len(images)}；结果目录：{out}', flush=True)
    with csv_path.open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for i, path in enumerate(images, 1):
            start = time.monotonic()
            row = dict.fromkeys(fields, '')
            row['图片'] = path.name
            print(f'[{i}/{len(images)}] {path.name} ...', flush=True)
            try:
                status, result = post_image(path, args.timeout)
                row['HTTP状态'] = status
                row['请求结果'] = '成功' if 200 <= status < 300 else '失败'
                row['后端状态'] = result.get('status', '')
                row['错误信息'] = result.get('error', '')
                rows = result.get('chart_rows')
                row['识别数据行数'] = len(rows) if isinstance(rows, list) else ''
                json_file = path.stem + '.json'
                (out / json_file).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
                row['完整结果文件'] = json_file
                if result.get('chart_csv'):
                    data_file = path.stem + '_识别数据.csv'
                    (out / data_file).write_text(result['chart_csv'], encoding='utf-8-sig')
                    row['识别数据文件'] = data_file
            except Exception as exc:
                row['请求结果'] = '失败'
                row['错误信息'] = f'{type(exc).__name__}: {exc}'
            row['耗时秒'] = round(time.monotonic() - start, 2)
            writer.writerow(row)
            f.flush()
            print(f"  {row['请求结果']}，{row['耗时秒']} 秒 {row['错误信息']}", flush=True)
    print(f'完成，汇总结果：{csv_path}', flush=True)


if __name__ == '__main__':
    main()
