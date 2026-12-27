"use strict";
(function () {
    var STORAGE_KEY = "backoffice-tooltip-dismissed";
    var DISMISS_URL = "/admin/preferences/tooltip-dismissed/";

    function readLocal() {
        try {
            var raw = window.localStorage.getItem(STORAGE_KEY);
            var parsed = raw ? JSON.parse(raw) : [];
            return Array.isArray(parsed) ? parsed : [];
        } catch (err) {
            return [];
        }
    }

    function rememberLocally(key) {
        try {
            var keys = readLocal();
            if (keys.indexOf(key) === -1) {
                keys.push(key);
            }
            window.localStorage.setItem(STORAGE_KEY, JSON.stringify(keys));
        } catch (err) {
            /* storage unavailable: dismissal still applies for this page */
        }
    }

    function wasDismissed(key) {
        return readLocal().indexOf(key) !== -1;
    }

    function readCookie(name) {
        var parts = "; " + document.cookie;
        var index = parts.indexOf("; " + name + "=");
        if (index === -1) {
            return "";
        }
        return decodeURIComponent(parts.slice(index + name.length + 2).split(";")[0]);
    }

    var popover = null;
    var popoverHovered = false;
    var hideTimer = null;

    function removePopover() {
        if (popover && popover.parentNode) {
            popover.parentNode.removeChild(popover);
        }
        popover = null;
        popoverHovered = false;
    }

    function hidePopover() {
        if (hideTimer) {
            window.clearTimeout(hideTimer);
            hideTimer = null;
        }
        removePopover();
    }

    function scheduleHide() {
        if (hideTimer) {
            window.clearTimeout(hideTimer);
        }
        hideTimer = window.setTimeout(function () {
            if (!popoverHovered) {
                hidePopover();
            }
        }, 150);
    }

    function dismiss(key, trigger) {
        rememberLocally(key);
        hidePopover();
        if (trigger && trigger.parentNode) {
            trigger.parentNode.removeChild(trigger);
        }
        try {
            if (typeof window.fetch !== "function") {
                return;
            }
            var headers = { "Content-Type": "application/json" };
            var token = readCookie("csrftoken");
            if (token) {
                headers["X-CSRFToken"] = token;
            }
            window
                .fetch(DISMISS_URL, {
                    method: "POST",
                    credentials: "same-origin",
                    headers: headers,
                    body: JSON.stringify({ key: key }),
                })
                .catch(function () {
                    /* localStorage already remembers the dismissal */
                });
        } catch (err) {
            /* network or storage failure must never break the admin page */
        }
    }

    function positionPopover(pop, trigger) {
        var rect = trigger.getBoundingClientRect();
        var width = 280;
        var left = Math.max(8, Math.min(rect.left, window.innerWidth - width - 8));
        pop.style.left = left + "px";
        pop.style.top = Math.max(8, rect.bottom + 6) + "px";
    }

    function showPopover(trigger, key, text) {
        hidePopover();
        var pop = document.createElement("div");
        pop.className = "bo-tip-popover";
        pop.setAttribute("role", "tooltip");

        var body = document.createElement("span");
        body.className = "bo-tip-text";
        body.textContent = text;

        var close = document.createElement("button");
        close.type = "button";
        close.className = "bo-tip-close";
        close.setAttribute("aria-label", "Dismiss tip");
        close.textContent = "\u00d7";
        close.addEventListener("click", function (event) {
            event.preventDefault();
            event.stopPropagation();
            dismiss(key, trigger);
        });

        pop.appendChild(body);
        pop.appendChild(close);
        pop.addEventListener("mouseenter", function () {
            popoverHovered = true;
        });
        pop.addEventListener("mouseleave", scheduleHide);

        document.body.appendChild(pop);
        positionPopover(pop, trigger);
        popover = pop;
        popoverHovered = true;
    }

    function setupTip(tip) {
        var key = tip.getAttribute("data-bo-tip-key");
        var text = tip.getAttribute("data-bo-tip") || "";
        if (!key || wasDismissed(key)) {
            if (tip.parentNode) {
                tip.parentNode.removeChild(tip);
            }
            return;
        }
        function open() {
            try {
                showPopover(tip, key, text);
            } catch (err) {
                /* never throw from an event handler */
            }
        }
        tip.addEventListener("mouseenter", open);
        tip.addEventListener("focus", open);
        tip.addEventListener("click", function (event) {
            event.preventDefault();
            open();
        });
        tip.addEventListener("mouseleave", scheduleHide);
        tip.addEventListener("blur", scheduleHide);
    }

    function init() {
        try {
            var tips = document.querySelectorAll(".bo-tip[data-bo-tip-key]");
            for (var i = 0; i < tips.length; i += 1) {
                setupTip(tips[i]);
            }
            document.addEventListener("keydown", function (event) {
                if (event.key === "Escape") {
                    hidePopover();
                }
            });
        } catch (err) {
            /* leave the page usable if tips cannot initialise */
        }
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
