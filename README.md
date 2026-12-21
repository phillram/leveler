# Leveler

Make your music and videos equally loud, without losing quality. Windows only.

![Leveler](docs/main.png)

## Get it

Download `Leveler.exe` from the
[latest release](https://github.com/phillram/leveler/releases/latest) and run
it. Nothing to install, and nothing goes online.

## How to use it

1. Pick **Music** or **Video**.
2. Add files or folders: drag them in, or use **Add files** / **Add folder**.
3. Press **Analyze** to see how loud each file is.
4. Set the target volume, choose where to save, and press **Normalize**.

The map at the top shows every file as a dot: where it is now, and where it
will land. If a message in the list is cut off, rest the pointer on it to read
the whole thing.

## Lossless where possible

MP3, AAC and Opus files are changed **losslessly**. Leveler only adjusts the
volume setting stored in the file, so the sound itself is never touched, and
you can undo or redo it as often as you like. MP3s are changed exactly as
MP3Gain does it, and MP3Gain can undo them.

Other formats (FLAC, WAV, AC-3 in films…) can only be changed by re-encoding
their sound. Leveler does that only if you check **Re-encode when needed**,
and only the sound: picture, subtitles, chapters and tags stay as they are.

## Options

- **Target**: in MP3Gain's dB (89 is its default) or LUFS, the measure
  streaming services use (-14 to -18 is typical).
- **Prevent clipping**: files that would distort are turned up a little less.
- **Save to**:
  - a "Normalized" folder beside each file,
  - one folder of your choice (added folders keep their structure), or
  - over the originals.

## Safe by design

Every change is made on a copy and checked before it's kept. If anything looks
wrong, the original stays untouched and the **Log** says why. Running Leveler
again on files that are already done changes nothing.

## Run from source

Python 3.10 or newer:

```
pip install -r requirements.txt
python -m leveler
```

Build the exe with `python tools/build_exe.py`. Run the tests with
`python -m pytest`.
