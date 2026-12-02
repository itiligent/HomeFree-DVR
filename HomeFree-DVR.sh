#!/usr/bin/env bash
# Interactive and legacy stdin entry point for the HDHomeRun recorder.
set -uo pipefail

# Launch defaults for the terminal and GUI.
DEFAULT_HDHR_IP=172.20.20.20        # Update to your HDHomeRun IP
DEFAULT_ZONE=Australia/Melbourne    # Update to your timezone
videos_dir=~/Videos                 # Update path to video storage 
DEFAULT_OUTPUT_DIR="$videos_dir/HomeFreeDVR"
DEFAULT_JOB_LOG_BASE="$videos_dir/HomeFree"
DEFAULT_GUIDE_SOURCE=hdhomerun
DEFAULT_PRE_PADDING_MINUTES=15
DEFAULT_POST_PADDING_MINUTES=30

# Direct Python launches read these same defaults.
if [[ $# == 1 && ${1-} == --print-defaults ]]; then
    printf '%s\0' \
        "DEVICE=$DEFAULT_HDHR_IP" \
        "TZ=$DEFAULT_ZONE" \
        "OUTPUT_DIR=$DEFAULT_OUTPUT_DIR" \
        "JOB_LOG_BASE=$DEFAULT_JOB_LOG_BASE" \
        "GUIDE_SOURCE=$DEFAULT_GUIDE_SOURCE" \
        "PRE_PADDING_MINUTES=$DEFAULT_PRE_PADDING_MINUTES" \
        "POST_PADDING_MINUTES=$DEFAULT_POST_PADDING_MINUTES"
    exit 0
fi

job_log_base="${HOMEFREE_DVR_OUTPUT_DIR:-$DEFAULT_JOB_LOG_BASE}"
export HOMEFREE_DVR_OUTPUT_DIR="${HOMEFREE_DVR_OUTPUT_DIR:-$DEFAULT_OUTPUT_DIR}"
export HOMEFREE_DVR_JOB_DIR="${HOMEFREE_DVR_JOB_DIR:-$job_log_base/jobs}"
export HOMEFREE_DVR_LOG_DIR="${HOMEFREE_DVR_LOG_DIR:-$job_log_base/logs}"
export HOMEFREE_DVR_GUIDE_SOURCE="${HOMEFREE_DVR_GUIDE_SOURCE:-}"
export HOMEFREE_DVR_PRE_PADDING_MINUTES="${HOMEFREE_DVR_PRE_PADDING_MINUTES:-$DEFAULT_PRE_PADDING_MINUTES}"
export HOMEFREE_DVR_POST_PADDING_MINUTES="${HOMEFREE_DVR_POST_PADDING_MINUTES:-$DEFAULT_POST_PADDING_MINUTES}"

FILENAME_PROMPT='Preferred filename (Enter for automatic, .ts added if needed): '

say_error() { printf 'HomeFree DVR: %s\n' "$*" >&2; }

api() { "$python" -B "$core" "${config[@]}" --device="$device" "$@"; }

prompt() {
    printf '%s' "$1"
    IFS= read -r "$2"
}

number_between() {
    [[ $1 =~ ^[1-9][0-9]{0,6}$ ]] && (( 1 <= $1 && $1 <= $2 ))
}

refresh_status() {
    local response reason
    free_count=0
    response=$(api status --json) || :
    if ! jq -e '.device | type == "object"' >/dev/null <<<"$response"; then
        printf 'HDHomeRun at %s. Tuner status unknown.\n' "$device"
        return
    fi
    device=$(jq -r '.device.address' <<<"$response")
    free_count=$(jq -r '.device.free' <<<"$response")
    zone=$(jq -r '.timezone' <<<"$response")
    jq -r '
        .device |
        "\(.name // "HDHomeRun") at \(.address)  (\(.model // "model unknown"), firmware \(.firmware // "unknown"))",
        "Tuners: total \(.total // "unknown"), free \(.free), busy \(.busy), unknown \(.unknown // "unknown")",
        (.tuners[] | select(.state == "unknown") | "  tuner\(.index): \(.reason)")
    ' <<<"$response"
    if (( free_count == 0 )); then
        reason=$(jq -r '.device.reason' <<<"$response")
        printf 'New recordings are unavailable. %s\n' "$reason"
    fi
}

fetch_picker() {
    printf '\nFetching the channel lineup from %s ...\n' "$device"
    picker=$(api channels --json) || return 1
    picker=$(jq '.channels |= map(select(.url))' <<<"$picker") || return 1
    if ! jq -e '.channels | length > 0' >/dev/null <<<"$picker"; then
        say_error 'The channel lineup has no entries with stream URLs.'
        return 1
    fi
}

pick_channel() {
    local idx count answer
    count=$(jq -r '.channels | length' <<<"$picker")
    printf '\nAvailable channels\n'
    jq -r '.channels | to_entries[] | "  \(.key + 1)) \(.value.channel) — \(.value.name)"' <<<"$picker"
    while prompt "Enter number (1-$count), or C to cancel: " idx; do
        [[ $idx == [cC] ]] && return 1
        if number_between "$idx" "$count"; then
            answer=$(jq -r --argjson i "$(( idx - 1 ))" '.channels[$i] | [.channel, .name] | join(" ")' <<<"$picker")
            choice=$(jq -r --argjson i "$(( idx - 1 ))" '.channels[$i].channel' <<<"$picker")
            printf 'Selected %s\n' "$answer"
            return 0
        fi
        printf 'Enter a number from 1 to %s.\n' "$count"
    done
    return 1
}

record_now() {
    local output duration answer response path result code suggestion
    fetch_picker && pick_channel || return 0
    prompt "$FILENAME_PROMPT" output || return 0
    while :; do
        prompt 'Duration (HH:MM:SS or seconds, blank for Ctrl+C): ' duration || return 0
        response=$(api record-now --channel="$choice" --duration="$duration" --output="$output" --preview --json) || return 0
        path=$(jq -r '.job.output_path' <<<"$response")
        printf 'Output %s (%s)\n' "$path" "$(jq -r '.job.duration' <<<"$response")"
        prompt 'Start recording? [y/N] ' answer || return 0
        [[ $answer == [yY] || $answer == [yY][eE][sS] ]] || return 0
        result=$(api record-now --channel="$choice" --duration="$duration" --output="$path" --json) || :
        code=$(jq -r '.error.code // ""' <<<"$result")
        if [[ $code == schedule_conflict && -z $duration ]]; then
            suggestion=$(jq -r '.error.details.suggested_duration_seconds // 0' <<<"$result")
            if (( suggestion > 0 )); then
                printf 'At the time of the check, a duration under %s seconds would fit.\n' "$suggestion"
            fi
            prompt 'Try a finite duration? [y/N] ' answer || return 0
            if [[ $answer == [yY] || $answer == [yY][eE][sS] ]]; then
                output=$path
                continue
            fi
        fi
        jq -r 'select(.job) | .job |
            "\(.status): \(.id)\n\(if .status == "partial" then .partial_path elif .status == "completed" then .output_path else .reason end)\nJob log \(.log_path)"
        ' <<<"$result"
        return 0
    done
}

schedule_entry() {
    local index=$1 start stop output
    printf '\nJob %s (%s)\n' "$index" "$zone"
    pick_channel || return 1
    printf 'Enter explicit dates as YYYY-MM-DD HH:MM in %s. Add an offset when needed.\n' "$zone"
    prompt 'Start date and time: ' start || return 1
    prompt 'Stop date and time: ' stop || return 1
    prompt "$FILENAME_PROMPT" output || return 1
    entry=$(jq -cn --arg channel "$choice" --arg start "$start" --arg stop "$stop" --arg output "$output" \
        '{channel: $channel, start: $start, stop: $stop, output: $output}')
}

schedule_jobs() {
    local count index draft preview answer submitted manifest result
    local -a entries=()
    refresh_status
    (( free_count > 0 )) || return 0
    while :; do
        prompt "How many jobs (1-$free_count), or C to cancel: " count || return 0
        [[ $count == [cC] ]] && return 0
        number_between "$count" "$free_count" && break
        printf 'This session can add up to %s jobs.\n' "$free_count"
    done
    fetch_picker || return 0
    for (( index = 1; index <= count; index++ )); do
        schedule_entry "$index" || return 0
        entries+=("$entry")
    done
    while :; do
        draft=$(printf '%s\n' "${entries[@]}" | jq -s '.')
        if preview=$(api schedule --jobs-file=- --preview --json <<<"$draft"); then
            printf '\nConfirm the recording windows (%s)\n' "$zone"
            jq -r '.jobs[] |
                "  \(.entry)) \(.channel) — \(.channel_name)\n     \(.planned_start_local) to \(.planned_stop_local) (\(.duration))\n     \(.output_path)"
            ' <<<"$preview"
            prompt 'Y to queue, enter a job number to edit, or C to cancel: ' answer || return 0
            if [[ $answer == [yY] || $answer == [yY][eE][sS] ]]; then
                manifest=$(jq -cn --argjson draft "$draft" --argjson preview "$preview" '
                    $draft | to_entries | map(.value + {output: $preview.jobs[.key].output_path})
                ')
                submitted=$(api schedule --jobs-file=- --json <<<"$manifest") || :
                jq -r '.jobs[]? | "  Job \(.entry): \(.id) — \(if .queued then "queued" else .status end)\(if .reason == "" then "" else " (" + .reason + ")" end)"' <<<"$submitted"
                return 0
            fi
        else
            jq -r 'to_entries[] | "  \(.key + 1)) Channel \(.value.channel), \(.value.start) to \(.value.stop)"' <<<"$draft"
            prompt 'Enter a job number to edit, or C to cancel: ' answer || return 0
        fi
        [[ $answer == [cC] ]] && return 0
        if number_between "$answer" "$count"; then
            schedule_entry "$answer" || return 0
            entries[$(( answer - 1 ))]=$entry
        else
            printf 'Enter a job number from 1 to %s or C to cancel.\n' "$count"
        fi
    done
}

manage_jobs() {
    local state=$1 jobs id answer confirmation
    local -a options=()
    jobs=$(api list "--${state}-only" --json) || return 0
    if ! jq -e '.jobs | length > 0' >/dev/null <<<"$jobs"; then
        printf 'No %s recordings to cancel.\n' "$state"
        return 0
    fi
    jq -r '.jobs[] |
        "\(.id)  \(if .cancel_requested then "cancelling" else .status end)  \(.channel) \(.channel_name)",
        "  \(.planned_start_local) to \(.planned_stop_local // "manual stop") (\(.timezone), \(.duration))",
        "  Output \(.output_path)"
    ' <<<"$jobs" || return 0
    prompt "Enter a $state job ID to cancel, or Enter to return: " id || return 0
    [[ -n $id ]] || return 0
    confirmation="Cancel and delete scheduled job $id? [y/N] "
    if [[ $state == running ]]; then
        if ! jq -e --arg id "$id" 'any(.jobs[]; .id == $id)' >/dev/null <<<"$jobs"; then
            say_error 'Choose a job ID from the running recordings list.'
            return 0
        fi
        options=(--stop-running)
        confirmation="Stop recording $id? Captured video will be kept. [y/N] "
    fi
    prompt "$confirmation" answer || return 0
    if [[ $answer == [yY] || $answer == [yY][eE][sS] ]]; then
        api cancel "${options[@]}" -- "$id" || :
        refresh_status
    fi
}

menu() {
    local shortcut=$1 supplied=$2 selected
    command -v jq >/dev/null 2>&1 || { say_error 'Install jq to use the interactive menu.'; return 7; }
    if [[ $supplied == false ]]; then
        prompt "HDHomeRun address [$device]: " selected || return 0
        device=${selected:-$device}
    fi
    trap ':' INT
    printf '\n'
    # Reconcile interrupted queue operations even when device status is unavailable.
    api list --queued-only --json >/dev/null || :
    if [[ $shortcut == true ]]; then
        schedule_jobs
        return 0
    fi
    refresh_status
    while :; do
        printf '\n1) Record now\n2) Schedule recordings\n3) List or cancel queued recordings\n4) List or cancel running recordings\n5) Refresh tuner status\n6) Exit\n'
        prompt 'Choose an option: ' selected || return 0
        case $selected in
            1)
                refresh_status
                if (( free_count > 0 )); then
                    record_now
                    refresh_status
                else printf 'No tuner is confirmed free. Refresh status or manage your scheduled jobs.\n'
                fi
                ;;
            2) schedule_jobs ;;
            3) manage_jobs queued ;;
            4) manage_jobs running ;;
            5) refresh_status ;;
            6) return 0 ;;
            *) printf 'Choose a number from 1 to 6.\n' ;;
        esac
    done
}

legacy_stdin() {
    local ip channel output duration
    if ! IFS= read -r ip || ! IFS= read -r channel || ! IFS= read -r output ||
        { ! IFS= read -r duration && [[ -z $duration ]]; }; then
        say_error 'Expected four stdin lines in order: HDHomeRun address, channel, output path, duration.'
        return 2
    fi
    device=${ip:-$device}
    api record-now --channel="$channel" --output="$output" --duration="$duration"
}

main() {
    local local_script shortcut=false device_supplied=false force_menu=false
    local -a original=("$@")
    python=$(command -v python3) || { say_error 'Install Python 3.9 or newer.'; return 7; }
    if ! "$python" -B -c 'import sys; sys.exit(sys.version_info < (3, 9))'; then
        say_error 'Install Python 3.9 or newer.'
        return 7
    fi
    local_script=$(readlink -f -- "${BASH_SOURCE[0]}") || return 7
    core=${local_script%/*}/homefree_dvr.py
    [[ -r $core ]] || { say_error "Cannot find $core. Keep the supplied files together."; return 7; }

    config=()
    device=${HOMEFREE_DVR_DEVICE:-${TVRECORD_DEVICE:-$DEFAULT_HDHR_IP}}
    zone=${HOMEFREE_DVR_TZ:-${TVRECORD_TZ:-$DEFAULT_ZONE}}
    while (( $# > 0 )); do
        case $1 in
            --schedule) shortcut=true ;;
            menu) force_menu=true ;;
            --device|--timezone|--output-dir|--state-dir)
                if (( $# < 2 )); then
                    exec "$python" -B "$core" "${original[@]}"
                fi
                case $1 in
                    --device) device=$2; device_supplied=true ;;
                    --timezone) zone=$2; config+=("--timezone=$2") ;;
                    *) config+=("$1=$2") ;;
                esac
                shift ;;
            --device=*) device=${1#*=}; device_supplied=true ;;
            --timezone=*) zone=${1#*=}; config+=("$1") ;;
            --output-dir=*|--state-dir=*) config+=("$1") ;;
            *) exec "$python" -B "$core" "${original[@]}" ;;
        esac
        shift
    done
    if [[ $shortcut == true || $force_menu == true || -t 0 ]]; then
        menu "$shortcut" "$device_supplied"
    else
        legacy_stdin
    fi
}

main "$@"
