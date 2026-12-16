#!/usr/bin/env bash
# Run the full Agentless pipeline on one SWE-bench instance with deepseek-flash.
#
# Usage: ./run_instance.sh <instance_id> [--no-tests] [--eval]
#   --no-tests  skip the Docker validation stages; pick the patch by majority vote only
#   --eval      afterwards, run the SWE-bench evaluation on the final patch (Docker)
#
# Every stage skips work it has already done, so a failed run can simply be rerun.
set -euo pipefail

ID=${1:?usage: ./run_instance.sh <instance_id> [--no-tests] [--eval]}
shift
TESTS=1
EVAL=0
for arg in "$@"; do
  case $arg in
    --no-tests) TESTS=0 ;;
    --eval) EVAL=1 ;;
    *) echo "unknown option: $arg" >&2; exit 1 ;;
  esac
done

MODEL="--model deepseek-flash --backend deepseek"
LOC_SETS=4       # edit-location samples; each gets its own repair run
PATCHES=4        # patches generated per repair run (upstream: 10)
REPRO_SAMPLES=4  # reproduction tests generated (upstream: 40)

cd "$(dirname "$0")"
source .venv-wsl/bin/activate
export PYTHONPATH=${PYTHONPATH:-}:$(pwd)
if [ -f .env ]; then set -a; source .env; set +a; fi
: "${OPENAI_API_KEY:?set OPENAI_API_KEY (your DeepSeek key) in .env}"
if [ $((TESTS + EVAL)) -gt 0 ]; then
  docker info >/dev/null 2>&1 || { echo "Docker is not running (needed for tests/eval; use --no-tests)" >&2; exit 1; }
fi

OUT=results/$ID
LOC="python agentless/fl/localize.py $MODEL --target_id $ID --top_n 3"

echo "== repo structure (cloned once, then read from repo_structures/)"
python -m get_repo_structure.save_structure --instance_ids $ID --output_dir repo_structures
export PROJECT_FILE_LOC=$(pwd)/repo_structures

echo "== localize: files"
$LOC --file_level --skip_existing --output_folder $OUT/file_level

echo "== localize: related elements"
$LOC --related_level --compress_assign --compress --skip_existing \
  --output_folder $OUT/related_elements \
  --start_file $OUT/file_level/loc_outputs.jsonl

echo "== localize: edit locations ($LOC_SETS samples)"
$LOC --fine_grain_line_level --compress --skip_existing \
  --temperature 0.8 --num_samples $LOC_SETS \
  --output_folder $OUT/edit_location_samples \
  --start_file $OUT/related_elements/loc_outputs.jsonl

$LOC --merge --num_samples $LOC_SETS \
  --output_folder $OUT/edit_location_individual \
  --start_file $OUT/edit_location_samples/loc_outputs.jsonl

FOLDERS=()
for ((i = 0; i < LOC_SETS; i++)); do
  folder=$OUT/repair_sample_$((i + 1))
  FOLDERS+=("$folder")
  echo "== repair: location set $i -> $folder"
  python agentless/repair/repair.py $MODEL --target_id $ID \
    --loc_file $OUT/edit_location_individual/loc_merged_${i}-${i}_outputs.jsonl \
    --output_folder $folder \
    --loc_interval --top_n=3 --context_window=10 \
    --max_samples $PATCHES --cot --diff_format --gen_and_process
done
PATCH_FOLDERS=$(IFS=,; echo "${FOLDERS[*]}")
TOTAL=$((LOC_SETS * PATCHES))

RERANK_TESTS=""
if [ $TESTS = 1 ]; then
  echo "== regression: tests passing in the original repo"
  python agentless/test/run_regression_tests.py --run_id ${ID}_passing_tests \
    --output_file $OUT/passing_tests.jsonl --instance_ids $ID --num_workers 1

  echo "== regression: LLM removes tests the fix may legitimately change"
  python agentless/test/select_regression_tests.py $MODEL --target_id $ID \
    --passing_tests $OUT/passing_tests.jsonl \
    --output_folder $OUT/select_regression

  echo "== reproduction: generate $REPRO_SAMPLES tests"
  R=$OUT/reproduction_test_samples
  python agentless/test/generate_reproduction_tests.py $MODEL --target_id $ID \
    --max_samples $REPRO_SAMPLES --output_folder $R

  echo "== reproduction: keep tests that reproduce the issue on the original repo"
  for ((n = 0; n < REPRO_SAMPLES; n++)); do
    python agentless/test/run_reproduction_tests.py --testing \
      --run_id ${ID}_reproduction_filter_${n} \
      --test_jsonl $R/output_${n}_processed_reproduction_test.jsonl \
      --instance_ids $ID --num_workers 1
  done
  if [ ! -f $R/reproduction_tests.jsonl ]; then  # --select appends, so run it once
    python agentless/test/generate_reproduction_tests.py $MODEL \
      --max_samples $REPRO_SAMPLES --output_folder $R \
      --output_file reproduction_tests.jsonl --select
  fi

  for folder in "${FOLDERS[@]}"; do
    name=$(basename $folder)
    for ((n = 0; n < PATCHES; n++)); do
      echo "== test patch $name/$n"
      python agentless/test/run_regression_tests.py \
        --regression_tests $OUT/select_regression/output.jsonl \
        --predictions_path $folder/output_${n}_processed.jsonl \
        --run_id ${ID}_${name}_regression_${n} --instance_ids $ID --num_workers 1
      python agentless/test/run_reproduction_tests.py \
        --test_jsonl $R/reproduction_tests.jsonl \
        --predictions_path $folder/output_${n}_processed.jsonl \
        --run_id ${ID}_${name}_reproduction_${n} --instance_ids $ID --num_workers 1
    done
  done
  RERANK_TESTS="--regression --reproduction"
fi

echo "== rerank: choose the final patch from $TOTAL candidates"
python agentless/repair/rerank.py --target $ID --num_samples $TOTAL --deduplicate \
  $RERANK_TESTS --patch_folder $PATCH_FOLDERS --output_file $OUT/all_preds.jsonl

if [ $EVAL = 1 ]; then
  echo "== SWE-bench evaluation"
  python -m swebench.harness.run_evaluation --dataset_name SWE-bench/SWE-bench_Lite \
    --predictions_path $OUT/all_preds.jsonl --instance_ids $ID \
    --max_workers 1 --run_id ${ID}_eval
fi

echo "Done. Final patch: $OUT/all_preds.jsonl"
