"use strict";
(function () {
    var IMAGES_TIP = "Add up to 10 photos; the primary one is shown first.";
    var TIPS = [
        {
            field: "slug",
            key: "product.slug",
            text: "Preview generated from the product name; saved automatically.",
        },
        {
            field: "hsn_code",
            key: "product.hsn_code",
            text: "HSN code classifies this product for GST. Leave blank unless your tax regime uses it.",
        },
        {
            field: "tax_code",
            key: "product.tax_code",
            text: "Tax code classifies this product for tax. Leave blank unless your tax regime uses it.",
        },
        {
            field: "price",
            key: "product.price",
            text: "Selling price; variant prices override it when variants exist.",
        },
        {
            field: "stock",
            key: "product.stock",
            text: "Stock changes through the inventory ledger; use Adjust stock from the product list, or edit variant rows.",
        },
        {
            field: "size",
            key: "product.size",
            text: "Display size shown to customers (for example 50 or 100).",
        },
        {
            field: "weight_grams",
            key: "product.weight_grams",
            text: "Parcel weight in grams; leave blank to use the default shipping weight.",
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
        var heading = document.getElementById("images-heading");
        if (heading && !hasTip(heading, "product.images")) {
            heading.appendChild(document.createTextNode(" "));
            heading.appendChild(createTip("product.images", IMAGES_TIP));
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
