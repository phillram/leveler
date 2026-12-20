# Leveler

Make music and video files equally loud. Windows only.

![Leveler](docs/main.png)

Leveler changes a file losslessly whenever its format allows: it only changes
the volume setting the file already carries, so the sound itself is never
touched, and adjusting a file again and again costs nothing.

Files that can't be changed that way can have **only their sound** re-encoded,
if you allow it. The picture, subtitles, cover art, chapters and tags are
copied over exactly, and the file keeps its format.

| Sound | How |
|---|---|
| MP3 | Lossless, exactly as MP3Gain does it: the same change, byte for byte. Moves in 1.5 dB steps. |
| AAC, in MP4, M4A, MOV, MKV, MKA, WebM and `.aac` | Lossless, as aacgain does it: the volume stored in each frame. Moves in 1.5 dB steps. |
| Opus, in `.opus`, MKV, WebM and MP4 | Lossless: the volume setting in its header. Exact. |
| HE-AAC, AC-3, E-AC-3, ALAC, MP3 or FLAC inside a video | Sound re-encoded, if **Re-encode when needed** is checked. |
| FLAC, WAV, AIFF | Sound rewritten, if allowed. Stays lossless at its own bit depth. |
| Anything else (Vorbis, WMA, AVI…) | Measured, but left alone. |

Each audio track in a file is changed its own way. A film with an AC-3 track
and an AAC track has only the AC-3 one re-encoded; the AAC one changes
losslessly in the same pass.

A lossless change never touches the picture or the sound itself, never changes
the file's size, and can be made again and again, or undone, without any loss:
every sample of the result is the original multiplied by exactly the change.

## Get it

Download `Leveler.exe` from the
[latest release](https://github.com/phillram/leveler/releases/latest) and run
it. It's a single file and needs nothing else installed: it never runs any
other program, and nothing goes online.

Or run it from source: see [Run from source](#run-from-source).

You can also drop files or folders onto `Leveler.exe`, or use **Open with**:
they're added and measured straight away.

## See how loud your files are

1. Pick **Music** or **Video** at the top left.
2. Drop files or folders onto the list, or use **Add files** / **Add folder**.
3. Press **Analyze**.

The **loudness map** above the list shows every file as a dot on one loudness
scale: on the **now** line where it is, on the **after** line where it will
land, with a faint line between the two. The target runs down the middle, with
the band lossless changes land in shaded around it, and dots that will land in
it turn green. Hover over a dot to see the file; click it to select its row
(Ctrl+click to add it).

The columns:

- **Volume**: how loud the file is now.
- **Will be**: how loud it will be after **Normalize**. Usually the target;
  MP3s and AAC land within 0.75 dB of it (they move in 1.5 dB steps), and a
  file changed losslessly that would clip stops short. *—* means it can't be
  changed.
- **Clipping**: *Y* if its loudest moments already clip.
- **Track gain**: how far it is from the target.
- **Clip (track)**: *Y* if turning it all the way to the target would clip.
- **Status**: how far it will move, in how many MP3 steps, and whether its
  sound will be re-encoded.

## Two ways to measure

Next to the target, pick the scale:

- **dB (MP3Gain)**: MP3Gain's own measure. Leveler decodes MP3s the way
  MP3Gain does, so the numbers match MP3Gain's to the hundredth of a dB. 89.0
  is MP3Gain's default.
- **LUFS**: EBU R128 loudness, the measure broadcasters and streaming
  services use. It follows how loud things sound to people more closely, so
  files end up more evenly loud, especially videos that mix speech, music and
  effects. -18 is comfortable; streaming services use -14 to -16,
  broadcasters -23 or -24.

Each mode remembers its own scale and target. Music starts on MP3Gain's
scale, Video on LUFS.

## Make them equally loud

1. Set the target.
2. Leave **Prevent clipping** checked to keep loud moments from clipping.
3. Check **Re-encode when needed** to change files that can't be changed
   losslessly. Video starts with it checked, Music without.
4. Choose where to **Save to**.
5. Press **Normalize**.

With nothing selected, Analyze and Normalize work on every file not done yet.
Select some files to do just those, or to do them again.

## Running it again

Normalizing files that are already done changes nothing, so you can run Leveler
over the same folders as often as you like:

- a lossless file on target is copied, or left, exactly as it is;
- a re-encoded file is never re-encoded again unless it's more than 0.5 dB off
  the target, for instance because you changed the target.

## When the sound is re-encoded

- Only the sound of the tracks that need it changes. Video, subtitles, cover
  art, attachments, chapters,
  tags, track names and languages are copied over exactly, and the sound stays
  in step with the picture to the sample.
- The file keeps its format: an MP4 with AAC sound stays an MP4 with AAC
  sound, at its own sample rate and channel layout. Lossy sound is encoded at
  a generous bitrate (AAC at 256 kbps for stereo, never lower than it had), so
  one more generation is as clean as it can be. FLAC, ALAC and WAV stay
  lossless at their own bit depth.
- The whole file moves by the same amount, so its quiet and loud parts keep
  their distance. Nothing is compressed.
- If turning it up would make a few peaks clip, only those peaks are held
  down, smoothly, for a split second each, and the file still lands on the
  target. The log says how far, when it happens.
- A track in the file that's already on target is copied as it is.
- If the sound has a gap or an overlap in its timing, the file is left alone
  rather than risk putting the sound out of step with the picture.
- Before anything is written, Leveler checks the drive has room for the copy.

## Prevent clipping

- Files changed **losslessly** that would clip stop a little short of the
  target, like MP3Gain's "don't clip" option.
- Files whose sound is **re-encoded** reach the target, with their loudest
  peaks held just below full scale.

## Save to

- **A "Normalized" folder beside each file**: `Album\song.mp3` is saved as
  `Album\Normalized\song.mp3`.
- **One folder**: everything goes into the folder you pick. Files added as part
  of a folder keep that folder and its subfolders: adding `Album\MP3` saves
  `Album\MP3\song.mp3` as `<picked folder>\MP3\song.mp3`. Files added on their
  own go straight into the picked folder.
- **Change the originals**: changes each file where it is, as MP3Gain does.
  Leveler warns you first when any of them will be re-encoded, since that
  can't be undone.

Saving to a folder, every file on the list ends up there, so the folder has
the same songs as the list. A file that isn't changed (already on target,
silent, a format Leveler can't change, or refused by a check) is copied as it is,
and its row says so.

Copies keep the original's date modified. Changed originals get today's date,
so backup and sync tools notice the change.

## Why nothing breaks

Every change is made on a copy and checked before it's kept:

- the file still has the same tracks, in the same order, and the same length;
- every packet that wasn't meant to change is unchanged: for a lossless change
  that's everything but the volume fields, for a re-encode everything but the
  re-encoded sound;
- for a lossless change, every decoded sample is the old one multiplied by
  exactly the change, so nothing else about the sound moved;
- it decodes as cleanly as before, with every sample there;
- measured again, its volume is exactly where it was planned to be;
- every tag, cover and chapter is the same, apart from the tags that describe
  volume.

If any check fails, the copy is thrown away, the original is untouched, and the
log says what didn't add up. Stopping, or closing Leveler, never leaves a file
half-changed.

## Undo, and other programs

- **MP3s** keep MP3Gain's undo information, so MP3Gain's **Undo Gain changes**
  puts their sound back exactly, including changes MP3Gain made earlier.
- Many MP3s have a few empty frames (often the last ones) already at the top of
  MP3's volume range. They hold no sound, so when there's no room to turn them
  up they're left as they are, and the song is still changed. A song whose
  frames with sound have no room is left alone.
- **AAC and Opus** changes are exact, so normalizing again to a different
  target, or back to where it was, is just as good as undoing. AAC comes back
  byte for byte.
- **Re-encoded** files can't be put back. Keep the originals, or save to a
  folder.
- ReplayGain tags (track and album) and Opus's R128 tags are shifted to match,
  so players that use them don't adjust a file twice.

## Other things

- **Files at once**: how many files to work on at the same time.
- **Stop**: files being worked on are left as they were.
- Double-click a row to show the file in its folder. Right-click to play it.
- **Log**: what happened to each file, and why one was refused. Check
  **Errors only** to see just the problems, ready to copy.

Settings are saved in `%APPDATA%\Leveler`.

## Run from source

Python 3.10 or newer:

```
pip install -r requirements.txt
python -m leveler              # the window
python tools/build_exe.py      # produces Leveler.exe
python -m pytest               # the tests
```

With MP3Gain installed, the tests also check Leveler's numbers and MP3 changes
against MP3Gain's.
