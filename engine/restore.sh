#!/bin/bash
# Restore parts of a MacBackup copy. Needs nothing installed: bash and tar come with macOS, zstd is in tools/ next to this file.
#
#   bash restore.sh                          list the parts
#   bash restore.sh projects/my-app          restore one part into your home folder
#   bash restore.sh projects/my-app /tmp/try restore it somewhere else, to have a look
#   bash restore.sh keys                     every part of a layer: keys, ai, projects, system
#   bash restore.sh all                      everything
#   bash restore.sh kept/projects/my-app.2026-12-31T10-00-00     an older version that was set aside
#
# A part is a main archive, plus <part>+changes.tar.zst with what changed since. In this order: unpack the main archive,
# remove what was deleted since (listed in the manifest of the changes), unpack the changes.
# Files that exist in both places are overwritten; other files in the target folder are left alone.
# If the drive drops off for a moment (a loose cable), the script waits for it and starts the same part again.
{      # bash reads everything up to the last line before it starts: this file is on that drive too
set -u
here="$(cd "$(dirname "$0")" && pwd)" || exit 1
export PATH="/usr/bin:/bin:$here/tools:$PATH" LC_ALL=en_US.UTF-8
want="${1:-}"
target="${2:-$HOME}"
store=archives
case "$target" in /*) ;; *) target="$PWD/$target";; esac
case "$want" in kept/*) store=kept; want="${want#kept/}";; esac
want="${want#archives/}"; want="${want%.tar.zst}"; want="${want%+changes}"; want="${want%/}"
base="$here/$store"
[ -d "$base" ] && exec 9< "$here/restore.sh" || exit 1
cd / || exit 1

# A file that was open when the drive went away can never be read again, even if the drive has already come back.
drive_stayed() { stat -f %z <&9 >/dev/null 2>&1; }
wait_for_drive() {
  local i
  echo "The drive was disconnected. Waiting for it (Ctrl+C to stop)..." >&2
  for ((i = 0; i < 3600; i++)); do
    if [ -d "$base" ] && { exec 9< "$here/restore.sh"; } 2>/dev/null; then return 0; fi
    sleep 1
  done
  echo "The drive did not come back within an hour" >&2
  return 1
}

parts() { cd "$base" && find . -name '*.tar.zst' ! -name '*+changes.tar.zst' ! -name '._*' | sed -e 's|^\./||' -e 's|\.tar\.zst$||' | LC_ALL=C sort; }      # always in a pipe: "cd" stays there

if [ -z "$want" ]; then
  parts | cat
  echo; echo "Restore one of them:  bash \"$here/restore.sh\" <part> [folder]     everything:  bash \"$here/restore.sh\" all"
  exit 0
fi

chosen() {
  parts | while IFS= read -r p; do
    # "part+..." are big files that belong to the part
    case "$p" in
      ("$want"|"$want"/*|"$want"+*) echo "$p";;
      (*) if [ "$want" = all ]; then echo "$p"; fi;;
    esac
  done
}
# Oldest first: should two parts have the same file (the settings were changed at some time), the newer copy wins.
# But a big file ("part+...") always comes after its part, which may have an old copy of it or list it as deleted.
age() {
  local a b
  a="$(stat -f %m "$base/$1.tar.zst" 2>/dev/null || echo 0)"; b="$(stat -f %m "$base/$1+changes.tar.zst" 2>/dev/null || echo 0)"
  echo "$((a > b ? a : b))"
}
by_age() {
  local p a b
  while IFS= read -r p; do
    a="$(age "$p")"; b=0
    case "$p" in *+*) b="$(age "${p%+*}")";; esac
    printf '%s\t%s\n' "$((a > b ? a : b))" "$p"
  done | LC_ALL=C sort -s -n -k1,1 | cut -f2-
}
list="$(chosen | by_age)"
while ! drive_stayed; do wait_for_drive || exit 1; list="$(chosen | by_age)"; done
if [ -z "$list" ]; then echo "No such part: $want (run without arguments to see the list)" >&2; exit 1; fi
command -v zstd >/dev/null || { echo "zstd not found: it should be in $here/tools, or: brew install zstd" >&2; exit 1; }
mkdir -p "$target" && target="$(cd "$target" && pwd)" || exit 1

if [ "$target" = "$HOME" ] && [ -t 0 ]; then
  echo "$list" | sed 's/^/  /' | head -20
  printf 'Restore %s part(s) into %s? Existing files with the same names will be overwritten. [y/N] ' "$(echo "$list" | wc -l | tr -d ' ')" "$target"
  read -r answer
  case "$answer" in y|Y|yes) ;; *) exit 1;; esac
fi

# "._name" files are ordinary files here, not attributes of the next file.
plain=--no-mac-metadata; /usr/bin/tar $plain --version >/dev/null 2>&1 || plain=
unpack() { /usr/bin/tar -xp $plain -f "$1" -C "$target"; }          # in this order: -p switches the attributes on

size() { echo $(($(wc -c < "$1"))); }
remark() { awk -F'\t' -v what="# $2" '$1 == what { print $2; exit }' "$1" 2>/dev/null; }

# Names in the lists have \n, \t and \\ in them; from here on they are separated by NUL.
names() { while IFS= read -r p; do printf '%b\0' "$p"; done; }

# Of the paths on stdin, those that are not behind a link in the target folder: there they would be other people's files,
# perhaps on another disk. The folders of the others become writable.
inside() {
  local p d last=/
  while IFS= read -r -d '' p; do
    p="${p%/}"; d="$p"
    while case "$d" in */*) true;; *) false;; esac; do d="${d%/*}"; [ -L "$target/$d" ] && continue 2; done
    d="${p%/*}"
    if [ "$d" != "$last" ]; then last="$d"; [ ! -d "$target/$d" ] || [ -w "$target/$d" ] || chmod u+w "$target/$d"; fi
    printf '%s\0' "$p"
  done
}

# Paths deleted since the main archive was made; $1 = list, $2 = files or folders.
deleted() {
  awk -F'\t' -v what="$2" '$5 == "x" && $1 !~ /^\// && $1 !~ /(^|\/)\.\.(\/|$)/ && ((what == "folders") == ($1 ~ /\/$/)) { print $1 }' "$1" | names | inside
}

# Folders without files in them, at the paths on stdin.
remove_empty() {
  while IFS= read -r -d '' p; do if [ -d "$target/$p" ] && [ ! -L "$target/$p" ]; then find "$target/$p" -type d -empty -delete; fi; done
}

# A -wal or -journal that the target folder already had next to a database would be replayed into the restored one and
# break it. Only next to databases that really were restored a moment ago (size and date).
drop_old_journals() {
  local p bytes at now
  awk -F'\t' '$5 == "s" { printf "%s\t%d\t%d\n", $1, $2, $3 / 1000000000 }' "$1" | while IFS=$'\t' read -r p bytes at; do
    printf -v p '%b' "$p"
    now="$(stat -f '%z %m' "$target/$p" 2>/dev/null)" || continue
    [ "${now% *}" = "$bytes" ] && [ $((${now#* } - at)) -ge -1 ] && [ $((${now#* } - at)) -le 1 ] || continue
    printf '%s\0' "$p-wal" "$p-shm" "$p-journal"
  done | inside | (cd "$target" && xargs -0 rm -f --)
}

# The changes and their list are replaced one after the other. After a loss of power in between the right list still has .tmp at the
# end; while there is a .part, the changes themselves were not replaced yet. The size alone may be the same by chance.
list_of() {
  local l
  for l in "$1.files.tsv.tmp" "$1.files.tsv"; do
    if [ "$l" = "$1.files.tsv.tmp" ] && [ -e "$1.tar.zst.part" ]; then continue; fi
    if [ "$(remark "$l" "this archive")" = "$(size "$1.tar.zst")" ]; then echo "$l"; return; fi
  done
  echo "note: $1: the list belongs to another version of the changes, some deleted files may come back" >&2
  echo "$1.files.tsv"
}

restore_part() {
  local p="$1" ok=1 changes changed
  unpack "$base/$p.tar.zst" || ok=0
  drop_old_journals "$base/$p.files.tsv"
  changes="$base/$p+changes"
  if [ -f "$changes.tar.zst" ]; then
    changed="$(list_of "$changes")"
    # Changes count from one particular main archive; after an interrupted replacement they may belong to the previous one.
    if [ "$(remark "$changed" "main archive")" = "$(size "$base/$p.tar.zst")" ]; then
      deleted "$changed" files | (cd "$target" && xargs -0 rm -f --) || ok=0
      deleted "$changed" folders | remove_empty
      # a folder that became a file or a link: what is left of it must not be in the way
      awk -F'\t' '$5 ~ /^[fsl]$/ { print $1 }' "$changed" | names | inside | remove_empty
      unpack "$changes.tar.zst" || ok=0
      drop_old_journals "$changed"
    else
      echo "note: $p+changes belongs to an older main archive, which is already replaced by a newer one: skipped"
    fi
  fi
  [ $ok = 1 ]
}

failed=0
while IFS= read -r p; do
  while :; do
    restore_part "$p"; ok=$?
    if drive_stayed; then break; fi
    ok=1; wait_for_drive || break
    echo "once more from the start: $p" >&2
  done
  if [ $ok = 0 ]; then echo "restored  $p"; else echo "PROBLEMS  $p (see the messages above)" >&2; failed=$((failed + 1)); fi
done <<< "$list"
[ $failed = 0 ] || { echo "$failed part(s) with problems" >&2; exit 1; }
exit 0
}
