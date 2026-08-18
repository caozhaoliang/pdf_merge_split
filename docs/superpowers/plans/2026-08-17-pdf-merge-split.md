# PDF Merge and Split Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 构建一个跨平台 Python 命令行脚本，能够按实际文件大小无损拆分大型 PDF，并按显式输入顺序合并多个 PDF。

**Architecture:** 所有用户入口位于 `pdf_merge_split.py`，但内部按大小解析、输入校验、候选文件生成、分卷搜索、原子发布、合并和 CLI 调度划分为独立函数。拆分采用真实临时 PDF 试写、指数扩张与二分查找；页面和可兼容书签由 `pypdf.PdfWriter.append()` 导入，书签异常时退化为仅复制页面。

**Tech Stack:** Python 3.10+、pypdf 6.x、标准库 argparse/dataclasses/decimal/pathlib/tempfile/unittest

---

## 文件职责

- Create: `pdf_merge_split.py` — 命令行入口、领域类型、拆分和合并实现。
- Create: `requirements.txt` — 固定兼容的 `pypdf` 主版本范围。
- Create: `tests/__init__.py` — 允许按模块运行单个测试类。
- Create: `tests/test_pdf_merge_split.py` — 动态构造 PDF 的单元测试及 CLI 集成测试。
- Create: `README.md` — 安装、命令示例、大小语义、安全行为和限制。
- Existing reference: `docs/superpowers/specs/2026-08-17-pdf-merge-split-design.md` — 已批准的行为规范，不修改。

当前目录不是 Git 仓库。每个任务仍列出标准提交命令；实际执行时只有在用户后来初始化 Git 后才运行这些提交命令，否则将检查点记录在实施结果中但不执行提交。

### Task 1: 建立依赖、领域类型和大小解析

**Files:**
- Create: `requirements.txt`
- Create: `tests/__init__.py`
- Create: `tests/test_pdf_merge_split.py`
- Create: `pdf_merge_split.py`

- [ ] **Step 1: 写入依赖声明**

创建 `requirements.txt`：

```text
pypdf>=6.0,<7
```

- [ ] **Step 2: 创建测试包并写大小解析失败测试**

创建空文件 `tests/__init__.py`，创建 `tests/test_pdf_merge_split.py`：

```python
from __future__ import annotations

import unittest

from pdf_merge_split import DEFAULT_MAX_SIZE, format_size, parse_size


class SizeParsingTests(unittest.TestCase):
    def test_default_size_is_100_mib(self) -> None:
        self.assertEqual(DEFAULT_MAX_SIZE, 100 * 1024 * 1024)

    def test_parse_supported_units(self) -> None:
        cases = {
            "1B": 1,
            "1KB": 1_000,
            "1KiB": 1_024,
            "1.5 MB": 1_500_000,
            "2mib": 2 * 1024 * 1024,
            "1GB": 1_000_000_000,
            "1GiB": 1024**3,
        }
        for raw_value, expected in cases.items():
            with self.subTest(raw_value=raw_value):
                self.assertEqual(parse_size(raw_value), expected)

    def test_parse_rejects_invalid_or_non_positive_values(self) -> None:
        for raw_value in ("", "0MB", "-1MB", "10", "MB", "1TB", "abc"):
            with self.subTest(raw_value=raw_value):
                with self.assertRaisesRegex(ValueError, "大小"):
                    parse_size(raw_value)

    def test_format_size_uses_binary_units(self) -> None:
        self.assertEqual(format_size(1_572_864), "1.50 MiB")


if __name__ == "__main__":
    unittest.main()
```

- [ ] **Step 3: 运行测试并确认因模块缺失而失败**

Run:

```bash
python -m unittest tests.test_pdf_merge_split.SizeParsingTests -v
```

Expected: FAIL，包含 `ModuleNotFoundError: No module named 'pdf_merge_split'`。

- [ ] **Step 4: 实现领域类型和大小解析**

创建 `pdf_merge_split.py`：

```python
from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

DEFAULT_MAX_SIZE = 100 * 1024 * 1024
SIZE_PATTERN = re.compile(
    r"^\s*(\d+(?:\.\d+)?)\s*(B|KB|KIB|MB|MIB|GB|GIB)\s*$",
    re.IGNORECASE,
)
SIZE_FACTORS = {
    "B": 1,
    "KB": 1_000,
    "KIB": 1_024,
    "MB": 1_000_000,
    "MIB": 1_048_576,
    "GB": 1_000_000_000,
    "GIB": 1_073_741_824,
}


class PdfToolError(Exception):
    """表示可直接展示给用户的 PDF 处理错误。"""


@dataclass(frozen=True)
class Candidate:
    """表示一个经过实测的临时分卷。"""

    path: Path
    start: int
    end: int
    size: int


@dataclass(frozen=True)
class PartResult:
    """表示一个已经发布的分卷结果。"""

    path: Path
    start: int
    end: int
    size: int
    exceeds_limit: bool


@dataclass
class WarningCollector:
    """收集去重后的非致命警告。"""

    messages: list[str] = field(default_factory=list)
    _seen: set[str] = field(default_factory=set)

    def add(self, message: str) -> None:
        """只记录一次相同的警告。"""
        if message not in self._seen:
            self._seen.add(message)
            self.messages.append(message)


def parse_size(raw_value: str) -> int:
    """把带单位的大小字符串转换为字节数。

    Args:
        raw_value: 包含数值和 B、KB、KiB、MB、MiB、GB 或 GiB 单位的字符串。

    Returns:
        向下取整后的正整数字节数。

    Raises:
        ValueError: 输入格式无效或结果不是正数。
    """
    match = SIZE_PATTERN.fullmatch(raw_value)
    if match is None:
        raise ValueError(f"大小格式无效：{raw_value!r}")

    try:
        number = Decimal(match.group(1))
    except InvalidOperation as exc:
        raise ValueError(f"大小格式无效：{raw_value!r}") from exc

    size = int(number * SIZE_FACTORS[match.group(2).upper()])
    if size <= 0:
        raise ValueError("大小必须大于 0 字节")
    return size


def format_size(size: int) -> str:
    """把字节数格式化为 MiB。"""
    return f"{size / (1024 * 1024):.2f} MiB"
```

- [ ] **Step 5: 运行大小解析测试**

Run:

```bash
python -m unittest tests.test_pdf_merge_split.SizeParsingTests -v
```

Expected: 4 tests PASS。

- [ ] **Step 6: 建立版本检查点**

Git 已初始化时运行：

```bash
git add requirements.txt pdf_merge_split.py tests/__init__.py tests/test_pdf_merge_split.py
git commit -m "feat: add PDF tool foundations"
```

当前目录仍非 Git 仓库时跳过命令，并记录“Task 1 未提交：目录不是 Git 仓库”。

### Task 2: 实现输入校验、读取器生命周期和元数据清洗

**Files:**
- Modify: `pdf_merge_split.py`
- Modify: `tests/test_pdf_merge_split.py`

- [ ] **Step 1: 为测试 PDF 工厂和输入校验写失败测试**

在 `tests/test_pdf_merge_split.py` 的导入区加入：

```python
import tempfile
from pathlib import Path

from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, TextStringObject
```

把被测模块导入改为：

```python
from pdf_merge_split import (
    DEFAULT_MAX_SIZE,
    PdfToolError,
    close_reader,
    format_size,
    load_reader,
    parse_size,
    validate_pdf_path,
)
```

在 `SizeParsingTests` 后加入：

```python
def create_pdf(path: Path, markers: list[str]) -> None:
    """创建带自定义页面标识的测试 PDF。"""
    writer = PdfWriter()
    for marker in markers:
        page = writer.add_blank_page(width=200, height=200)
        page[NameObject("/Marker")] = TextStringObject(marker)
    writer.add_metadata({"/Title": "测试文档", "/Author": "测试作者"})
    writer.write(path)
    writer.close()


class InputValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_validate_accepts_pdf_case_insensitively(self) -> None:
        input_path = self.root / "sample.PDF"
        create_pdf(input_path, ["A"])
        self.assertEqual(validate_pdf_path(input_path), input_path.resolve())

    def test_validate_rejects_missing_non_file_and_non_pdf(self) -> None:
        directory = self.root / "folder.pdf"
        directory.mkdir()
        text_file = self.root / "sample.txt"
        text_file.write_text("not a PDF", encoding="utf-8")

        invalid_paths = (self.root / "missing.pdf", directory, text_file)
        for invalid_path in invalid_paths:
            with self.subTest(invalid_path=invalid_path):
                with self.assertRaises(PdfToolError):
                    validate_pdf_path(invalid_path)

    def test_load_reader_rejects_corrupt_empty_and_encrypted_pdf(self) -> None:
        corrupt_path = self.root / "corrupt.pdf"
        corrupt_path.write_bytes(b"not a PDF")

        empty_path = self.root / "empty.pdf"
        empty_writer = PdfWriter()
        empty_writer.write(empty_path)
        empty_writer.close()

        encrypted_path = self.root / "encrypted.pdf"
        encrypted_writer = PdfWriter()
        encrypted_writer.add_blank_page(width=100, height=100)
        encrypted_writer.encrypt("secret")
        encrypted_writer.write(encrypted_path)
        encrypted_writer.close()

        for invalid_path in (corrupt_path, empty_path, encrypted_path):
            with self.subTest(invalid_path=invalid_path):
                with self.assertRaises(PdfToolError):
                    load_reader(invalid_path)

    def test_load_reader_returns_non_encrypted_document(self) -> None:
        input_path = self.root / "sample.pdf"
        create_pdf(input_path, ["A", "B"])
        reader = load_reader(input_path)
        try:
            self.assertEqual(len(reader.pages), 2)
        finally:
            close_reader(reader)
```

- [ ] **Step 2: 运行校验测试并确认缺少函数**

Run:

```bash
python -m unittest tests.test_pdf_merge_split.InputValidationTests -v
```

Expected: FAIL，导入错误指出 `close_reader`、`load_reader` 或 `validate_pdf_path` 尚不存在。

- [ ] **Step 3: 实现校验、读取和元数据函数**

在 `pdf_merge_split.py` 的 `pathlib` 导入后加入：

```python
from typing import Any

from pypdf import PdfReader
from pypdf.errors import PdfReadError
```

在文件末尾加入：

```python
def validate_pdf_path(path: Path) -> Path:
    """验证并规范化输入 PDF 路径。"""
    try:
        resolved = path.expanduser().resolve(strict=True)
    except OSError as exc:
        raise PdfToolError(f"输入文件不存在或无法访问：{path}") from exc

    if not resolved.is_file():
        raise PdfToolError(f"输入路径不是普通文件：{path}")
    if resolved.suffix.lower() != ".pdf":
        raise PdfToolError(f"输入文件扩展名必须是 .pdf：{path}")
    return resolved


def load_reader(path: Path) -> PdfReader:
    """打开并验证未加密且至少包含一页的 PDF。"""
    try:
        reader = PdfReader(str(path), strict=False)
        if reader.is_encrypted:
            close_reader(reader)
            raise PdfToolError(f"暂不支持加密 PDF：{path}")
        if len(reader.pages) == 0:
            close_reader(reader)
            raise PdfToolError(f"PDF 不包含任何页面：{path}")
        return reader
    except PdfToolError:
        raise
    except (OSError, PdfReadError, ValueError) as exc:
        raise PdfToolError(f"无法读取 PDF：{path}（{exc}）") from exc


def close_reader(reader: PdfReader) -> None:
    """关闭 PdfReader 内部持有的输入流。"""
    stream: Any = getattr(reader, "stream", None)
    close_method = getattr(stream, "close", None)
    if callable(close_method):
        close_method()


def clean_metadata(
    reader: PdfReader,
    warnings: WarningCollector,
) -> dict[str, str]:
    """提取可安全交给 PdfWriter 的字符串元数据。"""
    try:
        source = reader.metadata
    except Exception as exc:
        warnings.add(f"无法读取文档元数据，已跳过：{type(exc).__name__}")
        return {}

    if not source:
        return {}

    metadata: dict[str, str] = {}
    for key, value in source.items():
        if not isinstance(key, str) or not key.startswith("/") or value is None:
            warnings.add("发现不兼容的文档元数据字段，已跳过")
            continue
        try:
            metadata[key] = str(value)
        except Exception:
            warnings.add(f"元数据字段 {key} 无法转换为文本，已跳过")
    return metadata
```

这里对元数据访问使用宽泛异常捕获，是因为它属于可降级的非核心功能；页面读取错误仍由 `load_reader()` 或后续页面复制直接失败。

- [ ] **Step 4: 运行校验测试**

Run:

```bash
python -m unittest tests.test_pdf_merge_split.InputValidationTests -v
```

Expected: 4 tests PASS。

- [ ] **Step 5: 运行当前全部测试**

Run:

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

Expected: 8 tests PASS。

- [ ] **Step 6: 建立版本检查点**

Git 已初始化时运行：

```bash
git add pdf_merge_split.py tests/test_pdf_merge_split.py
git commit -m "feat: validate PDF inputs"
```

### Task 3: 生成带元数据和书签降级能力的候选分卷

**Files:**
- Modify: `pdf_merge_split.py`
- Modify: `tests/test_pdf_merge_split.py`

- [ ] **Step 1: 扩展测试工厂并写候选分卷失败测试**

在 `tests/test_pdf_merge_split.py` 的 pypdf 导入后加入：

```python
from pypdf.generic import DecodedStreamObject, NameObject, TextStringObject
```

把 `create_pdf()` 替换为：

```python
def create_pdf(
    path: Path,
    markers: list[str],
    payload_size: int = 0,
    outline_pages: list[int] | None = None,
) -> None:
    """创建带页面标识、可选负载和书签的测试 PDF。"""
    writer = PdfWriter()
    for index, marker in enumerate(markers):
        page = writer.add_blank_page(width=200, height=200)
        page[NameObject("/Marker")] = TextStringObject(marker)
        if payload_size > 0:
            stream = DecodedStreamObject()
            payload = (f"% page-{index}-".encode("ascii") + b"x" * payload_size)
            stream.set_data(payload)
            page[NameObject("/Contents")] = writer._add_object(stream)

    for page_number in outline_pages or []:
        writer.add_outline_item(
            title=f"书签-{page_number + 1}",
            page_number=page_number,
        )

    writer.add_metadata({"/Title": "测试文档", "/Author": "测试作者"})
    writer.write(path)
    writer.close()
```

把被测模块导入扩展为：

```python
from pdf_merge_split import (
    DEFAULT_MAX_SIZE,
    PdfToolError,
    WarningCollector,
    close_reader,
    format_size,
    load_reader,
    parse_size,
    validate_pdf_path,
    write_candidate,
)
```

在 `InputValidationTests` 后加入：

```python
class CandidateWritingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.input_path = self.root / "source.pdf"
        create_pdf(
            self.input_path,
            ["A", "B", "C", "D"],
            payload_size=2_048,
            outline_pages=[0, 1, 3],
        )
        self.reader = load_reader(self.input_path)

    def tearDown(self) -> None:
        close_reader(self.reader)
        self.temporary_directory.cleanup()

    def test_write_candidate_copies_requested_pages_and_metadata(self) -> None:
        warnings = WarningCollector()
        candidate = write_candidate(
            reader=self.reader,
            start=1,
            end=3,
            output_dir=self.root,
            metadata={"/Title": "测试文档"},
            warnings=warnings,
        )
        try:
            result = PdfReader(str(candidate.path))
            self.assertEqual(candidate.start, 1)
            self.assertEqual(candidate.end, 3)
            self.assertEqual(candidate.size, candidate.path.stat().st_size)
            self.assertEqual(len(result.pages), 2)
            self.assertEqual(
                [str(page["/Marker"]) for page in result.pages],
                ["B", "C"],
            )
            self.assertEqual(result.metadata.title, "测试文档")
        finally:
            candidate.path.unlink(missing_ok=True)

    def test_write_candidate_rejects_invalid_page_range(self) -> None:
        warnings = WarningCollector()
        for start, end in ((-1, 1), (1, 1), (0, 5)):
            with self.subTest(start=start, end=end):
                with self.assertRaises(PdfToolError):
                    write_candidate(
                        self.reader,
                        start,
                        end,
                        self.root,
                        {},
                        warnings,
                    )

    def test_candidate_contains_only_in_range_outlines(self) -> None:
        warnings = WarningCollector()
        candidate = write_candidate(
            self.reader,
            1,
            4,
            self.root,
            {},
            warnings,
        )
        try:
            result = PdfReader(str(candidate.path))
            titles = [str(item.title) for item in result.outline]
            self.assertIn("书签-2", titles)
            self.assertIn("书签-4", titles)
            self.assertNotIn("书签-1", titles)
        finally:
            candidate.path.unlink(missing_ok=True)
```

- [ ] **Step 2: 运行候选分卷测试并确认失败**

Run:

```bash
python -m unittest tests.test_pdf_merge_split.CandidateWritingTests -v
```

Expected: FAIL，导入错误指出 `write_candidate` 尚不存在。

- [ ] **Step 3: 实现临时文件清理和候选写入**

在 `pdf_merge_split.py` 导入区加入：

```python
import os
import tempfile

from pypdf import PdfWriter
```

在 `clean_metadata()` 后加入：

```python
def remove_file(path: Path | None) -> None:
    """删除临时文件；不存在时保持幂等。"""
    if path is None:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def build_range_writer(
    reader: PdfReader,
    start: int,
    end: int,
    metadata: dict[str, str],
    warnings: WarningCollector,
) -> PdfWriter:
    """构造页码范围写入器，书签失败时退化为仅复制页面。"""
    writer = PdfWriter()
    try:
        writer.append(reader, pages=(start, end), import_outline=True)
    except Exception as exc:
        writer.close()
        warnings.add(
            f"部分书签不兼容，分卷将仅保留页面：{type(exc).__name__}"
        )
        writer = PdfWriter()
        writer.append(reader, pages=(start, end), import_outline=False)

    if metadata:
        try:
            writer.add_metadata(metadata)
        except Exception as exc:
            warnings.add(f"文档元数据无法写入，已跳过：{type(exc).__name__}")
    return writer


def write_candidate(
    reader: PdfReader,
    start: int,
    end: int,
    output_dir: Path,
    metadata: dict[str, str],
    warnings: WarningCollector,
) -> Candidate:
    """把连续页码范围写入同目录临时文件并返回实测结果。"""
    total_pages = len(reader.pages)
    if start < 0 or end <= start or end > total_pages:
        raise PdfToolError(
            f"内部页码范围无效：[{start}, {end})，总页数 {total_pages}"
        )

    file_descriptor, raw_path = tempfile.mkstemp(
        prefix=".pdf-tool-candidate-",
        suffix=".tmp.pdf",
        dir=output_dir,
    )
    os.close(file_descriptor)
    temporary_path = Path(raw_path)
    writer: PdfWriter | None = None
    try:
        writer = build_range_writer(reader, start, end, metadata, warnings)
        writer.write(str(temporary_path))
        size = temporary_path.stat().st_size
        return Candidate(temporary_path, start, end, size)
    except BaseException:
        remove_file(temporary_path)
        raise
    finally:
        if writer is not None:
            writer.close()
```

`BaseException` 仅用于确保 `KeyboardInterrupt` 时也删除尚未返回的临时文件，然后原样重新抛出；业务错误不会被吞掉。

- [ ] **Step 4: 运行候选分卷测试**

Run:

```bash
python -m unittest tests.test_pdf_merge_split.CandidateWritingTests -v
```

Expected: 3 tests PASS。

- [ ] **Step 5: 运行全部测试并检查临时文件**

Run:

```bash
python -m unittest discover -s tests -p "test_*.py" -v
find . -name ".pdf-tool-candidate-*.tmp.pdf" -print
```

Expected: 11 tests PASS；`find` 不输出任何路径。

- [ ] **Step 6: 建立版本检查点**

Git 已初始化时运行：

```bash
git add pdf_merge_split.py tests/test_pdf_merge_split.py
git commit -m "feat: write measured PDF candidates"
```

### Task 4: 实现最大分卷搜索和安全发布

**Files:**
- Modify: `pdf_merge_split.py`
- Modify: `tests/test_pdf_merge_split.py`

- [ ] **Step 1: 写搜索和发布失败测试**

把被测模块导入扩展为：

```python
from pdf_merge_split import (
    DEFAULT_MAX_SIZE,
    Candidate,
    PdfToolError,
    WarningCollector,
    close_reader,
    find_largest_part,
    format_size,
    load_reader,
    parse_size,
    publish_candidate,
    validate_pdf_path,
    write_candidate,
)
```

在 `CandidateWritingTests` 后加入：

```python
class PartSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.input_path = self.root / "source.pdf"
        create_pdf(
            self.input_path,
            ["A", "B", "C", "D", "E"],
            payload_size=12_000,
        )
        self.reader = load_reader(self.input_path)

    def tearDown(self) -> None:
        close_reader(self.reader)
        self.temporary_directory.cleanup()

    def test_find_largest_part_stays_within_measured_limit(self) -> None:
        warnings = WarningCollector()
        two_page_probe = write_candidate(
            self.reader,
            0,
            2,
            self.root,
            {},
            warnings,
        )
        limit = two_page_probe.size
        two_page_probe.path.unlink()

        candidate, exceeds_limit = find_largest_part(
            reader=self.reader,
            start=0,
            max_size=limit,
            output_dir=self.root,
            metadata={},
            warnings=warnings,
            original_size=self.input_path.stat().st_size,
        )
        try:
            self.assertFalse(exceeds_limit)
            self.assertLessEqual(candidate.size, limit)
            self.assertEqual(candidate.end, 2)
        finally:
            candidate.path.unlink(missing_ok=True)

    def test_single_oversized_page_is_returned_with_flag(self) -> None:
        warnings = WarningCollector()
        candidate, exceeds_limit = find_largest_part(
            self.reader,
            0,
            1,
            self.root,
            {},
            warnings,
            self.input_path.stat().st_size,
        )
        try:
            self.assertTrue(exceeds_limit)
            self.assertEqual(candidate.end, 1)
            self.assertGreater(candidate.size, 1)
        finally:
            candidate.path.unlink(missing_ok=True)

    def test_publish_refuses_overwrite_and_allows_explicit_replace(self) -> None:
        temporary = self.root / "candidate.tmp.pdf"
        temporary.write_bytes(b"new")
        destination = self.root / "part.pdf"
        destination.write_bytes(b"old")
        candidate = Candidate(temporary, 0, 1, 3)

        with self.assertRaises(PdfToolError):
            publish_candidate(candidate, destination, overwrite=False)
        self.assertEqual(destination.read_bytes(), b"old")
        self.assertTrue(temporary.exists())

        publish_candidate(candidate, destination, overwrite=True)
        self.assertEqual(destination.read_bytes(), b"new")
        self.assertFalse(temporary.exists())
```

- [ ] **Step 2: 运行搜索测试并确认缺少函数**

Run:

```bash
python -m unittest tests.test_pdf_merge_split.PartSearchTests -v
```

Expected: FAIL，指出 `find_largest_part` 或 `publish_candidate` 尚不存在。

- [ ] **Step 3: 实现候选替换、搜索和发布**

在 `write_candidate()` 后加入：

```python
def keep_better_candidate(
    current: Candidate,
    previous: Candidate,
) -> Candidate:
    """保留页数更多的候选并立即删除旧候选。"""
    if current.end <= previous.end:
        remove_file(current.path)
        return previous
    remove_file(previous.path)
    return current


def find_largest_part(
    reader: PdfReader,
    start: int,
    max_size: int,
    output_dir: Path,
    metadata: dict[str, str],
    warnings: WarningCollector,
    original_size: int,
) -> tuple[Candidate, bool]:
    """查找从 start 开始且不超过上限的最大连续分卷。"""
    total_pages = len(reader.pages)
    if start < 0 or start >= total_pages:
        raise PdfToolError(f"拆分起始页无效：{start + 1}")
    if max_size <= 0:
        raise PdfToolError("分卷大小上限必须大于 0 字节")

    best: Candidate | None = None
    try:
        single = write_candidate(
            reader,
            start,
            start + 1,
            output_dir,
            metadata,
            warnings,
        )
        if single.size > max_size:
            return single, True
        best = single

        remaining = total_pages - start
        average_page_size = max(1, original_size // total_pages)
        estimated_length = max(1, min(remaining, max_size // average_page_size))
        low = 1
        high: int | None = None

        if estimated_length > 1:
            estimated = write_candidate(
                reader,
                start,
                start + estimated_length,
                output_dir,
                metadata,
                warnings,
            )
            if estimated.size <= max_size:
                best = keep_better_candidate(estimated, best)
                low = estimated_length
            else:
                high = estimated_length
                remove_file(estimated.path)

        while high is None and low < remaining:
            trial_length = min(remaining, max(low + 1, low * 2))
            trial = write_candidate(
                reader,
                start,
                start + trial_length,
                output_dir,
                metadata,
                warnings,
            )
            if trial.size <= max_size:
                best = keep_better_candidate(trial, best)
                low = trial_length
                if low == remaining:
                    return best, False
            else:
                high = trial_length
                remove_file(trial.path)

        if high is None:
            return best, False

        while low + 1 < high:
            middle = (low + high) // 2
            trial = write_candidate(
                reader,
                start,
                start + middle,
                output_dir,
                metadata,
                warnings,
            )
            if trial.size <= max_size:
                best = keep_better_candidate(trial, best)
                low = middle
            else:
                high = middle
                remove_file(trial.path)

        return best, False
    except BaseException:
        if best is not None:
            remove_file(best.path)
        raise


def publish_candidate(
    candidate: Candidate,
    destination: Path,
    overwrite: bool,
) -> None:
    """在同一文件系统内发布候选文件，并遵守覆盖策略。"""
    try:
        if overwrite:
            os.replace(candidate.path, destination)
            return
        os.link(candidate.path, destination)
        candidate.path.unlink()
    except FileExistsError as exc:
        raise PdfToolError(f"输出文件已存在：{destination}") from exc
    except OSError as exc:
        raise PdfToolError(f"无法发布输出文件 {destination}：{exc}") from exc
```

`os.link()` 的目标创建是原子的，并在目标已存在时失败；成功后删除同目录临时名字。启用覆盖时才使用 `os.replace()`。

- [ ] **Step 4: 运行搜索测试**

Run:

```bash
python -m unittest tests.test_pdf_merge_split.PartSearchTests -v
```

Expected: 3 tests PASS。

- [ ] **Step 5: 运行全部测试并确认临时文件清理**

Run:

```bash
python -m unittest discover -s tests -p "test_*.py" -v
find . -name "*.tmp.pdf" -print
```

Expected: 14 tests PASS；`find` 无输出。

- [ ] **Step 6: 建立版本检查点**

Git 已初始化时运行：

```bash
git add pdf_merge_split.py tests/test_pdf_merge_split.py
git commit -m "feat: find size-bounded PDF parts"
```

### Task 5: 实现完整拆分流程、命名、进度和中断清理

**Files:**
- Modify: `pdf_merge_split.py`
- Modify: `tests/test_pdf_merge_split.py`

- [ ] **Step 1: 写完整拆分失败测试**

在测试文件导入区加入：

```python
import contextlib
import io
```

把被测模块导入扩展为：

```python
from pdf_merge_split import (
    DEFAULT_MAX_SIZE,
    Candidate,
    PdfToolError,
    WarningCollector,
    close_reader,
    find_largest_part,
    format_size,
    load_reader,
    parse_size,
    publish_candidate,
    split_pdf,
    validate_pdf_path,
    write_candidate,
)
```

在 `PartSearchTests` 后加入：

```python
class SplitPdfTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.input_path = self.root / "large.pdf"
        create_pdf(
            self.input_path,
            ["A", "B", "C", "D", "E", "F"],
            payload_size=10_000,
            outline_pages=[0, 2, 5],
        )

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def measured_two_page_limit(self) -> int:
        reader = load_reader(self.input_path)
        warnings = WarningCollector()
        try:
            candidate = write_candidate(
                reader,
                0,
                2,
                self.root,
                {},
                warnings,
            )
            try:
                return candidate.size
            finally:
                candidate.path.unlink(missing_ok=True)
        finally:
            close_reader(reader)

    def test_split_covers_every_page_once_and_respects_limit(self) -> None:
        output_dir = self.root / "parts"
        limit = self.measured_two_page_limit()
        results = split_pdf(
            self.input_path,
            output_dir,
            limit,
            overwrite=False,
        )

        self.assertGreater(len(results), 1)
        self.assertEqual(results[0].path.name, "large_part_001_pages_1-2.pdf")
        markers: list[str] = []
        for result in results:
            self.assertLessEqual(result.size, limit)
            reader = PdfReader(str(result.path))
            markers.extend(str(page["/Marker"]) for page in reader.pages)
        self.assertEqual(markers, ["A", "B", "C", "D", "E", "F"])

    def test_split_defaults_output_directory_from_input_name(self) -> None:
        limit = self.input_path.stat().st_size * 2
        results = split_pdf(
            self.input_path,
            output_dir=None,
            max_size=limit,
            overwrite=False,
        )
        self.assertEqual(results[0].path.parent, self.root / "large_parts")
        self.assertTrue(results[0].path.exists())

    def test_split_reports_single_page_over_limit_as_warning(self) -> None:
        output_dir = self.root / "tiny-parts"
        standard_error = io.StringIO()
        with contextlib.redirect_stderr(standard_error):
            results = split_pdf(
                self.input_path,
                output_dir,
                max_size=1,
                overwrite=False,
            )
        self.assertEqual(len(results), 6)
        self.assertTrue(all(result.exceeds_limit for result in results))
        self.assertIn("单页", standard_error.getvalue())

    def test_split_refuses_existing_part_without_overwrite(self) -> None:
        output_dir = self.root / "parts"
        output_dir.mkdir()
        existing = output_dir / "large_part_001_pages_1-6.pdf"
        existing.write_bytes(b"keep")

        with self.assertRaises(PdfToolError):
            split_pdf(
                self.input_path,
                output_dir,
                max_size=self.input_path.stat().st_size * 2,
                overwrite=False,
            )
        self.assertEqual(existing.read_bytes(), b"keep")
        self.assertEqual(list(output_dir.glob("*.tmp.pdf")), [])
```

- [ ] **Step 2: 运行拆分测试并确认缺少函数**

Run:

```bash
python -m unittest tests.test_pdf_merge_split.SplitPdfTests -v
```

Expected: FAIL，指出 `split_pdf` 尚不存在。

- [ ] **Step 3: 实现输出目录、命名和拆分循环**

在 `publish_candidate()` 后加入：

```python
def prepare_output_directory(path: Path) -> Path:
    """创建输出目录并验证可以在其中建立临时文件。"""
    resolved = path.expanduser().resolve(strict=False)
    try:
        resolved.mkdir(parents=True, exist_ok=True)
        if not resolved.is_dir():
            raise PdfToolError(f"输出路径不是目录：{resolved}")
        descriptor, raw_path = tempfile.mkstemp(
            prefix=".pdf-tool-write-check-",
            dir=resolved,
        )
        os.close(descriptor)
        Path(raw_path).unlink()
    except PdfToolError:
        raise
    except OSError as exc:
        raise PdfToolError(f"输出目录不可写：{resolved}（{exc}）") from exc
    return resolved


def part_filename(stem: str, number: int, start: int, end: int) -> str:
    """生成包含一基页码范围的分卷名称。"""
    return f"{stem}_part_{number:03d}_pages_{start + 1}-{end}.pdf"


def split_pdf(
    input_path: Path,
    output_dir: Path | None,
    max_size: int = DEFAULT_MAX_SIZE,
    overwrite: bool = False,
) -> list[PartResult]:
    """按实测大小上限拆分 PDF。"""
    source = validate_pdf_path(input_path)
    if max_size <= 0:
        raise PdfToolError("分卷大小上限必须大于 0 字节")

    destination_dir = prepare_output_directory(
        output_dir if output_dir is not None else source.with_name(f"{source.stem}_parts")
    )
    warnings = WarningCollector()
    reader = load_reader(source)
    results: list[PartResult] = []
    try:
        total_pages = len(reader.pages)
        metadata = clean_metadata(reader, warnings)
        original_size = source.stat().st_size
        print(f"输入文件：{source}")
        print(f"总页数：{total_pages}")
        print(f"分卷上限：{format_size(max_size)}（{max_size} 字节）")

        start = 0
        part_number = 1
        while start < total_pages:
            candidate: Candidate | None = None
            try:
                candidate, exceeds_limit = find_largest_part(
                    reader=reader,
                    start=start,
                    max_size=max_size,
                    output_dir=destination_dir,
                    metadata=metadata,
                    warnings=warnings,
                    original_size=original_size,
                )
                destination = destination_dir / part_filename(
                    source.stem,
                    part_number,
                    candidate.start,
                    candidate.end,
                )
                if not overwrite and destination.exists():
                    raise PdfToolError(f"输出文件已存在：{destination}")
                if not exceeds_limit and candidate.size > max_size:
                    raise PdfToolError(
                        f"内部大小校验失败：{destination.name} 超过分卷上限"
                    )
                publish_candidate(candidate, destination, overwrite)
                candidate = None
                result = PartResult(
                    path=destination,
                    start=start,
                    end=(start + 1 if exceeds_limit else 0),
                    size=destination.stat().st_size,
                    exceeds_limit=exceeds_limit,
                )
                actual_end = PdfReader(str(destination)).get_num_pages() + start
                result = PartResult(
                    path=destination,
                    start=start,
                    end=actual_end,
                    size=destination.stat().st_size,
                    exceeds_limit=exceeds_limit,
                )
                results.append(result)
                print(
                    f"已生成第 {part_number} 卷：第 {result.start + 1}-{result.end} 页，"
                    f"{format_size(result.size)}，{result.path}"
                )
                if exceeds_limit:
                    print(
                        f"警告：第 {result.start + 1} 页单页大小已超过目标上限，"
                        "无法通过无损分页进一步缩小",
                        file=sys.stderr,
                    )
                start = result.end
                part_number += 1
            finally:
                if candidate is not None:
                    remove_file(candidate.path)

        for message in warnings.messages:
            print(f"警告：{message}", file=sys.stderr)
        print(
            f"拆分完成：共 {len(results)} 卷、{total_pages} 页，输出目录：{destination_dir}"
        )
        return results
    finally:
        close_reader(reader)
```

同时在导入区加入：

```python
import sys
```

在写入后立即再次打开目标只为计算页数会造成不必要 I/O，应在同一步把 `split_pdf()` 中从 `publish_candidate(...)` 到 `results.append(result)` 的片段替换为下面的最终版本：

```python
                candidate_end = candidate.end
                candidate_size = candidate.size
                publish_candidate(candidate, destination, overwrite)
                candidate = None
                result = PartResult(
                    path=destination,
                    start=start,
                    end=candidate_end,
                    size=candidate_size,
                    exceeds_limit=exceeds_limit,
                )
                results.append(result)
```

最终文件中不得保留前一个临时版本的两次 `PartResult` 构造或 `PdfReader(str(destination))` 调用。

- [ ] **Step 4: 运行拆分测试**

Run:

```bash
python -m unittest tests.test_pdf_merge_split.SplitPdfTests -v
```

Expected: 4 tests PASS；测试日志会显示分卷进度。

- [ ] **Step 5: 增加模拟异常清理测试**

在测试导入区加入：

```python
from unittest import mock
```

在 `SplitPdfTests` 中加入：

```python
    def test_split_cleans_candidate_when_publish_is_interrupted(self) -> None:
        output_dir = self.root / "interrupted"
        with mock.patch(
            "pdf_merge_split.publish_candidate",
            side_effect=KeyboardInterrupt,
        ):
            with self.assertRaises(KeyboardInterrupt):
                split_pdf(
                    self.input_path,
                    output_dir,
                    max_size=self.input_path.stat().st_size * 2,
                )
        self.assertEqual(list(output_dir.glob("*.tmp.pdf")), [])
```

- [ ] **Step 6: 运行拆分测试和全部测试**

Run:

```bash
python -m unittest tests.test_pdf_merge_split.SplitPdfTests -v
python -m unittest discover -s tests -p "test_*.py" -v
```

Expected: `SplitPdfTests` 5 tests PASS；全部 19 tests PASS。

- [ ] **Step 7: 建立版本检查点**

Git 已初始化时运行：

```bash
git add pdf_merge_split.py tests/test_pdf_merge_split.py
git commit -m "feat: split PDFs by measured size"
```

### Task 6: 实现按顺序合并、书签偏移和原子输出

**Files:**
- Modify: `pdf_merge_split.py`
- Modify: `tests/test_pdf_merge_split.py`

- [ ] **Step 1: 写合并失败测试**

把被测模块导入扩展为：

```python
from pdf_merge_split import (
    DEFAULT_MAX_SIZE,
    Candidate,
    PdfToolError,
    WarningCollector,
    close_reader,
    find_largest_part,
    format_size,
    load_reader,
    merge_pdfs,
    parse_size,
    publish_candidate,
    split_pdf,
    validate_pdf_path,
    write_candidate,
)
```

在 `SplitPdfTests` 后加入：

```python
class MergePdfTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.first = self.root / "first.pdf"
        self.second = self.root / "second.pdf"
        create_pdf(self.first, ["A", "B"], outline_pages=[1])
        create_pdf(self.second, ["C", "D"], outline_pages=[0])

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_merge_preserves_argument_order_metadata_and_outlines(self) -> None:
        output = self.root / "merged.pdf"
        result = merge_pdfs([self.second, self.first], output, overwrite=False)

        self.assertEqual(result, output.resolve())
        reader = PdfReader(str(output))
        self.assertEqual(
            [str(page["/Marker"]) for page in reader.pages],
            ["C", "D", "A", "B"],
        )
        self.assertEqual(reader.metadata.title, "测试文档")
        titles = [str(item.title) for item in reader.outline]
        self.assertEqual(titles, ["书签-1", "书签-2"])
        self.assertEqual(reader.get_destination_page_number(reader.outline[0]), 0)
        self.assertEqual(reader.get_destination_page_number(reader.outline[1]), 3)

    def test_merge_refuses_existing_output_without_overwrite(self) -> None:
        output = self.root / "merged.pdf"
        output.write_bytes(b"keep")
        with self.assertRaises(PdfToolError):
            merge_pdfs([self.first], output, overwrite=False)
        self.assertEqual(output.read_bytes(), b"keep")

    def test_merge_allows_explicit_overwrite(self) -> None:
        output = self.root / "merged.pdf"
        output.write_bytes(b"old")
        merge_pdfs([self.first], output, overwrite=True)
        self.assertEqual(len(PdfReader(str(output)).pages), 2)

    def test_merge_rejects_output_equal_to_input(self) -> None:
        with self.assertRaisesRegex(PdfToolError, "输出路径.*输入"):
            merge_pdfs([self.first, self.second], self.first, overwrite=True)

    def test_merge_requires_at_least_one_input(self) -> None:
        with self.assertRaises(PdfToolError):
            merge_pdfs([], self.root / "merged.pdf")
```

- [ ] **Step 2: 运行合并测试并确认缺少函数**

Run:

```bash
python -m unittest tests.test_pdf_merge_split.MergePdfTests -v
```

Expected: FAIL，指出 `merge_pdfs` 尚不存在。

- [ ] **Step 3: 实现路径同一性、合并写入和书签降级**

在 `split_pdf()` 后加入：

```python
def paths_refer_to_same_file(first: Path, second: Path) -> bool:
    """判断两个路径是否指向同一文件，包括不存在的输出路径。"""
    try:
        if first.exists() and second.exists():
            return os.path.samefile(first, second)
    except OSError:
        pass
    return first.resolve(strict=False) == second.resolve(strict=False)


def build_merged_writer(
    readers: list[PdfReader],
    metadata: dict[str, str],
    warnings: WarningCollector,
) -> PdfWriter:
    """按读取器顺序构造合并结果，书签异常时整体退化为仅复制页面。"""
    writer = PdfWriter()
    try:
        for reader in readers:
            writer.append(reader, import_outline=True)
    except Exception as exc:
        writer.close()
        warnings.add(
            f"部分书签不兼容，合并结果将仅保留页面：{type(exc).__name__}"
        )
        writer = PdfWriter()
        for reader in readers:
            writer.append(reader, import_outline=False)

    if metadata:
        try:
            writer.add_metadata(metadata)
        except Exception as exc:
            warnings.add(f"文档元数据无法写入，已跳过：{type(exc).__name__}")
    return writer


def merge_pdfs(
    input_paths: list[Path],
    output_path: Path,
    overwrite: bool = False,
) -> Path:
    """严格按照输入参数顺序合并多个 PDF。"""
    if not input_paths:
        raise PdfToolError("至少需要一个待合并的 PDF 文件")

    sources = [validate_pdf_path(path) for path in input_paths]
    destination = output_path.expanduser().resolve(strict=False)
    if destination.suffix.lower() != ".pdf":
        raise PdfToolError(f"输出文件扩展名必须是 .pdf：{output_path}")
    for source in sources:
        if paths_refer_to_same_file(source, destination):
            raise PdfToolError(f"输出路径不能与输入文件相同：{source}")
    if destination.exists() and not overwrite:
        raise PdfToolError(f"输出文件已存在：{destination}")

    destination_dir = prepare_output_directory(destination.parent)
    readers: list[PdfReader] = []
    warnings = WarningCollector()
    temporary_path: Path | None = None
    writer: PdfWriter | None = None
    try:
        for index, source in enumerate(sources, start=1):
            reader = load_reader(source)
            readers.append(reader)
            print(f"[{index}/{len(sources)}] {source}：{len(reader.pages)} 页")

        metadata = clean_metadata(readers[0], warnings)
        writer = build_merged_writer(readers, metadata, warnings)
        descriptor, raw_path = tempfile.mkstemp(
            prefix=".pdf-tool-merge-",
            suffix=".tmp.pdf",
            dir=destination_dir,
        )
        os.close(descriptor)
        temporary_path = Path(raw_path)
        writer.write(str(temporary_path))
        candidate = Candidate(
            path=temporary_path,
            start=0,
            end=sum(len(reader.pages) for reader in readers),
            size=temporary_path.stat().st_size,
        )
        publish_candidate(candidate, destination, overwrite)
        temporary_path = None

        for message in warnings.messages:
            print(f"警告：{message}", file=sys.stderr)
        print(
            f"合并完成：共 {candidate.end} 页，{format_size(candidate.size)}，"
            f"输出文件：{destination}"
        )
        return destination
    except PdfToolError:
        raise
    except (OSError, PdfReadError, ValueError) as exc:
        raise PdfToolError(f"合并 PDF 失败：{exc}") from exc
    finally:
        if writer is not None:
            writer.close()
        remove_file(temporary_path)
        for reader in readers:
            close_reader(reader)
```

这里在任何一个书签导入异常后重建整个 `PdfWriter`，确保不会把失败前已部分写入的页面重复保留。退化只影响书签，第二次页面复制仍失败时异常会继续向上报告。

- [ ] **Step 4: 运行合并测试**

Run:

```bash
python -m unittest tests.test_pdf_merge_split.MergePdfTests -v
```

Expected: 5 tests PASS。

- [ ] **Step 5: 增加合并中断清理测试**

在 `MergePdfTests` 中加入：

```python
    def test_merge_cleans_temporary_file_after_write_failure(self) -> None:
        output = self.root / "merged.pdf"
        with mock.patch.object(PdfWriter, "write", side_effect=OSError("磁盘已满")):
            with self.assertRaises(PdfToolError):
                merge_pdfs([self.first, self.second], output)
        self.assertFalse(output.exists())
        self.assertEqual(list(self.root.glob("*.tmp.pdf")), [])
```

- [ ] **Step 6: 运行全部测试**

Run:

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

Expected: 25 tests PASS。

- [ ] **Step 7: 建立版本检查点**

Git 已初始化时运行：

```bash
git add pdf_merge_split.py tests/test_pdf_merge_split.py
git commit -m "feat: merge PDFs in explicit order"
```

### Task 7: 增加 argparse 命令行、中文错误和退出码

**Files:**
- Modify: `pdf_merge_split.py`
- Modify: `tests/test_pdf_merge_split.py`

- [ ] **Step 1: 写 CLI 失败测试**

在测试导入区加入：

```python
import subprocess
import sys
```

把被测模块导入扩展为：

```python
from pdf_merge_split import (
    DEFAULT_MAX_SIZE,
    Candidate,
    PdfToolError,
    WarningCollector,
    build_parser,
    close_reader,
    find_largest_part,
    format_size,
    load_reader,
    main,
    merge_pdfs,
    parse_size,
    publish_candidate,
    split_pdf,
    validate_pdf_path,
    write_candidate,
)
```

在 `MergePdfTests` 后加入：

```python
class CommandLineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.first = self.root / "first.pdf"
        self.second = self.root / "second.pdf"
        create_pdf(self.first, ["A", "B"], payload_size=1_024)
        create_pdf(self.second, ["C"], payload_size=1_024)

    def tearDown(self) -> None:
        self.temporary_directory.cleanup()

    def test_parser_defaults_split_limit_to_100_mib(self) -> None:
        arguments = build_parser().parse_args(["split", str(self.first)])
        self.assertEqual(arguments.max_size, DEFAULT_MAX_SIZE)
        self.assertIsNone(arguments.output_dir)
        self.assertFalse(arguments.overwrite)

    def test_parser_rejects_invalid_size_with_exit_2(self) -> None:
        with self.assertRaises(SystemExit) as context:
            build_parser().parse_args(
                ["split", str(self.first), "--max-size", "bad"]
            )
        self.assertEqual(context.exception.code, 2)

    def test_main_returns_0_for_split_and_merge(self) -> None:
        parts_dir = self.root / "parts"
        split_code = main(
            [
                "split",
                str(self.first),
                "--max-size",
                "1MiB",
                "--output-dir",
                str(parts_dir),
            ]
        )
        merged = self.root / "merged.pdf"
        merge_code = main(
            [
                "merge",
                str(self.first),
                str(self.second),
                "--output",
                str(merged),
            ]
        )
        self.assertEqual(split_code, 0)
        self.assertEqual(merge_code, 0)
        self.assertTrue(merged.exists())

    def test_main_returns_1_and_writes_runtime_error_to_stderr(self) -> None:
        standard_error = io.StringIO()
        with contextlib.redirect_stderr(standard_error):
            code = main(["split", str(self.root / "missing.pdf")])
        self.assertEqual(code, 1)
        self.assertIn("错误：", standard_error.getvalue())

    def test_main_returns_130_for_keyboard_interrupt(self) -> None:
        with mock.patch(
            "pdf_merge_split.split_pdf",
            side_effect=KeyboardInterrupt,
        ):
            standard_error = io.StringIO()
            with contextlib.redirect_stderr(standard_error):
                code = main(["split", str(self.first)])
        self.assertEqual(code, 130)
        self.assertIn("已中断", standard_error.getvalue())

    def test_script_help_is_available(self) -> None:
        result = subprocess.run(
            [sys.executable, "pdf_merge_split.py", "--help"],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("split", result.stdout)
        self.assertIn("merge", result.stdout)
```

- [ ] **Step 2: 运行 CLI 测试并确认缺少入口函数**

Run:

```bash
python -m unittest tests.test_pdf_merge_split.CommandLineTests -v
```

Expected: FAIL，指出 `build_parser` 或 `main` 尚不存在。

- [ ] **Step 3: 实现 argparse 参数类型、解析器和 main**

在导入区加入：

```python
import argparse
from collections.abc import Sequence
```

在文件末尾加入：

```python
def size_argument(raw_value: str) -> int:
    """为 argparse 转换大小参数并提供用户可读错误。"""
    try:
        return parse_size(raw_value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def build_parser() -> argparse.ArgumentParser:
    """创建命令行参数解析器。"""
    parser = argparse.ArgumentParser(
        description="按实际大小拆分 PDF，或按参数顺序合并多个 PDF。",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    split_parser = subparsers.add_parser(
        "split",
        help="按实际输出大小自动拆分 PDF",
    )
    split_parser.add_argument("input", type=Path, help="输入 PDF 文件")
    split_parser.add_argument(
        "--max-size",
        type=size_argument,
        default=DEFAULT_MAX_SIZE,
        metavar="SIZE",
        help="每卷大小上限，默认 100MiB",
    )
    split_parser.add_argument(
        "--output-dir",
        type=Path,
        help="输出目录，默认是输入文件同级的 <文件名>_parts",
    )
    split_parser.add_argument(
        "--overwrite",
        action="store_true",
        help="允许覆盖同名输出文件",
    )

    merge_parser = subparsers.add_parser(
        "merge",
        help="按参数顺序合并 PDF",
    )
    merge_parser.add_argument(
        "inputs",
        type=Path,
        nargs="+",
        help="按合并顺序列出的输入 PDF",
    )
    merge_parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="合并后的 PDF 路径",
    )
    merge_parser.add_argument(
        "--overwrite",
        action="store_true",
        help="允许覆盖输出文件",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """解析命令行并返回进程退出码。"""
    arguments = build_parser().parse_args(argv)
    try:
        if arguments.command == "split":
            split_pdf(
                input_path=arguments.input,
                output_dir=arguments.output_dir,
                max_size=arguments.max_size,
                overwrite=arguments.overwrite,
            )
        else:
            merge_pdfs(
                input_paths=arguments.inputs,
                output_path=arguments.output,
                overwrite=arguments.overwrite,
            )
        return 0
    except KeyboardInterrupt:
        print("操作已中断；已生成的正式文件予以保留。", file=sys.stderr)
        return 130
    except PdfToolError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"错误：PDF 处理失败（{type(exc).__name__}: {exc}）", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
```

`main()` 最后一层异常捕获是进程边界保护，确保第三方库未被归一化的异常仍以中文错误和退出码 1 呈现；函数级实现不以宽泛异常掩盖错误。

- [ ] **Step 4: 运行 CLI 测试**

Run:

```bash
python -m unittest tests.test_pdf_merge_split.CommandLineTests -v
```

Expected: 6 tests PASS；无效大小用例会由 argparse 向标准错误输出用法提示。

- [ ] **Step 5: 手动验证帮助和参数错误退出码**

Run:

```bash
python pdf_merge_split.py --help
python pdf_merge_split.py split --help
python pdf_merge_split.py merge --help
python pdf_merge_split.py split missing.pdf --max-size invalid
printf "exit=%s\n" "$?"
```

Expected:

- 三条帮助命令退出码均为 0，并展示中文参数说明。
- 最后一条命令显示大小格式无效，`exit=2`。

- [ ] **Step 6: 运行全部测试**

Run:

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```

Expected: 31 tests PASS。

- [ ] **Step 7: 建立版本检查点**

Git 已初始化时运行：

```bash
git add pdf_merge_split.py tests/test_pdf_merge_split.py
git commit -m "feat: add PDF command line interface"
```

### Task 8: 完善文档并执行端到端验收

**Files:**
- Create: `README.md`
- Modify: `tests/test_pdf_merge_split.py`

- [ ] **Step 1: 写 README 内容验收测试**

在 `CommandLineTests` 中加入：

```python
    def test_readme_documents_commands_limits_and_signature_warning(self) -> None:
        readme_path = Path(__file__).resolve().parents[1] / "README.md"
        content = readme_path.read_text(encoding="utf-8")
        required_phrases = (
            "python pdf_merge_split.py split",
            "python pdf_merge_split.py merge",
            "100 MiB",
            "单页",
            "数字签名",
            "--overwrite",
        )
        for phrase in required_phrases:
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, content)
```

- [ ] **Step 2: 运行文档测试并确认 README 缺失**

Run:

```bash
python -m unittest \
  tests.test_pdf_merge_split.CommandLineTests.test_readme_documents_commands_limits_and_signature_warning \
  -v
```

Expected: ERROR，包含 `FileNotFoundError`，因为 `README.md` 尚不存在。

- [ ] **Step 3: 创建完整 README**

创建 `README.md`：

```markdown
# PDF 自动拆分与合并

这是一个基于 Python 和 `pypdf` 的本地命令行工具。它可以按最终生成文件的实际大小拆分大型 PDF，也可以严格按照参数顺序合并多个 PDF。页面不会被渲染或重新压缩，因此不会主动降低图片质量。

## 环境要求

- Python 3.10 或更高版本
- macOS、Linux 或 Windows

安装依赖：

```bash
python -m pip install -r requirements.txt
```

## 按大小自动拆分

默认每卷上限为 **100 MiB**：

```bash
python pdf_merge_split.py split large.pdf
```

默认输出目录为输入文件同级的 `large_parts`，输出名称包含分卷序号和页码范围：

```text
large_part_001_pages_1-123.pdf
large_part_002_pages_124-241.pdf
```

指定大小和输出目录：

```bash
python pdf_merge_split.py split large.pdf \
  --max-size 50MiB \
  --output-dir split_output
```

支持的单位为 `B`、`KB`、`KiB`、`MB`、`MiB`、`GB` 和 `GiB`，不区分大小写。`KB`、`MB`、`GB` 使用十进制；`KiB`、`MiB`、`GiB` 使用二进制。

工具会反复生成临时候选 PDF 并测量真实字节数，因此正常分卷不会超过目标上限。若某一单页本身已经大于目标值，无损分页无法进一步缩小它；该页会被单独输出并显示警告。

## 按顺序合并

```bash
python pdf_merge_split.py merge \
  part_1.pdf part_2.pdf part_3.pdf \
  --output merged.pdf
```

合并顺序严格等于命令行中的输入顺序。

## 覆盖保护

默认不会覆盖已有正式文件。确定需要替换时显式增加：

```bash
--overwrite
```

输入 PDF 始终以只读方式打开。输出先写入目标目录中的临时文件，写入成功后再发布为正式文件。中断时已完成的正式分卷会保留，未完成的临时文件会被清理。

## 书签和元数据

工具会尽量保留能够定位到内部页面的书签，并在拆分或合并后调整页码。外部链接、脚本动作或损坏书签可能无法复制；遇到这类情况时，工具会发出警告并继续处理页面。拆分沿用原文档元数据，合并以第一个输入文件的元数据为准。

## 限制

- 不支持解密受密码保护的 PDF。
- 不负责修复损坏的 PDF。
- 不保证分卷大小贴近上限，只保证正常分卷不超过上限。
- 页面共享字体、图片等资源时，增加一页可能导致输出大小明显跳变。
- 任何 PDF 重写操作通常都会使原有数字签名失效；需要验证签名时请保留原文件。
- 工具不重新编码页面内容，不提供图片降采样或有损压缩。

## 退出码

- `0`：处理成功。
- `1`：PDF 读取、校验或写入失败。
- `2`：命令行参数无效。
- `130`：用户按下 `Ctrl+C` 中断。

## 运行测试

```bash
python -m unittest discover -s tests -p "test_*.py" -v
```
```

- [ ] **Step 4: 运行文档测试和完整测试套件**

Run:

```bash
python -m unittest \
  tests.test_pdf_merge_split.CommandLineTests.test_readme_documents_commands_limits_and_signature_warning \
  -v
python -m unittest discover -s tests -p "test_*.py" -v
```

Expected: 文档测试 PASS；完整测试 32 tests PASS。

- [ ] **Step 5: 执行静态编译检查**

Run:

```bash
python -m py_compile pdf_merge_split.py tests/test_pdf_merge_split.py
```

Expected: 退出码 0，无输出。

- [ ] **Step 6: 在临时目录执行真实 CLI 端到端验收**

先用测试工厂生成两个小型输入文件：

```bash
python - <<'PY'
from pathlib import Path
from pypdf import PdfWriter

root = Path(".manual-check")
root.mkdir(exist_ok=True)
for name, pages in (("first.pdf", 5), ("second.pdf", 3)):
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    writer.write(root / name)
    writer.close()
PY
python pdf_merge_split.py split .manual-check/first.pdf \
  --max-size 1KiB \
  --output-dir .manual-check/parts
python pdf_merge_split.py merge \
  .manual-check/first.pdf .manual-check/second.pdf \
  --output .manual-check/merged.pdf
python - <<'PY'
from pathlib import Path
from pypdf import PdfReader

root = Path(".manual-check")
parts = sorted((root / "parts").glob("*.pdf"))
assert parts, "拆分结果为空"
assert sum(len(PdfReader(str(path)).pages) for path in parts) == 5
assert len(PdfReader(str(root / "merged.pdf")).pages) == 8
print("端到端验收通过")
PY
```

Expected: 两条工具命令退出码为 0，最终输出 `端到端验收通过`。

- [ ] **Step 7: 清理人工验收资产并确认没有临时文件**

Run:

```bash
python - <<'PY'
import shutil
from pathlib import Path

shutil.rmtree(Path(".manual-check"), ignore_errors=True)
PY
find . -name "*.tmp.pdf" -print
```

Expected: `.manual-check` 被删除；`find` 无输出。

- [ ] **Step 8: 最终规范检查**

逐项确认：

```bash
python pdf_merge_split.py --help >/dev/null
python -m unittest discover -s tests -p "test_*.py" -v
python -m py_compile pdf_merge_split.py tests/test_pdf_merge_split.py
```

Expected: 三条命令均退出码 0；完整测试仍为 32 tests PASS。

人工检查：

- `pdf_merge_split.py` 所有函数均有完整类型注解。
- 所有代码注释和面向用户的错误信息均为简体中文。
- 单行长度不超过 120 字符。
- 没有未使用的导入或变量。
- README 明确说明单页超限、覆盖保护和数字签名失效。

- [ ] **Step 9: 建立最终版本检查点**

Git 已初始化时运行：

```bash
git add README.md requirements.txt pdf_merge_split.py tests
git commit -m "docs: complete PDF tool usage guide"
```

当前目录仍非 Git 仓库时跳过，并在最终实施报告中明确列出“未提交、未推送”。
