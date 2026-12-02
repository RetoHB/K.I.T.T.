"""Plays speech through the real Player mixer + LED thread and compares with v1's algorithm."""
import subprocess, sys, threading, time
from pathlib import Path
import numpy as np
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from kitt.audio import Player, OUT_RATE
from kitt.leds import Animator, VoiceBox, vu_levels

wav = sys.argv[1] if len(sys.argv) > 1 else "/tmp/kitt_en-us+m3_140.wav"
raw = subprocess.run(["ffmpeg", "-v", "error", "-i", wav, "-ar", str(OUT_RATE), "-ac", "1", "-f", "s16le", "-"],
                     capture_output=True, check=True).stdout
speech = np.frombuffer(raw, np.int16)
speech = np.tile(speech, 3)[: OUT_RATE * 4]  # ~4 s

# v1 reference: 100-sample chunks, value = int(10/max*amp) with to_int(1000), running max
ref, mx = [], 0
for i in range(0, len(speech), 100):
    sl = speech[i:i + 100] / 32768.0
    amp = int(np.sqrt(np.mean(sl * sl)) * 1000)
    mx = max(mx, amp)
    ref.append(int(10.0 / mx * amp) if mx else 0)

class Box(VoiceBox):
    def __init__(self):
        super().__init__(enabled=False); self.log = []
    def set(self, c, l, r):
        if not self.log or self.log[-1][1] != (c, l, r):
            self.log.append((time.monotonic(), (c, l, r)))
        self.state = (c, l, r)

player = Player(); player.output_latency = 0.0
style = sys.argv[2] if len(sys.argv) > 2 else "v1"
box = Box(); anim = Animator(box, boot_sweep=False, vu_style=style); anim.player = player
anim._thread = threading.Thread(target=anim._run, daemon=True); anim._thread.start()
anim.set_mode("speaking")
player.play_voice(speech.tobytes())
t0 = time.monotonic()
while player.voice_pending_ms > 0:  # consume like a sound card: 480 samples / 20 ms
    player._mix(480); time.sleep(0.02)
time.sleep(0.3)
anim._stop.set()
seg = [s for t, s in box.log if t0 <= t <= t0 + 4.0]
changes = len(seg) / 4.0
vals = [s[0] for s in seg]
print(f"v1 reference : {len(ref)/ (len(speech)/OUT_RATE):.0f} updates/s possible, value histogram {np.bincount(ref, minlength=11)}")
print(f"new engine   : {changes:.0f} LED changes/s, centre-level histogram {np.bincount(vals, minlength=11)}")
print("final state after speech:", box.state)
assert box.state == (0, 0, 0)
assert changes > 60, "LEDs update too slowly"
ref_changes = sum(1 for a, b in zip(ref, ref[1:]) if a != b) / (len(speech) / OUT_RATE)
print(f"v1 reference : {ref_changes:.0f} LED changes/s")
assert changes > 0.8 * ref_changes, "new engine changes noticeably less often than v1"
