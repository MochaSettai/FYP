import json
import os
import re
import resource
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed

import docker
from swebench.harness.constants import (
    END_TEST_OUTPUT,
    RUN_EVALUATION_LOG_DIR,
    START_TEST_OUTPUT,
)
from swebench.harness.run_evaluation import get_dataset_from_preds, run_instance
from swebench.harness.utils import (
    make_test_spec,
    parse_eval_script,
    record_test_exit_code,
)
from swebench.types import TestSpec
from tqdm import tqdm

OPEN_FILE_LIMIT = 4096

NOOP_PATCH = """diff --git a/this_is_invisible.py b/this_is_invisible.py
new file mode 100644
index 0000000..e69de29
--- /dev/null
+++ b/this_is_invisible.py
@@ -0,0 +1 @@
+# This is a commented out line
"""

NOOP_PATCH_2 = """diff --git a/this_is_invisible_2.py b/this_is_invisible_2.py
new file mode 100644
index 0000000..e69de29
--- /dev/null
+++ b/this_is_invisible_2.py
@@ -0,0 +1 @@
+# This is a commented out line
"""


# swebench >= 5 evaluates against the SWE-bench/* datasets, whose instances carry
# a pre-built Docker `image` and a ready-made `eval_script`. The princeton-nlp/*
# datasets Agentless loads elsewhere have the same instances without those fields.
HARNESS_DATASETS = {
    "princeton-nlp/SWE-bench_Lite": "SWE-bench/SWE-bench_Lite",
    "princeton-nlp/SWE-bench_Verified": "SWE-bench/SWE-bench_Verified",
}

HEREDOC_DELIMITER = "EOF_114329324912"


def harness_dataset_name(dataset_name):
    return HARNESS_DATASETS.get(dataset_name, dataset_name)


def instance_log_dir(run_id, instance_id):
    # run_instance logs to <RUN_EVALUATION_LOG_DIR>/<run_id>/<model_name_or_path>/<id>;
    # every prediction built here uses model_name_or_path "test"
    return os.path.join(str(RUN_EVALUATION_LOG_DIR), run_id, "test", instance_id)


def split_eval_script(instance):
    """
    Split a dataset eval_script into (setup commands, test commands).

    The script is: setup, `git checkout <base> <test files>`, apply the gold
    test patch, START marker, test command(s), END marker, reset. The setup is
    everything before that checkout; the test commands sit between the markers.
    """
    lines = parse_eval_script(instance["eval_script"])
    start = next(i for i, l in enumerate(lines) if START_TEST_OUTPUT in l)
    end = next(i for i, l in enumerate(lines) if END_TEST_OUTPUT in l)
    reset_prefix = f"git checkout {instance['base_commit']} "
    reset = max(
        i for i, l in enumerate(lines[:start]) if l.startswith(reset_prefix)
    )
    return lines[:reset], lines[start + 1 : end]


def wrap_test_commands(setup, test_commands):
    return record_test_exit_code(
        setup
        + [f": '{START_TEST_OUTPUT}'"]
        + test_commands
        + [f": '{END_TEST_OUTPUT}'"]
    )


def remove_ansi_sequences(input_string):
    ansi_escape_pattern = r"\x1b\[\d+m"
    clean_string = re.sub(ansi_escape_pattern, "", input_string)

    return clean_string


def txt_file_contains_string(path_to_txt, expected_output, other_patterns=[]):
    """
    Check if the given text file contains the specified string.
    :param path_to_txt: Path to the text file.
    :param expected_output: The string to search for in the text file.
    :return: True if the string is found in the text file, otherwise False.
    """
    try:
        with open(path_to_txt, "r", encoding="utf-8") as file:
            content = file.read()
            filtered_content = remove_ansi_sequences(content)
            for pattern in other_patterns:
                if pattern in filtered_content:
                    return False
            return expected_output in filtered_content

    except FileNotFoundError:
        pass
    except IOError:
        print(f"An error occurred while reading the file at {path_to_txt}.")

    return False


def create_instance_test_dict(jsonl_file_path):
    instance_test_dict = {}

    with open(jsonl_file_path, "r") as file:
        for line in file:
            json_obj = json.loads(line.strip())
            instance_id = json_obj["instance_id"]
            test_patch = json_obj["test_patch"]
            instance_test_dict[instance_id] = test_patch

    return instance_test_dict


def extract_resolved_info(directory_path):
    # Check if the directory exists
    if not os.path.exists(directory_path) or not os.path.isdir(directory_path):
        return {}

    result = {}
    for subdir in os.listdir(directory_path):
        subdir_path = os.path.join(directory_path, subdir)
        if os.path.isdir(subdir_path):
            report_path = os.path.join(subdir_path, "report.json")
            if os.path.isfile(report_path):
                try:
                    with open(report_path, "r", encoding="utf-8") as report_file:
                        data = json.load(report_file)
                        resolved_value = data.get(subdir, {}).get("resolved", False)
                        result[subdir] = resolved_value
                except (json.JSONDecodeError, KeyError):
                    result[subdir] = False
            # else:
            #     result[subdir] = False
    return result


def reproduction_verdict(run_id, instance_id, testing_patches):
    """
    Judge a reproduction run by what reproduce_bug.py printed, not by harness
    grading (there are no repo tests to grade). On the original repo
    (testing_patches) the test must reproduce the issue; with a patch it must
    report it resolved.
    """
    if testing_patches:
        expected_output = "Issue reproduced"
        other_patterns = ["Issue resolved", "Other issues"]
    else:
        expected_output = "Issue resolved"
        other_patterns = ["Issue reproduced", "Other issues"]
    path_to_log = os.path.join(instance_log_dir(run_id, instance_id), "test_output.txt")
    return txt_file_contains_string(
        path_to_log, expected_output, other_patterns=other_patterns
    )


def make_reproduction_sec(instance) -> TestSpec:
    """Run the generated reproduce_bug.py instead of the repo's tests."""
    if isinstance(instance, TestSpec):
        return instance
    spec = make_test_spec(instance)
    setup, _ = split_eval_script(instance)
    apply_reproduce_test_command = (
        f"git apply -v - <<'{HEREDOC_DELIMITER}'\n"
        f"{instance['production_test']}\n{HEREDOC_DELIMITER}"
    )
    spec.eval_script_list = wrap_test_commands(
        setup + [apply_reproduce_test_command], ["python3 reproduce_bug.py"]
    )
    return spec


def make_regression_spec(instance) -> TestSpec:
    """
    Run the instance's test command on the repo's existing tests, i.e. without
    the gold test patch, so PASS_TO_PASS holds tests that pass in the original repo.
    """
    if isinstance(instance, TestSpec):
        return instance
    spec = make_test_spec(instance)
    setup, test_commands = split_eval_script(instance)
    spec.eval_script_list = wrap_test_commands(setup, test_commands)
    return spec


def rearrange_patches(test_specs):
    """
    rearrange the patches such that slower instance_ids are evaluated first
    this way pipelining will be faster.
    """

    slow_instance_ids = ["sympy__sympy-11870"]

    slow_specs = [
        test_spec
        for test_spec in test_specs
        if test_spec.instance_id in slow_instance_ids
    ]

    if len(slow_specs) != 0:
        print(
            f"rearrange patches such that {[x.instance_id for x in slow_specs]} are evaluated first"
        )
        rearranged_test_specs = slow_specs
        for test_spec in test_specs:
            if test_spec.instance_id not in slow_instance_ids:
                rearranged_test_specs.append(test_spec)
        return rearranged_test_specs
    else:
        return test_specs


def run_reproduction_tests(
    instance_ids: list,
    model_patches: list,
    max_workers: int,
    run_id: str,
    instances_to_run: list,
    timeout: int,
    testing_patches: bool,
    apply_model_patch=True,
    test_jsonl=None,
    dataset_name="princeton-nlp/SWE-bench_Lite",
):
    assert len(instance_ids) == len(
        model_patches
    ), "There must be the same number of instance_ids as model patches"
    resource.setrlimit(resource.RLIMIT_NOFILE, (OPEN_FILE_LIMIT, OPEN_FILE_LIMIT))
    dataset_name = harness_dataset_name(dataset_name)

    instance_to_reproduction_code = create_instance_test_dict(test_jsonl)

    print(f"Using run_id: {run_id}")

    split = "test"
    client = docker.from_env()

    predictions = {}

    for idx, one_instance_id in enumerate(instance_ids):
        if not apply_model_patch:
            patch_to_apply = NOOP_PATCH
        else:
            patch_to_apply = model_patches[idx]
        if testing_patches:
            predictions[one_instance_id] = {
                "model_name_or_path": "test",
                "model_patch": NOOP_PATCH,
                "instance_id": one_instance_id,
            }
            # instance_to_reproduction_code[one_instance_id] = patch_to_apply
        else:
            predictions[one_instance_id] = {
                "model_name_or_path": "test",  # TODO change.
                "model_patch": patch_to_apply,
                "instance_id": one_instance_id,
            }

    # images are pre-built; run_instance pulls them on first use
    instances = get_dataset_from_preds(
        dataset_name, split, instance_ids, predictions, run_id, rewrite_reports=False
    )

    if not instances:
        print("No instances to run.")

    no_f2p_instances = []

    for instance in instances:
        revised_instance = instance
        revised_instance["FAIL_TO_PASS"] = "[]"
        revised_instance["PASS_TO_PASS"] = "[]"

        if instance["instance_id"] in instance_to_reproduction_code:
            revised_instance["production_test"] = instance_to_reproduction_code[
                instance["instance_id"]
            ]
            # only run if there is production test
            no_f2p_instances.append(revised_instance)

    test_specs = list(map(make_reproduction_sec, no_f2p_instances))

    test_specs = rearrange_patches(test_specs)

    # Load in previously evaluated results
    resolved_dict = extract_resolved_info(
        os.path.join(str(RUN_EVALUATION_LOG_DIR), run_id, "test")
    )

    if instances_to_run:
        ids = instances_to_run
    else:
        ids = [
            test_spec.instance_id
            for test_spec in test_specs
            if test_spec.instance_id not in list(resolved_dict.keys())
        ]

    results = {}

    print(
        f"Running {len([test_spec for test_spec in test_specs if test_spec.instance_id in ids])} unevaluated instances..."
    )

    # Set the empty instances as not resolving the issue
    for index, patch in enumerate(model_patches):
        if patch == "":
            resolved_dict[instance_ids[index]] = False

    with tqdm(total=len(ids), smoothing=0, colour="MAGENTA") as pbar:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            # Create a future for running each instance
            futures = {
                executor.submit(
                    run_instance,
                    test_spec,
                    predictions[test_spec.instance_id],
                    client,
                    run_id,
                    timeout,
                ): test_spec.instance_id
                for test_spec in test_specs
                if test_spec.instance_id in ids
            }
            # Wait for each future to complete
            for future in as_completed(futures):
                pbar.update(1)
                instance_id = futures[future]
                try:
                    future.result()
                except Exception:
                    traceback.print_exc()
                    results[instance_id] = False
                    continue
                results[instance_id] = reproduction_verdict(
                    run_id, instance_id, testing_patches
                )

    # Instances skipped above still need a verdict: ones already run under this
    # run_id (read the existing log), and ones with an empty patch (they fail).
    for index, instance_id in enumerate(instance_ids):
        if instance_id in results:
            continue
        if apply_model_patch and not testing_patches and model_patches[index] == "":
            results[instance_id] = False
            continue
        if os.path.isfile(
            os.path.join(instance_log_dir(run_id, instance_id), "test_output.txt")
        ):
            results[instance_id] = reproduction_verdict(
                run_id, instance_id, testing_patches
            )

    print("All instances run.")
    return results


def run_tests(
    instance_ids: list,
    model_patches: list,
    max_workers: int,
    run_id: str,
    regression_test_file: str,
    instances_to_run: list,
    timeout: int,
    apply_model_patch=True,
    dataset_name="princeton-nlp/SWE-bench_Lite",
):
    assert len(instance_ids) == len(
        model_patches
    ), "There must be the same number of instance_ids as model patches"
    resource.setrlimit(resource.RLIMIT_NOFILE, (OPEN_FILE_LIMIT, OPEN_FILE_LIMIT))
    dataset_name = harness_dataset_name(dataset_name)

    print(f"Using run_id: {run_id}")

    split = "test"
    client = docker.from_env()

    predictions = {}

    for idx, one_instance_id in enumerate(instance_ids):
        if not apply_model_patch:
            patch_to_apply = NOOP_PATCH
        else:
            patch_to_apply = model_patches[idx]
        predictions[one_instance_id] = {
            "model_name_or_path": "test",
            "model_patch": patch_to_apply,
            "instance_id": one_instance_id,
        }

    # images are pre-built; run_instance pulls them on first use
    instances = get_dataset_from_preds(
        dataset_name, split, instance_ids, predictions, run_id, rewrite_reports=False
    )

    print(f"Running {len(instances)} unevaluated instances...")
    if not instances:
        print("No instances to run.")

    instance_test_dict = {}

    if regression_test_file:
        with open(regression_test_file, "r") as file:
            for line in file:
                json_obj = json.loads(line.strip())
                instance_id = json_obj["instance_id"]
                test = json_obj["tests_passing_in_original_repo"]
                instance_test_dict[instance_id] = test

    no_f2p_instances = []
    for instance in instances:
        revised_instance = instance
        revised_instance["FAIL_TO_PASS"] = "[]"
        # DO NOT USE any of the PASS_TO_PASS in swebench
        # it is either obtained from all passing tests (after LLM filtering)
        # or all tests are ran
        if regression_test_file:
            revised_instance["PASS_TO_PASS"] = instance_test_dict[
                instance["instance_id"]
            ]
        else:
            revised_instance["PASS_TO_PASS"] = "[]"

        no_f2p_instances.append(revised_instance)

    test_specs = list(map(make_regression_spec, no_f2p_instances))

    test_specs = rearrange_patches(test_specs)

    # Load in previously evaluated results
    resolved_dict = extract_resolved_info(
        os.path.join(str(RUN_EVALUATION_LOG_DIR), run_id, "test")
    )

    if instances_to_run:
        ids = instances_to_run
    else:
        ids = [
            test_spec.instance_id
            for test_spec in test_specs
            if test_spec.instance_id not in list(resolved_dict.keys())
        ]

    results = {}

    # Set the empty instances as not resolving the issue
    for index, patch in enumerate(model_patches):
        if patch == "":
            resolved_dict[instance_ids[index]] = False

    with tqdm(total=len(ids), smoothing=0, colour="MAGENTA") as pbar:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            # Create a future for running each instance
            futures = {
                executor.submit(
                    run_instance,
                    test_spec,
                    predictions[test_spec.instance_id],
                    client,
                    run_id,
                    timeout,
                ): test_spec.instance_id
                for test_spec in test_specs
                if test_spec.instance_id in ids
            }
            # Wait for each future to complete
            for future in as_completed(futures):
                pbar.update(1)
                instance_id = futures[future]
                try:
                    result = future.result()
                except Exception:
                    traceback.print_exc()
                    resolved_dict[instance_id] = False
                    continue
                if result:
                    resolved_dict[instance_id] = result[1][instance_id]["resolved"]

    print("All instances run.")
    return resolved_dict
