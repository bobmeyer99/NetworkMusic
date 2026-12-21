# Network Music

Play the music you keep on your home network through the eisy. The sound comes out of a Bluetooth speaker or the eisy's back earphone jack. It works with a NAS (a network storage drive such as a Buffalo LinkStation) or with a shared folder on a computer.

## What it does

* Reads your music over Windows file sharing (SMB). Nothing is installed on the storage, and nothing is copied to the eisy except the song that is playing and the next one.
* Expects the usual layout: one folder per artist, and inside it either the songs directly or one sub-folder per album.
* Adds a **Network Music Player** node with lists to pick an **Artist**, **Album** and **Song** from, plus Play / Pause / Stop / Next / Previous, Skip Forward / Back, Volume, Shuffle and Repeat.
* **Play Artist**, **Play Album** and **Shuffle Whole Library** start music in one step, so they are handy in programs and in UD Mobile.
* Shows what is playing (artist and song), the position and the length of the song.

## Setup

1. Install the plugin and open its configuration page.
2. Enter **NAS_HOST** (the address of the NAS or computer, for example `192.168.0.155`) and **SHARE_NAME** (the shared folder that holds your music, for example `usbdisk1`).
3. Leave **NAS_USER** and **NAS_PASSWORD** empty if the share opens without a login (guest access). Otherwise enter them. Like every plugin setting, the password is stored on the eisy as plain text.
4. If your music is in a folder inside the share, put that folder in **MUSIC_FOLDER**.
5. Save. The artist list appears in a few seconds (reading a library of several thousand songs takes about 3 seconds).

Press **Rescan Library** after you add music. The list is also read again when the plugin starts and once a day while nothing is playing.

## Things to know

* Programs store the *number* of the artist in the list. If you add or remove artist folders, the numbers can move, so check programs that play a particular artist or album.
* **Shuffle** and **Repeat**: Repeat takes effect at once. Shuffle takes effect the next time you start something to play.
* The sound output follows the Podcast Player and Internet Radio plugins. **Auto** uses a connected Bluetooth speaker, otherwise the back jack.
* Supported files: mp3, m4a, aac, flac, wav, ogg, opus, wma and aiff. Pictures, playlists and system folders are ignored.
* If the storage is off or unreachable, the saved artist list stays in use and a message appears on the configuration page. A song that cannot be fetched or played is skipped; after three in a row, playback stops with an error.
* Only files you already own are played. The plugin does not supply or stream any music.
* The plugin uses the free `pysmb` library, which `install.sh` installs.

## Please try it with your storage

Version 0.1.1. I (the author) have tested it with one Buffalo LinkStation opened without a password (guest access), playing on a Bluetooth speaker: reading the library, copying songs, and playing them. Everything below is expected to work but has **not** been tried:

* Other NAS makes (Synology, QNAP, Western Digital, TrueNAS and others)
* A shared folder on a Windows PC or a Mac
* A share that needs a user name and password
* Playing through the back earphone jack
* Servers that only offer newer SMB3 file sharing
* Very large libraries, and a whole album playing through

If you try one of these, please tell me what worked and what did not, and include the plugin's log if something failed. Ideas for other ways to reach your music are welcome too.

Plugin produced using eisy-ai.

## License Notice

This plugin's development referenced the following source(s), whose license is not on the standard permissive allowlist. Review their license terms before relying on or redistributing this plugin:

- [pysmb/python3/smb/SMBConnection.py at master · miketeo/pysmb · GitHub](https://github.com/miketeo/pysmb/blob/master/python3/smb/SMBConnection.py) -- license: NOASSERTION
- [pysmb/python2/smb/SMBConnection.py at master · 50onRed/pysmb · GitHub](https://github.com/50onRed/pysmb/blob/master/python2/smb/SMBConnection.py) -- license: NOASSERTION
- [pysmb/python3/smb/SMBConnection.py at master · 50onRed/pysmb · GitHub](https://github.com/50onRed/pysmb/blob/master/python3/smb/SMBConnection.py) -- license: NOASSERTION

See LICENSE.md for full third-party attribution.
