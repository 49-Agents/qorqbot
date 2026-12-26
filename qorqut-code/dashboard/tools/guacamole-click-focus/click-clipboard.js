(function installQorqutClipboard() {
    "use strict";
    var TOOLBAR = "[data-qorqut-clipboard]", FIELD = "#qorqut-clipboard-text";
    var DENIED = "Browser clipboard access was denied. Press Ctrl+C with the text selected.";
    var ICON = '<svg aria-hidden="true" viewBox="0 0 24 24" focusable="false"><path d="M8 5.5h8a2 2 0 0 1 2 2V19H6V7.5a2 2 0 0 1 2-2Zm2-3h4a2 2 0 0 1 2 2v1H8v-1a2 2 0 0 1 2-2Z"/><path d="M9 10h6M9 13h6M9 16h4"/></svg>';

    // Keeps the toolbar's events from the client tile and Guacamole's keyboard; browser defaults still apply.
    function stopToolbarEvent(event) {
        var target = event.target;
        if (target && target.nodeType === 1 && target.closest && target.closest(TOOLBAR)) event.stopPropagation();
    }
    function each(names, action) { names.split(" ").forEach(action); }

    // Resolves to whether the text reached the local clipboard.
    function copyText(text, field) {
        // Only while the field still holds the focus: a late rejection must not steal it back.
        function fallback() {
            if (!field || !field.isConnected || document.activeElement !== field) return false;
            field.value = text;
            field.select();
            try { return document.execCommand("copy"); }
            catch (ignore) { return false; }
        }
        if (navigator.clipboard && navigator.clipboard.writeText) {
            try { return navigator.clipboard.writeText(text).then(function () { return true; }, fallback); }
            catch (ignore) {}
        }
        return Promise.resolve(fallback());
    }

    function mount(service, ClipboardData, remote) {
        var host = document.querySelector(".client-view");
        if (!host || host.querySelector(TOOLBAR)) return;
        var toolbar = document.createElement("section");
        toolbar.className = "qorqut-clipboard-toolbar";
        toolbar.setAttribute("data-qorqut-clipboard", "");
        toolbar.setAttribute("aria-label", "Clipboard tools");
        toolbar.innerHTML =
            '<button type="button" class="qorqut-clipboard-toggle" aria-label="Open clipboard tools" aria-expanded="false" aria-controls="qorqut-clipboard-panel">' + ICON + '</button>' +
            '<div id="qorqut-clipboard-panel" class="qorqut-clipboard-panel" hidden>' +
            '<label for="qorqut-clipboard-text">Clipboard text</label>' +
            '<textarea id="qorqut-clipboard-text" rows="4" spellcheck="false" placeholder="Paste text here with Ctrl+V"></textarea>' +
            '<div class="qorqut-clipboard-actions">' +
            '<button type="button" data-qorqut-copy>Copy</button>' +
            '<button type="button" data-qorqut-send>Send to desktop</button>' +
            '</div>' +
            '<p class="qorqut-clipboard-status" aria-live="polite"></p>' +
            '</div>';
        host.appendChild(toolbar);

        function find(selector) { return toolbar.querySelector(selector); }
        var toggle = find(".qorqut-clipboard-toggle"), panel = find(".qorqut-clipboard-panel");
        var field = find(FIELD), status = find(".qorqut-clipboard-status");
        function say(message) { status.textContent = message; }
        each("pointerdown mousedown mouseup click touchstart", function (type) { toolbar.addEventListener(type, stopToolbarEvent); });

        toggle.addEventListener("click", function () {
            var open = panel.hidden;
            panel.hidden = !open;
            toggle.setAttribute("aria-expanded", String(open));
            toggle.setAttribute("aria-label", open ? "Close clipboard tools" : "Open clipboard tools");
            if (open && remote.value !== null && !field.value) field.value = remote.value;
        });
        find("[data-qorqut-copy]").addEventListener("click", function () {
            if (remote.value === null) return say("No remote text is available yet.");
            field.value = remote.value;
            field.focus();
            field.select();
            copyText(remote.value, field).then(function (copied) {
                say(copied ? "Remote text copied. The field stays selected for review." : DENIED);
            }, function () { say(DENIED); });
        });
        find("[data-qorqut-send]").addEventListener("click", function () {
            service.setClipboard(new ClipboardData({ source: null, type: "text/plain", data: field.value })).then(
                function () { say("Text sent to the desktop clipboard. Nothing was typed or submitted."); },
                function () { say("Could not send text to the desktop clipboard."); });
        });
    }

    function start($rootScope, $injector) {
        var service = $injector.get("clipboardService"), ClipboardData = $injector.get("ClipboardData");
        var remote = { value: null };
        var routing = false, observer = null, timer = null;

        function on(names, listener) { each(names, function (name) { $rootScope.$on(name, listener); }); }
        function hasView() { return document.querySelector(".client-view"); }
        function clearRemoteClipboard() { remote.value = null; }
        function stopObserver() {
            if (observer) observer.disconnect();
            if (timer) window.clearTimeout(timer);
            observer = timer = null;
        }
        // The view may be rendered after the route event; wait for it at most 5 s.
        function watch() {
            stopObserver();
            var root = document.body || document.documentElement;
            if (!root) return;
            observer = new MutationObserver(ensureToolbar);
            observer.observe(root, { childList: true, subtree: true });
            timer = window.setTimeout(stopObserver, 5000);
        }
        function ensureToolbar() {
            if (routing) return;
            if (hasView()) stopObserver();
            mount(service, ClipboardData, remote);
        }
        function ensureOrWatch() {
            ensureToolbar();
            if (!hasView()) watch();
        }

        on("guacClipboard", function clipboardChanged(event, data) {
            if (!(data && data.source && /^text\//.test(data.type || "") && typeof data.data === "string")) return;
            remote.value = data.data;
            var field = document.querySelector(FIELD);
            if (field && document.activeElement !== field) field.value = data.data;
        });
        // Capture on window runs before Guacamole's document-capture keyboard.
        each("keydown keypress keyup input beforeinput compositionstart compositionupdate compositionend copy cut paste",
            function (type) { window.addEventListener(type, stopToolbarEvent, true); });
        on("$routeChangeStart", function routeStarted() {
            routing = true;
            clearRemoteClipboard();
            stopObserver();
            var toolbar = document.querySelector(TOOLBAR);
            if (toolbar) toolbar.remove();
        });
        on("$routeUpdate guacClientFocused", clearRemoteClipboard);
        on("$routeChangeSuccess $routeChangeError", function routeFinished() {
            routing = false;
            ensureOrWatch();
        });
        ensureOrWatch();
    }

    if (window.angular && angular.module)
        angular.module("index").run(["$rootScope", "$injector", start]);
})();
