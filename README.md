# HomeFree DVR

HomeFree DVR records free-to-air TV from a SiliconDust HDHomeRun tuner to a Linux system. It saves recordings as MPEG transport stream (`.ts`) files and uses the tuner’s network streams directly, so you can record without any DVR subscription or installing any proprietary software.

This project uses a local browser interface to browse the programme guide, watch live TV and manage/view recordings. You can also schedule recordings from a CLI terminal.

## Quick start

You’ll need a Linux computer with Python 3.9 or later and an HDHomeRun tuner on your local network.

1. On Debian, Ubuntu or Linux Mint with systemd, install the dependencies and start the recording scheduler.

   ```bash
   sudo apt update
   sudo apt install bash coreutils procps python3 tzdata jq ffmpeg curl at xdg-utils
   sudo systemctl enable --now atd.service
   ```

2. Download and extract or clone this repository. In `HomeFree-DVR.sh`, set `DEFAULT_HDHR_IP` to your tuner’s IP address. Set `DEFAULT_ZONE` to your system's locale and time zone, such as `Australia/Melbourne`.

3. Open a terminal in the project folder and run these commands as a regular non sudo user.

   ```bash
   chmod +x HomeFree-DVR.sh
   ./HomeFree-DVR.sh gui
   ```

The launcher opens at the gui program guide page in your browser. You must leave the launcher running while you use the gui  interface.

## Watch and record in the browser

- Select a programme in the guide and choose **Record programme**. Check the extra time before and after the show, then select **Queue recording**.
- Use **Record now** to start immediately, or **Schedule manually** to choose a channel and enter start and stop times.
- Choose **Stream live** on an airing programme to open live TV in FFplay on the recording computer.
- Open **Recordings** to play saved files, cancel queued recordings or stop an active recording.

Leave the computer on and awake when a recording is due. Scheduled jobs run through `atd` even when the browser and GUI are closed. Keep the project folder in place while jobs are queued.

## Use the terminal

Open a terminal in the project folder and run `./HomeFree-DVR.sh` for the numbered menu. It walks you through recording now, scheduling a recording and managing jobs.

To run commands directly, first check the tuner and find the channel number you want.

```bash
./HomeFree-DVR.sh status
./HomeFree-DVR.sh channels
```

Replace `2` with a channel number from that list. This example records for 15 minutes and saves `Afternoon TV.ts`.

```bash
./HomeFree-DVR.sh record-now --channel 2 --duration 00:15:00 --output 'Afternoon TV'
```

For an open-ended recording, omit `--duration` and press `Ctrl+C` when you’re done.

To schedule ahead, replace `YYYY-MM-DD` with a future date and enter the start and stop times in your configured time zone.

```bash
./HomeFree-DVR.sh schedule --channel 2 \
  --start 'YYYY-MM-DD 19:30' --stop 'YYYY-MM-DD 20:00' --output 'Evening TV'
```

Run `list` to find the job ID. Use that ID in the corresponding command to cancel a queued recording or stop one in progress.

```bash
./HomeFree-DVR.sh list
./HomeFree-DVR.sh cancel QUEUED_JOB_ID
./HomeFree-DVR.sh cancel --stop-running RUNNING_JOB_ID
```

## Settings and saved recordings

Find your videos in `~/Videos/HomeFreeDVR` by default. In **Settings**, you can change the recording, job and log folders, tuner IP, time zone and padding. The GUI saves your choices in `gui/gui-settings.json` and gives them priority over the launch defaults. Set **Timezone** to `auto` to follow the local system's time zone. Relaunch after changing any values in the settings page via the restart button in the **Settings** page.

The CLI terminal uses the launch settings in `HomeFree-DVR.sh`. If you change the job or log folders in the GUI, set `HOMEFREE_DVR_JOB_DIR` and `HOMEFREE_DVR_LOG_DIR` to the same paths to manage those recordings from the terminal.
