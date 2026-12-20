"""Quantize Meta's original Muse Glimmer weights to MLX (text only).

    python scripts/convert_glimmer.py --bits 8 --out ./Muse-Glimmer-1.5-30B-MLX-8bit

Why not plain `mlx_lm convert`: mlx-lm 0.32.2 drops the vision weights by the
prefix "vision_", but Meta's checkpoint nests them under "model.vision_", so it
stops on 800 unexpected parameters. The fix here is that one prefix.
"""

import argparse
import pathlib
import shutil

REPO = "meta-models/Muse-Glimmer-1.5-30B"
# The licence terms travel with the weights.
NOTICES = ("LICENSE", "USAGE_POLICY.md")


def is_vision(key: str) -> bool:
    return key.removeprefix("model.").startswith("vision_")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--model", default=REPO, help="HF repo or local path of the original weights")
    ap.add_argument("--bits", type=int, default=4, choices=(3, 4, 5, 6, 8))
    ap.add_argument("--out", required=True, help="output folder (must not exist)")
    args = ap.parse_args()

    from huggingface_hub import snapshot_download
    from mlx_lm import convert
    from mlx_lm.models import muse_glimmer

    original = muse_glimmer.Model.sanitize

    def sanitize(self, weights):
        return original(self, {k: v for k, v in weights.items() if not is_vision(k)})

    muse_glimmer.Model.sanitize = sanitize
    convert(args.model, mlx_path=args.out, quantize=True, q_bits=args.bits)

    src = pathlib.Path(args.model)
    if not src.is_dir():
        src = pathlib.Path(snapshot_download(args.model, allow_patterns=list(NOTICES)))
    for name in NOTICES:
        if (src / name).exists():
            shutil.copy(src / name, pathlib.Path(args.out) / name)
    print(f"done: {args.out}")


if __name__ == "__main__":
    main()
