# 样例包说明（两张照片各缺 5 字节，补一块同时还原）

## 包结构

` samples/good/two_photos_5_bytes_each.zip ` 共 2146 字节 = 9 个 256 字节块（末块 98 字节）。

| 项 | 照片 A | 照片 B |
| --- | --- | --- |
| 名字 | `ridge-camera-a.jpg` | `ridge-camera-b.jpg` |
| 本地头偏移 | 0 | 1048 |
| 正文偏移 | 48 | 1096 |
| 正文长度 | 1000 | 900 |
| 原 CRC32 | `eeb44f49` | `381e6ec8` |
| 缺口（包内全局偏移） | `1024,1025,1026,1027,1028` | `1275,1276,1277,1278,1279` |
| 缺口在原图中的值 | `a9 fc 90 e0 a7` | `e6 72 ed a7 05` |

两段缺口都位于 **第 4 块（字节 1024–1279）**。该块同时覆盖照片 A 的尾部（A 正文到 1047）
和照片 B 的正文，因此补发 1 块即可让两张照片各剩 0 个缺失字节、直接通过原 CRC 校验。

- 补发块号：**4**
- 补发内容：`samples/good/block_4.bin`（256 字节）
- SHA-256：`e65c57edc60e8e4f61ae285fe9577cc4c062e1c4f6d69e6a4376a99c714d2e54`
- 全局偏移 1024–1279 的十六进制见 `two_photos_5_bytes_each.json` 的 `plan_block_hex`

> 注意：5 个缺失字节 = 40 个未知位 > 32 个 CRC 方程，所以**未补块前两张照片都只能是“待定”**；
> 补齐这块后才变成“完整/可下载”。这正是“补一块就能同时还原”的含义：补块本身提供真实字节，
> CRC 只负责确认补块后数据自洽。

## 一次完整操作（HTTP）

```bash
# 1) 上传填零包并标注缺口
curl -X POST http://localhost:8080/api/upload \
  -F archive=@samples/good/two_photos_5_bytes_each.zip \
  -F gaps='1024-1028, 1275-1279'
# -> 201，retransmit_plan.blocks == [4]，两张照片 status == "pending"

# 2) 补发第 4 块
curl -X POST 'http://localhost:8080/api/sessions/<id>/blocks?block=4' \
  -H 'Content-Type: application/octet-stream' \
  --data-binary @samples/good/block_4.bin
# -> 200，accepted == true，两张照片 status == "complete"，downloadable == true

# 3) 下载原图
curl -OJ 'http://localhost:8080/api/sessions/<id>/photo?index=0'
curl -OJ 'http://localhost:8080/api/sessions/<id>/photo?index=1'
```

两张下载文件的 SHA-256 与 `two_photos_5_bytes_each.json` 中的记录一致，且与原包的正文逐字节相同。

## 坏包样例

见 `samples/bad/README.md`；HTTP 层返回的稳定错误码见根目录 README 的接口表。
