#!/bin/bash

if [ ! -e ".venv/bin/activate" ]
then
  echo "Did not find a Python virtual environment. Creating one now."
  python3.12 -m venv .venv
else
  echo "Found existing Python virtual environment."
fi

echo "Activating Python virtual environment."
source ./.venv/bin/activate

pip install --upgrade pip
pip install --upgrade certifi
pip install --upgrade yt_dlp
pip install "python-telegram-bot[all]" python-vlc validators py3langid pykakasi
pip install kokoro-onnx soundfile  # For /kokoro. Needs Python 3.10 to 3.13

mkdir -p models
for file in kokoro-v1.0.onnx voices-v1.0.bin
do
  [ -f "models/$file" ] || curl -L -o "models/$file" \
    "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.1/$file"
done

if { command -v brew 2>&1; } > /dev/null
then
  brew install ffmpeg espeak-ng
else
  apt install ffmpeg espeak-ng
fi