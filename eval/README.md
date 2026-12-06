# 模块三检索评测

[题集](dataset.json)包含历史基准 31 题、历史复核 4 题和模块三复核 11 题。命令对每题使用同一个已发布手册、文本和 `top_k`，分别请求 `lexical`、`vector`、`hybrid`。运行前核对手册型号、版本、引用位置及已导入 PDF 的 SHA-256。手册 ID 和来源记录在题集内。

## 复跑准备

先按 [项目启动说明](../README.md#docker-compose) 启动并导入示例手册。题集的 ATV12 条目使用自带的 `atv12-2018` 示例记录。通过主管账号的「手册管理」另行导入以下两份完整官方 PDF，填写表中的 ID 和版本，选择对应的 PDF 页码区间，核对草稿后发布。页码从 PDF 第一页开始计数。完整 PDF 请从厂商获取，并与 [题集](dataset.json) 中的 SHA-256 对照。

| 型号 | 手册 ID | 版本 | PDF 页码 | 官方来源 |
| --- | --- | --- | --- | --- |
| ATV320 | `atv320-full-v06` | `NVE41295 · 06` | 404–420 | [NVE41295](https://www.se.com/sg/en/download/document/NVE41295/) |
| ATV340 | `atv340-full-v11` | `NVE61643 · 11` | 585–624 | [NVE61643](https://www.se.com/sg/en/download/document/NVE61643/) |

启用 Ollama 向量模型后运行对照。问答评测另外需要 Ollama 生成模型。使用本文各命令时，将 `REPAIR_EVAL_URL` 设为实际端口对应的地址。

## 运行

在项目根目录运行。通过环境变量提供当前用户的 `REPAIR_EVAL_TOKEN`，或通过 `REPAIR_EVAL_USERNAME` 与 `REPAIR_EVAL_PASSWORD` 登录。三种角色均可运行评测。服务地址默认 `http://127.0.0.1:8010`，可用 `REPAIR_EVAL_URL` 或 `--base-url` 指定。

```powershell
.\.venv\Scripts\python.exe -m eval.run --report .runtime/eval-module3.json
.\.venv\Scripts\python.exe -m eval.run --split module3_holdout --warmup --ask --ask-strategy hybrid --require-effective --report .runtime/eval-module3-holdout.json
```

`--top-k` 默认为 3，可设为 1–10。`--split` 可重复，支持 `benchmark`、`previous_holdout` 和 `module3_holdout`。`--ask` 额外核对已标注问题的状态、来源和逐字引文。生成文本可按题目的 `review` 字段复核。

`--ask` 默认运行普通问答接口。加 `--ask-strategy hybrid` 可通过 Agent 显式测试混合检索问答，也可选择 `lexical` 或 `vector`。报告记录路由、实际策略、降级原因和引用是否属于该次检索的证据清单。`--warmup` 为每份有描述题的手册发出一次向量预热请求，结果单列在 `warmup` 中，耗时独立于正式评测。

## 报告

- `observed` 给出调用方可见结果，包括精确码、型号约束和降级。每题记录请求策略、实际策略、降级原因和引用。
- `effective_only` 统计实际运行各策略的样本。`paired_backends` 用三种策略都实际运行的同一批题进行比较，便于查看排序器差异。
- 指标含 Hit@1、Hit@k、Recall@k、MRR@k、否定题正确率、检索状态正确率、引用正确率、跨手册引用数和 HTTP 耗时。否定题需同时满足期望状态和空结果。结果按题集分组和测试类别汇总。
- 脚本把请求或响应契约错误以及越出所选手册的引用作为失败。`--require-effective` 要求没有后端降级且存在可比较样本。`--min-paired-hybrid-recall` 可要求共同样本上的混合检索召回率达到指定阈值。评测完成后写出 JSON，再以退出码 0 或 1 表示门槛结果。题集、认证或手册预检失败以退出码 2 结束。

## Cross-Encoder 对照

在 `REPAIR_RERANK_MODEL_DIR` 指定本地模型目录，其中包含模型发布页固定修订 `1427fd652930e4ba29e8149678df786c240d8825` 的 `tokenizer.json` 和 `onnx/model_quint8_avx2.onnx`。两个文件都放在目录根部。服务在首次加载时校验 SHA-256，通过 ONNX Runtime 在本机 CPU 推理。已验证环境为 `onnxruntime==1.25.1` 和 `tokenizers==0.22.2`。 [模型说明](https://huggingface.co/cross-encoder/mmarco-mMiniLMv2-L12-H384-v1) · [固定修订](https://huggingface.co/cross-encoder/mmarco-mMiniLMv2-L12-H384-v1/tree/1427fd652930e4ba29e8149678df786c240d8825)

```powershell
.\.venv\Scripts\python.exe -m eval.run --rerank-ab --warmup --require-effective --report .runtime/eval-rerank-ab.json
```

评测给同一个 `/api/v1/retrieve` 接口提交两次同题同参的混合检索，分别设置 `rerank:false` 和 `rerank:true`。两侧沿用相同手册内、按 RRF 排好且最多十条的候选池。每题交替请求顺序。报告逐题核对两个候选池的顺序一致，另计预热、实际重排、快捷路径、少于两条候选和降级。P95 来自 HTTP 检索响应耗时，重排推理阶段有单独计时。

本机预热后，两组各 46 题且候选池全部一致。全量 Recall@3 与 MRR@3 取 36 道有答案题，P95 取全量 46 道。实际重排 19 道，其中 18 道有答案。其余 27 道为 17 道精确码、5 道确定性约束、3 道单候选、2 道空候选。两组均无降级和越出所选手册的引用。

| 指标 | 混合 RRF | 同池 Cross-Encoder |
| --- | ---: | ---: |
| 全量 Recall@3 | 94.44% | 88.89% |
| 全量 MRR@3 | 0.9306 | 0.8843 |
| 全量检索 P95 | 100.78 ms | 346.54 ms |
| 实际重排配对 Recall@3 | 88.89% | 77.78% |
| 实际重排配对 MRR@3 | 0.8611 | 0.7685 |
| 实际重排配对检索 P95 | 110.26 ms | 601.58 ms |

当前权重在此题集降低了召回和首条相关结果的排名，并增加了响应耗时，因此保留 `REPAIR_RERANK_DEFAULT=0`。已配置模型的调用方可显式发送 `rerank:true` 实验。 [公开报告与逐题数值](evidence/rerank-ab-summary.json)
