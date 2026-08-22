from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject, TextStringObject

from pdf_merge_split import (
    DEFAULT_MAX_SIZE,
    Candidate,
    PdfToolError,
    WarningCollector,
    build_parser,
    clean_metadata,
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
            payload = f"% page-{index}-".encode("ascii") + b"x" * payload_size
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

    def test_load_reader_accepts_encrypted_document_with_empty_user_password(self) -> None:
        input_path = self.root / "empty-password.pdf"
        writer = PdfWriter()
        writer.add_blank_page(width=100, height=100)
        writer.encrypt(user_password="", owner_password="owner-secret")
        writer.write(input_path)
        writer.close()

        reader = load_reader(input_path)
        try:
            self.assertEqual(len(reader.pages), 1)
        finally:
            close_reader(reader)

    def test_load_reader_returns_non_encrypted_document(self) -> None:
        input_path = self.root / "sample.pdf"
        create_pdf(input_path, ["A", "B"])
        reader = load_reader(input_path)
        try:
            self.assertEqual(len(reader.pages), 2)
        finally:
            close_reader(reader)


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
                clean_metadata(reader, warnings),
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
        self.assertEqual(
            results[0].path.parent,
            (self.root / "large_parts").resolve(),
        )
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

    def test_merge_cleans_temporary_file_after_write_failure(self) -> None:
        output = self.root / "merged.pdf"
        with mock.patch.object(PdfWriter, "write", side_effect=OSError("磁盘已满")):
            with self.assertRaises(PdfToolError):
                merge_pdfs([self.first, self.second], output)
        self.assertFalse(output.exists())
        self.assertEqual(list(self.root.glob("*.tmp.pdf")), [])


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


if __name__ == "__main__":
    unittest.main()
