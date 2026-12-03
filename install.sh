#!/bin/sh
set -eu

project_root=$(CDPATH='' cd "$(dirname "$0")" && pwd -P)
launcher=$project_root/start.sh
if [ ! -x "$launcher" ]; then
    printf 'Launcher is not executable: %s\n' "$launcher" >&2
    exit 1
fi

bin_dir=${HOME:?}/.local/bin
link=$bin_dir/clive
mkdir -p "$bin_dir"
if [ -L "$link" ]; then
    if [ "$(readlink "$link")" != "$launcher" ]; then
        printf 'Refusing to replace existing symlink: %s\n' "$link" >&2
        exit 1
    fi
elif [ -e "$link" ]; then
    printf 'Refusing to replace existing file: %s\n' "$link" >&2
    exit 1
else
    ln -s "$launcher" "$link"
fi

printf 'Clive launcher: %s\n' "$link"
case :$PATH: in
    *:"$bin_dir":*) ;;
    *) printf 'Add %s to PATH to run clive from anywhere.\n' "$bin_dir" ;;
esac
