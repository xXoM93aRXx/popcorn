/** @odoo-module **/

import { _t } from "@web/core/l10n/translation";
import { rpc } from "@web/core/network/rpc";
import { renderToElement } from "@web/core/utils/render";
import publicWidget from "@web/legacy/js/public/public_widget";

publicWidget.registry.PopcornYearReview = publicWidget.Widget.extend({
    selector: "#wrapwrap",
    events: {
        "click .o_popcorn_year_review_replay": "_onReplay",
        "click .o_popcorn_year_review_close": "_onClose",
        "click .o_popcorn_year_review_previous": "_onPrevious",
        "click .o_popcorn_year_review_next": "_onNext",
        "click .o_popcorn_year_review_pick_photo": "_onPickPhoto",
        "change .o_popcorn_year_review_report_options input[type=file]": "_onPhotoSelected",
        "submit .o_popcorn_year_review_report_options": "_onReportSubmit",
    },

    async start() {
        await this._super(...arguments);
        this.reviewRoot = this.el.querySelector(".o_popcorn_year_review_root");
        if (this.reviewRoot) {
            await this._loadReview(false);
        }
    },

    async _onReplay(event) {
        await this._loadReview(true, event.currentTarget);
    },

    async _loadReview(replay, trigger = null) {
        if (!this.reviewRoot || this.loadingReview || this.review) {
            return;
        }
        this.loadingReview = true;
        if (trigger) {
            trigger.disabled = true;
        }
        try {
            const review = await rpc("/popcorn/year-review/get", { replay });
            if (this.isDestroyed()) {
                return;
            }
            this.el.querySelector(".o_popcorn_year_review_replay")?.classList.toggle("d-none", !review.available);
            if (review.show && review.steps.length) {
                this._openReview(review, trigger);
            }
        } finally {
            this.loadingReview = false;
            if (trigger) {
                trigger.disabled = false;
            }
        }
    },

    _openReview(review, trigger) {
        this.review = review;
        this.replayTrigger = trigger;
        this.stepIndex = 0;
        this.reviewRoot.appendChild(renderToElement("popcorn.YearReview", { review }));
        this.keydownHandler = this._onKeydown.bind(this);
        document.addEventListener("keydown", this.keydownHandler);
        document.body.classList.add("o_popcorn_year_review_open");
        this._showStep(0);
        this.el.querySelector(".o_popcorn_year_review_close").focus();
        if (review.progress_review_id) {
            rpc("/popcorn/year-review/opened", { review_id: review.progress_review_id }).catch(() => {});
        }
    },

    destroy() {
        this.cancelCountUp?.();
        if (this.keydownHandler) {
            document.removeEventListener("keydown", this.keydownHandler);
        }
        document.body.classList.remove("o_popcorn_year_review_open");
        return this._super(...arguments);
    },

    _showStep(index) {
        const steps = [...this.el.querySelectorAll(".o_popcorn_year_review_step")];
        const previousIndex = this.stepIndex;
        this.stepIndex = Math.max(0, Math.min(index, steps.length - 1));
        const direction = this.stepIndex < previousIndex ? "backward" : "forward";
        steps.forEach((step, stepIndex) => {
            const isCurrent = stepIndex === this.stepIndex;
            step.classList.toggle("is-active", isCurrent);
            step.classList.toggle("is-forward", isCurrent && direction === "forward");
            step.classList.toggle("is-backward", isCurrent && direction === "backward");
            step.setAttribute("aria-hidden", String(!isCurrent));
        });
        this.el.querySelector(".o_popcorn_year_review_previous").disabled = this.stepIndex === 0;
        const isLast = this.stepIndex === steps.length - 1;
        this.el.querySelector(".o_popcorn_year_review_next").classList.toggle("d-none", isLast);
        this.el.querySelector(".o_popcorn_year_review_actions").classList.toggle("has-report-options", isLast);
        this.el.querySelector(".o_popcorn_year_review_report_options").classList.toggle("d-none", !isLast);
        this.cancelCountUp?.();
        this.cancelCountUp = window.popcornYearReviewCountUp(steps[this.stepIndex]);
    },

    _onPrevious() {
        if (this.stepIndex === 0) {
            return;
        }
        this._showStep(this.stepIndex - 1);
    },

    _onNext() {
        if (this.stepIndex === this.review.steps.length - 1) {
            return;
        }
        this._showStep(this.stepIndex + 1);
    },

    _onPickPhoto() {
        this.reviewRoot.querySelector('input[name="photo"]').click();
    },

    async _onPhotoSelected(event) {
        const input = event.currentTarget;
        const file = input.files[0];
        if (!file) {
            return;
        }
        this.preparingPhoto = true;
        this._setReportStatus(_t("Preparing photo…"), true);
        await new Promise((resolve) => requestAnimationFrame(() => requestAnimationFrame(resolve)));
        try {
            await this._resizePhoto(input, file);
            if (input.files[0].size > 8 * 1024 * 1024) {
                input.value = "";
                this._setReportStatus(_t("This photo is too large. Choose a smaller photo or continue without one."));
                return;
            }
        } finally {
            this.preparingPhoto = false;
        }
        input.form.requestSubmit();
    },

    async _resizePhoto(input, file) {
        if (file.size < 256 * 1024 || !window.createImageBitmap || !window.DataTransfer) {
            return;
        }
        let bitmap;
        try {
            bitmap = await createImageBitmap(file);
            const scale = Math.min(1, 900 / Math.max(bitmap.width, bitmap.height));
            const canvas = document.createElement("canvas");
            canvas.width = Math.max(1, Math.round(bitmap.width * scale));
            canvas.height = Math.max(1, Math.round(bitmap.height * scale));
            const context = canvas.getContext("2d", { alpha: false });
            context.fillStyle = "#fff";
            context.fillRect(0, 0, canvas.width, canvas.height);
            context.drawImage(bitmap, 0, 0, canvas.width, canvas.height);
            const blob = await new Promise((resolve) => canvas.toBlob(resolve, "image/jpeg", 0.85));
            if (blob && blob.size < file.size) {
                const replacement = new DataTransfer();
                replacement.items.add(new File([blob], "report-photo.jpg", { type: blob.type }));
                input.files = replacement.files;
            }
        } catch {
            // The server can handle image formats the browser cannot decode.
        } finally {
            bitmap?.close();
        }
    },

    _onReportSubmit(event) {
        if (this.preparingPhoto || this.submittingReport) {
            event.preventDefault();
            return;
        }
        this.submittingReport = true;
        this._setReportStatus(
            event.currentTarget.elements.photo.files.length
                ? _t("Uploading photo and creating your report…")
                : _t("Creating your report…"),
            true,
        );
        const reset = () => {
            this.submittingReport = false;
            this._setReportStatus("");
        };
        window.addEventListener("pageshow", reset, { once: true });
    },

    _setReportStatus(message, busy = false) {
        const status = this.reviewRoot.querySelector(".o_popcorn_year_review_report_status");
        if (!status) {
            return;
        }
        status.textContent = message;
        status.hidden = !message;
        status.classList.toggle("is-busy", busy);
        const form = this.reviewRoot.querySelector(".o_popcorn_year_review_report_options");
        form.setAttribute("aria-busy", String(busy));
        for (const button of form.querySelectorAll("button")) {
            button.disabled = busy;
        }
    },

    _onClose() {
        if (this.preparingPhoto || this.submittingReport) {
            return;
        }
        this.cancelCountUp?.();
        document.removeEventListener("keydown", this.keydownHandler);
        this.keydownHandler = null;
        this.el.querySelector(".o_popcorn_year_review")?.remove();
        document.body.classList.remove("o_popcorn_year_review_open");
        this.review = null;
        this.replayTrigger?.focus();
        this.replayTrigger = null;
    },

    _onKeydown(event) {
        if (this.preparingPhoto || this.submittingReport) {
            return;
        }
        if (event.key === "Escape") {
            this._onClose();
        } else if (event.key === "ArrowLeft") {
            this._onPrevious();
        } else if (event.key === "ArrowRight") {
            this._onNext();
        } else if (event.key === "Tab") {
            const controls = [...this.el.querySelectorAll(
                ".o_popcorn_year_review button:not([disabled]):not(.d-none)"
            )].filter((button) => button.getClientRects().length);
            const firstControl = controls[0];
            const lastControl = controls[controls.length - 1];
            if (event.shiftKey && document.activeElement === firstControl) {
                event.preventDefault();
                lastControl.focus();
            } else if (!event.shiftKey && document.activeElement === lastControl) {
                event.preventDefault();
                firstControl.focus();
            }
        }
    },
});

export default publicWidget.registry.PopcornYearReview;
