"use strict";
(function () {
    var STORAGE_KEY = "backoffice-tooltip-dismissed";
    var DISMISS_URL = "/admin/preferences/tooltip-dismissed/";
    var HIDE_DELAY_MS = 150;

    // [selector, tooltip key, tooltip text]: annotations for ambiguous admin controls.
    var BUTTON_TIPS = [
        ['.submit-row input[name="_save"]', "btn.save", "Save your changes."],
        [
            '.submit-row input[name="_continue"]',
            "btn.continue",
            "Save and keep editing this page.",
        ],
        [
            '.submit-row input[name="_addanother"]',
            "btn.addanother",
            "Save and create another one.",
        ],
        ['.object-tools a.addlink', "btn.addlink", "Create a new item."],
        [
            "a.deletelink",
            "btn.delete",
            "Delete this item. You will be asked to confirm.",
        ],
        ["#changelist-search input[type=submit]", "btn.search", "Search the list."],
        [
            "#changelist-form .actions button[type=submit], #changelist-form .actions input[type=submit]",
            "btn.bulk",
            "Run the chosen bulk action on the selected rows.",
        ],
        [
            "#result_list thead th .text a",
            "btn.sort",
            "Click a column heading to sort.",
        ],
        [".paginator a", "btn.paginate", "Go to another page."],
        ["a.historylink", "btn.history", "See the change history."],
    ];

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
    var activeTrigger = null;
    var activeKey = "";
    var activeText = "";

    function removePopover() {
        if (popover && popover.parentNode) {
            popover.parentNode.removeChild(popover);
        }
        popover = null;
        popoverHovered = false;
        activeTrigger = null;
        activeKey = "";
        activeText = "";
    }

    function hidePopover() {
        if (hideTimer) {
            window.clearTimeout(hideTimer);
            hideTimer = null;
        }
        removePopover();
    }

    function pointerInPopover() {
        if (!popover) {
            return false;
        }
        if (popoverHovered) {
            return true;
        }
        try {
            return popover.matches(":hover");
        } catch (err) {
            return false;
        }
    }

    function focusInPopover() {
        return !!(
            popover &&
            document.activeElement &&
            popover.contains(document.activeElement)
        );
    }

    function scheduleHide() {
        if (hideTimer) {
            window.clearTimeout(hideTimer);
        }
        hideTimer = window.setTimeout(function () {
            hideTimer = null;
            if (pointerInPopover() || focusInPopover()) {
                return;
            }
            hidePopover();
        }, HIDE_DELAY_MS);
    }

    function dismiss(key, trigger) {
        rememberLocally(key);
        hidePopover();
        if (
            trigger &&
            trigger.classList &&
            trigger.classList.contains("bo-tip") &&
            trigger.parentNode
        ) {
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
            if (hideTimer) {
                window.clearTimeout(hideTimer);
                hideTimer = null;
            }
            popoverHovered = true;
        });
        pop.addEventListener("mouseleave", function () {
            popoverHovered = false;
            scheduleHide();
        });

        document.body.appendChild(pop);
        positionPopover(pop, trigger);
        popover = pop;
        popoverHovered = false;
        activeTrigger = trigger;
        activeKey = key;
        activeText = text;
    }

    function visibleText(el) {
        var text = el.value || el.textContent || "";
        return text.trim();
    }

    function annotateElement(el, key, text) {
        if (el.hasAttribute("data-bo-tip-key") || el.classList.contains("bo-tip")) {
            return;
        }
        if (!visibleText(el)) {
            return;
        }
        el.setAttribute("data-bo-tip-key", key);
        el.setAttribute("data-bo-tip", text);
    }

    function annotate(root) {
        try {
            if (!root || !root.querySelectorAll) {
                return;
            }
            for (var i = 0; i < BUTTON_TIPS.length; i += 1) {
                var nodes = root.querySelectorAll(BUTTON_TIPS[i][0]);
                for (var j = 0; j < nodes.length; j += 1) {
                    annotateElement(nodes[j], BUTTON_TIPS[i][1], BUTTON_TIPS[i][2]);
                }
            }
        } catch (err) {
            /* annotation is optional */
        }
    }

    function annotateTarget(node) {
        if (!node || node.nodeType !== 1 || !node.closest) {
            return;
        }
        try {
            for (var i = 0; i < BUTTON_TIPS.length; i += 1) {
                var el = node.closest(BUTTON_TIPS[i][0]);
                if (el) {
                    annotateElement(el, BUTTON_TIPS[i][1], BUTTON_TIPS[i][2]);
                }
            }
        } catch (err) {
            /* annotation is optional */
        }
    }

    function findTip(node) {
        if (!node || node.nodeType !== 1 || !node.closest) {
            return null;
        }
        annotateTarget(node);
        return node.closest("[data-bo-tip-key]");
    }

    function openFromEvent(event) {
        try {
            var tip = findTip(event.target);
            if (!tip) {
                return;
            }
            var key = tip.getAttribute("data-bo-tip-key");
            var text = tip.getAttribute("data-bo-tip") || "";
            if (!key) {
                return;
            }
            if (wasDismissed(key)) {
                if (tip.classList.contains("bo-tip") && tip.parentNode) {
                    tip.parentNode.removeChild(tip);
                }
                return;
            }
            if (activeTrigger === tip && popover) {
                return;
            }
            showPopover(tip, key, text);
        } catch (err) {
            /* never throw from an event handler */
        }
    }

    function closeFromEvent(event) {
        try {
            if (!activeTrigger) {
                return;
            }
            var related = event.relatedTarget;
            if (related && related.nodeType === 1) {
                if (activeTrigger.contains(related)) {
                    return;
                }
                if (popover && popover.contains(related)) {
                    return;
                }
            }
            var target = event.target;
            var tip =
                target && target.closest
                    ? target.closest("[data-bo-tip-key]")
                    : null;
            if (tip && tip !== activeTrigger) {
                return;
            }
            scheduleHide();
        } catch (err) {
            /* never throw from an event handler */
        }
    }

    function init() {
        try {
            annotate(document);
            document.addEventListener("mouseover", openFromEvent);
            document.addEventListener("focusin", openFromEvent);
            document.addEventListener("mouseout", closeFromEvent);
            document.addEventListener("focusout", closeFromEvent);
            document.addEventListener("click", function (event) {
                try {
                    var target = event.target;
                    var tip =
                        target && target.closest
                            ? target.closest(".bo-tip[data-bo-tip-key]")
                            : null;
                    if (!tip) {
                        return;
                    }
                    event.preventDefault();
                    openFromEvent(event);
                } catch (err) {
                    /* never throw from an event handler */
                }
            });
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
