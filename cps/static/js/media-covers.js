/* Covers of videos, audio files and images, in the lists of the standard theme.
 *
 * A browser that knows aspect-ratio gives each cover its box before the picture arrives.
 * Elsewhere the box grows when the picture arrives, so the grid is laid out again then.
 */
(function () {
    "use strict";

    if (window.CSS && CSS.supports && CSS.supports("aspect-ratio", "1 / 1")) {
        return;
    }

    var waiting = null;

    function layout() {
        waiting = null;
        $(".discover .row.display-flex, #list").each(function () {
            if ($(this).data("isotope")) {
                $(this).isotope("layout");
            }
        });
    }

    function arrived(event) {
        var picture = event.target;
        if (picture.tagName === "IMG" && /\bkind-(video|audio|image)\b/.test(picture.className) && !waiting) {
            waiting = window.setTimeout(layout, 100);
        }
    }

    // a picture that arrives, or fails to, says so with an event that does not bubble: it is caught on its way down
    document.addEventListener("load", arrived, true);
    document.addEventListener("error", arrived, true);
}());
