#!/bin/bash
# Deploy origin/master on PythonAnywhere. Installed as ~/bin/pa_deploy.sh and
# tied to one SSH key (command="..." in authorized_keys), so that key can only:
#
#   check           report what a deploy would do; changes no code or data
#   deploy <sha>    deploy exactly that commit, which must be origin/master
#
# The installed copy is not updated by a deploy: reinstall it after editing
# (docs/DEPLOY.md).
set -Eeuo pipefail

APP="$HOME/InventoryApp"
PY="$HOME/.virtualenvs/inventory/bin/python"
WSGI="/var/www/scentory_eu_pythonanywhere_com_wsgi.py"
URL="https://scentory.eu.pythonanywhere.com/"
STATE="$HOME/.pa_deploy_last"      # last commit deployed in full by this script
LOCK="$HOME/.pa_deploy.lock"

STEP="starting"
CHANGED=0

say()  { printf '%s\n' "$*"; }
step() { STEP="$1"; say "== $1"; }
stop() { trap - ERR; say "STOPPED: $*"; exit 1; }

failed() {
    trap - ERR
    say "FAILED at: $STEP"
    if [ "$CHANGED" = 1 ]; then
        say "The code (and maybe the database) was already updated; the site was NOT confirmed healthy."
    else
        say "No code or data was changed."
    fi
    exit 1
}

preflight() {
    step "preflight"
    [ -x "$PY" ] || stop "python not found: $PY"
    [ -w "$WSGI" ] || stop "WSGI file not found or not writable: $WSGI (present: $(ls /var/www/*_wsgi.py 2>/dev/null | tr '\n' ' ' || true))"
    cd "$APP"
    [ "$(git symbolic-ref --short -q HEAD || true)" = master ] || stop "the checkout is not on master"
    git fetch --quiet origin
    say "deployed: $(git log -1 --format='%h %s' HEAD)"
    say "target:   $(git log -1 --format='%h %s' origin/master)"
    local dirty
    dirty="$(git status --porcelain --untracked-files=no)"
    [ -z "$dirty" ] || { say "locally modified files:"; say "$dirty"; }
    if [ -n "$(git log --oneline origin/master..HEAD)" ]; then
        git log --oneline origin/master..HEAD
        stop "this checkout has the commits above, which are not on GitHub"
    fi
}

# True when a path changed since the last full deploy, or when that is unknown
# (first run, or a deploy that failed half way).
changed_since_last() {
    local last=""
    [ ! -f "$STATE" ] || last="$(cat "$STATE")"
    [ -n "$last" ] && git cat-file -e "$last^{commit}" 2>/dev/null || return 0
    ! git diff --quiet "$last" origin/master -- "$@"
}

do_check() {
    preflight
    say "commits to deploy: $(git rev-list --count HEAD..origin/master)"
    git log --oneline -n 30 HEAD..origin/master
    say "new migrations:"
    git diff --name-only --diff-filter=A HEAD origin/master -- '*/migrations/*.py'
    if changed_since_last requirements.txt; then say "pip install: yes"; else say "pip install: no"; fi
    if changed_since_last '*/static/*'; then say "collectstatic: yes"; else say "collectstatic: no"; fi
    say "CHECK OK"
}

do_deploy() {
    local want="$1" pip=0 static=0 code="" ok=0 i
    exec 9>"$LOCK"
    flock -n 9 || stop "another deploy is running"
    preflight
    [[ "$(git rev-parse origin/master)" == "$want"* ]] || stop "origin/master is not $want; someone pushed since it was tested"
    if changed_since_last requirements.txt; then pip=1; fi
    if changed_since_last '*/static/*'; then static=1; fi

    step "backup"
    "$PY" manage.py backup_db
    step "update code"
    git merge --ff-only --quiet origin/master
    CHANGED=1
    if [ "$pip" = 1 ]; then step "pip install"; "$PY" -m pip install --quiet -r requirements.txt; fi
    step "check"
    "$PY" manage.py check
    step "migrate"
    "$PY" manage.py migrate --noinput
    if [ "$static" = 1 ]; then step "collectstatic"; "$PY" manage.py collectstatic --noinput | tail -n 1; fi

    step "reload"
    touch "$WSGI"
    step "site answers"
    sleep 5
    for i in 1 2 3 4 5 6; do
        code="$(curl -s -L -o /dev/null -m 30 -w '%{http_code}' "$URL" || true)"
        say "HTTP $code"
        if [ "$code" = 200 ]; then ok=1; break; fi
        sleep 5
    done
    [ "$ok" = 1 ] || failed
    git rev-parse HEAD > "$STATE"
    say "DEPLOY OK: $(git log -1 --format='%h %s')"
}

main() {
    export GIT_TERMINAL_PROMPT=0 PYTHONIOENCODING=utf-8
    trap failed ERR
    local -a args=("$@")
    # Through the restricted key the request arrives here, never as a command.
    if [ -n "${SSH_ORIGINAL_COMMAND+x}" ]; then read -r -a args <<< "$SSH_ORIGINAL_COMMAND" || true; fi
    if [ "${#args[@]}" = 1 ] && [ "${args[0]}" = check ]; then
        do_check
    elif [ "${#args[@]}" = 2 ] && [ "${args[0]}" = deploy ] && [[ "${args[1]}" =~ ^[0-9a-f]{7,40}$ ]]; then
        do_deploy "${args[1]}"
    else
        say "REFUSED: only 'check' or 'deploy <sha>'"
        exit 2
    fi
}

main "$@"
exit
