"""Fetch pinned model artifacts during the local add-on build."""

from hashlib import sha256
from pathlib import Path
from urllib.request import urlopen

HUGGING_FACE = "https://huggingface.co"
SHERPA_RELEASES = "https://github.com/k2-fsa/sherpa-onnx/releases/download"
SPEAKER_MODEL = "3dspeaker_speech_eres2net_sv_en_voxceleb_16k.onnx"
VAD_MODEL = "silero_vad.onnx"
MODEL_DIR = Path(__file__).with_name("models")

# Each model lists where to get it, in order, with the checksum expected from that place. Files on a sherpa-onnx
# release can be replaced under the same name, so each model also has a Hugging Face address fixed to one commit.
#
# The two speaker files hold the same network and weights: sherpa-onnx exported the model again on 19 November 2026
# with a newer PyTorch, and only the PyTorch version written in the file differs. Voice profiles work with either.
# Never add a checksum here without checking that: a different network would stop saved profiles matching.
MODELS = (
    (
        SPEAKER_MODEL,
        32 * 1024 * 1024,
        (
            (
                f"{HUGGING_FACE}/csukuangfj/speaker-embedding-models/resolve/"
                f"0743f301363dec56491a490f6d6cbc9d67f9a3bf/{SPEAKER_MODEL}",
                "c59158379255ad66e161679cca6af8d52d51e389e3224ab7d7a7baae295c2db5",
            ),
            (
                f"{SHERPA_RELEASES}/speaker-recongition-models/{SPEAKER_MODEL}",
                "c4947caf150b8502fdd75bbe4089b971ab1ec42e90ee3ba547faca2cde44d9ee",
            ),
        ),
    ),
    (
        VAD_MODEL,
        4 * 1024 * 1024,
        (
            (
                f"{SHERPA_RELEASES}/asr-models/{VAD_MODEL}",
                "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6",
            ),
            (
                f"{HUGGING_FACE}/R4kSo1997/sherpa-onnx-silero-vad-v5/resolve/"
                f"4a6e5a75370a3ca741c950f8feda0dbed11c18ac/{VAD_MODEL}",
                "9e2449e1087496d8d4caba907f23e0bd3f78d91fa552479bb9c23ac09cbb1fd6",
            ),
        ),
    ),
)


def fetch(url: str, digest: str, max_bytes: int) -> bytes:
    """Download one file, refusing anything but the exact file expected."""
    with urlopen(url, timeout=60) as response:
        data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("file is larger than expected")
    if (found := sha256(data).hexdigest()) != digest:
        raise ValueError(f"checksum is {found}, expected {digest}")
    return data


def main() -> None:
    MODEL_DIR.mkdir(exist_ok=True)
    for filename, max_bytes, sources in MODELS:
        problems = []
        for url, digest in sources:
            try:
                data = fetch(url, digest, max_bytes)
            except (OSError, ValueError) as err:
                problems.append(f"{url}: {err}")
                print(f"Skipped {problems[-1]}", flush=True)
                continue
            (MODEL_DIR / filename).write_bytes(data)
            break
        else:
            raise ValueError(f"Invalid model download: {filename} ({'; '.join(problems)})")


if __name__ == "__main__":
    main()
