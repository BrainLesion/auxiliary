# auxiliary

Python package `auxiliary` (Poetry): utilities for medical image processing: image I/O for NIfTI, TIFF and DICOM through SimpleITK, intensity normalization (percentile-based and windowing), DICOM to NIfTI and NIfTI to DICOM conversion, and path handling (`turbopath`).

## Layout
- `auxiliary/`: package with the modules `io.py`, `conversion.py`, `runscript.py` and the subpackages `nifti`, `normalization`, `tiff`, `turbopath`. `docs/source/`: Sphinx documentation.
- There is no `tests/` directory yet, new behavior should come with a test.

## Commands
```bash
poetry install
poetry run pytest
```
Python ^3.10, extra `dcm2niix` for the DICOM conversion. Versions come from git tags (poetry-dynamic-versioning).

## Project-specific review points
- Other packages depend on it (for example `preprocessing`, see its `pyproject.toml`). A change to a public function signature or to the default behavior of a normalization breaks downstream results.
- SimpleITK uses (x, y, z) index order while numpy arrays use (z, y, x). Check every conversion between them, and that spacing, origin and direction are preserved when writing images.

## Rules for reviews and answers

- This repository is public, so everything you write here is public. Never quote patient data, credentials or private information about people.
- Claude pushes only when a user with write access asks for it with `@claude`. It never pushes to the default branch and never force-pushes. It works on the branch of the pull request, or on a new branch. For a pull request from a fork it pushes to a branch `pr-N` of this repository, not to the fork. A review that nobody asked to fix does not push.
- Report problems that a change introduces and that you checked, with the file and line. Do not comment on formatting: the lint workflow checks it with black, and a separate autoformat workflow fixes it. Never write a slash command (a word that starts with `/`) in a comment, because comments can trigger that workflow.
- Check the numerics of image code: array axes and orientation, voxel spacing, dtype and value range, and whether label maps stay integer-valued.
- Check that a change keeps the public API and the documented behavior (README and the Sphinx documentation in `docs/source`, where the repository has one) consistent, and that new behavior has a test.
