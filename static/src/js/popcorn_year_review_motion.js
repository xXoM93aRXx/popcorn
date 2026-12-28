/** @odoo-module ignore **/

window.popcornYearReviewCountUp = function (step) {
    const number = step.querySelector(".o_popcorn_year_review_hero_metric strong");
    const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
    const value = number?.textContent.trim();
    const target = Number(value);
    if (!value || !Number.isFinite(target) || target === 0 || reducedMotion.matches) {
        return;
    }

    const decimals = value.split(".")[1]?.length || 0;
    const delay = step.querySelector(".o_popcorn_year_review_media") ? 400 : 280;
    const start = performance.now() + delay;
    const duration = 650;
    let frame;

    function count(now) {
        const progress = Math.max(0, Math.min(1, (now - start) / duration));
        if (progress === 1 || reducedMotion.matches) {
            number.textContent = value;
            return;
        }
        const eased = 1 - (1 - progress) ** 3;
        number.textContent = (target * eased).toFixed(decimals);
        frame = requestAnimationFrame(count);
    }

    number.textContent = (0).toFixed(decimals);
    frame = requestAnimationFrame(count);
    return () => {
        cancelAnimationFrame(frame);
        number.textContent = value;
    };
};
