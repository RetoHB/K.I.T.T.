"""openWakeWord inference with plain onnxruntime + numpy (no tflite / scipy / sklearn).

Pipeline (same as openWakeWord 0.6):
  80 ms int16 audio @16 kHz -> melspectrogram.onnx -> (x/10 + 2) -> 76-frame windows, step 8
  -> embedding_model.onnx (96-dim) -> last N embeddings -> <wakeword>.onnx -> score 0..1
Any openWakeWord .onnx model (e.g. from the Home Assistant wake word collection or
trained with the openWakeWord Colab notebook) can be dropped into DATA_DIR/models.
"""

from __future__ import annotations

import logging
from pathlib import Path

import numpy as np

log = logging.getLogger("wakeword")

FRAME = 1280  # samples per 80 ms
MEL_CONTEXT = 160 * 3  # extra samples so streaming melspec frames line up


class WakeWord:
    def __init__(self, models_dir: Path, model_name: str, threshold: float = 0.5, patience: int = 1):
        import onnxruntime as ort

        opts = ort.SessionOptions()
        opts.inter_op_num_threads = 1
        opts.intra_op_num_threads = 1
        prov = ["CPUExecutionProvider"]
        self.mel = ort.InferenceSession(str(models_dir / "melspectrogram.onnx"), opts, providers=prov)
        self.emb = ort.InferenceSession(str(models_dir / "embedding_model.onnx"), opts, providers=prov)
        path = models_dir / f"{model_name}.onnx"
        if not path.exists():
            raise FileNotFoundError(f"wake word model {path} not found")
        self.ww = ort.InferenceSession(str(path), opts, providers=prov)
        self.ww_input = self.ww.get_inputs()[0].name
        self.n_feat = int(self.ww.get_inputs()[0].shape[1])  # usually 16 embeddings (1.28 s)
        self.name = model_name
        self.threshold = threshold
        self.patience = max(1, patience)
        self.reset()
        log.info("wake word '%s' loaded (threshold %.2f)", model_name, threshold)

    def reset(self) -> None:
        self.raw = np.zeros(0, np.int16)
        self.melbuf = np.ones((76, 32), np.float32)
        # warm-up with noise like openWakeWord does, so the feature buffer is full
        noise = np.random.randint(-1000, 1000, 16000 * 2).astype(np.int16)
        self.feats = np.zeros((0, 96), np.float32)
        for i in range(0, len(noise), FRAME):
            self._features(noise[i : i + FRAME])
        self.hits = 0
        self.frames_seen = 0
        self.last_score = 0.0

    def _melspec(self, x: np.ndarray) -> np.ndarray:
        out = self.mel.run(None, {self.mel.get_inputs()[0].name: x.astype(np.float32)[None, :]})[0]
        return np.squeeze(out) / 10.0 + 2.0

    def _features(self, frame: np.ndarray) -> None:
        self.raw = np.concatenate((self.raw, frame))[-(FRAME * 10) :]
        if len(self.raw) < FRAME + MEL_CONTEXT:
            seg = np.concatenate((np.zeros(FRAME + MEL_CONTEXT - len(self.raw), np.int16), self.raw))
        else:
            seg = self.raw[-(FRAME + MEL_CONTEXT) :]
        mel = self._melspec(seg)
        self.melbuf = np.vstack((self.melbuf, mel))[-970:]
        window = self.melbuf[-76:][None, :, :, None].astype(np.float32)
        emb = self.emb.run(None, {self.emb.get_inputs()[0].name: window})[0].reshape(1, 96)
        self.feats = np.vstack((self.feats, emb))[-120:]

    def process(self, frame: np.ndarray) -> bool:
        """Feed one 80 ms frame (1280 int16 samples). Returns True on detection."""
        if len(frame) != FRAME:
            raise ValueError("frame must be 1280 samples")
        self._features(frame)
        x = self.feats[-self.n_feat :][None, :, :].astype(np.float32)
        score = float(self.ww.run(None, {self.ww_input: x})[0].reshape(-1)[0])
        self.frames_seen += 1
        if self.frames_seen < 5:  # openWakeWord ignores the first frames after reset
            score = 0.0
        self.last_score = score
        if score >= self.threshold:
            self.hits += 1
            if self.hits >= self.patience:
                self.hits = 0
                return True
        else:
            self.hits = 0
        return False


def available_models(models_dir: Path) -> list[str]:
    skip = {"melspectrogram", "embedding_model", "silero_vad"}
    return sorted(p.stem for p in models_dir.glob("*.onnx") if p.stem not in skip)
