# Running this fork of Agentless

How to run this fork end to end on **one SWE-bench instance** with DeepSeek.
The upstream guide, `README_swebench.md`, is for full-benchmark runs with OpenAI. Use this file instead.

Everything below was run successfully on `django__django-10914` with `deepseek-flash`
(final patch resolved by the SWE-bench evaluation), except the stage marked **unverified**.

---

## 1. Prerequisites

- Windows with WSL2 (Ubuntu). Everything runs inside WSL, not in Windows Python.
  Keep the repo on the WSL filesystem (e.g. `~/FYP`); `/mnt/c` is much slower.
- Python 3.14 (`python3 --version`); the pinned requirements install and import on it.
- Docker Desktop with **WSL integration** on (Settings → Resources → WSL integration).
  Check with `docker run --rm hello-world` from WSL. Only the test and evaluation stages need it.
- A DeepSeek API key.
- *(Optional)* an OpenAI API key, only for the embedding-retrieval stage.
- Disk: ~40 MB per cached repo structure, plus a few GB per SWE-bench Docker image
  (one image per instance, pulled on first use and reused).

## 2. Setup

```bash
cd ~/FYP
python3 -m venv .venv-wsl
source .venv-wsl/bin/activate
pip install -r requirements.txt      # includes flake8 and the SWE-bench harness
export PYTHONPATH=$PYTHONPATH:$(pwd)
```

Put your key in `.env` (git-ignored). The scripts don't read `.env` themselves;
`run_instance.sh` loads it, or run `set -a; source .env; set +a` in your shell.

```
OPENAI_API_KEY=<your DeepSeek key>
```

## 3. Quick start: the whole pipeline in one command

```bash
./run_instance.sh django__django-10914 --eval
```

| Option | Effect |
|--------|--------|
| *(none)* | localize → repair → Docker validation → rerank |
| `--no-tests` | skip Docker validation; choose the patch by majority vote only |
| `--eval` | afterwards, run the SWE-bench evaluation on the final patch |

- Final patch: `results/<id>/all_preds.jsonl`
- Evaluation report: `logs/evaluation/<id>_eval/` (summary printed at the end)
- Every stage skips work it has already done, so after a failure just rerun the same command.
- Sample counts are set at the top of the script: 4 location sets × 4 patches = 16 candidates,
  4 reproduction tests (upstream uses 4 × 10 and 40).
- Cost on `django__django-10914`: a few cents of `deepseek-flash`.

## 4. API keys

| Backend     | Variable it reads   | Notes |
|-------------|---------------------|-------|
| `deepseek`  | `OPENAI_API_KEY`    | Uses the OpenAI client with DeepSeek's base URL; there is no separate DeepSeek variable |
| `openai`    | `OPENAI_API_KEY`    | Not yet migrated to current models (Phase 2) |
| `anthropic` | `ANTHROPIC_API_KEY` | Not yet migrated; prompt caching is broken (see Known issues) |

Retrieval (`retrieve.py`) always calls OpenAI embeddings (`text-embedding-3-small`), whatever backend
you choose, so it needs a **real OpenAI key** in `OPENAI_API_KEY`. With DeepSeek, change the key for that stage only.
`run_instance.sh` skips retrieval.

## 5. Run one instance, stage by stage

This is what `run_instance.sh` does. Set up the shell first:

```bash
source .venv-wsl/bin/activate
export PYTHONPATH=$PYTHONPATH:$(pwd)
set -a; source .env; set +a
MODEL="--model deepseek-flash --backend deepseek"   # always pass both; the defaults are a retired OpenAI model
ID=django__django-10914
OUT=results/$ID
```

Each stage filters to one instance, but the flag name differs:

| Script | Filter flag |
|--------|-------------|
| `localize.py`, `retrieve.py`, `repair.py`, `select_regression_tests.py`, `generate_reproduction_tests.py` | `--target_id` |
| `run_regression_tests.py`, `run_reproduction_tests.py` | `--instance_ids` |
| `rerank.py` | `--target` |
| `combine.py` | none |

Tip: add `--mock` to `localize.py` to count prompt tokens without calling the API.

### 5.0 Cache the repo structure

Without this, every stage clones the repo from GitHub again (slow, and a dropped
connection mid-clone makes later stages fail with `... file not found`).

```bash
python -m get_repo_structure.save_structure --instance_ids $ID --output_dir repo_structures
export PROJECT_FILE_LOC=$(pwd)/repo_structures
```

Run it as a module (`python -m`); running the file directly fails with
`'get_repo_structure' is not a package`.

### 5.1 Localization

```bash
# a. files
python agentless/fl/localize.py --file_level $MODEL --target_id $ID --skip_existing \
    --output_folder $OUT/file_level

# b. related elements (functions, classes, variables)
python agentless/fl/localize.py --related_level $MODEL --target_id $ID --skip_existing \
    --top_n 3 --compress_assign --compress \
    --start_file $OUT/file_level/loc_outputs.jsonl \
    --output_folder $OUT/related_elements

# c. edit locations: 4 samples
python agentless/fl/localize.py --fine_grain_line_level $MODEL --target_id $ID --skip_existing \
    --top_n 3 --compress --temperature 0.8 --num_samples 4 \
    --start_file $OUT/related_elements/loc_outputs.jsonl \
    --output_folder $OUT/edit_location_samples

# d. split the samples into loc_merged_{0..3}-{0..3}_outputs.jsonl
python agentless/fl/localize.py --merge $MODEL --target_id $ID --top_n 3 --num_samples 4 \
    --start_file $OUT/edit_location_samples/loc_outputs.jsonl \
    --output_folder $OUT/edit_location_individual
```

Use `--skip_existing` on a–c: these stages append to `loc_outputs.jsonl`, so a rerun without it
calls the API again and duplicates the entry.

**Optional, unverified: irrelevant files + embedding retrieval + combine** (needs an OpenAI key).
Run between a and b, then use `$OUT/file_level_combined/combined_locs.jsonl` as b's `--start_file`.

```bash
python agentless/fl/localize.py --file_level --irrelevant $MODEL --target_id $ID \
    --output_folder $OUT/file_level_irrelevant

export OPENAI_API_KEY=<real openai key>
python agentless/fl/retrieve.py --index_type simple --filter_type given_files --target_id $ID \
    --filter_file $OUT/file_level_irrelevant/loc_outputs.jsonl \
    --output_folder $OUT/retrieval_embedding \
    --persist_dir embedding/swe-bench_simple
export OPENAI_API_KEY=<deepseek key>

python agentless/fl/combine.py --top_n 3 \
    --retrieval_loc_file $OUT/retrieval_embedding/retrieve_locs.jsonl \
    --model_loc_file $OUT/file_level/loc_outputs.jsonl \
    --output_folder $OUT/file_level_combined
```

### 5.2 Repair: one run per location set

```bash
for i in 0 1 2 3; do
  python agentless/repair/repair.py $MODEL --target_id $ID \
    --loc_file $OUT/edit_location_individual/loc_merged_${i}-${i}_outputs.jsonl \
    --output_folder $OUT/repair_sample_$((i+1)) \
    --loc_interval --top_n=3 --context_window=10 \
    --max_samples 4 --cot --diff_format --gen_and_process
done
```

Each run writes `output_{0..3}_processed.jsonl` (one patch each).

### 5.3 Regression tests *(Docker)*

```bash
# 1. tests that pass on the original repo
python agentless/test/run_regression_tests.py --run_id ${ID}_passing_tests \
    --output_file $OUT/passing_tests.jsonl --instance_ids $ID --num_workers 1

# 2. the model removes tests the fix may legitimately change
python agentless/test/select_regression_tests.py $MODEL --target_id $ID \
    --passing_tests $OUT/passing_tests.jsonl --output_folder $OUT/select_regression

# 3. run the remaining tests against every patch
for f in 1 2 3 4; do for n in 0 1 2 3; do
  python agentless/test/run_regression_tests.py \
    --regression_tests $OUT/select_regression/output.jsonl \
    --predictions_path $OUT/repair_sample_$f/output_${n}_processed.jsonl \
    --run_id ${ID}_repair_sample_${f}_regression_${n} --instance_ids $ID --num_workers 1
done; done
```

For `django__django-10914`: 99 passing tests, the model drops the 2 upload-permission tests
(the fix changes that behaviour), 97 run against each patch.

### 5.4 Reproduction tests *(Docker)*

```bash
R=$OUT/reproduction_test_samples

# 1. generate 4 candidate reproduce_bug.py scripts
python agentless/test/generate_reproduction_tests.py $MODEL --target_id $ID \
    --max_samples 4 --output_folder $R

# 2. keep those that print "Issue reproduced" on the original repo
for n in 0 1 2 3; do
  python agentless/test/run_reproduction_tests.py --testing \
    --run_id ${ID}_reproduction_filter_${n} \
    --test_jsonl $R/output_${n}_processed_reproduction_test.jsonl \
    --instance_ids $ID --num_workers 1
done

# 3. pick one by majority vote (run once: it appends to the output file)
python agentless/test/generate_reproduction_tests.py $MODEL --max_samples 4 \
    --output_folder $R --output_file reproduction_tests.jsonl --select

# 4. run it against every patch: a pass means it prints "Issue resolved"
for f in 1 2 3 4; do for n in 0 1 2 3; do
  python agentless/test/run_reproduction_tests.py --test_jsonl $R/reproduction_tests.jsonl \
    --predictions_path $OUT/repair_sample_$f/output_${n}_processed.jsonl \
    --run_id ${ID}_repair_sample_${f}_reproduction_${n} --instance_ids $ID --num_workers 1
done; done
```

### 5.5 Rerank: choose the final patch

```bash
python agentless/repair/rerank.py --target $ID --num_samples 16 --deduplicate \
    --regression --reproduction \
    --patch_folder $OUT/repair_sample_1/,$OUT/repair_sample_2/,$OUT/repair_sample_3/,$OUT/repair_sample_4/ \
    --output_file $OUT/all_preds.jsonl
```

`--num_samples` is the total over all folders. Drop `--regression --reproduction` for a plain
majority vote (no Docker). Without `--output_file` the result goes to `all_preds.jsonl` in the
current directory, overwritten on every run.

### 5.6 Cost

```bash
python dev/util/cost.py --output_file <stage output.jsonl>
```

## 6. Evaluate with the SWE-bench harness *(Docker)*

```bash
python -m swebench.harness.run_evaluation \
    --dataset_name SWE-bench/SWE-bench_Lite \
    --predictions_path $OUT/all_preds.jsonl \
    --instance_ids $ID --max_workers 1 --run_id ${ID}_eval
```

- Use `SWE-bench/SWE-bench_Lite`, not `princeton-nlp/SWE-bench_Lite`. The installed harness
  (swebench 5) needs the newer dataset's `image`/`eval_script` fields, else `KeyError: 'image'`.
  Agentless's own stages still load `princeton-nlp/...`; the instances and IDs are the same.
- Look for `Instances resolved: 1` in the summary. Per-instance logs and `report.json` are in
  `logs/evaluation/<run_id>/`.
- The harness pulls a pre-built image per instance (no local build), so it takes a couple of minutes.

## 7. Expected outputs (`django__django-10914`)

| Stage | Output | Good result |
|-------|--------|-------------|
| File level | `file_level/loc_outputs.jsonl` | `django/conf/global_settings.py`, `django/core/files/storage.py`, ... |
| Related elements | `related_elements/loc_outputs.jsonl` | `variable: FILE_UPLOAD_PERMISSIONS`, `FileSystemStorage._save`, ... |
| Repair | `repair_sample_*/output_*_processed.jsonl` | `FILE_UPLOAD_PERMISSIONS = 0o644` |
| Regression | `repair_sample_*/output_*_regression_test_results.jsonl` | `"regression": []` (no failing tests) |
| Reproduction | `repair_sample_*/output_*_reproduction_test_results.jsonl` | `"reproduction": true` |
| Rerank | `all_preds.jsonl` | the `0o644` patch |
| Evaluation | `logs/evaluation/<run_id>/` | `Instances resolved: 1` |

## 8. Known issues

- **Run from WSL only.** A Windows venv fails because Agentless shells out to Linux commands such as `rm -rf`.
- **Anthropic prompt caching is broken** under the pinned SDK (`anthropic==2.4.0`). Repair with
  `--max_samples > 1` hangs for about 2 hours, then returns nothing. Don't use the `anthropic` backend yet.
- **Never install the `llama-index` umbrella package.** It downgrades `openai` and breaks NumPy/pyarrow.
  Use `llama-index-core` + `llama-index-embeddings-openai` only.
- **Keep the machine awake** during a run: a sleep mid-clone or mid-request breaks the stage (rerun to resume).

## 9. Troubleshooting

| Symptom | Cause / fix |
|---------|-------------|
| `KeyError: 'image'` in the evaluation | Use `--dataset_name SWE-bench/SWE-bench_Lite` |
| `AssertionError: <file> file not found` in repair | The repo clone failed; cache the structure (5.0) and rerun |
| `RuntimeError: flake8 not found on PATH` | Activate `.venv-wsl` (flake8 is in `requirements.txt`) |
| `'get_repo_structure' is not a package` | Run `python -m get_repo_structure.save_structure`, not the file path |
| `docker: command not found` in WSL | Turn on WSL integration in Docker Desktop, then reopen the terminal |
| HF Hub "unauthenticated requests" warning | Harmless; set `HF_TOKEN` in `.env` to silence it |
