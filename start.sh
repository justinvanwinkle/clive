#!/bin/sh
set -eu

source=$0
while [ -L "$source" ]; do
    directory=$(CDPATH='' cd "$(dirname "$source")" && pwd -P)
    target=$(readlink "$source")
    case $target in
        /*) source=$target ;;
        *) source=$directory/$target ;;
    esac
done
project_root=$(CDPATH='' cd "$(dirname "$source")" && pwd -P)

minimum=$(
    sed -n 's/^required-version = ">=\([0-9.]*\)"$/\1/p' \
        "$project_root/pyproject.toml"
)
if [ -z "$minimum" ]; then
    printf '%s\n' 'Cannot read uv required-version from pyproject.toml' >&2
    exit 1
fi
IFS=. read -r required_major required_minor required_patch <<EOF
$minimum
EOF
for part in "$required_major" "$required_minor" "$required_patch"; do
    case $part in
        ''|*[!0-9]*)
            printf 'Invalid uv required-version: %s\n' "$minimum" >&2
            exit 1
            ;;
    esac
done

compatible_uv() {
    output=$("$1" --version 2>/dev/null) || return 1
    case $output in
        'uv '*) version=${output#uv } ;;
        *) return 1 ;;
    esac
    version=${version%% *}
    IFS=. read -r major minor patch <<EOF
$version
EOF
    for part in "$major" "$minor" "$patch"; do
        case $part in
            ''|*[!0-9]*) return 1 ;;
        esac
    done
    [ "$major" -gt "$required_major" ] || {
        [ "$major" -eq "$required_major" ] && {
            [ "$minor" -gt "$required_minor" ] || {
                [ "$minor" -eq "$required_minor" ] &&
                    [ "$patch" -ge "$required_patch" ]
            }
        }
    }
}

private_bin=${HOME:?}/.local/share/clive/bin
private_uv=$private_bin/uv
if uv_bin=$(command -v uv) && compatible_uv "$uv_bin"; then
    :
elif compatible_uv "$private_uv"; then
    uv_bin=$private_uv
else
    if ! command -v curl >/dev/null 2>&1; then
        printf '%s\n' 'curl is required to install uv' >&2
        exit 1
    fi
    installer=$(mktemp "${TMPDIR:-/tmp}/clive-uv.XXXXXX")
    trap 'rm -f "$installer"' 0
    curl --proto '=https' --tlsv1.2 --connect-timeout 10 \
        --max-time 120 -fsSL https://astral.sh/uv/install.sh \
        -o "$installer"
    UV_INSTALL_DIR=$private_bin UV_NO_MODIFY_PATH=1 sh "$installer"
    rm -f "$installer"
    trap - 0
    if ! compatible_uv "$private_uv"; then
        printf 'Installed uv does not meet required-version >=%s\n' \
            "$minimum" >&2
        exit 1
    fi
    uv_bin=$private_uv
fi

exec "$uv_bin" run --project "$project_root" clive "$@"
