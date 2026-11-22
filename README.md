# Godox G3 固件镜像

自动下载 [官方固件清单](https://www.godox.com/Downloads/G3_firmwares.json) 中的全部固件。

下载规则：`https://www.godox.com` + `base_url` + `/` + `firmware_url`

## 本地运行

```bash
python download_firmwares.py
```

仅依赖 Python 标准库（3.8+）。常用参数：

| 参数 | 说明 |
| --- | --- |
| `--out-dir DIR` | 输出目录，默认 `./firmwares` |
| `--manifest-url URL` | 自定义清单地址 |
| `--workers N` | 并发数，默认 6 |
| `--retries N` | 失败重试次数，默认 3 |
| `--timeout N` | 单次请求超时秒数，默认 60 |
| `--limit N` | 只下载前 N 个（调试用） |
| `--force` | 重新下载已存在文件 |
| `--no-extract` | 只保留 zip，不解压 bin |

输出结构：

```
firmwares/
├── archives/<firmware_url>       官方 zip 原件
├── bins/<压缩包名>/<内部文件>     解压出的 .bin
├── source_manifest.json          官方清单原文
└── manifest.json                 镜像清单（sha256、大小、版本、日期、内容指纹）
```

`manifest.json` 不含时间戳；`content_sha256` 由固件文件名 + sha256 + 大小计算，内容不变则不变。

## GitHub Actions

将本目录作为独立仓库根目录推送。`.github/workflows/update-firmwares.yml` 会：

1. 每天 UTC 03:17（北京时间 11:17）或手动触发时下载全部固件。
2. 将 `firmwares/` 变更提交回仓库。
3. 以 `firmware-<content_sha256 前 12 位>` 为 tag 创建 Release，附带全部 zip、镜像清单和官方清单；tag 已存在则跳过。

手动触发时可勾选 `force` 强制重下。默认 `GITHUB_TOKEN` 需具备 `contents: write` 权限（workflow 已声明）；若组织禁用 token 推送，改用有推送权限的 PAT 作为 `PAT` secret，并在 checkout 步骤添加 `token: ${{ secrets.PAT }}`。
