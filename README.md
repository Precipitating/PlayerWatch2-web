# PlayerWatch

Make highlight compilations of chosen players from a full match video. PlayerWatch reads
the match's event data from WhoScored, finds each player's actions, cuts them out of your
first-half and second-half videos, and joins them into one video per player. You use it
from a page in your web browser; everything runs on your own computer.

## What you need

- Python 3.10 or newer (on Windows, tick "Add Python to PATH" when installing)
- FFmpeg, with both `ffmpeg` and `ffprobe` available from a terminal. Check with
  `ffmpeg -version`. A recent version is recommended, because older ones can fail on
  transitions.
- Two video files, one for each half of the match
- The match's **live** link from WhoScored, like
  `https://www.whoscored.com/matches/1234567/live/...`

## Install

Open a terminal in this folder and run:

    python -m pip install -r requirements.txt

On Windows you can use `py` in place of `python`.

## Run

    python main.py

Your browser opens at http://127.0.0.1:8765. If it doesn't, open the address the terminal
prints. Keep the terminal open while you use PlayerWatch, and press Ctrl+C in it to stop.

## Using it

Work down the five steps on the page.

1. **Match.** Paste the live link and choose Load match. Matches you've loaded before open
   instantly from your saved data.

   To start from a club instead, type its name under "Or find a match by club" and choose
   Find club. If several clubs match, pick one. You can also paste a WhoScored team page link
   (`https://www.whoscored.com/teams/13/show/england-arsenal`) instead of a name.

   PlayerWatch then lists that club's played matches, newest first. It shows the latest six
   with the newest selected; "Show all" lists the rest. To find a particular match:
   - Type in the search box. It looks at the teams, score and date, and ignores accents, so
     `Chelsea`, `atletico`, `Dec` or `2026-12` all work. Several words must all match.
   - Or set a "Played from" and "to" date range.

   Choose Use this match and it loads for you.

   The list starts with the matches on the club's fixtures page, which is usually only part of
   the current season. To search further back, use "Search further back" under the club: choose
   a tournament (the club's own tournaments are listed first), how many seasons to look at, and
   Load older matches. PlayerWatch reads each season from WhoScored one at a time (a few seconds
   each), keeps only that club's matches and adds them to the same list, so the search box and
   date range then cover all of them. Run it again with another tournament, such as a cup or
   European competition, to add those matches too.
2. **Videos.** Choose the first half and second half videos. Browse opens a file dialog, or
   you can paste a path. A watermark image is optional and is placed at the bottom centre.
3. **Sync and timing.**
   - If the video's clock doesn't line up with the match time, pick "Set the offset from a
     frame". Show a frame, read the match clock in it, type it as MM:SS and choose Set
     offset. Do this for both halves. You can edit the offset by hand afterwards.
   - If the video time already matches the match time, choose that option instead.
   - Set how many seconds before each action every clip starts.
   - "Clip length settings" holds the finer settings: padding after actions, goal
     celebration length, how far a pass or shot clip may extend, and transition length.
4. **Players.** Tick the players you want. Each one gets their own settings:
   - **When each clip ends:** worked out from what happens next, or a fixed time after the
     action.
   - **Which actions:** both, successful only, or unsuccessful only, and optionally only
     certain action types. With no types ticked, all are included.
   - **Transition** between clips, or straight cuts.
   - **Custom audio** to replace the match sound.

   "Copy the first player's settings to the others" saves repeating yourself.
5. **Make compilations.** The Start button lists anything still missing. Each player's
   progress shows as a pitch, one side for each half. You can cancel at any time; files
   that were already finished are kept.

## Where the files go

Next to `main.py`:

- `<Player name>/` holds that player's videos:
  - `<matchid>_<name>_FirstHalf_comp.mp4`
  - `<matchid>_<name>_SecondHalf_comp.mp4`
  - `<matchid>_<name>_full_comp.mp4`, both halves joined (only made when the player has
    actions in both halves)
- `FootballData/match_events.db` is your saved match data. Delete it to force a fresh
  download.

Running the same player and match again replaces their files.

## Speed settings

PlayerWatch picks its settings from your computer when it starts. The line at the top of
the page tells you what it chose.

- **Encoder.** It test-encodes with NVIDIA, Intel, AMD and Apple hardware encoders and uses
  the first that works, otherwise your CPU (x264).
- **Parallel jobs and threads.** Based on your CPU threads and free memory.
- **Presets.** Smaller CPUs get faster presets.
- **Transitions.** Clips are read straight from the source and joined in parallel batches,
  with the watermark and the final encode done once at the end.
- **Retries.** If an FFmpeg step fails it is retried twice. If a hardware encoder keeps
  failing, hardware decoding is switched off, then the run falls back to the CPU.

You can override these with environment variables set before starting:

| Variable | Effect |
| --- | --- |
| `PLAYERWATCH_ENCODER` | `auto` (default), `libx264`, `h264_nvenc`, `h264_qsv`, `h264_amf` or `h264_videotoolbox` |
| `PLAYERWATCH_JOBS` | How many FFmpeg processes run at once |
| `PLAYERWATCH_HWDECODE` | `0` turns off hardware decoding |
| `PLAYERWATCH_RETRIES` | Extra attempts when an FFmpeg step fails (default 2) |

On Windows: `set PLAYERWATCH_ENCODER=libx264` then `python main.py`.
On macOS and Linux: `PLAYERWATCH_ENCODER=libx264 python main.py`.

## If something goes wrong

- **`No module named ...`**: run `python -m pip install -r requirements.txt` with the same
  Python you start the app with.
- **Couldn't fetch the match page**: check the link is the live link, and try again in a
  minute. WhoScored sometimes refuses requests.
- **Club search or "latest match" fails**: WhoScored protects its fixtures pages more
  strictly than match pages, so this can be blocked. PlayerWatch then shows a link to the
  club's fixtures page. Open it, click the match you want, and paste that match's link into
  the box at the top. If the page loads but no matches can be read from it, it is saved to
  `FootballData/last_fixtures_page.html`.
- **"Load older matches" finds nothing**: the console
  shows what happened for each month (`[tournament] stage ... 202510: 12 matches`). If the page
  or a feed response couldn't be read, a copy is saved to
  `FootballData/last_tournament_page.html` or `FootballData/last_fixtures_feed.txt`.
- **Browse does nothing or says a dialog isn't available**: paste the file path instead. On
  Linux, installing Tk (`sudo apt install python3-tk`) enables the dialog.
- **Can't read a frame**: the video is shorter than the minute you asked for. Pick an
  earlier minute.
- **A player shows "No matching actions"**: your action filters or the successful or
  unsuccessful choice left nothing for that player.
- **A player failed**: open "Details from FFmpeg" at the bottom of the page for the reason.
  Other players carry on.
- **Port in use**: PlayerWatch tries ports 8765 to 8784 and prints the one it uses.

## The files

| File | What it does |
| --- | --- |
| `main.py` | Starts the local server |
| `server.py` | The local web server and its API |
| `pipeline.py` | Loads the match, works out each player's clips, builds the compilations |
| `clipper.py` | Cutting, transitions and encoding with FFmpeg |
| `action_analyser.py` | Finds where each action starts and ends from the event data |
| `database.py` | Settings, the action list, transitions, and saved match data |
| `player.py` | Holds one player's settings and clips |
| `web/` | The page you see in the browser |
