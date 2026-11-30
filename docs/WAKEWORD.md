# Wake word

The clock listens for its wake word in one of two ways.

1. **On-device keyword models** (`clock/wakeword.py`). Fast and free: about 80 ms of latency,
   a few percent of one CPU core, no audio leaves the clock until the wake word fires.
2. **Whisper text matching.** If no keyword model loads, every burst of speech goes to
   speech-to-text and the clock checks the text for any entry in `wake_words`. This works with no
   model files at all, but it is slower, sends more audio to your STT provider and uses more of
   its quota.

The repository ships no model files, so a fresh install uses option 2.

## How the on-device path works

It is an [openWakeWord](https://github.com/dscripka/openWakeWord)-style pipeline written with
numpy and onnxruntime only (no `openwakeword` package on the clock):

```
16 kHz audio -> melspectrogram.onnx -> embedding_model.onnx -> one small classifier per keyword
```

The first two models are shared. Each keyword adds one tiny classifier:

| keyword | file | role |
| --- | --- | --- |
| `wake` | `hey_strawberry.onnx` | "hey strawberry". Starts listening, plays the chime. |
| `stop` | `stop.onnx` | "stop" while music or video plays. Only active during playback. |
| `name` | `name.onnx` | A bare "strawberry". Never chimes on its own; a hit sends the audio to Whisper to confirm. |

Any file that is missing switches that keyword off. The thresholds and file names are in
[CONFIG.md](CONFIG.md).

## Getting the feature models

```
tools/fetch_models.sh
clock/deploy.sh          # sends changed files, models/*.onnx included
```

They come from openWakeWord's v0.5.1 release. The embedding model is openWakeWord's
re-implementation of Google's speech_embedding model (Apache-2.0 on TF Hub). openWakeWord's code
is Apache-2.0, but its README says the pre-trained models it includes are CC BY-NC-SA 4.0
(non-commercial) because of their training data. Read
[their license section](https://github.com/dscripka/openWakeWord#license) before you use them.
That uncertainty is why this repository does not include them.

## Training keyword models

The original clock used classifiers trained on a desktop machine with openWakeWord's training
approach: synthetic speech of the phrase from a text-to-speech engine, plus negative audio, run
through the two feature models, then a small fully connected classifier exported to ONNX. Those
models are not included: their training data cannot be shared and the training scripts were
not kept.

To make your own, follow openWakeWord's
[training notebook](https://github.com/dscripka/openWakeWord#training-new-models). The classifier
must take the last N embeddings (`[1, N, 96]`) and return one score from 0 to 1. `wakeword.py`
reads N from the model's input shape. Put the file in `clock/models/` under the names above and
deploy it.

Useful tools while tuning:

```
python3 clock/wakeword.py score some.wav       # scores per 80 ms
python3 clock/wakeword.py far long.raw         # false accepts on s16le 16 kHz mono audio
python3 clock/wakeword.py bench                # CPU time per 80 ms block
```

`wake_dump_dir` in config.json saves short clips around hits and near misses on the clock, and
`wake_rec_dir` records what the detector hears during playback. Both are good material for a
second round of training. Clear them out when you are done; they are recordings of your home.

## Optional: numpy melspectrogram

`wakeword.py` can replace the ONNX melspectrogram with numpy's FFT if it finds
`models/melspectrogram.npz` with three arrays: `win` (the 512-sample window), `melW` (the
257x32 mel matrix) and `lo` (the power floor). On the clock this saves about 5 ms per 160 ms of
audio. The loader compares it against the ONNX model and ignores it on any mismatch. No exporter
for this file ships yet (see [KNOWN_ISSUES.md](KNOWN_ISSUES.md)); without it the ONNX model is used
and everything works.

## Changing the wake word

`assistant_name` changes only what the clock calls itself. To answer to another name, set
`wake_words` for the Whisper fallback and train new classifiers for the model path.
