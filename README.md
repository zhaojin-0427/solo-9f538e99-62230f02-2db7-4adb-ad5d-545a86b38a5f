# 山顶观测站 · ZIP32 照片补发恢复工具

单卷 ZIP32、照片 **stored（不压缩）**、**不加密**，本地文件头带有原始长度与 CRC-32。
下传链路每轮只允许补发一个 256 字节块；已收到的包里，漏收的字节被填零。
本工具解析这样的包，标出缺口，凭实收字节 + 原 CRC-32 判断哪些照片能**唯一**还原并开放原图下载，
并给出**块数最少**的补发计划；补块按号提交、逐块校验，冲突或导致无解的块整块拒收、进度不变。

## 快速开始

### Docker Compose（推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8080
```

镜像基于 `python:3.12-slim`，只用标准库，无编译依赖；容器以非 root（uid 10001）运行，
根文件系统只读、丢弃全部 capability、带 `/healthz` 健康检查。

### 直接运行（无 Docker 也可）

```bash
python3 -m ziprescue.webapp --host 0.0.0.0 --port 8080
```

要求 Python ≥ 3.8，无第三方依赖。

## 网页流程

1. **上传单卷 ZIP32**，在“漏收后填零的字节偏移”里标注全局偏移（从 0 起算）。支持
   `1024`（单点）、`1024-1028`（闭区间）、`1275:5`（起点:长度），逗号/空格/分号分隔；
   也可上传标注文件。缺口必须完整落在照片正文内，最多涉及 12 个 256 字节块。
2. 页面立即给出实收概况、缺口区间、**补发计划**（最少块号）和每张照片状态：
   `可还原/完整`（出现“下载原图”按钮）、`待定`、`无解/标注冲突`。
3. 在“按块号补交原块”处填块号并上传该块原始字节（或粘贴十六进制）。接受后清单、
   可下载列表和计划实时更新；被拒时显示原因，进度不变。

## 判定规则

- 每张照片正文长度 `L`，CRC-32 是输入的 32 位**线性**函数。已知除缺口外的全部字节时，
  每个缺失字节带来 8 个未知位：**≤ 4 个缺失字节**时 32 个校验方程可唯一解出；超过 4 个
  字节，未知量多于方程，只能保持“待定”。
- 工具对每张照片建立 GF(2) 线性方程组（32 行），由 `zlib.crc32` 的反射多项式表推导列向量，
  用二进制矩阵快速幂处理“缺口之后的零字节位移”，因此可对较大照片快速求解。
- 只有方程**相容且满秩**、解出后**重新计算 CRC 与原值一致**，才开放该照片下载。
- 补发计划只在“含缺口”的块中搜最小子集（缺口最多 12 块 → 至多 4096 种组合），
  逐照片验证补完后剩余缺口 ≤4 字节且秩满，取块数最少者（同块数取字典序最小）。
- 补块校验：先逐字节比对——非缺口位置必须与实收一致，已补齐位置不得二次冲突；
  再在副本上试应用，若任何照片从“可还原/完整”变为“无解/多解”，整块拒收，内存状态不变。

## HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 网页 |
| GET | `/healthz` | 健康检查 |
| POST | `/api/upload` | `multipart/form-data`：`archive` 文件 + 可选 `gaps` 文本；或直接二进制包 + 请求头 `X-Missing-Bytes` |
| GET | `/api/sessions/<id>` | 清单：照片、缺口、补发计划、已收/被拒块 |
| POST | `/api/sessions/<id>/blocks?block=N` | 提交第 N 块原始字节；`application/octet-stream` 或 JSON `{"data_base64": ...}` / `{"data_hex": ...}` |
| GET | `/api/sessions/<id>/photo?index=N` | 下载已唯一还原的照片（`Content-Disposition` 附件；响应头 `X-Photo-SHA256`） |

坏包统一返回 HTTP 400 与稳定错误码：`bad_header_signature`、`length_out_of_bounds`、
`truncated_archive`、`unsupported_zip_feature`、`header_mismatch`、`bad_gaps` 等，
`message` 字段给出中文原因与偏移；服务不退出，继续接收。

## 命令行

```bash
python3 -m ziprescue inspect samples/good/two_photos_5_bytes_each.zip \
    --gaps "1024-1028,1275-1279"
python3 -m ziprescue plan    <包> --gaps "..."
python3 -m ziprescue recover <包> --gaps "..." -o out/
python3 -m ziprescue apply   <包> --gaps "..." --block 4 --block-file samples/good/block_4.bin
```

## 仓库结构

```
ziprescue/
  zipscan.py    严格 ZIP32 解析与坏包诊断（stored/未加密/单卷/长度与 CRC 一致性）
  crcsolve.py   CRC-32 线性方程组：相容性、秩、唯一解
  session.py    会话：缺口校验、逐照片状态、最小补发计划、补块接收/拒收
  webapp.py     标准库 HTTP 服务（上传、清单、补块、下载）
  index.html    网页
  cli.py        命令行
samples/good/   两张照片各缺 5 字节、补第 4 块同时还原的样包 + 原始包 + 补块 + 元数据
samples/bad/    签名错误 / 长度越界 / 截断三个坏包 + 破坏说明
tools/          make_samples.py（重建样例）、selftest.py（端到端自测）、
                verify_manifest.py（独立复核：ZIP 解析 + CRC 秩 + 计划充分性/最小性）
tests/          单元 + HTTP 集成测试（48 项）
evidence/       自测输出与样例说明
```

## 样例包

`samples/good/two_photos_5_bytes_each.zip`：两张 JPEG，长度 1000 / 900 字节，
缺 5 + 5 字节，缺口都落在第 4 块（1024–1279）：

- 照片 A：包内正文偏移 48，缺口 `1024–1028`
- 照片 B：包内正文偏移 1096，缺口 `1275–1279`
- 最少补发：**块 4**（`samples/good/block_4.bin`，256 字节，SHA-256 见元数据）
- 补完后两张照片均可下载，与原图逐字节一致

## 自测

```bash
python3 -m unittest discover -s tests -v
python3 tools/selftest.py --out-dir "$SOLO_CHECK_OUTPUT_DIR"
# 或对 Compose 服务：python3 tools/selftest.py --base-url http://127.0.0.1:8080
```

`tools/verify_manifest.py` 不依赖服务内部实现，独立重算 ZIP 结构、CRC 秩与补发计划的最小性。
