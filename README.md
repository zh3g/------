# ChartAudit｜科研论文图表核验工作台

输入论文 PDF 与可选的 XLSX 或 CSV，查看图、正文和源数据的核对结果。点击核验项可以定位 PDF 证据和源表单元格。遇到歧义时可选择由 AI 给出建议，或由作者确认。任务记录会显示实际参与的处理方式，可将结果、证据锚点和处理记录一起导出为 JSON。

## Windows 本地启动

在项目根目录运行下面的命令。需要 Python 3.12 和 Node.js 22+（含 npm）。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend/requirements.txt
.\start-local.ps1
```

浏览器打开 [本地工作台](http://127.0.0.1:8872)。默认只监听本机。使用 `-RebuildFrontend` 可重建前端，`-BackendOnly` 可仅启动后端。需要改端口时可用 `.\start-local.ps1 -Port 8873`。

## 命令行核验图表与源数据（ChartAudit CLI）

`chartaudit` 是准确优先的本地核验命令，输入论文 PDF 和作者发布的 XLSX，默认自动定位图/子图、从图像独立读数、从原表独立复算，逐项报告「一致」「有差异」「待复核」。安装后可用 `chartaudit`，也可直接用 `python -m chartaudit`（项目根目录）：

```powershell
python -m chartaudit audit "论文/Rudgalvyte-et-al-eLife-103497.pdf" "论文/elife-103497-fig2-data1.xlsx" --out "outputs/check-01" --target "Figure 2B"
```

可选 `--mapping map.json` 显式指定工作表、列、行范围、单位与聚合方式；显式映射单独统计。`--target "Figure 2B"` 收窄目标子图。每条报告含读图误差区间、图号/子图/页码、单位、源表 sheet/range/aggregate、逐项证据锚点与判定理由；输出 `report.json`、`report.csv`、`summary.json` 以及带框局部图 `evidence/*.png`。歧义不强行配对，内置 profile 仅在输入 PDF 的 SHA-256 完全匹配时作为强证据使用，新 PDF 不会错误套用专属映射。LLM 不决定数值，标准答案与 recipe 永不进入预测输入。

其它命令：

```powershell
python -m chartaudit inventory --out outputs/cli-inventory          # 全量 1119 样本清单
python -m chartaudit bench --out outputs/cli-bench-dev --split dev  # 可续跑、答案隔离的批量评测
python -m chartaudit synth --out outputs/cli-synth --count 2000     # 可复现合成柱图+XLSX/PDF
python -m chartaudit synth-eval --manifest outputs/cli-synth/manifest.json
python -m chartaudit controlled --out outputs/cli-controlled --manifest outputs/cli-synth/manifest.json
python -m chartaudit demo --out outputs/cli-phase1-acceptance       # 通过/差异/待复核三样例
```

`bench` 按 paper_id（并合并 DOI 与源文件前缀）固定划分 dev/heldout，gold 仅由评分器读取；raw chart digitization 与 end-to-end mapping/verification 分开计分，漏读与待复核计入分母，歧义 recipe 单列。评测结果含 `metrics.json`、`scored.json`、`error_cases.json`、`bench_summary.json`。完整进展见 `进展说明.md`。

## 视觉模型

内置的中国移动云 ecloud 使用 OpenAI Chat Completions 协议，预设模型为 deepseek-v4.1-flash。使用这个预设时，运行下面的命令并按提示输入密钥。模型密钥以密文保存，主密钥在独立文件中。

```powershell
.\.venv\Scripts\python.exe run_local.py --set-ecloud-key
```

启动本地服务或通用图表 CLI 时，如果没有设置 `CHARTAUDIT_AI_KEY` 且没有加密的 ecloud 密钥，可以使用根目录 `.env.local` 中的 `CHARTAUDIT_API_KEY`、`CHARTAUDIT_BASE_URL` 和 `CHARTAUDIT_MODEL`。视觉模型也支持对应的 `CHARTAUDIT_VLM_*` 配置。前端显示所选供应商和模型。需要使用系统代理时，在启动前设置 `$env:CHARTAUDIT_TRUST_ENV_PROXY = '1'`。

要使用其他供应商，可在网页的供应商设置中填写名称、接口地址、模型和密钥。管理令牌由服务端生成，保存在本机的 `.runtime/admin-token`，仅供管理员读取。密钥不随供应商列表返回。生产环境应把主密钥与数据库分开保存，仅对服务账号开放，并通过 HTTPS 访问。首次部署保留实际使用 CodeArts、云资源创建与部署的证据。

## 真实论文演示

首页「核验原论文全篇」载入正式论文和出版方源表。「演示源表差异」使用同一篇论文与测试用 Excel 副本，可查看差异及 PDF 与工作表的高亮。

首页「图 2B 对照演示」提供可重复操作的两个样例。两套都只验收图 2B 的 T60 目标柱。

- **完整通过样例**用原论文和出版方源表。T60 的 `cmk-1(lf)` 组在 Figure 2a!P4:P109 的 106 个观测齐全，页面应显示该项通过。全篇核验入口可以另行检查其他图表和正文。
- **残缺 AI 复核样例**使用标注为演示副本的 PDF 和缺少观测的 Excel。P30:P52 留空，共缺 23 个观测。打开待复核项，点击「让 AI 判断」可查看 AI 找到的线索和补充材料建议。空白仍记为缺失，系统保留待复核。
- 两个样例的 XLSX 可在首页分别下载。残缺样例旁提供配套 PDF。

项目本地样例使用 Rudgalvyte 等发表于 eLife 的开放论文，DOI 为 10.7554/eLife.103497。PDF 第 6 页有图 2。作者发布的配套 Excel 中，“Figure 2a”工作表 P 列的 106 个数值均值为 80.2895，与 PlotGround 对应题目的 80.29% 一致。核验时使用原始论文和同版本的补充材料。PlotGround 使用的 bioRxiv v2 原稿也已下载到论文目录。预印本原稿的图 2 在第 25 页，配套数据位于数据集目录中的 613419_file05.xlsx。期刊版和预印本的 PDF 页码各自保存。

- [正式论文的出版页面](https://doi.org/10.7554/eLife.103497)
- [开放获取 PDF 原文件](https://pmc-oa-opendata.s3.amazonaws.com/PMC12043318.1/PMC12043318.1.pdf)
- [作者发布的图 2 源数据](https://pmc-oa-opendata.s3.amazonaws.com/PMC12043318.1/elife-103497-fig2-data1.xlsx)
- [PlotGround-1k 数据来源](https://huggingface.co/datasets/yhzhang3/PlotGround-1k)

这两份出版文件在本机分别放在 `论文/Rudgalvyte-et-al-eLife-103497.pdf` 和 `论文/elife-103497-fig2-data1.xlsx`。对照演示用的两份 XLSX 和配套 PDF 存放在 `outputs/chartaudit-demo-20261125/`，可用 `CHARTAUDIT_DEMO_DIR` 改用其他目录。运行数据、模型密钥、演示副本和第三方下载文件均由 Git 忽略。

## 运行范围与验收

完整 PDF + XLSX 核验会独立读取图表与源表，并把需要确认的项目交给 AI 或人工复核。单图读数与通用图表上传入口可用于单独检查读图结果。

**ChartUpload 当前基础阶段：**网页上传一张 PNG/JPEG 柱图；XLSX/XLSM 可选（无工作簿时仍可导出图读 CSV，但不显示准确率或标准 CSV）。需要数据核验时固定复用 ecloud `deepseek-v4.1-flash` provider。AI 仅提出工作表、表头行、数据行范围及类别/系列/数值列坐标；发给 AI 的预览会遮蔽数字/公式单元格、普通文本中的阿拉伯数字和可识别的独立/有上下文中文数词，同时保留普通中文标签。Python 校验坐标后从原文件读取值并导出带 `source_sheet`、`source_cell` 的标准 CSV。存在多个候选或 AI 声明结构疑点时必须人工确认；越界坐标、空单元格、缺少公式缓存、损坏文件、非数值/重复表头或可识别的标题/摘要标记，以及单位/系列证据不足时保留待复核，不推算或补造数值。页面可分别下载标准 CSV 与图读 CSV。综合点匹配率以所选 AI 范围中全部可解析标准点为分母，图上漏读仍计入；未映射图点、重复键或范围/点集不能完整确定时只显示已匹配点一致率并明确降级，任何读数都不构成独立标注的盲测准确率。

ChartUpload 显式保留、展示并可导出 AI 读图中间层 JSON 和源表结构规则 JSON。等待选择时，页面展示候选规则。Python 根据读图记录校验坐标、换算图值，并按确认的规则从源表取数，生成图读 CSV、标准 CSV 与逐项对照结果。

**本阶段实现与自动检查（2026-12-02；等待负责人独立网页验收）：**`python -m pytest backend/tests/test_workbook_candidates.py -q`：19 passed；`python -m compileall -q backend`：通过；`npm.cmd run build`（frontend）：通过。较广回归命令（排除当前缺失 `extract_figures` 模块的两项测试文件）结果为 64 passed、5 skipped、7 failed；这 7 项依赖本地未提供的 eLife/demo PDF/XLSX 或本地注释资源，不是本阶段自动测试通过项。网页人工验收尚未执行。

任务完成或进入待复核后，点「导出 JSON」保存报告、PDF、源表和当前选中的证据。首页的「导入 JSON」会建一条恢复记录，并打开保存的核验项、PDF 高亮及 Excel 工作表和单元格高亮。JSON 含有原始论文和源表，分享前请按原件权限处理。

- 常规线性柱状图可按刻度和柱高读数。源表与图里的单位、数值、系列和正文结论在能确定对应关系时逐项核对。复合图可为指定子图配置区域和源表映射。
- 文件可选上传源表。材料不足时，报告显示仅 PDF 或待复核，并保留已经找到的证据。无法确定的密集曲线、通用架构图和模糊截图需要人工确认。
- LaTeX 论文先导出 PDF 供核验。基础流程图和架构图按可见文字、箭头及对应正文核对。复杂结构或缺少独立实现依据时保留待复核。
- 当前运行环境为本地。比赛云端联调、RDS／Redis 和 CodeArts 部署记录可在正式部署阶段接入。

后端验收命令为 `python -m pytest backend/tests -q`，需要安装 pytest。前端在 frontend 目录运行 `npm.cmd run build`。真实样例通过和受控差异两个入口可用来检查 PDF 与 XLSX 的定位。

在本地服务运行后，可安装 Playwright 并执行 `python frontend/tests/pdf_preview_smoke.py`。脚本用真实论文在第 4、6 页之间往返切换，并在缩放和改变窗口大小后检查 PDF 正文画布的像素内容。

## ai的想法

### 子图分割按核对任务触发

子图定位仍然有必要。核对图 2B 的某根柱子时，只要能可靠定位 B 图和目标系列，就可以开始核对。整图用于保留共享图例、坐标轴和跨面板引线，局部裁剪用于读标签、刻度和数据。需要批量导出子图，或要声明整张图的数据都已核对时，才需要逐个确认全部面板。

默认用 PDF 文字、局部 OCR、留白投影和前景轮廓提出候选。候选足够明确时由代码直接定位。OCR 漏读、多个候选重叠或附属内容归属不清时，再让视觉模型结合整图和局部图复核目标区域。模型给出的框要经过坐标、标签和相邻内容检查。若评测发现经常找不到主体框，再考虑用人工标注训练轻量 YOLO 来补充候选。

### 项目主线是逐项核对图和源表

1. **定位图中要核对的项。** 先确定图号、面板、系列、类别和单位。优先用 PDF 文字、OCR 或刻度几何读取图上数值。复杂图可由视觉模型辅助定位。保留读数位置及读图误差范围。
2. **找到源表并复算。** 用已知映射或视觉模型给出的候选定位文件、工作表、列和筛选条件。由代码读取单元格，执行均值、比例、归一化或单位换算。图上的读数要有独立的图像证据，避免用源表算出的值反推图上读数。
3. **输出结论与证据。** 数字标签按显示精度核对，像素估读按可解释的误差范围核对。结果分为「一致」「有差异」「待复核」，附上图中位置、源表行列和计算过程。整图结论还要报告已核对项和缺失项，避免把单项通过当成整图通过。

### 用现有数据集分阶段验收

用 `数据集/figures` 和 `数据集/source` 做逐项核对。通过 `数据集/questions.parquet` 的 `figure_file` 和 `source_file` 确定配对。第一阶段用已有 `recipe` 和标准答案检验源表复算，再核对从图上独立读出的目标值。第二阶段把 `recipe` 留作评分依据，让系统自行判断面板、系列和源表行列。加入修改过目标单元格的受控差异样例，验证系统能报出有证据的差异。

评测按论文划分开发集和留出集，分别记录目标定位、读图、图表对应和复算的结果，同时统计自动通过项的正确率与待复核比例。现有数据集以单项数值标注为主。整图分割需要另选样本标注所有面板边界，PDF 整图定位也要用原始 PDF 单独验收。
