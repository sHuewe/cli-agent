# Extract Markdown

A standalone command-line utility to prepare local documents for retrieval,
knowledge bases, or other text analysis. It uses Microsoft's
[MarkItDown](https://github.com/microsoft/markitdown) and does not require the
CLI Agent package, an LLM, Microsoft Office, or LibreOffice.

## Supported formats

| Extension | Extraction |
| --- | --- |
| `.md` | Byte-for-byte copy |
| `.pdf` | Extract text from PDF |
| `.docx` | Extract text, headings, lists and tables from Word documents |
| `.xls`, `.xlsx` | Extract spreadsheet worksheets and tables |

Legacy Word `.doc` files and other unsupported formats are skipped in directory
scans. OCR is not provided, so scanned PDFs without a text layer cannot be
extracted reliably. Complex layouts, figures and formatting may be lost.

## Installation

Python 3.10 or later (CLI Agent itself requires Python 3.11 or later).
From the repository root:

```powershell
py -m pip install -r scripts/extract_md/requirements.txt
```

On Linux/macOS, substitute `python3` for `py`. A virtual environment is
recommended. Dependencies are resolved using the Python package index
configured for your environment. Once installed, conversions use the local
document converters, without a cloud service.

## Usage

Convert an entire directory recursively:

```powershell
py scripts/extract_md/convert_to_md.py ./documents ./markdown
```

Convert a single document (the second argument is always an output directory):

```powershell
py scripts/extract_md/convert_to_md.py ./report.pdf ./markdown
```

Replace existing output files:

```powershell
py scripts/extract_md/convert_to_md.py ./documents ./markdown --overwrite
```

Show all options:

```powershell
py scripts/extract_md/convert_to_md.py --help
```

## Behavior

- The relative directory structure is preserved. Original files are unchanged.
- Output files have a `.md` extension. Existing outputs are skipped by default.
- Source files that would map to the same output (e.g. `report.pdf` and
  `report.docx`) are reported before any files are written; rename one of them
  to resolve the conflict.
- A nested output directory is excluded from subsequent scans.
- Errors are reported per file; other conversions continue. A conversion
  failure returns exit code 1. Successful runs (including skipped files) return 0.
- If no text can be extracted, the script reports an error instead of creating
  an empty Markdown file.
