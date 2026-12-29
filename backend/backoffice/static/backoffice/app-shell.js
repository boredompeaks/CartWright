"use strict";
(function () {
    var HIDE_AFTER_PX = 48;
    var DELTA_PX = 4;
    var lastY = 0;
    var ticking = false;

    function header() {
        return document.getElementById("header");
    }

    function headerHasFocus(el) {
        try {
            return el.matches(":focus-within");
        } catch (err) {
            return false;
        }
    }

    function setHidden(hidden) {
        var el = header();
        if (!el) {
            return;
        }
        if (hidden && headerHasFocus(el)) {
            hidden = false;
        }
        el.classList.toggle("bo-header-hidden", !!hidden);
    }

    function show() {
        setHidden(false);
    }

    function onScroll() {
        if (ticking) {
            return;
        }
        ticking = true;
        window.requestAnimationFrame(function () {
            ticking = false;
            try {
                var y =
                    window.pageYOffset ||
                    document.documentElement.scrollTop ||
                    0;
                if (y <= HIDE_AFTER_PX) {
                    show();
                    lastY = y;
                    return;
                }
                if (y > lastY + DELTA_PX) {
                    setHidden(true);
                } else if (y < lastY - DELTA_PX) {
                    show();
                }
                lastY = y;
            } catch (err) {
                /* scrolling must never break the page */
            }
        });
    }

    function init() {
        try {
            var el = header();
            if (!el) {
                return;
            }
            lastY = window.pageYOffset || document.documentElement.scrollTop || 0;
            window.addEventListener("scroll", onScroll, { passive: true });
            window.addEventListener("pointermove", show, { passive: true });
            window.addEventListener("touchstart", show, { passive: true });
            el.addEventListener("focusin", show);
        } catch (err) {
            /* leave the header static if the shell cannot initialise */
        }
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
