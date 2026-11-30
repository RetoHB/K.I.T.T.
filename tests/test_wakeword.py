"""Compare the onnxruntime-only wake word engine with the reference openWakeWord package.

Needs: pip install openwakeword (no-deps is fine) + model files in $KITT_TEST_MODELS.
    KITT_TEST_MODELS=~/.local/share/kitt/models python3 tests/test_wakeword.py some_audio.wav
"""
import os
import subprocess
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from kitt.wakeword import WakeWord  # noqa: E402

MODELS = Path(os.environ.get("KITT_TEST_MODELS", Path.home() / ".local/share/kitt/models"))


def scores(wav: str, model: str):
    from openwakeword.model import Model

    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", wav, "-ar", "16000", "-ac", "1", "-f", "s16le", "-"],
                         capture_output=True, check=True).stdout
    a = np.concatenate([np.zeros(24000, np.int16), np.frombuffer(raw, np.int16), np.zeros(16000, np.int16)])
    np.random.seed(0)
    mine = WakeWord(MODELS, model, 0.5)
    np.random.seed(0)
    ref = Model(wakeword_models=[str(MODELS / f"{model}.onnx")], inference_framework="onnx",
                melspec_model_path=str(MODELS / "melspectrogram.onnx"),
                embedding_model_path=str(MODELS / "embedding_model.onnx"))
    s1, s2 = [], []
    for i in range(0, len(a) - 1280, 1280):
        f = a[i:i + 1280]
        mine.process(f)
        s1.append(mine.last_score)
        s2.append(list(ref.predict(f).values())[0])
    return np.array(s1), np.array(s2)


if __name__ == "__main__":
    model = os.environ.get("KITT_TEST_WW", "hey_kitt")
    for wav in sys.argv[1:]:
        s1, s2 = scores(wav, model)
        print(f"{wav}: mine max {s1.max():.3f}  reference max {s2.max():.3f}  max diff {np.abs(s1 - s2).max():.5f}")
        assert np.abs(s1 - s2).max() < 0.01
