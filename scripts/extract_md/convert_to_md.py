"""Convert local documents to Markdown (Python 3.10+).

Install: python -m pip install -r requirements.txt

Usage:
    python convert_to_md.py ./documents ./markdown
    python convert_to_md.py ./document.pdf ./markdown --overwrite
"""

import argparse
import os
import shutil
import sys
import tempfile
from pathlib import Path

SUPPORTED = {".md", ".pdf", ".docx", ".xls", ".xlsx"}


def convert_file(source: Path, destination: Path, converter):
    """Write a complete output file atomically, never a partial conversion."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, filename = tempfile.mkstemp(prefix=".convert_", dir=destination.parent)
    os.close(fd)
    temporary = Path(filename)
    try:
        if source.suffix.lower() == ".md":
            # Byte-for-byte copy: no decoding, normalization or reformatting.
            shutil.copyfile(source, temporary)
        else:
            content = converter.convert_local(str(source)).markdown

            if not content or not content.strip():
                raise RuntimeError(
                    "No text extracted (possibly an empty or scanned document)."
                )
            temporary.write_text(content, encoding="utf-8", newline="\n")

        os.replace(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def collect_files(source: Path, output: Path) -> list[tuple[Path, Path]]:
    """Collect conversion jobs; exclude the output tree from recursive scans."""
    if source.is_file():
        if source.suffix.lower() not in SUPPORTED:
            raise ValueError(f"Unsupported file format: {source.suffix}")
        return [(source, output / source.with_suffix(".md").name)]

    if not source.is_dir():
        raise ValueError(f"Input does not exist: {source}")
    if source == output or source.is_relative_to(output):
        raise ValueError("Choose an output directory separate from the input.")

    jobs = []
    for root, dirs, filenames in os.walk(source, followlinks=False):
        root_path = Path(root)
        dirs[:] = sorted(
            name for name in dirs
            if (root_path / name).resolve() != output
            and not (root_path / name).is_symlink()
        )
        for name in sorted(filenames):
            path = root_path / name
            if path.suffix.lower() in SUPPORTED and path.is_file() and not path.is_symlink():
                destination = output / path.relative_to(source).with_suffix(".md")
                jobs.append((path, destination))
    return jobs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("input", type=Path, help="Input file or directory (recursive)")
    parser.add_argument("output", type=Path, help="Markdown output directory")
    parser.add_argument("--overwrite", action="store_true", help="Replace existing output files")
    args = parser.parse_args()

    source = args.input.expanduser().resolve()
    output = args.output.expanduser().resolve()
    try:
        if output.exists() and not output.is_dir():
            raise ValueError(f"Output is not a directory: {output}")
        jobs = collect_files(source, output)
        # Reject ambiguous mappings before writing anything, e.g. a.md and a.pdf.
        destinations = {}
        for src, dst in jobs:
            key = str(dst.resolve()).casefold()
            if key in destinations:
                raise ValueError(
                    f"Name collision: {destinations[key]} and {src} -> {dst}. "
                    "Rename one of the source files."
                )
            if not dst.resolve().is_relative_to(output):
                raise ValueError(f"Output path resolves outside target directory: {dst}")
            destinations[key] = src
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    converter = None
    converted = skipped = failed = 0
    for src, dst in jobs:
        try:
            if dst.resolve() == src.resolve() or (dst.exists() and dst.samefile(src)):
                print(f"SKIP (same file): {src}")
                skipped += 1
                continue
            if dst.exists() and not args.overwrite:
                print(f"SKIP (already exists): {dst}")
                skipped += 1
                continue

            if src.suffix.lower() != ".md" and converter is None:
                try:
                    from markitdown import MarkItDown
                except ImportError as exc:
                    raise RuntimeError(
                        f"Cannot import MarkItDown using {sys.executable}: {exc}. "
                        "Check dependencies from scripts/extract_md/requirements.txt."
                    ) from exc
                converter = MarkItDown(enable_plugins=False)

            convert_file(src, dst, converter)
            print(f"OK: {src} -> {dst}")
            converted += 1
        except Exception as exc:
            print(f"ERROR: {src}: {exc}", file=sys.stderr)
            failed += 1

    print(f"\nConverted: {converted}, skipped: {skipped}, failed: {failed}")
    if not jobs:
        print("No supported files found.")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
