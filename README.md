# K.I.T.T. voicebox v2 – realtime voice assistant

![K.I.T.T. with voicebox](./voicebox_pcb/KITT_with_voicebox.png)

A complete rewrite of the voicebox software. The hardware stays the same (Raspberry Pi 4,
USB microphone, USB speaker, [voicebox PCB](voicebox_pcb)). Everything else is new:

| v1 (2024) | v2 |
|---|---|
| Porcupine wake word → Cobra VAD → Leopard STT → ChatGPT → Polly TTS (one request per sentence) | One **realtime speech-to-speech** connection: hears, thinks and speaks in one step |
| 3 accounts (OpenAI, Picovoice, AWS) + `keys.py` + `aws configure` over SSH | **1 API key**, entered in a **web interface** |
| Picovoice free tier was shut down on 30 June 2026 | Local open-source wake word ([openWakeWord](https://github.com/dscripka/openWakeWord)), no account |
| Strict question → answer, 15 s limit | Fluent dialogue, follow-up questions without the wake word, **interrupt KITT** any time |
| Started from `.bashrc` | systemd service, Wi‑Fi setup hotspot, headless updates |

## Concept

```
 USB mic ─► PipeWire echo-cancel ─► 16 kHz ─┬─► openWakeWord "Hey KITT" (local, always on)
                                           └─► (after wake) ──► Realtime API (WebSocket) ──┐
                                                                 OpenAI gpt-realtime-2.1 or │
                                                                 Gemini 3.8 Live            │
 USB speaker ◄── mixer (voice + sound fx) ◄── 24 kHz speech ◄───────────────────────────────┘
       │
       └─► VU level ─► MCP23017 ×2 (I²C 0x20/0x21) ─► voicebox LED columns
```

* **Wake word** runs locally on the Pi. Default model: community “Hey KITT” model from the
  Home Assistant wake word collection (MIT). “Hey Jarvis” is installed as a fallback, and any
  openWakeWord `.onnx` can be uploaded in the web UI.
* **Conversation**: after the wake word the box opens a realtime session. The model's own voice
  activity detection decides when you've finished speaking. After a reply it keeps listening for
  follow-ups (default 12 s), then goes back to sleep. Say “thanks, that's all” and it says goodbye
  and sleeps right away.
* **Interrupting**: with echo cancellation (PipeWire WebRTC AEC, set up by the installer) you can just
  talk over KITT. Without it the box runs half-duplex: the mic is muted while KITT talks, and
  saying the wake word stops it.
* **Wake reply**: if you pause after “Hey KITT”, it answers with one of the original phrases
  (“How may I help?”, “I'm listening.” …). If you say “Hey KITT, what's the weather?” in one go,
  it answers directly.
* **Personality**: an editable character prompt, voice-delivery style, the original “who are you”
  answer and the 50-word guideline from v1. It answers in the language you speak (German/English).
* **Memory**: the last 30 min of conversation carry over between wake-ups. Long-term notes
  (“remember that I take my coffee black”) are kept until you delete them in the web UI.
* **Tools** the model can call: weather (Open‑Meteo, no key), timers with spoken alarm, volume,
  remember/forget, web search (OpenAI: via the Responses API using the same key; Gemini: Google
  Search grounding), end conversation, and your own **home actions**: any URL on your network
  (e.g. the garage door opener), with optional “ask for confirmation first”.
* **LEDs**: same behaviour as v1 – the RMS of every 100-sample slice (≈4 ms) of the voice that is
  audible right now, scaled against the loudest moment of the current sentence, no smoothing.
  Dark whenever KITT isn't speaking (optional glow while listening). Wake word: 0.2 s full flash
  like v1. The web UI shows a virtual copy of the voicebox.
* **Voice pitch**: the assistant voice can be lowered on the device (default −3 semitones) without
  changing its speed; volume goes up to 200 % with a soft limiter, and the speaker/mic hardware
  levels are set at startup (adjustable under *Audio & LEDs*).

## Quick start (about 20 minutes)

1. **Flash** *Raspberry Pi OS Lite (64-bit)* with Raspberry Pi Imager. In the settings set
   hostname `kitt`, your user, **Wi‑Fi** and **enable SSH**.
2. **Install** (the only SSH step):
   ```bash
   ssh <user>@kitt.local
   git clone -b v2 https://github.com/RetoHB/K.I.T.T..git && cd K.I.T.T.
   ./deploy/install.sh
   sudo reboot
   ```
3. **Open http://kitt.local** in your browser → choose a web password → *AI & Voice* → paste your
   API key → **Test connection** → **Save & preview voice**.
4. Say **“Hey KITT”**.

### API keys & cost (estimates; check the providers' pricing pages)
* **OpenAI** (platform.openai.com → API keys, prepaid credit): `gpt-realtime-2` (the default `gpt-realtime-2.1` is its successor) is listed at $32 per
  1M audio input tokens and $64 per 1M audio output tokens. Expect very roughly a few cents to
  ~10 cents per minute of actual conversation.
* **Google Gemini** (aistudio.google.com → Get API key): Gemini 3.8 Live is listed at about $0.005/min
  audio input and $0.018/min audio output. Clearly cheaper.
* Audio is only streamed after the wake word. Nothing leaves the box while it sleeps.

### Voice
OpenAI voices: `cedar`, `marin`, `ash`, `ballad`, `echo`, `verse`, … Gemini: `Charon`, `Orus`, `Fenrir`, …
Try them with *Save & preview voice*, then shape the delivery under *Personality → Voice delivery*.
Both providers only offer preset voices and don't allow cloning a real person's voice.

## Headless operation
* **Web UI** (`http://kitt.local`): every setting, live transcript, LED test, logs, Wi‑Fi, password.
* **Wi‑Fi fallback**: if no known network comes up after boot, the box opens the hotspot
  **KITT-Setup** (password `kitt-setup`, changeable). Join it and open http://10.42.0.1 → Wi‑Fi tab.
* **Updates** (*System → Updates*): check against GitHub, update the voicebox software (git pull +
  dependencies + restart) and run a full OS upgrade with a live log in the browser. Optional
  automatic mode: OS security patches nightly (unattended-upgrades), self-update and a reboot
  only if needed, at a set hour and only while KITT is asleep.

## Files
```
kitt/            Python app (asyncio)
  assistant.py   state machine: sleep → wake → conversation → sleep
  providers/     OpenAI Realtime + Gemini Live WebSocket clients
  wakeword.py    openWakeWord inference with plain onnxruntime
  audio.py       mic capture, mixing player, resampling
  leds.py        voicebox PCB driver + animations
  tools.py       weather, timers, memory, web search, home actions
  web/           web interface
deploy/          installer, updater, systemd units, PipeWire AEC config, Wi‑Fi fallback
tests/           LED mapping test, wake word comparison, end-to-end simulation with mock servers
voicebox_pcb/    KiCad project, gerbers, BOM (unchanged)
```
Run the offline tests: `python3 tests/test_leds.py` and `python3 tests/sim_e2e.py hey_kitt.wav`.

## Troubleshooting
* **Logs**: web UI → System → Log, or `journalctl --user -u kitt -f`.
* **No sound / wrong device**: *Audio & LEDs* → choose mic and speaker → *Test speaker*.
* **Wake word too deaf / too eager**: *Wake word* → watch the live score while speaking, adjust the threshold.
* **KITT interrupts itself**: set *Interrupt by talking* to *off*, or move the speaker away from the mic.
* **LEDs not found**: `i2cdetect -y 1` should show `20` and `21`. Check the 4‑pin I²C cable.

## Credits
Thanks to DevMiser for the original [DaVinci project](https://github.com/DevMiser/DaVinci) that v1 was
based on, to openWakeWord, and to the Home Assistant wake word collection for the “Hey KITT” model.
