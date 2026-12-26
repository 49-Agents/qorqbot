(function installQorqutClickFocus() {
    "use strict";
    // Guacamole prevents the default focus transfer of its display; its own input handling must stay untouched.
    function focusRemoteDisplay(event) {
        if (event.target instanceof Element && event.target.closest(".client-main .display")) window.focus();
    }
    document.addEventListener("mousedown", focusRemoteDisplay, true);
    document.addEventListener("pointerdown", function focusTouchDisplay(event) {
        if (event.pointerType !== "mouse") focusRemoteDisplay(event);
    }, true);
})();
