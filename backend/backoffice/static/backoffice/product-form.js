"use strict";
(function () {
    var TIPS = [
        {
            field: "slug",
            key: "product.slug",
            text: "Preview generated from the product name; saved automatically.",
        },
        {
            field: "hsn_code",
            key: "product.hsn_code",
            text: "HSN code classifies this product for tax. Leave blank unless your tax regime uses it.",
        },
        {
            field: "tax_code",
            key: "product.tax_code",
            text: "Tax code classifies this product for tax. Leave blank unless your tax regime uses it.",
        },
    ];
    var INLINE_TIPS = [
        {
            id: "images-heading",
            key: "product.images",
            text: "Add up to 10 photos to the product image pool; the primary one is shown first. Variants pick their photo from this pool.",
        },
        {
            id: "variants-heading",
            key: "product.variants",
            text: "Variants are the price, stock, size, weight and photo authority — they are what customers buy. Each variant picks one of the product's pool photos.",
        },
    ];

    function slugify(value) {
        var text = String(value || "");
        if (text.normalize) {
            text = text.normalize("NFKD");
        }
        text = text.replace(/[\u0300-\u036f]/g, "");
        text = text.replace(/[^\x00-\x7F]/g, "");
        text = text.toLowerCase();
        text = text.replace(/[^\w\s-]/g, "");
        text = text.replace(/[-\s]+/g, "-");
        return text.replace(/^[-_]+|[-_]+$/g, "");
    }

    function createTip(key, text) {
        var tip = document.createElement("span");
        tip.className = "bo-tip";
        tip.setAttribute("data-bo-tip-key", key);
        tip.setAttribute("data-bo-tip", text);
        tip.setAttribute("tabindex", "0");
        tip.setAttribute("role", "note");
        tip.setAttribute("aria-label", text);
        tip.textContent = "?";
        return tip;
    }

    function hasTip(row, key) {
        return !!row.querySelector('.bo-tip[data-bo-tip-key="' + key + '"]');
    }

    function addTips() {
        var i;
        for (i = 0; i < TIPS.length; i += 1) {
            var spec = TIPS[i];
            var row = document.querySelector(".form-row.field-" + spec.field);
            if (!row || hasTip(row, spec.key)) {
                continue;
            }
            var label = row.querySelector("label");
            var tip = createTip(spec.key, spec.text);
            if (label && label.parentNode) {
                label.parentNode.insertBefore(tip, label.nextSibling);
            } else {
                row.appendChild(tip);
            }
        }
        for (i = 0; i < INLINE_TIPS.length; i += 1) {
            var inline = INLINE_TIPS[i];
            var heading = document.getElementById(inline.id);
            if (heading && !hasTip(heading, inline.key)) {
                heading.appendChild(document.createTextNode(" "));
                heading.appendChild(createTip(inline.key, inline.text));
            }
        }
    }

    function updateSlugPreview() {
        var nameInput = document.getElementById("id_name");
        if (!nameInput) {
            return;
        }
        var preview = (slugify(nameInput.value) || "product").slice(0, 100);
        var rows = document.querySelectorAll(".field-slug");
        var i;
        for (i = 0; i < rows.length; i += 1) {
            var readonly = rows[i].querySelector(".readonly");
            if (readonly) {
                readonly.textContent = preview;
                continue;
            }
            var slugInput = rows[i].querySelector('input[name="slug"]');
            if (slugInput) {
                slugInput.value = preview;
            }
        }
    }

    function init() {
        addTips();
        var nameInput = document.getElementById("id_name");
        if (nameInput) {
            nameInput.addEventListener("input", updateSlugPreview);
        }
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
