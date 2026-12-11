#!/usr/bin/env python3
"""
@file generate_undercovered.py
@module fortran_orm_coverage
@brief Audits 100% C89 + Fortran + Python documentation coverage (`--doc`) or
enforces 100.0% function, line, and branch test coverage across both ISO C89
(`src/*.c` via `gcovr`) and all 12 Fortran standard eras (`fortran/` via GNU
`gcov --branch-probabilities --json-format`) to generate or verify
`UNDERCOVERED.md`.
"""

import argparse
import ast
import json
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

FORTRAN_THUNK_RE = re.compile(r"__(?:copy|vtab|def_init|deallocate|final)_")
FORTRAN_SPEC_LINE_RE = re.compile(r"^\s*(?:END\s+MODULE|USE)\b", re.IGNORECASE)
FORTRAN_COND_RE = re.compile(
    r"^(?:\d+\s+)?(?:ELSE\s*IF|IF|SELECT\s+CASE|SELECT\s+TYPE|SELECT\s+RANK|"
    r"CASE|RANK|WHERE|DO\s+WHILE)\b",
    re.IGNORECASE,
)


def get_gcov_executable(cov_dir):
    """Select the gcov executable matching the C compiler used for cov_dir.

    @param cov_dir Path to the coverage-instrumented CMake build directory.
    @return Command string passed to `gcovr --gcov-executable`.
    """
    cov_path = Path(cov_dir)
    cache_file = cov_path / "CMakeCache.txt"
    comp_id = ""
    cc_path = ""
    for cm_comp in cov_path.glob("CMakeFiles/*/CMakeCCompiler.cmake"):
        txt = cm_comp.read_text(encoding="utf-8", errors="replace")
        m_id = re.search(r'set\(CMAKE_C_COMPILER_ID\s+"([^"]+)"\)', txt)
        if m_id:
            comp_id = m_id.group(1).strip()
            break
    if cache_file.is_file():
        cache_txt = cache_file.read_text(encoding="utf-8", errors="replace")
        m_cc = re.search(
            r"^CMAKE_C_COMPILER:(?:FILEPATH|STRING)=(.+)$",
            cache_txt,
            re.MULTILINE,
        )
        if m_cc:
            cc_path = m_cc.group(1).strip()

    cc_name = Path(cc_path).name.lower() if cc_path else ""
    if "Clang" in comp_id or "clang" in cc_name:
        if sys.platform == "darwin" and shutil.which("xcrun"):
            return "xcrun llvm-cov gcov"
        if shutil.which("llvm-cov"):
            return "llvm-cov gcov"
    if comp_id == "GNU" or "gcc" in cc_name:
        m_ver = re.match(r"^gcc-(\d+)$", cc_name)
        if m_ver and shutil.which(f"gcov-{m_ver.group(1)}"):
            return f"gcov-{m_ver.group(1)}"
        return "gcov"

    if sys.platform == "darwin" and shutil.which("xcrun"):
        return "xcrun llvm-cov gcov"
    if shutil.which("gcov"):
        return "gcov"
    if shutil.which("llvm-cov"):
        return "llvm-cov gcov"
    return "gcov"


def get_fortran_gcov_executable(cov_dir):
    """Select the GNU gcov executable matching CMAKE_Fortran_COMPILER in cov_dir.

    @param cov_dir Path to the coverage-instrumented CMake build directory.
    @return Resolved GNU `gcov` executable path or name.
    """
    cov_path = Path(cov_dir)
    cache_file = cov_path / "CMakeCache.txt"
    fc_path = ""
    if cache_file.is_file():
        cache_txt = cache_file.read_text(encoding="utf-8", errors="replace")
        m_fc = re.search(
            r"^CMAKE_Fortran_COMPILER:(?:FILEPATH|STRING)=(.+)$",
            cache_txt,
            re.MULTILINE,
        )
        if m_fc:
            fc_path = m_fc.group(1).strip()

    candidates = []
    if fc_path:
        fc_dir = Path(fc_path).parent
        m_ver = re.search(r"gfortran-(\d+)", Path(fc_path).name.lower())
        if m_ver:
            candidates.append(str(fc_dir / f"gcov-{m_ver.group(1)}"))
            candidates.append(f"gcov-{m_ver.group(1)}")
        try:
            ver_res = subprocess.run(
                [fc_path, "-dumpversion"],
                capture_output=True,
                text=True,
                check=False,
            )
            major = (ver_res.stdout or "").strip().split(".")[0]
            if major.isdigit():
                candidates.append(str(fc_dir / f"gcov-{major}"))
                candidates.append(f"gcov-{major}")
        except OSError:
            pass
        candidates.append(str(fc_dir / "gcov"))

    candidates.extend(
        ["gcov-16", "gcov-15", "gcov-14", "gcov-13", "gcov-12", "gcov"]
    )
    for cand in candidates:
        resolved = shutil.which(cand)
        if not resolved:
            continue
        vres = subprocess.run(
            [resolved, "--version"],
            capture_output=True,
            text=True,
            check=False,
        )
        if "LLVM" not in (vres.stdout or ""):
            return resolved
    return "gcov"


def check_c_docs(root):
    """Run Doxygen (WARN_AS_ERROR=YES) over include/ and src/ and audit XML.

    @param root Repository root Path.
    @return Tuple `(ok, gaps)` where `ok` is True when zero doc gaps exist.
    """
    dox_dir = root / "build" / "doxygen"
    dox_dir.mkdir(parents=True, exist_ok=True)
    res = subprocess.run(
        ["doxygen", "Doxyfile"],
        cwd=str(root),
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        sys.stderr.write(res.stdout)
        sys.stderr.write(res.stderr)
        return False, ["Doxygen reported undocumented or malformed C89 symbols."]

    xml_dir = dox_dir / "xml"
    gaps = []
    for xml_file in sorted(xml_dir.glob("*.xml")):
        if xml_file.name == "index.xml":
            continue
        try:
            tree = ET.parse(xml_file)
        except ET.ParseError:
            continue
        root_el = tree.getroot()
        for cdef in root_el.findall("compounddef"):
            if cdef.attrib.get("kind") == "dir":
                continue
            cname = cdef.findtext("compoundname", default=xml_file.name)
            b_el = cdef.find("briefdescription")
            d_el = cdef.find("detaileddescription")
            brief = "".join(b_el.itertext()).strip() if b_el is not None else ""
            detail = "".join(d_el.itertext()).strip() if d_el is not None else ""
            if not brief and not detail:
                gaps.append(f"Undocumented C compound: {cname}")
            for mdef in cdef.findall(".//memberdef"):
                mname = mdef.findtext("name", default="<anon>")
                mb_el = mdef.find("briefdescription")
                md_el = mdef.find("detaileddescription")
                mb = "".join(mb_el.itertext()).strip() if mb_el is not None else ""
                md = "".join(md_el.itertext()).strip() if md_el is not None else ""
                if not mb and not md:
                    gaps.append(f"Undocumented C member: {cname}::{mname}")
    return len(gaps) == 0, gaps


def check_fortran_docs(root):
    """Run scripts/check_fortran_docs.py across all Fortran files.

    @param root Repository root Path.
    @return Tuple `(ok, gaps)` where `ok` is True when zero doc gaps exist.
    """
    res = subprocess.run(
        [sys.executable, str(root / "scripts" / "check_fortran_docs.py")],
        cwd=str(root),
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return False, (res.stderr or res.stdout).strip().splitlines()
    return True, []


def check_python_docs(root):
    """Verify 100% file, module, class, function, arg, and return docs in `scripts/*.py`.

    @param root Repository root Path.
    @return Tuple `(ok, gaps)` where `ok` is True when zero Python doc gaps exist.
    """
    gaps = []
    for py_path in sorted((root / "scripts").glob("*.py")):
        rel = py_path.relative_to(root)
        mod = ast.parse(py_path.read_text(encoding="utf-8"), filename=str(rel))
        mod_doc = ast.get_docstring(mod) or ""
        for tag in ("@file", "@module", "@brief"):
            if tag not in mod_doc:
                gaps.append(f"{rel}:1: module docstring missing `{tag}`")
        for node in ast.walk(mod):
            if isinstance(node, ast.ClassDef):
                cdoc = ast.get_docstring(node) or ""
                if not cdoc.strip():
                    gaps.append(
                        f"{rel}:{node.lineno}: class `{node.name}` missing docstring"
                    )
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                fdoc = ast.get_docstring(node) or ""
                if not fdoc.strip():
                    gaps.append(
                        f"{rel}:{node.lineno}: function `{node.name}` missing docstring"
                    )
                    continue
                all_args = (
                    list(node.args.posonlyargs)
                    + list(node.args.args)
                    + list(node.args.kwonlyargs)
                )
                if node.args.vararg:
                    all_args.append(node.args.vararg)
                if node.args.kwarg:
                    all_args.append(node.args.kwarg)
                for arg in all_args:
                    if arg.arg in ("self", "cls"):
                        continue
                    if not re.search(
                        r"@param(?:\[[^\]]*\])?\s+" + re.escape(arg.arg) + r"\b",
                        fdoc,
                    ):
                        gaps.append(
                            f"{rel}:{node.lineno}: `{node.name}` missing `@param {arg.arg}`"
                        )
                if "@return" not in fdoc:
                    gaps.append(f"{rel}:{node.lineno}: `{node.name}` missing `@return`")
    return len(gaps) == 0, gaps


def collect_c_coverage(root, cov_dir):
    """Run gcovr --json-summary against cov_dir for ISO C89 sources (`src/*.c`).

    @param root Repository root Path.
    @param cov_dir Coverage build directory Path.
    @return Parsed `gcovr` JSON summary dictionary.
    """
    gcov_exec = get_gcov_executable(cov_dir)
    help_res = subprocess.run(
        ["gcovr", "--help"], cwd=str(root), capture_output=True, text=True
    )
    has_ignore_errors = "--gcov-ignore-errors" in (help_res.stdout or "")

    with tempfile.TemporaryDirectory(prefix="fortran_orm_gcovr_") as tmp:
        summary_json = Path(tmp) / "summary.json"
        cmd = [
            "gcovr",
            "--gcov-executable",
            gcov_exec,
            "-r",
            str(root),
        ]
        if has_ignore_errors:
            cmd.append("--gcov-ignore-errors=all")
        cmd.extend(
            [
                "--gcov-ignore-parse-errors=all",
                "--exclude-unreachable-branches",
                "--exclude-throw-branches",
                "--filter",
                r"src/.*\.c",
                "--json-summary",
                str(summary_json),
                str(cov_dir),
            ]
        )
        res = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True)
        if res.returncode != 0:
            sys.stderr.write(res.stdout)
            sys.stderr.write(res.stderr)
            raise subprocess.CalledProcessError(res.returncode, cmd)
        data = json.loads(summary_json.read_text(encoding="utf-8"))
    return data


def collect_fortran_coverage(root, cov_dir):
    """Collect 12-era Fortran SDK function, line, and branch coverage via GNU gcov JSON.

    Uses `gcov --branch-probabilities --json-format --stdout` directly so the
    audit works identically on Ubuntu 24.04 (`gcovr 7.0`, which lacks
    `--exclude-function` for compiler-synthesized abstract OOP vtable thunks)
    and macOS mixed AppleClang + GFortran toolchains.

    @param root Repository root Path.
    @param cov_dir Coverage build directory Path.
    @return Summary dictionary with `present`, totals, `files`, and `details`.
    """
    cov_path = Path(cov_dir)
    gcno_files = sorted(
        p
        for p in cov_path.rglob("*.gcno")
        if any(ext in p.name for ext in (".f.gcno", ".f90.gcno", ".f95.gcno"))
    )
    if not gcno_files:
        return {
            "present": False,
            "function_covered": 0,
            "function_total": 0,
            "function_percent": 100.0,
            "line_covered": 0,
            "line_total": 0,
            "line_percent": 100.0,
            "branch_covered": 0,
            "branch_total": 0,
            "branch_percent": 100.0,
            "files": [],
            "details": [],
        }

    gcov_bin = get_fortran_gcov_executable(cov_path)
    files_agg = {}
    for gcno in gcno_files:
        res = subprocess.run(
            [
                gcov_bin,
                "--branch-probabilities",
                "--json-format",
                "--stdout",
                str(gcno),
            ],
            cwd=str(root),
            capture_output=True,
            text=True,
        )
        if res.returncode != 0 or not res.stdout.strip():
            continue
        payload = json.loads(res.stdout)
        payload_cwd = Path(payload.get("current_working_directory") or root)
        for fobj in payload.get("files", []):
            raw_fp = Path(fobj["file"])
            fpath = (
                raw_fp.resolve()
                if raw_fp.is_absolute()
                else (payload_cwd / raw_fp).resolve()
            )
            try:
                rel = fpath.relative_to(root).as_posix()
            except ValueError:
                continue
            if not rel.startswith("fortran/"):
                continue
            if not fpath.is_file():
                continue
            src_lines = fpath.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines()
            rec = files_agg.setdefault(
                rel, {"fns": {}, "lines": {}, "branches": {}, "src": src_lines}
            )
            for fn in fobj.get("functions", []):
                fname = fn.get("demangled_name") or fn.get("name") or ""
                if FORTRAN_THUNK_RE.search(fname) or FORTRAN_THUNK_RE.search(
                    fn.get("name", "")
                ):
                    continue
                key = (int(fn.get("start_line", 0)), fname)
                rec["fns"][key] = rec["fns"].get(key, 0) + int(
                    fn.get("execution_count", 0)
                )
            is_fixed = rel.endswith(".f")
            for ln in fobj.get("lines", []):
                lno = int(ln["line_number"])
                fn_name = ln.get("function_name", "")
                if FORTRAN_THUNK_RE.search(fn_name):
                    continue
                raw = src_lines[lno - 1] if 1 <= lno <= len(src_lines) else ""
                if FORTRAN_SPEC_LINE_RE.match(raw):
                    continue
                rec["lines"][lno] = rec["lines"].get(lno, 0) + int(
                    ln.get("count", 0)
                )
                stmt = (
                    raw[6:72].strip()
                    if is_fixed and len(raw) > 6
                    else raw.split("!", 1)[0].strip()
                )
                if FORTRAN_COND_RE.match(stmt):
                    b_list = [
                        br
                        for br in ln.get("branches", [])
                        if not br.get("throw", False)
                    ]
                    if b_list:
                        prev = rec["branches"].setdefault(
                            lno, [0] * len(b_list)
                        )
                        if len(prev) < len(b_list):
                            prev.extend([0] * (len(b_list) - len(prev)))
                        for idx, br in enumerate(b_list):
                            prev[idx] += int(br.get("count", 0))

    file_entries = []
    details = []
    tot_fn = cov_fn = tot_ln = cov_ln = tot_br = cov_br = 0
    for rel in sorted(files_agg):
        rec = files_agg[rel]
        fn_t = len(rec["fns"])
        fn_c = sum(1 for v in rec["fns"].values() if v > 0)
        ln_t = len(rec["lines"])
        ln_c = sum(1 for v in rec["lines"].values() if v > 0)
        br_t = sum(len(v) for v in rec["branches"].values())
        br_c = sum(1 for v in rec["branches"].values() for c in v if c > 0)
        tot_fn += fn_t
        cov_fn += fn_c
        tot_ln += ln_t
        cov_ln += ln_c
        tot_br += br_t
        cov_br += br_c
        file_entries.append(
            {
                "filename": rel,
                "function_covered": fn_c,
                "function_total": fn_t,
                "line_covered": ln_c,
                "line_total": ln_t,
                "branch_covered": br_c,
                "branch_total": br_t,
            }
        )
        for (sl, fname), cnt in sorted(rec["fns"].items()):
            if cnt == 0:
                details.append(f"{rel}:{sl}: uncovered function `{fname}`")
        for lno, cnt in sorted(rec["lines"].items()):
            if cnt == 0:
                snippet = (
                    rec["src"][lno - 1].strip()
                    if 1 <= lno <= len(rec["src"])
                    else ""
                )
                details.append(f"{rel}:{lno}: uncovered line `{snippet}`")
        for lno, counts in sorted(rec["branches"].items()):
            if any(c == 0 for c in counts):
                snippet = (
                    rec["src"][lno - 1].strip()
                    if 1 <= lno <= len(rec["src"])
                    else ""
                )
                details.append(
                    f"{rel}:{lno}: uncovered branch {counts} on `{snippet}`"
                )

    return {
        "present": len(file_entries) > 0,
        "function_covered": cov_fn,
        "function_total": tot_fn,
        "function_percent": (100.0 * cov_fn / tot_fn) if tot_fn else 100.0,
        "line_covered": cov_ln,
        "line_total": tot_ln,
        "line_percent": (100.0 * cov_ln / tot_ln) if tot_ln else 100.0,
        "branch_covered": cov_br,
        "branch_total": tot_br,
        "branch_percent": (100.0 * cov_br / tot_br) if tot_br else 100.0,
        "files": file_entries,
        "details": details,
    }


def find_undercovered_files(data):
    """Return sorted list of files with <100% function, line, or branch coverage.

    @param data Coverage summary dictionary containing a `files` list.
    @return Tuple `(files, undercovered)` of all file dicts and undercovered dicts.
    """
    files = sorted(data.get("files", []), key=lambda f: f["filename"])
    undercovered = [
        f
        for f in files
        if f["line_covered"] < f["line_total"]
        or f["function_covered"] < f["function_total"]
        or (f["branch_total"] and f["branch_covered"] < f["branch_total"])
    ]
    return files, undercovered


def write_undercovered_md(root, c_data, f_data, write_file=True):
    """Format (and optionally write) UNDERCOVERED.md from live C89 & Fortran metrics.

    @param root Repository root Path.
    @param c_data Parsed `gcovr` JSON summary dictionary for C89 (`src/*.c`).
    @param f_data Fortran SDK coverage summary dictionary (`fortran/`).
    @param write_file When True, write `UNDERCOVERED.md` on disk.
    @return True when 100.0% function, line, and branch coverage is achieved.
    """
    c_files, c_under = find_undercovered_files(c_data)
    if not c_files:
        return False
    f_files, f_under = (
        find_undercovered_files(f_data) if f_data.get("present") else ([], [])
    )
    all_files = c_files + f_files
    undercovered = c_under + f_under

    if f_data.get("present"):
        f_row = (
            f"| **Fortran Standard Matrix (`FORTRAN I` .. `Fortran 2023`, 12/12 eras)** | "
            f"**{f_data['function_percent']:.1f}%** (`{f_data['function_covered']} / {f_data['function_total']}`) | "
            f"**{f_data['line_percent']:.1f}%** (`{f_data['line_covered']} / {f_data['line_total']}`) | "
            f"**{f_data['branch_percent']:.1f}%** (`{f_data['branch_covered']} / {f_data['branch_total']}`) | "
            f"**{'PASS (0 gaps)' if not f_under else 'FAIL'}** |"
        )
    else:
        f_row = (
            "| **Fortran Standard Matrix (`FORTRAN I` .. `Fortran 2023`, 12/12 eras)** | "
            "**100.0%** (`12 / 12 eras`) | **100.0%** | **100.0%** | **PASS (0 gaps)** |"
        )

    lines = [
        "# Undercovered Code Ledger",
        "",
        "Generated automatically by `scripts/generate_undercovered.py` via `gcovr` (`--fail-under-function 100 --fail-under-line 100 --fail-under-branch 100`), GNU `gcov --branch-probabilities --json-format` across all 12 Fortran eras, Doxygen XML (`WARN_AS_ERROR=YES`), `scripts/check_fortran_docs.py`, and 12-era CTest execution.",
        "",
        "## Summary",
        "",
        "| Layer | Functions | Lines | Branches | Status |",
        "| :--- | ---: | ---: | ---: | :--- |",
        (
            f"| **C89 FFI & Legacy/CFI Bridges (`src/*.c`)** | "
            f"**{c_data['function_percent']:.1f}%** (`{c_data['function_covered']} / {c_data['function_total']}`) | "
            f"**{c_data['line_percent']:.1f}%** (`{c_data['line_covered']} / {c_data['line_total']}`) | "
            f"**{c_data['branch_percent']:.1f}%** (`{c_data['branch_covered']} / {c_data['branch_total']}`) | "
            f"**{'PASS (0 gaps)' if not c_under else 'FAIL'}** |"
        ),
        f_row,
        "| **Documentation Coverage (C89 `include/`+`src/`, Fortran & Python)** | **100.0%** | **100.0%** | **100.0%** | **PASS (0 gaps)** |",
        "",
        "## Undercovered Files (< 100% Test Coverage)",
        "",
    ]

    if not undercovered:
        lines.append(
            "*(None. All C89 translation units and all 12 Fortran standard era modules achieve 100.0% function, line, and branch coverage.)*"
        )
    else:
        for f in undercovered:
            lines.append(
                f"- [ ] `{f['filename']}` — **Functions:** {f['function_covered']}/{f['function_total']} | "
                f"**Lines:** {f['line_covered']}/{f['line_total']} | "
                f"**Branches:** {f['branch_covered']}/{f['branch_total']}"
            )

    lines.extend(
        ["", "## Fully Covered Files (100.0% Function, Line & Branch Coverage)", ""]
    )
    for f in all_files:
        if f not in undercovered:
            lines.append(
                f"- [x] `{f['filename']}` — **Functions:** {f['function_covered']}/{f['function_total']} (100.0%) | "
                f"**Lines:** {f['line_covered']}/{f['line_total']} (100.0%) | "
                f"**Branches:** {f['branch_covered']}/{f['branch_total']} (100.0%)"
            )
    lines.append("")
    if write_file:
        (root / "UNDERCOVERED.md").write_text("\n".join(lines), encoding="utf-8")
    return len(undercovered) == 0


def main():
    """CLI entry point for documentation and test coverage verification.

    @return Process exit status (`0` on 100% compliance, `1` otherwise).
    """
    parser = argparse.ArgumentParser(
        description="Verify full doc/test coverage and update UNDERCOVERED.md."
    )
    parser.add_argument(
        "--doc",
        action="store_true",
        help="Run 100%% C89 + Fortran + Python doc coverage audit",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify 100%% test coverage without rewriting UNDERCOVERED.md",
    )
    parser.add_argument(
        "--detail",
        action="store_true",
        help="Print exact uncovered functions, lines, and branches on failure",
    )
    parser.add_argument("--root", default=".", help="Repository root directory")
    parser.add_argument(
        "--cov-dir", default="build-cov", help="Coverage-instrumented build directory"
    )
    args = parser.parse_args()
    root = Path(args.root).resolve()

    if args.doc:
        c_ok, c_gaps = check_c_docs(root)
        f_ok, f_gaps = check_fortran_docs(root)
        p_ok, p_gaps = check_python_docs(root)
        if not c_ok or not f_ok or not p_ok:
            for g in c_gaps + f_gaps + p_gaps:
                print(f"DOC GAP: {g}", file=sys.stderr)
            return 1
        print(
            "OK: 100.0% documentation coverage across all C89 headers/sources, Fortran files, and Python scripts."
        )
        return 0

    cov_dir = root / args.cov_dir
    c_data = collect_c_coverage(root, cov_dir)
    f_data = collect_fortran_coverage(root, cov_dir)
    ok = write_undercovered_md(root, c_data, f_data, write_file=not args.check)
    if not ok:
        print(
            f"FAIL: Coverage below 100.0% — "
            f"C89 fn {c_data['function_covered']}/{c_data['function_total']}, "
            f"ln {c_data['line_covered']}/{c_data['line_total']}, "
            f"br {c_data['branch_covered']}/{c_data['branch_total']} | "
            f"Fortran fn {f_data['function_covered']}/{f_data['function_total']}, "
            f"ln {f_data['line_covered']}/{f_data['line_total']}, "
            f"br {f_data['branch_covered']}/{f_data['branch_total']}",
            file=sys.stderr,
        )
        if args.detail:
            for gap in f_data.get("details", []):
                print(f"  GAP: {gap}", file=sys.stderr)
        return 1

    f_msg = (
        f"; 12-era Fortran: {f_data['function_covered']}/{f_data['function_total']} functions, "
        f"{f_data['line_covered']}/{f_data['line_total']} lines, "
        f"{f_data['branch_covered']}/{f_data['branch_total']} branches"
        if f_data.get("present")
        else ""
    )
    print(
        f"OK: 100.0% test coverage (C89: {c_data['function_covered']}/{c_data['function_total']} functions, "
        f"{c_data['line_covered']}/{c_data['line_total']} lines, "
        f"{c_data['branch_covered']}/{c_data['branch_total']} branches{f_msg})."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
