"""
Pre-compute the repo structure for SWE-bench instances so pipeline stages can
read it from PROJECT_FILE_LOC instead of cloning the repo again at every stage.

Usage:
    python -m get_repo_structure.save_structure --instance_ids django__django-10914 \
        --output_dir repo_structures
    export PROJECT_FILE_LOC=$(pwd)/repo_structures
"""

import argparse
import json
import os

from datasets import load_dataset

from get_repo_structure.get_repo_structure import get_project_structure_from_scratch


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--instance_ids", nargs="+", required=True)
    parser.add_argument("--output_dir", type=str, required=True)
    parser.add_argument(
        "--dataset",
        type=str,
        default="princeton-nlp/SWE-bench_Lite",
        choices=["princeton-nlp/SWE-bench_Lite", "princeton-nlp/SWE-bench_Verified"],
    )
    parser.add_argument("--playground", type=str, default="playground")
    args = parser.parse_args()

    os.makedirs(args.output_dir, exist_ok=True)
    bench = {x["instance_id"]: x for x in load_dataset(args.dataset, split="test")}

    for instance_id in args.instance_ids:
        out_path = os.path.join(args.output_dir, f"{instance_id}.json")
        if os.path.exists(out_path):
            print(f"{instance_id}: already cached at {out_path}")
            continue
        bug = bench[instance_id]
        d = get_project_structure_from_scratch(
            bug["repo"], bug["base_commit"], instance_id, args.playground
        )
        # clone/checkout failures are only printed upstream, which leaves an
        # empty structure; refuse to cache that
        if not d["structure"] or not any(d["structure"].values()):
            raise RuntimeError(
                f"{instance_id}: empty repo structure (clone or checkout failed?)"
            )
        tmp_path = out_path + ".tmp"
        with open(tmp_path, "w") as f:
            json.dump(d, f)
        os.replace(tmp_path, out_path)
        print(f"{instance_id}: saved {out_path}")


if __name__ == "__main__":
    main()
