"use strict";
(function () {
    var THEME_URL = "/admin/preferences/theme/";
    var VALID = { auto: true, light: true, dark: true };

    function readCookie(name) {
        var parts = "; " + document.cookie;
        var index = parts.indexOf("; " + name + "=");
        if (index === -1) {
            return "";
        }
        return decodeURIComponent(parts.slice(index + name.length + 2).split(";")[0]);
    }

    // The meta tag only renders for signed-in staff, so its absence also marks
    // the anonymous login page (nothing to sync or save there).
    function serverTheme() {
        try {
            var meta = document.querySelector('meta[name="backoffice-theme"]');
            var mode = meta ? meta.content : "";
            return VALID[mode] ? mode : "";
        } catch (err) {
            return "";
        }
    }

    function applyTheme(mode) {
        if (!VALID[mode]) {
            return;
        }
        document.documentElement.dataset.theme = mode;
    }

    function syncFromServer(meta) {
        try {
            var stored = window.localStorage.getItem("theme_server");
            if (stored !== meta) {
                window.localStorage.setItem("theme", meta);
                window.localStorage.setItem("theme_server", meta);
            }
            var chosen = window.localStorage.getItem("theme");
            applyTheme(VALID[chosen] ? chosen : meta);
        } catch (err) {
            applyTheme(meta);
        }
    }

    function postTheme(mode, meta) {
        try {
            if (!meta || typeof window.fetch !== "function") {
                return;
            }
            var headers = { "Content-Type": "application/json" };
            var token = readCookie("csrftoken");
            if (token) {
                headers["X-CSRFToken"] = token;
            }
            window
                .fetch(THEME_URL, {
                    method: "POST",
                    credentials: "same-origin",
                    headers: headers,
                    body: JSON.stringify({ theme: mode }),
                })
                .then(function (response) {
                    if (!response.ok) {
                        return null;
                    }
                    return response.json();
                })
                .then(function (data) {
                    if (data && VALID[data.theme]) {
                        window.localStorage.setItem("theme_server", data.theme);
                    }
                })
                .catch(function () {
                    /* offline: localStorage still carries the choice */
                });
        } catch (err) {
            /* storage or network failure must never break the admin page */
        }
    }

    function init() {
        try {
            var meta = serverTheme();
            if (meta) {
                syncFromServer(meta);
            }
            document.addEventListener("click", function (event) {
                var target = event.target;
                var toggle = target && target.closest ? target.closest(".theme-toggle") : null;
                if (!toggle) {
                    return;
                }
                // Django's own theme toggle updates localStorage first.
                window.setTimeout(function () {
                    try {
                        var mode = window.localStorage.getItem("theme");
                        if (!VALID[mode]) {
                            return;
                        }
                        applyTheme(mode);
                        postTheme(mode, meta);
                    } catch (err) {
                        /* never throw from the toggle handler */
                    }
                }, 0);
            });
        } catch (err) {
            /* leave the page usable if theme sync cannot initialise */
        }
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
