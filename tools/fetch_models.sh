#!/bin/sh
# Download the two openWakeWord feature models into clock/models/.
#
# They come from the openWakeWord v0.5.1 release. openWakeWord's code is Apache-2.0, but its
# README puts the pre-trained models it ships under CC BY-NC-SA 4.0 (non-commercial). Read
# https://github.com/dscripka/openWakeWord#license and decide whether that fits your use before
# running this. This repository does not redistribute them.
#
# Keyword classifiers (hey_strawberry.onnx, stop.onnx, name.onnx) are not downloaded here.
# Train your own, see docs/WAKEWORD.md.
set -eu
cd "$(dirname "$0")/../clock"
mkdir -p models
BASE=https://github.com/dscripka/openWakeWord/releases/download/v0.5.1
for f in melspectrogram.onnx embedding_model.onnx; do
	if [ -s "models/$f" ]; then
		echo "models/$f already there"
		continue
	fi
	curl -fL --retry 2 -o "models/$f.part" "$BASE/$f"
	mv "models/$f.part" "models/$f"
	echo "models/$f downloaded"
done
