"use strict";
(function () {
    function readSetting(name) {
        var root = document.documentElement;
        var body = document.body;
        if (root && root.getAttribute(name)) {
            return root.getAttribute(name);
        }
        if (body && body.getAttribute(name)) {
            return body.getAttribute(name);
        }
        return "";
    }

    function readMeta(name) {
        var meta = document.querySelector('meta[name="' + name + '"]');
        return meta && meta.getAttribute("content") ? meta.getAttribute("content") : "";
    }

    function isDirty(field) {
        if (field.type === "checkbox" || field.type === "radio") {
            return field.checked !== field.defaultChecked;
        }
        if (field.type === "file") {
            return field.files.length > 0;
        }
        if (field.options) {
            var initial = field.multiple ? -1 : 0;
            var i;
            for (i = 0; i < field.options.length; i += 1) {
                var option = field.options[i];
                if (field.multiple && option.selected !== option.defaultSelected) {
                    return true;
                }
                if (option.defaultSelected) {
                    initial = i;
                }
            }
            return !field.multiple && field.selectedIndex !== initial;
        }
        return field.value !== field.defaultValue;
    }

    // A reload would lose focus, typed input or ticked rows.
    function isBusy() {
        var el = document.activeElement;
        var tag = el ? (el.tagName || "").toUpperCase() : "";
        if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") {
            return true;
        }
        if (el && el.isContentEditable) {
            return true;
        }
        var fields = document.querySelectorAll("input, textarea, select");
        return Array.prototype.some.call(fields, isDirty);
    }

    function start() {
        var url = readSetting("data-revision-url") || readMeta("backoffice-revision-url");
        if (!url) {
            return;
        }
        var initial = readSetting("data-revision") || readMeta("backoffice-revision") || null;
        var seconds = parseInt(
            readSetting("data-poll-seconds") || readMeta("backoffice-poll-seconds"),
            10
        );
        if (!(seconds >= 10)) {
            seconds = 25;
        }
        var baseDelay = seconds * 1000;
        var maxDelay = 120000;
        var delay = baseDelay;

        function schedule() {
            window.setTimeout(tick, delay);
        }

        function tick() {
            if (document.hidden) {
                schedule();
                return;
            }
            try {
                window
                    .fetch(url, {
                        headers: { Accept: "application/json" },
                        credentials: "same-origin",
                    })
                    .then(function (res) {
                        if (!res.ok) {
                            throw new Error("revision poll failed");
                        }
                        return res.json();
                    })
                    .then(function (data) {
                        delay = baseDelay;
                        if (!data || typeof data.rev !== "string") {
                            schedule();
                            return;
                        }
                        if (initial === null || initial === "") {
                            initial = data.rev;
                            schedule();
                            return;
                        }
                        if (data.rev === initial) {
                            schedule();
                            return;
                        }
                        if (isBusy()) {
                            schedule();
                            return;
                        }
                        window.location.reload();
                    })
                    .catch(function () {
                        delay = Math.min(delay * 2, maxDelay);
                        schedule();
                    });
            } catch (err) {
                delay = Math.min(delay * 2, maxDelay);
                schedule();
            }
        }

        schedule();
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", start);
    } else {
        start();
    }
})();
