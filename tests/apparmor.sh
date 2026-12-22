#!/bin/bash
# Runs the app as Home Assistant does, under its AppArmor profile: the image's
# own init (s6-overlay), which hands /data to user upaq and starts the bridge
# as that user. A Mosquitto broker (TLS with a throwaway CA, which the app
# reads from /ssl) and a stand-in console (tests/fake_console.py) share the
# app's network namespace, so all three meet on localhost.
#
# Checks: the console's certificate is pinned, discovery and a new reading
# reach the broker, a command reaches the console; the bridge runs as upaq,
# under the profile in enforce mode; a stop says "offline"; and the kernel
# logged no DENIED line for the profile. A copy of the profile without the
# ssl folder, loaded under a name of its own, must log one: proof that a
# missing right shows up.
#
# Needs a kernel with AppArmor and the profile loaded first:
#   sudo apparmor_parser -r -W upaq_mqtt/apparmor.txt
# --no-apparmor runs the same without the profile, for a machine without
# AppArmor (scripts/check.sh on macOS).
#
# Usage: tests/apparmor.sh <image> <mosquitto image> [--no-apparmor]
set -euo pipefail
cd "$(dirname "$0")/.."
image=$1
mosquitto=$2
apparmor=true
[[ "${3:-}" == --no-apparmor ]] && apparmor=false

readonly PROFILE=upaq_mqtt
readonly WITHOUT_SSL=upaq_mqtt_without_ssl
readonly KEY=00005e005301
run=upaq-apparmor-$$
certs=$(mktemp -d)
work=$(mktemp -d)
containers=()
volumes=()
loaded_copy=false

cleanup() {
    for c in ${containers[@]+"${containers[@]}"}; do
        docker rm -f "$c" > /dev/null 2>&1 || true
    done
    for v in ${volumes[@]+"${volumes[@]}"}; do
        docker volume rm "$v" > /dev/null 2>&1 || true
    done
    if $loaded_copy; then
        sudo apparmor_parser -R "${work}/without-ssl.txt" || true
    fi
    rm -rf "$certs" "$work"
}
trap cleanup EXIT

fail() {
    echo "FAILED: $*"
    exit 1
}

# DENIED lines the kernel logged for a profile
denials() {
    sudo dmesg | grep 'apparmor="DENIED"' | grep -F "profile=\"$1\"" || true
}

# A volume filled with the files of a host folder, as root, modes kept
volume_from() { # volume_from <name> <dir> <file...>
    local name=$1 dir=$2
    shift 2
    docker volume create "$name" > /dev/null
    volumes+=("$name")
    tar -C "$dir" -c "$@" | docker run --rm -i -v "$name:/x" --entrypoint tar "$image" -x -C /x
}

# The retained payload of a topic, empty when there is none
retained() {
    docker exec "${run}-broker" mosquitto_sub -h localhost -p 1883 -t "$1" -C 1 -W 2 2> /dev/null || true
}

wait_for() { # wait_for <topic> <payload>
    local value=""
    for _ in $(seq 1 30); do
        value=$(retained "$1")
        [[ "$value" == "$2" ]] && return 0
        sleep 1
    done
    fail "$1 is '${value}', not '$2'"
}

# The options of a Home Assistant installation with its own broker over TLS
options() {
    cat << 'JSON'
{"protect_host": "localhost:8443", "protect_username": "bridge", "protect_password": "pw",
 "certificate_check": "pin", "certificate_fingerprint": "", "enable_controls": true,
 "min_interval": 0, "discovery_prefix": "homeassistant", "log_level": "info",
 "mqtt_host": "localhost", "mqtt_port": 8883, "mqtt_tls": true, "mqtt_ca": "ca.pem"}
JSON
}

start_app() { # start_app <name> <profile or ""> : the app with fresh data
    local name=$1 profile=$2 security=()
    options > "${work}/options.json"
    volume_from "${name}-data" "$work" options.json
    [[ -n "$profile" ]] && security=(--security-opt "apparmor=${profile}")
    docker run -d --name "$name" --network "container:${run}-broker" \
        -v "${name}-data:/data" -v "${run}-ssl:/ssl:ro" ${security[@]+"${security[@]}"} \
        "$image" > /dev/null
    containers+=("$name")
}

echo "--- broker and console"
tests/make-certs.sh "$certs"
# The broker reads its certificates as its own user
chmod 755 "$certs"
docker run -d --name "${run}-broker" \
    -v "${PWD}/tests/mosquitto.conf:/mosquitto/config/mosquitto.conf:ro" \
    -v "${certs}:/mosquitto/certs:ro" "$mosquitto" > /dev/null
containers+=("${run}-broker")
docker run -d --name "${run}-console" --network "container:${run}-broker" \
    -v "${PWD}/tests/fake_console.py:/fake_console.py:ro" -v "${certs}:/certs:ro" \
    --entrypoint python3 "$image" /fake_console.py /certs/server.pem /certs/server.key > /dev/null
containers+=("${run}-console")
volume_from "${run}-ssl" "$certs" ca.pem
sleep 2
for c in broker console; do
    if [[ "$(docker inspect -f '{{.State.Running}}' "${run}-${c}")" != true ]]; then
        docker logs "${run}-${c}" 2>&1 | tail -n 20
        fail "the ${c} does not run"
    fi
done

app_log() {
    echo "--- app log"
    docker logs "${run}-app" 2>&1 | tail -n 40
}

echo "--- the app under ${PROFILE}"
$apparmor && before=$(denials "$PROFILE" | wc -l)
start_app "${run}-app" "$($apparmor && echo "$PROFILE")"
trap 'app_log; cleanup' EXIT

wait_for up_airquality/bridge/availability online
wait_for up_airquality/bridge/protect ON
echo "ok: connected to the broker over TLS (mqtt_ca from /ssl) and to the console"
[[ -n "$(retained "homeassistant/device/up_airquality_${KEY}/config")" ]] || fail "no discovery"
wait_for "up_airquality/${KEY}/co2" 701
echo "ok: discovery and the reading from the update stream reach the broker"

docker exec "${run}-broker" mosquitto_pub -h localhost -p 1883 -q 1 \
    -t "up_airquality/${KEY}/led_brightness/set" -m 55
wait_for "up_airquality/${KEY}/led_brightness/state" 55
grep -qF 'PATCH 5f0c1e2d3a4b5c6d7e8f9a0b {"airQualitySettings": {"ringLedBrightness": 55}}' \
    <<< "$(docker logs "${run}-console" 2>&1)" || fail "the command did not reach the console"
echo "ok: a command reaches the console"

owners=$(docker run --rm -v "${run}-app-data:/data" --entrypoint stat "$image" -c '%U %n' \
    /data/certificate.json /data/sensors.json)
echo "$owners"
[[ "$(grep -c '^upaq ' <<< "$owners")" == 2 ]] || fail "the pinned certificate and the sensor list are not upaq's"
echo "ok: the pinned certificate and the sensor list are written as upaq"

uid=$(docker run --rm --entrypoint id "$image" -u upaq)
if $apparmor; then
    bridge=$(docker top "${run}-app" -eo pid,uid,label,args | grep 'upaq_bridge' || true)
    echo "$bridge"
    [[ "$bridge" =~ ^\ *[0-9]+\ +${uid}\ +${PROFILE}\ +\(enforce\)\  ]] || fail "the bridge does not run as uid ${uid} under ${PROFILE} (enforce)"
    echo "ok: the bridge runs as upaq under ${PROFILE} (enforce)"
else
    bridge=$(docker top "${run}-app" -eo pid,uid,args | grep 'upaq_bridge' || true)
    echo "$bridge"
    [[ "$bridge" =~ ^\ *[0-9]+\ +${uid}\  ]] || fail "the bridge does not run as uid ${uid}"
    echo "ok: the bridge runs as upaq"
fi

docker stop -t 20 "${run}-app" > /dev/null
wait_for up_airquality/bridge/availability offline
echo "ok: a stop says offline"

if $apparmor; then
    found=$(denials "$PROFILE" | tail -n +"$((before + 1))")
    [[ -z "$found" ]] || fail "the profile denied:"$'\n'"${found}"
    echo "ok: no DENIED line for ${PROFILE}"

    echo "--- proof: a copy without the ssl folder"
    sed -e "s/^profile ${PROFILE} /profile ${WITHOUT_SSL} /" -e '/^ *\/ssl\//d' \
        upaq_mqtt/apparmor.txt > "${work}/without-ssl.txt"
    ! grep -q '/ssl/' "${work}/without-ssl.txt" || fail "the copy still allows /ssl"
    sudo apparmor_parser -r -W "${work}/without-ssl.txt"
    loaded_copy=true
    start_app "${run}-without-ssl" "$WITHOUT_SSL"
    for _ in $(seq 1 30); do
        [[ "$(docker inspect -f '{{.State.Running}}' "${run}-without-ssl")" == false ]] && break
        sleep 1
    done
    docker logs "${run}-without-ssl" 2>&1 | tail -n 5
    found=$(denials "$WITHOUT_SSL")
    echo "$found"
    [[ -n "$found" ]] || fail "no DENIED line without the ssl folder: the check would miss a missing right"
    echo "ok: a missing right shows up as DENIED"
fi
echo "All AppArmor checks passed."
