from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from pypdf import PasswordType, PdfReader, PdfWriter
from pypdf.errors import PdfReadError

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


def validate_pdf_path(path: Path) -> Path:
    """验证并规范化输入 PDF 路径。

    Args:
        path: 待验证的本地路径。

    Returns:
        已规范化的绝对路径。

    Raises:
        PdfToolError: 路径不存在、不是普通文件或扩展名不是 PDF。
    """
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
    """打开并验证未加密且至少包含一页的 PDF。

    Args:
        path: 已存在的 PDF 文件路径。

    Returns:
        经过基础校验的 PDF 读取器。

    Raises:
        PdfToolError: PDF 损坏、加密或不包含页面。
    """
    try:
        reader = PdfReader(str(path), strict=False)
        if reader.is_encrypted and reader.decrypt("") == PasswordType.NOT_DECRYPTED:
            close_reader(reader)
            raise PdfToolError(f"PDF 需要密码，暂不支持：{path}")
        if len(reader.pages) == 0:
            close_reader(reader)
            raise PdfToolError(f"PDF 不包含任何页面：{path}")
        return reader
    except PdfToolError:
        raise
    except (OSError, PdfReadError, ValueError) as exc:
        raise PdfToolError(f"无法读取 PDF：{path}（{exc}）") from exc


def close_reader(reader: PdfReader) -> None:
    """关闭 PdfReader 内部持有的输入流。

    Args:
        reader: 待关闭的 PDF 读取器。
    """
    stream: Any = getattr(reader, "stream", None)
    close_method = getattr(stream, "close", None)
    if callable(close_method):
        close_method()


def clean_metadata(
    reader: PdfReader,
    warnings: WarningCollector,
) -> dict[str, str]:
    """提取可安全交给 PDF 写入器的字符串元数据。

    Args:
        reader: 元数据来源。
        warnings: 非致命警告收集器。

    Returns:
        清洗后的元数据映射。
    """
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


def remove_file(path: Path | None) -> None:
    """删除临时文件；不存在时保持幂等。

    Args:
        path: 待删除的临时文件路径。
    """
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
    """构造页码范围写入器，书签失败时退化为仅复制页面。

    Args:
        reader: 输入 PDF 读取器。
        start: 从零开始且包含的起始页。
        end: 从零开始且不包含的结束页。
        metadata: 待复制的文档元数据。
        warnings: 非致命警告收集器。

    Returns:
        包含指定页面范围的 PDF 写入器。
    """
    writer = PdfWriter()
    try:
        writer.append(reader, pages=(start, end), import_outline=True)
    except Exception as exc:
        writer.close()
        warnings.add(f"部分书签不兼容，分卷将仅保留页面：{type(exc).__name__}")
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
    """把连续页码范围写入同目录临时文件并返回实测结果。

    Args:
        reader: 输入 PDF 读取器。
        start: 从零开始且包含的起始页。
        end: 从零开始且不包含的结束页。
        output_dir: 临时文件所在目录。
        metadata: 待复制的文档元数据。
        warnings: 非致命警告收集器。

    Returns:
        带实际字节数的候选分卷。

    Raises:
        PdfToolError: 页码范围无效。
    """
    total_pages = len(reader.pages)
    if start < 0 or end <= start or end > total_pages:
        raise PdfToolError(f"内部页码范围无效：[{start}, {end})，总页数 {total_pages}")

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


def keep_better_candidate(current: Candidate, previous: Candidate) -> Candidate:
    """保留页数更多的候选并立即删除旧候选。

    Args:
        current: 新生成的候选分卷。
        previous: 当前最佳候选分卷。

    Returns:
        页数更多的候选分卷。
    """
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
    """查找从起始页开始且不超过上限的最大连续分卷。

    Args:
        reader: 输入 PDF 读取器。
        start: 从零开始的起始页。
        max_size: 分卷字节数上限。
        output_dir: 候选临时文件目录。
        metadata: 待复制的文档元数据。
        warnings: 非致命警告收集器。
        original_size: 原 PDF 的实际字节数。

    Returns:
        最佳候选及其是否因单页本身而超过上限。

    Raises:
        PdfToolError: 起始页或大小上限无效。
    """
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
    """在同一文件系统内发布候选文件，并遵守覆盖策略。

    Args:
        candidate: 已写完的临时候选。
        destination: 正式输出路径。
        overwrite: 是否允许替换已有文件。

    Raises:
        PdfToolError: 输出已存在或文件无法发布。
    """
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


def prepare_output_directory(path: Path) -> Path:
    """创建输出目录并验证可以在其中建立临时文件。

    Args:
        path: 待创建或验证的输出目录。

    Returns:
        规范化的可写目录路径。

    Raises:
        PdfToolError: 输出路径不是目录或无法写入。
    """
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
    """生成包含一基页码范围的分卷名称。

    Args:
        stem: 原 PDF 不含扩展名的文件名。
        number: 从一开始的分卷序号。
        start: 从零开始且包含的起始页。
        end: 从零开始且不包含的结束页。

    Returns:
        PDF 分卷文件名。
    """
    return f"{stem}_part_{number:03d}_pages_{start + 1}-{end}.pdf"


def split_pdf(
    input_path: Path,
    output_dir: Path | None,
    max_size: int = DEFAULT_MAX_SIZE,
    overwrite: bool = False,
) -> list[PartResult]:
    """按实测大小上限拆分 PDF。

    Args:
        input_path: 输入 PDF 路径。
        output_dir: 输出目录；为空时根据输入文件名生成。
        max_size: 正常分卷字节数上限。
        overwrite: 是否允许替换已有同名分卷。

    Returns:
        按页码顺序排列的正式分卷结果。

    Raises:
        PdfToolError: 输入、输出或 PDF 处理失败。
    """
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
            f"拆分完成：共 {len(results)} 卷、{total_pages} 页，"
            f"输出目录：{destination_dir}"
        )
        return results
    finally:
        close_reader(reader)


def paths_refer_to_same_file(first: Path, second: Path) -> bool:
    """判断两个路径是否指向同一文件，包括不存在的输出路径。

    Args:
        first: 第一个路径。
        second: 第二个路径。

    Returns:
        两个路径是否表示同一文件位置。
    """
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
    """按读取器顺序构造合并结果，书签异常时整体退化为仅复制页面。

    Args:
        readers: 按合并顺序排列的读取器。
        metadata: 第一个输入文件的清洗后元数据。
        warnings: 非致命警告收集器。

    Returns:
        包含全部输入页面的 PDF 写入器。
    """
    writer = PdfWriter()
    try:
        for reader in readers:
            writer.append(reader, import_outline=True)
    except Exception as exc:
        writer.close()
        warnings.add(f"部分书签不兼容，合并结果将仅保留页面：{type(exc).__name__}")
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
    """严格按照输入参数顺序合并多个 PDF。

    Args:
        input_paths: 按合并顺序排列的输入 PDF 路径。
        output_path: 合并结果路径。
        overwrite: 是否允许替换已有输出。

    Returns:
        规范化后的合并结果路径。

    Raises:
        PdfToolError: 输入无效、输出冲突或 PDF 写入失败。
    """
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


def size_argument(raw_value: str) -> int:
    """为 argparse 转换大小参数并提供用户可读错误。

    Args:
        raw_value: 命令行中的大小字符串。

    Returns:
        大小对应的字节数。

    Raises:
        argparse.ArgumentTypeError: 大小格式无效。
    """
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
    """解析命令行并返回进程退出码。

    Args:
        argv: 不包含程序名的命令行参数；为空时读取系统参数。

    Returns:
        约定的进程退出码。
    """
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
