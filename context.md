## 2026-12-21T19:56:46.560071+00:00

First version. Reads an Artist / Album / songs music library from an SMB (Windows file sharing) share such as a Buffalo LinkStation, using the pure-Python pysmb library (guest access works without a password). Artist, album and song pick lists are filled in live with updateJsonProfile. Each song is copied from the NAS to a small temporary file (the next one is copied while the current one plays) and played with ffmpeg on the Bluetooth speaker or the back earphone jack, using the same output code as Podcast Player. Tested against a real Buffalo LinkStation (211 artists, 4630 songs, guest access) for scan, copy, ffprobe length and ffmpeg decode; actual sound output was not exercised in the live test.

Sources consulted: pysmb/python3/smb/SMBConnection.py at master · miketeo/pysmb · GitHub (NOASSERTION), pysmb/python2/smb/SMBConnection.py at master · 50onRed/pysmb · GitHub (NOASSERTION), pysmb/python3/smb/SMBConnection.py at master · 50onRed/pysmb · GitHub (NOASSERTION), Python: Python3: Utilizing the smb protocol to access files remotely on a server, Python SMBConnection.listPath Examples, smb.SMBConnection.SMBConnection.listPath Python Examples - HotExamples, miarec smbfs, pypi.org, pypi.org, pypi.org

## 2026-12-21T20:13:04.752881+00:00

Renamed the plugin from "NAS Music" to "Network Music" (node names too; node addresses unchanged: ctl, music). Rewrote the store description to invite testing with other NAS brands, shared folders and password-protected shares. README and settings help reworded to say it works with any SMB share, not only a NAS. No playback or library code changed.

## 2026-12-21T20:32:56.678312+00:00

0.1.1: reworded the on-screen messages that still said NAS (scan status 'Reading Share', driver label 'Music Library', setup/read-failure notices, login and copy errors) to 'share' / 'storage'. Setting names (NAS_HOST etc.) unchanged so saved settings keep working. No logic changes. music_player.py is now tracked in generation_inputs.json.

