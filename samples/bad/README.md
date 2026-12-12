# 坏包样例

| 文件 | 期望错误码 | 破坏方式 |
| --- | --- | --- |
| `bad_header_signature.zip` | `bad_header_signature` | 包首本地文件头 `PK\x03\x04` 被改成 `PX\x03\x04` |
| `bad_length_out_of_bounds.zip` | `length_out_of_bounds` | 第一张照片在本地头和中央目录中的长度被改大 10,000,000 字节，正文终点越过包尾 |
| `bad_truncated.zip` | `truncated_archive` | 包在照片正文中间被截断（391 / 1618 字节），缺少正文尾部、中央目录和结尾记录 |

`bad_cases.json` 记录了每个包的具体破坏偏移与原始/现值，供自动核对。
服务遇到这些包时返回 HTTP 400、稳定错误码和中文原因，进程不退出，后续请求照常处理。
