"use strict";
{
    const meta = document.querySelector('meta[name="backoffice-theme"]');
    const mode = meta ? meta.content : "auto";
    if (mode === "light" || mode === "dark" || mode === "auto") {
        document.documentElement.dataset.theme = mode;
        localStorage.setItem("theme", mode);
    }
}
