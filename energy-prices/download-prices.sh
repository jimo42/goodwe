#!/bin/bash
VERSION="1.2"
# v1.2 (2026-12-13): DST-safe validation. The expected number of rows is taken
#   from the real Europe/Prague day (92 / 96 / 100) via price_common.py instead
#   of a fixed 96. getPricesFromENTSOE.py/getPricesFromOTE.py 2.0 produce files
#   with those row counts.
# v1.1 (2026-10-19): Request next-day prices from 13:00 local time.
set -u

SCRIPT_DIR=$( cd -- "$( dirname -- "${BASH_SOURCE[0]}" )" >/dev/null 2>&1; pwd )
cd "$SCRIPT_DIR"

log(){
    echo "$*"
}

expected_slots(){
    DAY="$1"
    N=$(python3 ./price_common.py slots "$DAY" 2>/dev/null)
    case "$N" in
        92|96|100) echo "$N" ;;
        *) echo 96 ;;
    esac
}

valid_csv(){
    FILE="$1"
    DAY="$2"
    if [ ! -s "$FILE" ]
    then
        return 1
    fi
    EXPECTED_SLOTS=$(expected_slots "$DAY")
    awk -F';' -v expected="$EXPECTED_SLOTS" '
        BEGIN { ok=1 }
        NF != 2 { ok=0 }
        $1 !~ /^[0-2][0-9]:[0-5][0-9]$/ { ok=0 }
        $2 !~ /^-?[0-9]+([,.][0-9]+)?$/ { ok=0 }
        END { if (NR != expected) ok=0; exit(ok ? 0 : 1) }
    ' "$FILE"
}

download_html_snapshot(){
    DESIRED_DATE="$1"
    HTML="$DESIRED_DATE.html"
    URL="https://www.ote-cr.cz/cs/kratkodobe-trhy/elektrina/denni-trh?date=$DESIRED_DATE"
    TMP="$HTML.tmp"
    if curl -fLsS "$URL" -o "$TMP"
    then
        mv "$TMP" "$HTML"
        log "OTE html snapshot downloaded for $DESIRED_DATE."
    else
        rm -f "$TMP"
        log "OTE html snapshot download failed for $DESIRED_DATE."
    fi
}

fetch_ote(){
    DESIRED_DATE="$1"
    CSV="$DESIRED_DATE.csv"
    rm -f "$CSV.tmp"
    if ./getPricesFromOTE.py "$DESIRED_DATE"
    then
        if valid_csv "$CSV" "$DESIRED_DATE"
        then
            log "OTE csv valid for $DESIRED_DATE."
            return 0
        fi
        log "OTE csv invalid for $DESIRED_DATE."
        rm -f "$CSV"
    else
        log "OTE fetch failed for $DESIRED_DATE."
    fi
    return 1
}

fetch_entsoe(){
    DESIRED_DATE="$1"
    CHECK="$DESIRED_DATE"_check.csv
    rm -f "$CHECK.tmp"
    if ./getPricesFromENTSOE.py "$DESIRED_DATE"
    then
        if valid_csv "$CHECK" "$DESIRED_DATE"
        then
            log "ENTSO-E csv valid for $DESIRED_DATE."
            return 0
        fi
        log "ENTSO-E csv invalid for $DESIRED_DATE."
        rm -f "$CHECK"
    else
        log "ENTSO-E fetch failed for $DESIRED_DATE."
    fi
    return 1
}

get_file(){
    DESIRED_DATE="$1"
    CSV="$DESIRED_DATE.csv"
    CHECK="$DESIRED_DATE"_check.csv

    log "Processing $DESIRED_DATE."
    download_html_snapshot "$DESIRED_DATE"

    fetch_ote "$DESIRED_DATE"
    OTE_RC=$?

    if valid_csv "$CHECK" "$DESIRED_DATE"
    then
        log "Existing ENTSO-E check csv is valid for $DESIRED_DATE."
        ENTSOE_RC=0
    else
        rm -f "$CHECK"
        fetch_entsoe "$DESIRED_DATE"
        ENTSOE_RC=$?
    fi

    if valid_csv "$CSV" "$DESIRED_DATE"
    then
        if valid_csv "$CHECK" "$DESIRED_DATE"
        then
            if diff -q "$CSV" "$CHECK" >/dev/null 2>&1
            then
                log "OTE and ENTSO-E CSVs match for $DESIRED_DATE; removing redundant check file."
                rm -f "$CHECK"
            else
                log "WARNING: OTE and ENTSO-E CSVs differ for $DESIRED_DATE; keeping both files."
            fi
        fi
        return 0
    fi

    if valid_csv "$CHECK" "$DESIRED_DATE"
    then
        log "Primary OTE CSV missing, but ENTSO-E fallback is valid for $DESIRED_DATE."
        return 0
    fi

    log "ERROR: no valid price CSV from either source for $DESIRED_DATE."
    return 1
}

log "download-prices.sh version=$VERSION"
log "$(date)"

TODAY=$(date "+%Y-%m-%d" --date "today")
if valid_csv "$TODAY.csv" "$TODAY"
then
    log "Today's primary file exists and is valid."
else
    log "Today's primary file missing or invalid."
    get_file "$TODAY"
fi

TOMORROW=$(date "+%Y-%m-%d" --date "tomorrow")
if valid_csv "$TOMORROW.csv" "$TOMORROW"
then
    log "Tomorrow's primary file exists and is valid."
else
    log "Tomorrow's primary file missing or invalid."
    if [ "$(date +"%H")" -ge 13 ]
    then
        get_file "$TOMORROW"
    else
        log "Tomorrow prices are not requested before 13:00 local time."
    fi
fi
