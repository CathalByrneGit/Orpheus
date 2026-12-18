# Scanned pages: Pleias-OCR

A page with no text layer is rendered to an image and read by an OCR engine.
Pleias-OCR is the default when it is installed: about 28M parameters, MIT
licensed, CPU-only through ONNX (roughly 0.1-1.5 s a page here). Tesseract stays
as the fallback; `ORPHEUS_OCR_ENGINE=tesseract` forces it.

```bash
pip install -e '.[ocr]'
orpheus ocr setup          # ~110 MB, once; pinned revision
orpheus ocr status         # what is missing, which engine is in use
orpheus ocr run doc_...    # read pages stored without text, then extract again
```

Settings: `ORPHEUS_PLEIAS_DIR` (where the model lives), `ORPHEUS_OCR_THREADS`.
The download is pinned to the commit macrox was tested against, because the
folder holds code that is imported and language models that are unpickled.

## What is stored

The page text is built from the model's elements in reading order, one line per
line of text, one line per table row (`cell | cell`). Headers, footers and page
numbers are kept: a Bates number in a footer is useful. Each line is also stored
with its box on the page, as offsets into that text (`document_pages.layout_json`).
A page read from a text layer has no layout.

That is what lets a fact on a scanned page be shown on the scan:
**See it on the scan** on a fact opens the page image with its quotation outlined.
The quotation is found in the page text by the same alignment extraction used,
and one that cannot be found says so rather than outlining a guess.

The page image is served only for a document the reader may see, and only from
where Orpheus puts page images; a path in the database pointing anywhere else is
refused. Redaction deletes the images and the layout with the page.

## Limits

A small model. It scored 74 on olmOCR-bench where a 1B-parameter model scores 82,
so expect errors on handwriting, stamps and degraded scans, and check a scanned
fact against the image. Reading order in a multi-column header can come out
scrambled. Black redaction boxes read as empty, not as text. The one extension
point is `textract.set_ocr_provider`: a provider returns text, or
`{"text", "layout"}` when it knows where each line was.
