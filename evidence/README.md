# 验证证据

本目录保存生成物与自测结果，便于复核，不参与运行时逻辑。

| 文件 | 内容 |
| --- | --- |
| `sample_walkthrough.md` | 两张照片各缺 5 字节的样包逐项说明与一次完整 HTTP 操作记录 |
| `out/selftest_report.json` | `tools/selftest.py` 最新一次端到端自测的 JSON 报告（16 项检查） |
| `test_run.txt` | 单元 + HTTP 集成测试的完整输出（48 项） |
| `manifest_before.json` / `manifest_after.json` | 修复前 / 补第 4 块后的服务清单快照 |
| `verify_before.json` / `verify_after.json` | 独立复核工具对上述快照的判定（计划充分且最小） |

## 复现

```bash
python3 -m unittest discover -s tests -v 2>&1 | tee evidence/test_run.txt
python3 tools/selftest.py --out-dir evidence/out
python3 tools/verify_manifest.py \
    --manifest evidence/manifest_before.json \
    --archive samples/good/two_photos_5_bytes_each.zip \
    --gaps "1024-1028,1275-1279" \
    --original samples/good/two_photos_5_bytes_each.original.zip
python3 tools/verify_manifest.py \
    --manifest evidence/manifest_after.json \
    --archive samples/good/two_photos_5_bytes_each.zip \
    --gaps "1024-1028,1275-1279" \
    --original samples/good/two_photos_5_bytes_each.original.zip --filled 4
```

样例包本身与预期值均由 `tools/make_samples.py` 确定性生成（种子来自文件名），
可直接重跑重建并比对 SHA-256。
