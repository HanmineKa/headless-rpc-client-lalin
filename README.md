# OpenSource-Lalin

## 📦 Prerequisites

Before running this project, make sure you have installed:

1. **FFmpeg**
   - Download from [FFmpeg.org](https://ffmpeg.org/download.html)
   - Add it to your system PATH so it can be accessed from the terminal

2. **Node.js / Java**
   - Node.js: [nodejs.org](https://nodejs.org/)
   - Java (optional, if required): [Adoptium](https://adoptium.net/) or [Oracle JDK](https://www.oracle.com/java/technologies/downloads/)

3. **Python Packages**
   - Install all dependencies listed in `requirements.txt`:
     ```bash
     pip install -r requirements.txt
     ```

---

## 🎶 Bot Commands
```bash
|         Command          |            Description             |
|--------------------------|------------------------------------|
| `|play <url or keyword>` | Play audio or add to queue         |
| `|skip`                  | Skip current song                  |
| `|back`                  | Play the last queued track next    |
| `|shuffle`               | Shuffle the queue (at least 3)     |
| `|pause`                 | Pause playback                     |
| `|resume`                | Resume from pause                  |
| `|stop`                  | Stop playback and clear the queue  |
| `|loop <none|one|all>`   | Set loop mode                      |
| `|queue`                 | Show upcoming tracks (first 10)    |
| `|playlist <number>`     | Play a queued track next           |
| `|delete <number>`       | Remove a queued track              |
| `|now`                   | Show currently playing song        |
```

Playlist previews mark each checked item as queued or skipped. An unavailable
playlist item is skipped without preventing later items from being queued.
Tracks longer than 10 minutes (or with an unknown duration) are rejected.
Playlists containing more than 30 entries are rejected without adding any tracks.
`|playlist <number>` plays the selected queue item next and keeps the remaining
queued tracks in their existing order. `|back` moves the last queued track to
the front, and `|shuffle` randomizes the upcoming queue when it has at least
three tracks. `|delete <number>` removes the queued track at the position shown
by `|queue`. `|back` skips the currently playing loop entry and still selects
the last distinct queued track in loop modes. If no other track is queued,
`|skip` and `|back` leave the current track playing. New `|play` requests
report their queue position.
The bot stays in the voice channel after `|stop` and disconnects only after
the channel has been empty of human members for 60 seconds. If its voice
connection drops, it clears the stale client and retries the connection.

## Windows

Install the Discord desktop app, sign in, and make sure FFmpeg is available on
`PATH`. Then install the Python dependencies and start the client:

```powershell
py -m pip install -r requirements.txt
py main.py
```

The Windows launcher locates `Discord.exe` under `%LOCALAPPDATA%\Discord`.
