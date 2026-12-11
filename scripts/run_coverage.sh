#!/usr/bin/env bash
# @file run_coverage.sh
# @module fortran_orm_coverage_runner
# @brief Builds coverage-instrumented (`build-cov`) and sanitizer-instrumented
# (`build-asan`) test suites, enforces 100.0% function/line/branch coverage
# across both ISO C89 and all 12 Fortran eras via `gcovr` +
# `generate_undercovered.py`, and verifies zero ASan/UBSan findings.

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT_DIR"

DEP_ARGS=()
if [ -d "$ROOT_DIR/../c-orm" ]; then
  DEP_ARGS+=("-DFORTRAN_ORM_C_ORM_DIR=$ROOT_DIR/../c-orm")
elif [ -d "$ROOT_DIR/build/_deps/c_orm-src" ]; then
  DEP_ARGS+=("-DFORTRAN_ORM_C_ORM_DIR=$ROOT_DIR/build/_deps/c_orm-src")
fi

for pair in \
  "FETCHCONTENT_SOURCE_DIR_CDD_C:cdd-c" \
  "FETCHCONTENT_SOURCE_DIR_CFS:c-fs" \
  "FETCHCONTENT_SOURCE_DIR_C89STRINGUTILS:c89stringutils" \
  "FETCHCONTENT_SOURCE_DIR_C_STR_SPAN:c-str-span" \
  "FETCHCONTENT_SOURCE_DIR_GREATEST:greatest"; do
  var="${pair%%:*}"
  rep="${pair#*:}"
  if [ -d "$ROOT_DIR/../$rep" ]; then
    DEP_ARGS+=("-D${var}=$ROOT_DIR/../$rep")
  elif [ -d "$ROOT_DIR/build/_deps/${rep//-/_}-src" ]; then
    DEP_ARGS+=("-D${var}=$ROOT_DIR/build/_deps/${rep//-/_}-src")
  fi
done

GEN_ARGS=()
if command -v ninja >/dev/null 2>&1; then
  GEN_ARGS+=("-G" "Ninja")
fi

echo "==> [1/3] Configuring & running coverage build (build-cov)..."
find build-cov -name "*.gcda" -delete 2>/dev/null || true
cmake -S . -B build-cov \
  ${GEN_ARGS[@]+"${GEN_ARGS[@]}"} \
  -DFORTRAN_ORM_ENABLE_COVERAGE=ON \
  -DFORTRAN_ORM_BUILD_TESTS=ON \
  -DFORTRAN_ORM_BUILD_EXAMPLES=ON \
  ${DEP_ARGS[@]+"${DEP_ARGS[@]}"}
cmake --build build-cov -j4
ctest --test-dir build-cov --output-on-failure -j4

echo "==> [2/3] Enforcing 100.0% C89 & 12-era Fortran function, line, and branch coverage..."
python3 -B scripts/generate_undercovered.py --check --cov-dir build-cov --detail

GCOV_BIN="$(python3 -B -c 'import scripts.generate_undercovered as g; print(g.get_gcov_executable("build-cov"))')"
GCOVR_HELP="$(gcovr --help 2>&1)"
GCOVR_EXTRA=()
if grep -q -- "--gcov-ignore-errors" <<< "$GCOVR_HELP"; then
  GCOVR_EXTRA+=("--gcov-ignore-errors=all")
fi

gcovr \
  --gcov-executable "$GCOV_BIN" \
  -r "$ROOT_DIR" \
  ${GCOVR_EXTRA[@]+"${GCOVR_EXTRA[@]}"} \
  --gcov-ignore-parse-errors=all \
  --exclude-unreachable-branches \
  --exclude-throw-branches \
  --filter 'src/.*\.c' \
  --fail-under-function 100 \
  --fail-under-line 100 \
  --fail-under-branch 100 \
  build-cov

echo "==> [3/3] Building & running AddressSanitizer + UndefinedBehaviorSanitizer C89 suite (build-asan)..."
cmake -S . -B build-asan \
  ${GEN_ARGS[@]+"${GEN_ARGS[@]}"} \
  -DFORTRAN_ORM_ENABLE_ASAN=ON \
  -DFORTRAN_ORM_BUILD_TESTS=ON \
  -DFORTRAN_ORM_BUILD_EXAMPLES=OFF \
  ${DEP_ARGS[@]+"${DEP_ARGS[@]}"}
cmake --build build-asan --target test_fortran_orm_c -j4

if [ "$(uname -s)" = "Darwin" ]; then
  export ASAN_OPTIONS="detect_leaks=0:abort_on_error=1"
else
  export ASAN_OPTIONS="detect_leaks=1:abort_on_error=1"
fi
export UBSAN_OPTIONS="print_stacktrace=1:halt_on_error=1"

./build-asan/test_fortran_orm_c

echo "OK: 100.0% coverage (function/line/branch) + ASan/UBSan verification passed."
