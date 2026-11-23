# Godox G3 固件镜像

当前固件与历史固件按设备分类放在同一目录树 `firmwares/`，只保留原始 zip 压缩包。更新日志（中英文文本 + 官方 PDF）一并保存。

下载规则：`https://www.godox.com` + `base_url` + `/` + `firmware_url`（PDF 同目录）

## 目录结构

```
firmwares/
├── X3C/
│   ├── archives/
│   │   ├── X3C_V1.35_APP.zip      当前版本
│   │   └── X3C_V1.26_APP.zip      历史版本
│   └── docs/
│       ├── X3C Firmware Instructions.pdf
│       └── X3C_V1.26_APP.pdf
├── X3N/ ...
├── manifest.json                  当前固件清单（70 条）
├── legacy_manifest.json           历史固件清单（30 条）
└── source_manifest.json           官方清单原文
```

`manifest.json` / `legacy_manifest.json` 均不含时间戳；`content_sha256` 只由固件文件名 + sha256 + 大小计算，内容不变则不变。

## 当前固件

```bash
python download_firmwares.py
```

仅依赖 Python 标准库（3.8+）。常用参数：

| 参数 | 说明 |
| --- | --- |
| `--out-dir DIR` | 输出根目录，默认 `./firmwares` |
| `--manifest-url URL` | 自定义清单地址 |
| `--workers N` | 并发数，默认 6 |
| `--retries N` | 失败重试次数，默认 3 |
| `--timeout N` | 单次请求超时秒数，默认 60 |
| `--limit N` | 只下载前 N 个（调试用） |
| `--force` | 重新下载已存在文件 |
| `--no-docs` | 不下载更新日志 PDF |

清单中每条记录含 `update_contents`（中英文更新说明）、`update_contents_url`、`doc`、`doc_sha256`。

## 历史固件回溯

```bash
python download_legacy_firmwares.py
```

策略：以当前版本号递减生成旧版文件名，HEAD/1 字节 GET 探测；连续 `--max-misses` 次未命中后停止该设备。同时读取 `sources/*.json` 中的历史清单作为种子，覆盖跳版/回退等不规则情况。已存在的 zip/PDF 直接复用，不重复下载。

常用参数（其余同当前固件脚本）：

| 参数 | 说明 |
| --- | --- |
| `--device ID` | 只搜索指定设备，可重复 |
| `--current URL/FILE` | 当前清单，默认官方在线清单 |
| `--seed FILE ...` | 指定历史清单；默认扫描 `sources/` |
| `--max-misses N` | 连续 N 次未命中后停止，默认 5 |
| `--max-candidates N` | 每台设备最多尝试的候选版本数，默认 80 |
| `--delay SEC` | 每次探测间隔，默认 0.25 |
| `--include-current` | 也保存当前版本 |

输出写入同一 `firmwares/<设备>/`，并生成 `legacy_manifest.json`（含 `search_report`），不覆盖当前清单。

本次实测：70 台设备全扫，保存 30 个历史固件，其中 8 个仅存在于 2024-12-19 老清单，另发现 22 个更旧版本。老清单中 `AD200Pro_A_V1.6(for Version A) .zip` 的扩展名前多余空格已自动归一化。

## GitHub Actions

将本目录作为独立仓库根目录推送。`.github/workflows/update-firmwares.yml` 会：

1. 每天 UTC 03:17（北京时间 11:17）或手动触发时下载全部固件与更新日志。
2. 将 `firmwares/` 变更提交回仓库。
3. 以 `firmware-<content_sha256 前 12 位>` 为 tag 创建 Release。Release 资源按 `manifest.json` 精确列出当前固件的 zip 与 PDF，不包含历史固件。

手动触发时可勾选 `force` 强制重下。默认 `GITHUB_TOKEN` 需具备 `contents: write` 权限（workflow 已声明）；若组织禁用 token 推送，改用有推送权限的 PAT 作为 `PAT` secret，并在 checkout 步骤添加 `token: ${{ secrets.PAT }}`。
