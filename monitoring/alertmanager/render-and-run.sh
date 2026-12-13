#!/bin/sh
# Alertmanager v0.27 does not expand env vars in its config (verified
# against the pinned image), so render the template to the /tmp tmpfs at
# startup. awk via ENVIRON + index/substr: no sed replacement escaping
# pitfalls for URLs containing &, #, or /. Empty env renders to a refused
# loopback stub that fails loudly in logs, never silently.
set -eu
umask 077
awk '
  BEGIN {
    url = ENVIRON["ALERTMANAGER_WEBHOOK_URL"]
    if (url == "") url = "http://127.0.0.1:9/disabled"
    token = "__ALERTMANAGER_WEBHOOK_URL__"
  }
  {
    line = $0
    while ((i = index(line, token)) > 0) {
      line = substr(line, 1, i - 1) url substr(line, i + length(token))
    }
    print line
  }' /etc/alertmanager/alertmanager.yml.tmpl > /tmp/alertmanager.yml
exec /bin/alertmanager --config.file=/tmp/alertmanager.yml --storage.path=/alertmanager
