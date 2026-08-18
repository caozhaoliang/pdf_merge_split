# PDF 自动拆分与合并工具

这是一个基于 Python 和 [`pypdf`](https://pypdf.readthedocs.io/) 的本地命令行工具，支持：

- 按**最终输出文件的实际大小**自动拆分大型 PDF。
- 严格按照命令行传入顺序合并多个 PDF。
- 尽量保留 PDF 的内部页面书签和文档元数据。
- 默认保护已有文件，避免意外覆盖。
- 在不渲染、不重新压缩页面的情况下完成处理，避免主动降低图片质量。

> [!IMPORTANT]
> 任何 PDF 重写操作通常都会使原文件中的数字签名失效。需要验证签名时，请保留原始 PDF。

## 目录

- [环境要求](#环境要求)
- [安装](#安装)
- [快速开始](#快速开始)
- [自动拆分 PDF](#自动拆分-pdf)
- [合并 PDF](#合并-pdf)
- [命令参数](#命令参数)
- [文件覆盖与操作安全](#文件覆盖与操作安全)
- [书签与元数据](#书签与元数据)
- [退出码](#退出码)
- [常见问题](#常见问题)
- [已知限制](#已知限制)
- [运行测试](#运行测试)

## 环境要求

- Python 3.10 或更高版本
- macOS、Linux 或 Windows
- 足够的临时磁盘空间；处理大型文件时，建议至少预留输入文件大小两倍的可用空间

## 安装

### 1. 获取项目

进入包含以下文件的项目目录：

```text
pdf_merge_split.py
requirements.txt
README.md
tests/
```

### 2. 创建虚拟环境

macOS 或 Linux：

```bash
python -m venv .venv
source .venv/bin/activate
```

Windows PowerShell：

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
```

### 3. 安装依赖

```bash
python -m pip install -r requirements.txt
```

安装完成后查看帮助：

```bash
python pdf_merge_split.py --help
```

## 快速开始

### 使用默认值拆分

默认把 PDF 拆成每卷不超过 **100 MiB** 的多个文件：

```bash
python pdf_merge_split.py split large.pdf
```

### 指定大小拆分

```bash
python pdf_merge_split.py split large.pdf \
  --max-size 50MiB \
  --output-dir split_output
```

### 按顺序合并

```bash
python pdf_merge_split.py merge \
  part_1.pdf part_2.pdf part_3.pdf \
  --output merged.pdf
```

## 自动拆分 PDF

### 基本命令

```bash
python pdf_merge_split.py split INPUT.pdf
```

默认输出目录位于输入文件旁边，名称为 `<输入文件名>_parts`。例如：

```text
large.pdf
large_parts/
├── large_part_001_pages_1-123.pdf
├── large_part_002_pages_124-241.pdf
└── large_part_003_pages_242-300.pdf
```

每个分卷的文件名包含：

- 原文件名
- 三位起始的分卷序号
- 该分卷在原文档中的起止页码

序号超过 `999` 后会自然增长，不会截断。

### 指定分卷大小

```bash
python pdf_merge_split.py split large.pdf --max-size 20MB
```

支持以下单位，大小写均可：

| 单位 | 含义 | 字节数 |
|---|---|---:|
| `B` | 字节 | 1 |
| `KB` | 十进制千字节 | 1,000 |
| `KiB` | 二进制千字节 | 1,024 |
| `MB` | 十进制兆字节 | 1,000,000 |
| `MiB` | 二进制兆字节 | 1,048,576 |
| `GB` | 十进制吉字节 | 1,000,000,000 |
| `GiB` | 二进制吉字节 | 1,073,741,824 |

数值可以包含小数：

```bash
python pdf_merge_split.py split large.pdf --max-size 1.5GiB
```

### 大小控制原理

PDF 页面可能共享图片、字体和其他资源，因此不能只用“原文件大小 ÷ 总页数”精确预测每个分卷的大小。本工具会：

1. 生成候选分卷。
2. 测量候选文件的实际字节数。
3. 动态扩大或缩小页码范围。
4. 找到不超过上限的最大连续页码范围。
5. 验证实际大小后发布正式文件。

因此，除“单页自身已经超过上限”的情况外，正常分卷不会超过指定大小。

如果某一单页本身已经超过目标大小，无损分页无法继续缩小该页。工具会把该单页独立输出，并在标准错误流中显示警告。

## 合并 PDF

### 基本命令

```bash
python pdf_merge_split.py merge INPUT1.pdf INPUT2.pdf \
  --output OUTPUT.pdf
```

输入文件会严格按照命令行中的先后顺序合并。例如：

```bash
python pdf_merge_split.py merge cover.pdf content.pdf appendix.pdf \
  --output complete.pdf
```

合并结果的页面顺序为：

1. `cover.pdf` 的全部页面
2. `content.pdf` 的全部页面
3. `appendix.pdf` 的全部页面

至少需要传入一个 PDF。输出路径不能与任何输入文件指向同一个文件。

## 命令参数

### `split` 子命令

```text
python pdf_merge_split.py split INPUT
    [--max-size SIZE]
    [--output-dir DIRECTORY]
    [--overwrite]
```

| 参数 | 是否必填 | 默认值 | 说明 |
|---|---|---|---|
| `INPUT` | 是 | 无 | 待拆分的 PDF 文件 |
| `--max-size SIZE` | 否 | `100MiB` | 每个正常分卷的大小上限 |
| `--output-dir DIRECTORY` | 否 | `<文件名>_parts` | 分卷输出目录 |
| `--overwrite` | 否 | 关闭 | 允许覆盖本次生成的同名分卷 |

查看详细帮助：

```bash
python pdf_merge_split.py split --help
```

### `merge` 子命令

```text
python pdf_merge_split.py merge INPUT [INPUT ...]
    --output OUTPUT
    [--overwrite]
```

| 参数 | 是否必填 | 默认值 | 说明 |
|---|---|---|---|
| `INPUT [INPUT ...]` | 是 | 无 | 按合并顺序列出的一个或多个 PDF |
| `--output OUTPUT` | 是 | 无 | 合并后的 PDF 路径 |
| `--overwrite` | 否 | 关闭 | 允许覆盖已有输出文件 |

查看详细帮助：

```bash
python pdf_merge_split.py merge --help
```

## 文件覆盖与操作安全

### 默认拒绝覆盖

如果目标文件已经存在，工具默认停止操作并报告错误，不会修改已有文件。

确认需要替换时，显式增加：

```bash
--overwrite
```

示例：

```bash
python pdf_merge_split.py merge a.pdf b.pdf \
  --output merged.pdf \
  --overwrite
```

### 临时文件与中断

- 输入 PDF 始终以只读方式打开。
- 输出会先写入目标目录中的临时文件，成功后再发布为正式文件。
- 按下 `Ctrl+C` 中断时，尚未发布的临时文件会被清理。
- 拆分过程中已经成功生成的正式分卷会予以保留。
- 工具不会自动删除或修改原始 PDF。

## 书签与元数据

工具采用“尽量保留”的策略：

- 拆分时保留目标位于当前页码范围内的兼容书签。
- 合并时自动调整各输入文件书签的页码偏移。
- 拆分结果继承原 PDF 的兼容元数据。
- 合并结果采用第一个输入 PDF 的兼容元数据。
- 外部文件跳转、网络链接、脚本动作、损坏书签等内容可能无法复制。
- 如果书签导入失败，工具会发出警告并退化为仅复制页面，不让非核心书签问题阻止页面处理。

## 退出码

| 退出码 | 含义 |
|---:|---|
| `0` | 操作成功；可能存在非致命警告 |
| `1` | PDF 校验、读取、拆分、合并或写入失败 |
| `2` | 命令行参数无效 |
| `130` | 用户按下 `Ctrl+C` 中断 |

在脚本或自动化任务中，可以根据退出码判断操作结果。

## 常见问题

### 为什么分卷没有刚好达到目标大小？

PDF 页面大小并不均匀，而且页面之间可能共享资源。工具保证正常分卷不超过上限，但不保证每个分卷都恰好接近上限。

### 为什么一个分卷仍然超过了上限？

仅当某一单页本身已经超过上限时才会发生。该页无法通过继续拆分页码来缩小，工具会将它单独输出并显示警告。

### 拆分或合并会降低图片质量吗？

工具不会把页面渲染成图片，也不会主动重新压缩页面内容，因此不会主动降低图片质量。

### 为什么处理大型 PDF 需要较长时间？

为了保证实际文件大小不超过限制，工具需要多次试写并测量候选分卷。PDF 越大、页数越多，处理时间和临时磁盘使用量就可能越高。

### 可以处理加密 PDF 吗？

当前版本不支持加密 PDF。请先使用合法密码在可信工具中解密，再进行拆分或合并。

### 可以直接覆盖原 PDF 吗？

不可以。合并输出路径不得与任一输入文件相同。这样可以避免处理失败时破坏原文件。

## 已知限制

- 不支持解密受密码保护的 PDF。
- 不负责修复损坏或结构严重异常的 PDF。
- 不支持按图片质量或压缩率缩小单页。
- 不保证分卷大小恰好接近上限。
- 某些复杂、损坏或非页面型书签可能无法保留。
- PDF 表单、附件、JavaScript 动作等高级对象不保证完整保留。
- 任何重写操作通常都会使原有数字签名失效。
- 超大 PDF 的动态试写过程可能耗时较长，并占用较多临时磁盘空间。

## 运行测试

运行完整测试套件：

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

执行 Python 编译检查：

```bash
python -m py_compile pdf_merge_split.py tests/test_pdf_merge_split.py
```

当前测试覆盖以下主要行为：

- 大小参数解析与格式化
- 输入 PDF 校验
- 页面及元数据复制
- 拆分大小上限
- 单页超限处理
- 分卷命名和页面顺序
- 合并顺序和书签页码偏移
- 默认覆盖保护与显式覆盖
- 异常及中断后的临时文件清理
- CLI 帮助和退出码

## 项目结构

```text
.
├── pdf_merge_split.py
├── requirements.txt
├── README.md
├── tests/
│   ├── __init__.py
│   └── test_pdf_merge_split.py
└── docs/
    └── superpowers/
        ├── plans/
        └── specs/
```
