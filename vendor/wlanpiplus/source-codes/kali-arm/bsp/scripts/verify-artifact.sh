#!/bin/bash
#
# verify-artifact.sh ARTIFACT SIGNATURE: may this update be installed?
#
# Exit 0 means yes, everything else no. One line with the reason goes to stdout; what openssl says goes to
# stderr, only after a failure or with WC_VERIFY_DEBUG=1.
#
# 1. The key. A raw SHA-256 signature, checked with the public keys built into the image. It always has to be
# right.
# 2. The certificate chain (PKCS#7). It is checked only when the clock can be trusted. Certificates have
# dates, and a board without a clock battery can start months in the past; it must still be able to update.
# The chain adds an issuer and a way to revoke. It never replaces check 1.
#
# Exit codes. wc-update depends on them, so never renumber:
#   0  may be installed
#   2  wrong use
#   3  no usable key on this sensor: nothing is trusted
#   4  file or signature missing or unreadable
#   5  the signature is wrong
#   6  the chain is wrong, and the clock can be trusted
#   7  openssl is missing
#   8  the file is intact, but none of the keys here signed it: the installed image is probably
#      older than the key. Another download won't help.
#
# Settings, for the tests; by default the paths on a sensor:
#   WC_SIGNING_PUBKEY   one key                    /usr/share/wlan-commander/signing.pub
#   WC_TRUSTED_KEYS     folder with keys           /usr/share/wlan-commander/trusted-keys
#   WC_SIGNING_CHAIN    CA for the chain           /usr/share/wlan-commander/signing-chain.pem
#   WC_CHAIN_SIG        PKCS#7                     the signature's name with .p7
#   WC_CLOCK_PROBE      command that says whether the clock is trusted
#   WC_EXPECTED_SHA256  the published hash; used after a failure, to tell 5 from 8
#
# The file is about 1 GB. openssl reads it in pieces; nothing here loads it into memory.

# Deliberately NOT -e: openssl's non-zero exits are data here, not accidents.
set -uo pipefail

PUBKEY="${WC_SIGNING_PUBKEY:-/usr/share/wlan-commander/signing.pub}"
TRUSTED_D="${WC_TRUSTED_KEYS:-/usr/share/wlan-commander/trusted-keys}"
CHAIN_CA="${WC_SIGNING_CHAIN:-/usr/share/wlan-commander/signing-chain.pem}"
CLOCK_PROBE="${WC_CLOCK_PROBE:-timedatectl show -p NTPSynchronized --value}"

ERRLOG="$(mktemp -t wc-verify.XXXXXX 2>/dev/null || echo /tmp/wc-verify.$$)"
# shellcheck disable=SC2329  # invoked by the EXIT trap below
cleanup() { rm -f "$ERRLOG" "${SIGNER_PEM:-}"; }
trap cleanup EXIT

# One line on stdout, then leave. $1 = exit code, $2 = the line.
finish() {
    local code="$1"; shift
    echo "$*"
    if [ "$code" -ne 0 ] || [ "${WC_VERIFY_DEBUG:-0}" = "1" ]; then
        [ -s "$ERRLOG" ] && sed 's/^/verify-artifact: /' "$ERRLOG" >&2
    fi
    exit "$code"
}

[ "$#" -eq 2 ] || finish 2 "FAIL: usage: verify-artifact.sh <artifact> <signature>"
ARTIFACT="$1"
SIG="$2"

command -v openssl >/dev/null 2>&1 || finish 7 "FAIL: openssl not found"

# --- inputs -----------------------------------------------------------------
[ -f "$ARTIFACT" ] && [ -r "$ARTIFACT" ] || finish 4 "FAIL: artifact not readable: $ARTIFACT"
[ -f "$SIG" ] && [ -r "$SIG" ]           || finish 4 "FAIL: signature not readable: $SIG"
[ -s "$SIG" ]                            || finish 4 "FAIL: signature file is empty: $SIG"

# --- 1. pinned key: fail closed before anything else ------------------------
#
# Any key of the set may have signed it. More than one key is what makes a change of keys possible: a new key
# has to be on the sensors before the first release is signed with it. A file that is not a key is skipped,
# because an extra key can only add trust. No usable key at all is an error.
KEYS=""
NKEYS=0
NBAD=0
if [ -f "$PUBKEY" ] && [ -r "$PUBKEY" ]; then
    if openssl pkey -pubin -in "$PUBKEY" -noout >"$ERRLOG" 2>&1; then
        KEYS="$PUBKEY"
        NKEYS=1
    else
        finish 3 "FAIL: pinned signing key is not a usable public key: $PUBKEY"
    fi
fi
if [ -d "$TRUSTED_D" ]; then
    for k in "$TRUSTED_D"/*.pub; do
        [ -f "$k" ] && [ -r "$k" ] || continue
        if openssl pkey -pubin -in "$k" -noout >/dev/null 2>&1; then
            KEYS="$KEYS
$k"
            NKEYS=$((NKEYS + 1))
        else
            NBAD=$((NBAD + 1))
        fi
    done
fi
[ "$NKEYS" -gt 0 ] \
    || finish 3 "FAIL: no usable trusted key ($PUBKEY absent/unusable, $TRUSTED_D empty or unreadable), refusing to verify"

MATCHED=""
OLDIFS="$IFS"; IFS='
'
for k in $KEYS; do
    if openssl dgst -sha256 -verify "$k" -signature "$SIG" "$ARTIFACT" >"$ERRLOG" 2>&1; then
        MATCHED="$k"
        break
    fi
done
IFS="$OLDIFS"

if [ -z "$MATCHED" ]; then
    # Only the wording of the refusal is decided here; nothing below can accept the file.
    #
    # The published hash comes over TLS from the catalogue. If it matches, the file is intact and the key is
    # the reason. It is worked out only now, so a good update costs nothing.
    if [ -n "${WC_EXPECTED_SHA256:-}" ]; then
        ACTUAL="$(openssl dgst -sha256 "$ARTIFACT" 2>/dev/null | sed 's/.*= *//')"
        WANT="$(printf '%s' "$WC_EXPECTED_SHA256" | tr '[:upper:]' '[:lower:]')"
        if [ -n "$ACTUAL" ] && [ "$ACTUAL" = "$WANT" ]; then
            finish 8 "FAIL: artifact is intact (sha256 matches the catalogue) but signed by a key this image does not pin ($NKEYS trusted); this image is probably older than the key rotation"
        fi
        if [ -n "$ACTUAL" ] && [ "$ACTUAL" != "$WANT" ]; then
            finish 5 "FAIL: pinned-key signature did not verify AND sha256 does not match the catalogue for $ARTIFACT"
        fi
    fi

    # The PKCS#7 can tell the same, if it is there: when its digest matches, somebody signed exactly these
    # bytes. -noverify leaves out the certificate, which may have expired.
    HINT=""
    case "$SIG" in
        *.sig) HINT="${SIG%.sig}.p7" ;;
        *)     HINT="${SIG}.p7" ;;
    esac
    HINT="${WC_CHAIN_SIG:-$HINT}"
    if [ -f "$HINT" ] && openssl cms -verify -inform DER -in "$HINT" \
            -content "$ARTIFACT" -binary -noverify \
            -out /dev/null >/dev/null 2>&1; then
        finish 8 "FAIL: artifact is intact but signed by a key this image does not pin ($NKEYS trusted); this image is probably older than the key rotation"
    fi

    # Neither is there, so say that it is not known. The caller's advice depends on this sentence.
    if [ -z "${WC_EXPECTED_SHA256:-}" ] && [ ! -f "$HINT" ]; then
        finish 5 "FAIL: pinned-key signature did not verify for $ARTIFACT (no sha256 or PKCS#7 supplied, so corruption and an untrusted signing key cannot be told apart)"
    fi
    finish 5 "FAIL: pinned-key signature did not verify for $ARTIFACT"
fi

# Name the key by its fingerprint: SHA-256 of the DER public key. While keys are being changed, that shows
# which one a sensor still uses.
FPR="$(openssl pkey -pubin -in "$MATCHED" -outform DER 2>/dev/null \
       | openssl dgst -sha256 2>/dev/null | sed 's/.*= *//' | cut -c1-16)"
KEYNOTE=" (key $(basename "$MATCHED") sha256:${FPR:-unknown})"
[ "$NBAD" -eq 0 ] || KEYNOTE="$KEYNOTE ($NBAD unusable file(s) in $TRUSTED_D skipped)"

# From here the artifact is authentic. Nothing below may turn a pass into a
# fail except an affirmatively bad chain checked against a trusted clock.

# --- 2. chain: corroboration, gated on the clock ----------------------------
case "$SIG" in
    *.sig) DEFAULT_P7="${SIG%.sig}.p7" ;;
    *)     DEFAULT_P7="${SIG}.p7" ;;
esac
CHAIN_SIG="${WC_CHAIN_SIG:-$DEFAULT_P7}"

if [ ! -f "$CHAIN_SIG" ]; then
    finish 0 "OK: pinned-key signature valid$KEYNOTE; chain unverified (no PKCS#7 at $CHAIN_SIG)"
fi
if [ ! -f "$CHAIN_CA" ]; then
    finish 0 "OK: pinned-key signature valid$KEYNOTE; chain unverified (no pinned CA at $CHAIN_CA)"
fi

# CLOCK_PROBE is a command line in one string, so it is split into words on purpose. "yes" and
# "NTPSynchronized=yes" both count. Everything else, also an error, means that the clock is not trusted, which
# only leaves out the chain. A clock battery is no proof of the right time.
clock_is_trusted() {
    local out
    # wc-time knows best: it also accepts the time an owner confirmed. An old "synchronized" flag of the
    # kernel does not count when it is gone.
    if [ -z "${WC_CLOCK_PROBE+x}" ] && [ -x /usr/local/sbin/wc-time ]; then
        /usr/local/sbin/wc-time ready >/dev/null 2>&1
        return $?
    fi
    # shellcheck disable=SC2086
    out="$($CLOCK_PROBE 2>/dev/null)" || return 1
    out="${out#*=}"
    case "$(printf '%s' "$out" | tr '[:upper:]' '[:lower:]')" in
        yes|true|1) return 0 ;;
    esac
    return 1
}

if ! clock_is_trusted; then
    finish 0 "OK: pinned-key signature valid$KEYNOTE; chain unverified (no trusted clock)"
fi

SIGNER_PEM="$(mktemp -t wc-signer.XXXXXX 2>/dev/null || echo /tmp/wc-signer.$$)"
if ! openssl cms -verify -inform DER -in "$CHAIN_SIG" \
        -content "$ARTIFACT" -binary \
        -CAfile "$CHAIN_CA" -purpose any \
        -signer "$SIGNER_PEM" -out /dev/null >"$ERRLOG" 2>&1; then
    finish 6 "FAIL: chain did not verify against $CHAIN_CA (clock is trusted, so this is fatal)"
fi

SUBJECT="$(openssl x509 -in "$SIGNER_PEM" -noout -subject 2>/dev/null | sed 's/^subject= *//')"
finish 0 "OK: pinned-key signature valid$KEYNOTE; chain verified (${SUBJECT:-unknown signer})"
