#!/bin/bash
# Deploy origin/master on PythonAnywhere. Installed as ~/bin/pa_deploy.sh and
# tied to one SSH key (command="..." in authorized_keys), so that key can only:
#
#   check           report what a deploy would do; changes no code or data
#   stats           response times, errors and database sizes from the logs;
#                   read-only, counts and page paths only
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
    # A reload can take a while to answer (2026-12-22: 000 six times, then 200
    # in 3-6 s): wait longer, and say how long each try took and why it failed.
    # Exit 7 is "could not connect" from this server, before the site is even
    # asked (2026-12-22: ten times in 2 ms while the site answered from
    # outside): three of those in a row means this server cannot check it.
    local refused=0
    for i in 1 2 3 4 5 6 7 8 9 10; do
        code="$(curl -s -L -o /dev/null -m 30 -w '%{http_code} %{time_total}s' "$URL")" || code="$code (curl exit $?)"
        say "HTTP $code"
        if [ "${code%% *}" = 200 ]; then ok=1; break; fi
        case "$code" in *"curl exit 7)") refused=$((refused + 1)) ;; *) refused=0 ;; esac
        [ "$refused" -lt 3 ] || break
        sleep 5
    done
    if [ "$ok" != 1 ] && [ "$refused" -ge 3 ]; then
        trap - ERR
        git rev-parse HEAD > "$STATE"
        say "DEPLOYED, SITE NOT CHECKED: this server cannot connect to $URL; check it from outside."
        exit 3
    fi
    [ "$ok" = 1 ] || failed
    git rev-parse HEAD > "$STATE"
    say "DEPLOY OK: $(git log -1 --format='%h %s')"
}

# Read-only: how fast the site answers, from the host's own logs, plus the
# database and the folders that grow. Only counts, times and page paths
# (query strings and numbers taken out); no addresses, no message text.
LOGS="/var/log/scentory.eu.pythonanywhere.com"
RT='{t=0; for(i=NF;i>0;i--) if($i ~ /^response-time=/){t=substr($i,15)+0; break}}'
PAGE='{p=$7; sub(/\?.*/,"",p); gsub(/[0-9]+/,"N",p)}'
# RequestTiming's lines. PA puts the app's stderr in the server log (2026-12-22),
# so both logs are read; matched by shape, whatever the host puts in front.
TIMING=' timing (GET|POST|HEAD|PUT|PATCH|DELETE|OPTIONS) /'
timing_lines() { cat "$LOGS".server.log "$LOGS".error.log 2>/dev/null | grep -E "$TIMING"; }

do_stats() {
    trap - ERR
    set +e +o pipefail
    local here
    step "requests by day (static files left out)"
    zcat -f "$LOGS".access.log* 2>/dev/null | grep -v '"GET /static/' \
        | awk "$RT"'{d=substr($4,2,11); n[d]++; s[d]+=t; if(t>1)k[d]++; if(t>5)v[d]++}
            END{for(d in n) printf "%s  n=%6d  avg=%5.2fs  >1s=%3d%%  >5s=%5d\n", d, n[d], s[d]/n[d], 100*k[d]/n[d], v[d]}' \
        | sort -t/ -k3,3n -k2,2M -k1,1n | tail -n 21

    step "by hour, last two days"
    zcat -f "$LOGS".access.log* 2>/dev/null | grep -v '"GET /static/' \
        | awk "$RT"'{h=substr($4,2,14); n[h]++; s[h]+=t; if(t>1)k[h]++}
            END{for(h in n) printf "%s:00  n=%5d  avg=%5.2fs  >1s=%3d%%\n", h, n[h], s[h]/n[h], 100*k[h]/n[h]}' \
        | sort -t/ -k3,3n -k2,2M -k1,1n | tail -n 48

    step "pages by total time, current log"
    grep -v '"GET /static/' "$LOGS".access.log 2>/dev/null \
        | awk "$RT$PAGE"'{m=$6; sub(/"/,"",m); p=m" "p; n[p]++; s[p]+=t; if(t>x[p])x[p]=t}
            END{for(p in n) printf "total %7.1fs  n=%5d  avg %5.2fs  max %6.2fs  %s\n", s[p], n[p], s[p]/n[p], x[p], p}' \
        | sort -k2 -rn | head -n 25

    step "slowest requests, current log"
    grep -v '"GET /static/' "$LOGS".access.log 2>/dev/null \
        | awk "$RT$PAGE"'{m=$6; sub(/"/,"",m); printf "%7.2fs  %s  %s %s  %s\n", t, substr($4,2), m, p, $9}' \
        | sort -rn | head -n 20

    step "static files, current log"
    grep '"GET /static/' "$LOGS".access.log 2>/dev/null \
        | awk "$RT"'{n++; s+=t; if(t>1)k++} END{if(n) printf "n=%d  avg=%.2fs  >1s=%d\n", n, s/n, k}'

    step "error log by day"
    zcat -f "$LOGS".error.log* 2>/dev/null | grep -Ev "$TIMING" \
        | awk '/^20[0-9][0-9]-[0-9][0-9]-[0-9][0-9] /{d=$1; n[d]++}
            /database is locked/{l[d]++} /Traceback/{e[d]++}
            END{for(d in n) printf "%s  lines=%6d  tracebacks=%5d  db-locked=%5d\n", d, n[d], e[d], l[d]}' \
        | sort | tail -n 14

    # The app's own timing lines (stock/middleware.py RequestTiming), in ms.
    # cpu close to total: computing. cpu far below total: waiting - the disk,
    # a lock, the network, or a host too busy to give the worker its turn.
    step "app timing, current logs (avg ms)"
    timing_lines \
        | awk '{split($(NF-3),a,"="); split($(NF-2),b,"="); split($(NF-1),c,"="); n++; t+=a[2]; u+=b[2]; d+=c[2]; if(a[2]>1000)k++}
            END{if(n) printf "n=%d  total=%d  cpu=%d  db=%d  wait=%d  >1s=%d%%\n", n, t/n, u/n, d/n, (t-u)/n, 100*k/n; else print "no timing lines yet"}'
    step "app timing by page (avg ms)"
    timing_lines \
        | awk '{p=$(NF-6)" "$(NF-5); split($(NF-3),a,"="); split($(NF-2),b,"="); split($(NF-1),c,"="); split($NF,q,"=");
                n[p]++; T[p]+=a[2]; U[p]+=b[2]; D[p]+=c[2]; Q[p]+=q[2]}
            END{for(p in n) printf "sum %8d  n=%5d  total=%6d cpu=%6d db=%6d q=%4d  %s\n", T[p], n[p], T[p]/n[p], U[p]/n[p], D[p]/n[p], Q[p]/n[p], p}' \
        | sort -k2 -rn | head -n 25
    step "app timing, slowest requests"
    timing_lines \
        | awk '{split($(NF-3),a,"="); print a[2], $0}' | sort -rn | head -n 15 | cut -d' ' -f2-

    step "server log by day (worker starts, harakiri, memory)"
    zcat -f "$LOGS".server.log* 2>/dev/null | grep -Ev "$TIMING" \
        | awk '/^20[0-9][0-9]-[0-9][0-9]-[0-9][0-9] /{d=$1; n[d]++}
            /spawned uWSGI worker|respawned/{w[d]++} /HARAKIRI|harakiri/{h[d]++} /MEMORY|memory/{m[d]++}
            END{for(d in n) printf "%s  lines=%6d  worker-starts=%4d  harakiri=%4d  memory=%4d\n", d, n[d], w[d], h[d], m[d]}' \
        | sort | tail -n 14

    step "database and folders"
    cd "$APP" || return 1
    ls -l db.sqlite3* 2>/dev/null | awk '{printf "%10d  %s\n", $5, $9}'
    "$PY" - <<'PYEOF'
import sqlite3
from datetime import datetime, timezone
c = sqlite3.connect('file:db.sqlite3?mode=ro', uri=True, timeout=5)
print('journal_mode', c.execute('pragma journal_mode').fetchone()[0])
now = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
print('django_session', c.execute('select count(*) from django_session').fetchone()[0],
      'expired', c.execute('select count(*) from django_session where expire_date < ?', (now,)).fetchone()[0])
for table in ('stock_errorlog', 'stock_saleorder', 'stock_sale', 'stock_purchase', 'stock_product'):
    print(table, c.execute(f'select count(*) from {table}').fetchone()[0])
# How fast this host computes and reads the database file (same disk as the
# site): wall far above cpu on the loop means the host is short of CPU.
import time
w, u = time.perf_counter(), time.process_time()
sum(i * i for i in range(2_000_000))
print('probe cpu loop: wall %.0f ms, cpu %.0f ms' % ((time.perf_counter() - w) * 1000, (time.process_time() - u) * 1000))
w = time.perf_counter()
for _ in range(20):
    con = sqlite3.connect('file:db.sqlite3?mode=ro', uri=True, timeout=5)
    con.execute('select count(*) from stock_product').fetchone()
    con.close()
print('probe sqlite: 20 x open + read + close %.0f ms' % ((time.perf_counter() - w) * 1000))
PYEOF
    for here in cache backups media staticfiles; do
        [ -d "$here" ] && say "$here: $(find "$here" -type f | wc -l) files, $(du -sh "$here" | cut -f1)"
    done

    step "deploys (checkout moves)"
    git reflog -n 12 --date=iso --format='%gd  %h %s'
    say "STATS OK"
}

main() {
    export GIT_TERMINAL_PROMPT=0 PYTHONIOENCODING=utf-8
    trap failed ERR
    local -a args=("$@")
    # Through the restricted key the request arrives here, never as a command.
    if [ -n "${SSH_ORIGINAL_COMMAND+x}" ]; then read -r -a args <<< "$SSH_ORIGINAL_COMMAND" || true; fi
    if [ "${#args[@]}" = 1 ] && [ "${args[0]}" = check ]; then
        do_check
    elif [ "${#args[@]}" = 1 ] && [ "${args[0]}" = stats ]; then
        do_stats
    elif [ "${#args[@]}" = 2 ] && [ "${args[0]}" = deploy ] && [[ "${args[1]}" =~ ^[0-9a-f]{7,40}$ ]]; then
        do_deploy "${args[1]}"
    else
        say "REFUSED: only 'check', 'stats' or 'deploy <sha>'"
        exit 2
    fi
}

main "$@"
exit
